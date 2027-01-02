"""托管代理模式（proxy.mode = "managed"）的内核配置生成。

只负责生成与校验 `config.yaml`：内核的启动/停止由 `kernel.py` 负责。
节点来源使用 mihomo 原生 `proxy-providers` 直接指向订阅 URL，本模块不解析订阅内容。
"""
from __future__ import annotations

import json
import os
import secrets as _secrets
import socket
import tempfile
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Iterable

import yaml

from .config import ConfigError

# 内核配置模板版本；调整模板结构时递增，kernel.py 依据它决定是否重新生成配置。
KERNEL_CONFIG_VERSION = 1

# 托管模式代理端口起始值（避开 Clash Verge 默认 7897）；被占用时向后顺延。
MIXED_PORT_START = 7899
MIXED_PORT_RANGE = 32

# 控制接口端口随机选取范围（仅监听 127.0.0.1）。
CONTROLLER_PORT_MIN = 20000
CONTROLLER_PORT_MAX = 45000

# 策略组固定命名；guard 的 selector_group 留空时默认取 PROXY_GROUP。
PROXY_GROUP = "代理"
AUTO_GROUP = "自动选择"
MANUAL_GROUP = "手动选择"

_PROVIDER_NAME_ALLOWED = set(
    "abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789-_"
)


@dataclass(frozen=True)
class SubscriptionProvider:
    """一个订阅在内核配置中的 provider 定义（URL 明文仅写入数据目录内的配置文件）。"""

    name: str
    url: str
    interval_hours: float = 24.0


@dataclass
class KernelPlan:
    """write_kernel_config 的结果：配置落点与本次生成的关键参数。"""

    path: Path
    info_path: Path
    version: int
    mixed_port: int
    controller_port: int
    secret: str = field(repr=False)
    provider_names: list[str] = field(default_factory=list)


# ---------------------------------------------------------------------------
# 端口与密钥
# ---------------------------------------------------------------------------


def _port_free(port: int) -> bool:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        try:
            sock.bind(("127.0.0.1", port))
            return True
        except OSError:
            return False


def find_mixed_port(start: int = MIXED_PORT_START, count: int = MIXED_PORT_RANGE) -> int:
    """在 [start, start+count) 内找第一个未被占用的端口；找不到抛 ConfigError。"""
    if not 1024 <= start <= 65535:
        raise ConfigError(f"代理端口起始值不合法：{start}")
    for port in range(start, min(start + max(count, 1), 65536)):
        if _port_free(port):
            return port
    raise ConfigError(f"{start} ~ {start + count - 1} 端口均被占用，无法启动托管内核")


def find_controller_port() -> int:
    """在随机范围内找一个可用回环端口（生成时即知，供 clash_api 复用）。"""
    for _ in range(64):
        port = _secrets.randbelow(CONTROLLER_PORT_MAX - CONTROLLER_PORT_MIN) + CONTROLLER_PORT_MIN
        if _port_free(port):
            return port
    raise ConfigError("未能找到可用的控制接口端口")


def generate_secret() -> str:
    return _secrets.token_urlsafe(24)


def provider_name_for(name: str, index: int) -> str:
    """把订阅名转成合法且稳定的 provider 名（YAML 键与文件路径共用）。"""
    cleaned = "".join(ch if ch in _PROVIDER_NAME_ALLOWED else "-" for ch in name.strip())
    cleaned = cleaned.strip("-") or f"sub-{index + 1}"
    return cleaned[:64]


# ---------------------------------------------------------------------------
# 配置生成
# ---------------------------------------------------------------------------


def build_kernel_config(
    subscriptions: Iterable[SubscriptionProvider],
    *,
    mixed_port: int,
    controller_port: int,
    secret: str,
) -> dict[str, Any]:
    """生成内核 config.yaml 对应的字典（不落盘，供测试与落盘共用）。"""
    if not 1024 <= mixed_port <= 65535:
        raise ConfigError(f"代理端口不合法：{mixed_port}")
    if not 1024 <= controller_port <= 65535:
        raise ConfigError(f"控制接口端口不合法：{controller_port}")
    if not secret:
        raise ConfigError("控制接口 secret 不能为空")

    providers: dict[str, Any] = {}
    provider_names: list[str] = []
    for index, sub in enumerate(subscriptions):
        name = provider_name_for(sub.name, index)
        # 重名订阅顺延编号，保证 provider 名唯一
        base, suffix = name, 2
        while name in providers:
            name = f"{base}-{suffix}"
            suffix += 1
        provider_names.append(name)
        providers[name] = {
            "type": "http",
            "url": sub.url,
            "interval": int(max(1.0, sub.interval_hours) * 3600),
            "path": f"./providers/{name}.yaml",
            "proxy": "DIRECT",
            "health-check": {
                "enable": True,
                "url": "https://www.gstatic.com/generate_204",
                "interval": 600,
            },
        }

    use_all = provider_names
    if provider_names:
        auto_group: dict[str, Any] = {
            "type": "url-test",
            "use": list(use_all),
            "url": "https://www.gstatic.com/generate_204",
            "interval": 300,
            "tolerance": 50,
        }
        manual_group = {
            "type": "select",
            "proxies": [AUTO_GROUP, "DIRECT"],
            "use": list(use_all),
        }
        proxy_group = {
            "type": "select",
            "proxies": [AUTO_GROUP, MANUAL_GROUP, "DIRECT"],
        }
    else:
        # 无订阅时先以直连兜底启动，等待用户添加订阅后重新生成
        auto_group = {"type": "select", "proxies": ["DIRECT"]}
        manual_group = {"type": "select", "proxies": ["DIRECT"]}
        proxy_group = {"type": "select", "proxies": [AUTO_GROUP, MANUAL_GROUP]}

    return {
        "mixed-port": mixed_port,
        "bind-address": "127.0.0.1",
        "allow-lan": False,
        "mode": "rule",
        "log-level": "info",
        "external-controller": f"127.0.0.1:{controller_port}",
        "secret": secret,
        "find-process-mode": "always",
        "profile": {"store-selected": True},
        "proxy-providers": providers,
        "proxy-groups": [
            {"name": AUTO_GROUP, **auto_group},
            {"name": MANUAL_GROUP, **manual_group},
            {"name": PROXY_GROUP, **proxy_group},
        ],
        "rules": [
            "IP-CIDR,127.0.0.0/8,DIRECT,no-resolve",
            "IP-CIDR,10.0.0.0/8,DIRECT,no-resolve",
            "IP-CIDR,172.16.0.0/12,DIRECT,no-resolve",
            "IP-CIDR,192.168.0.0/16,DIRECT,no-resolve",
            "GEOIP,CN,DIRECT",
            f"MATCH,{PROXY_GROUP}",
        ],
    }


def validate_kernel_config(cfg: dict[str, Any]) -> list[str]:
    """校验生成结果的关键字段，返回问题列表（空列表表示通过）。"""
    errors: list[str] = []
    if not isinstance(cfg, dict):
        return ["配置不是字典"]

    port = cfg.get("mixed-port")
    if not isinstance(port, int) or not 1024 <= port <= 65535:
        errors.append(f"mixed-port 不合法：{port!r}")
    controller = cfg.get("external-controller")
    if not isinstance(controller, str) or not controller.startswith("127.0.0.1:"):
        errors.append(f"external-controller 不合法：{controller!r}")
    if not isinstance(cfg.get("secret"), str) or not cfg["secret"]:
        errors.append("secret 缺失")
    if cfg.get("find-process-mode") != "always":
        errors.append("find-process-mode 必须为 always（应用识别依赖）")
    if not isinstance(cfg.get("profile"), dict) or cfg["profile"].get("store-selected") is not True:
        errors.append("profile.store-selected 必须为 true")

    providers = cfg.get("proxy-providers")
    names: set[str] = set()
    if not isinstance(providers, dict):
        errors.append("proxy-providers 缺失")
    else:
        for name, body in providers.items():
            names.add(name)
            if not isinstance(body, dict) or not str(body.get("url") or "").strip():
                errors.append(f"provider「{name}」缺少 url")

    groups = cfg.get("proxy-groups")
    group_names = {g.get("name") for g in groups} if isinstance(groups, list) else set()
    for expected in (AUTO_GROUP, MANUAL_GROUP, PROXY_GROUP):
        if expected not in group_names:
            errors.append(f"缺少策略组「{expected}」")
    rules = cfg.get("rules")
    if not isinstance(rules, list) or not rules:
        errors.append("rules 缺失")
    elif not any(isinstance(r, str) and r.startswith("MATCH,") for r in rules):
        errors.append("rules 缺少 MATCH 兜底")
    return errors


# ---------------------------------------------------------------------------
# 落盘
# ---------------------------------------------------------------------------


def _atomic_write(path: Path, text: str, mode: int) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(dir=str(path.parent), prefix=f".{path.name}.", suffix=".tmp")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(text)
        os.chmod(tmp_name, mode)
        os.replace(tmp_name, path)
    except BaseException:
        try:
            os.unlink(tmp_name)
        except OSError:
            pass
        raise


def write_kernel_config(
    kernel_dir: Path,
    subscriptions: Iterable[SubscriptionProvider],
    *,
    mixed_port: int | None = None,
    controller_port: int | None = None,
    secret: str | None = None,
) -> KernelPlan:
    """生成并写入 `config.yaml` 与信息文件 `kernel-info.json`（均 0600）。

    端口/secret 未显式给出时自动探测与生成；信息文件供 kernel.py 与后续
    启动复用（生成时即知，无需从配置文件反解 secret）。
    """
    kernel_dir = Path(kernel_dir).expanduser()
    if mixed_port is None:
        mixed_port = find_mixed_port()
    if controller_port is None:
        controller_port = find_controller_port()
    if not secret:
        secret = generate_secret()

    subs = [s for s in subscriptions]
    cfg = build_kernel_config(
        subs, mixed_port=mixed_port, controller_port=controller_port, secret=secret
    )
    # 与 build_kernel_config 内部一致的清洗结果，供 kernel/guard 按名引用 provider
    actual_names: list[str] = []
    seen: set[str] = set()
    for index, sub in enumerate(subs):
        name = provider_name_for(sub.name, index)
        base, suffix = name, 2
        while name in seen:
            name = f"{base}-{suffix}"
            suffix += 1
        seen.add(name)
        actual_names.append(name)
    errors = validate_kernel_config(cfg)
    if errors:
        raise ConfigError("内核配置生成失败：" + "；".join(errors))

    text = yaml.safe_dump(cfg, allow_unicode=True, sort_keys=False)
    config_path = kernel_dir / "config.yaml"
    _atomic_write(config_path, text, 0o600)

    info = {
        "version": KERNEL_CONFIG_VERSION,
        "mixed_port": mixed_port,
        "controller_port": controller_port,
        "secret": secret,
        "providers": actual_names,
    }
    info_path = kernel_dir / "kernel-info.json"
    _atomic_write(info_path, json.dumps(info, ensure_ascii=False, indent=2), 0o600)
    return KernelPlan(
        path=config_path,
        info_path=info_path,
        version=KERNEL_CONFIG_VERSION,
        mixed_port=mixed_port,
        controller_port=controller_port,
        secret=secret,
        provider_names=actual_names,
    )


def read_kernel_info(kernel_dir: Path) -> dict[str, Any] | None:
    """读取 kernel-info.json；缺失或损坏时返回 None。"""
    path = Path(kernel_dir).expanduser() / "kernel-info.json"
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    return data if isinstance(data, dict) else None

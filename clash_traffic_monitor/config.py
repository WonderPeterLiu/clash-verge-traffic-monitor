"""Clash Verge 配置发现、控制接口候选生成与应用设置加载。

设计原则：
- 只从本机 Clash Verge 配置目录读取必要信息（控制接口、secret、订阅文件）。
- secret 仅保存在内存中，不写入日志、状态接口或数据库。
- 同时兼容 Clash Verge Rev 的服务模式（Unix 套接字）与普通外部控制端口。
"""
from __future__ import annotations

import json
import logging
import os
import sys
import tempfile
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import yaml

logger = logging.getLogger(__name__)

__version__ = "1.0.0"

APP_ID = "clash-verge-traffic-monitor"

# ---------------------------------------------------------------------------
# 托管代理模式（P2）：锁定的 mihomo 内核版本
# 升级内核时同步更新 THIRD_PARTY_NOTICES.md 与 kernel_fetch.KERNEL_SHA256
# ---------------------------------------------------------------------------

KERNEL_VERSION = "v1.19.17"
KERNEL_REVISION = "a001b1b"
KERNEL_SOURCE_URL = f"https://github.com/MetaCubeX/mihomo/releases/tag/{KERNEL_VERSION}"
CLASH_RUNTIME_FILES = ("clash-verge.yaml", "config.yaml")
CONFIG_FILE_KEYS = {
    "clash_dir",
    "controller",
    "poll_interval",
    "retention_days",
    "web_host",
    "web_port",
    "process_matching",
    "db_path",
    "proxy",
    "guard",
    "alerts",
    "subscriptions",
    "autostart",
    "update_check",
}

# 托管代理模式默认设置；可通过 config.json 的 proxy 块覆盖。
PROXY_DEFAULTS: dict[str, Any] = {
    "mode": "attached",  # attached：依附 Clash Verge；managed：本工具托管 mihomo 内核
    "kernel_path": "",  # 手动指定的内核路径；空表示按需下载到数据目录 kernel/bin/
    "preferred_region": "",  # 自动选择优先地区（如日本、美国）；空表示不限
}

# 代理守护默认设置；可通过 config.json 的 guard 块覆盖。
GUARD_DEFAULTS: dict[str, Any] = {
    "enabled": True,
    "interval": 30.0,
    "online_probe": True,
    "test_url": "https://www.gstatic.com/generate_204",
    "latency_threshold_ms": 3000,
    "probe_timeout_ms": 5000,
    "selector_group": "",
    "app_path": "",
    "mixed_port": 0,
    "delay_sample_interval": 300,
}

# 代理守护自动策略默认设置；可通过 config.json 的 guard.policy 块覆盖。
GUARD_POLICY_DEFAULTS: dict[str, Any] = {
    "auto_ensure": True,
    "auto_fix": True,
    "fix_trigger": "slow",
    "bad_stable_seconds": 90,
    "fix_cooldown_seconds": 300,
    "max_fixes_per_hour": 3,
    "respect_manual_stop": True,
}

# 开机自启默认设置；可通过 config.json 的 autostart 块覆盖。
AUTOSTART_DEFAULTS: dict[str, Any] = {
    "enabled": False,
}

# 应用内更新检查默认设置；可通过 config.json 的 update_check 块覆盖。
UPDATE_CHECK_DEFAULTS: dict[str, Any] = {
    "enabled": True,
    "check_interval_hours": 24,
}

# 提醒与通知默认设置；可通过 config.json 的 alerts 块覆盖。
ALERTS_DEFAULTS: dict[str, Any] = {
    "enabled": True,
    "low_quota_ratio": 0.10,
    "expire_days": 3,
    "notify_guard": True,
    "notify_actions": True,
    "system_notifications": True,
}

# 订阅后台任务默认设置；可通过 config.json 的 subscriptions 块覆盖。
SUBSCRIPTIONS_DEFAULTS: dict[str, Any] = {
    "auto_update_enabled": True,
    "auto_update_check_interval": 60.0,
    "auto_update_retry_delay": 60.0,
    "snapshot_interval": 300.0,
}


class ConfigError(RuntimeError):
    """配置缺失或格式不合法。"""


@dataclass(frozen=True)
class ClashEndpoint:
    """一个可供探测的 Clash 控制接口。"""

    kind: str  # "unix" | "http"
    address: str  # 套接字路径或完整 URL
    secret: str = field(default="", repr=False)

    @property
    def display(self) -> str:
        if self.kind == "unix":
            return f"unix://{self.address}"
        return self.address


@dataclass
class MonitorSettings:
    """合并 CLI / 环境变量 / 配置文件 / 默认值后的运行设置。"""

    data_dir: Path
    db_path: Path
    clash_dir: Path | None = None
    poll_interval: float = 1.0
    retention_days: int = 90
    web_host: str = "127.0.0.1"
    web_port: int = 8787
    process_matching: bool = True
    explicit_controller: str | None = None
    explicit_secret: str | None = field(default=None, repr=False)
    config_path: Path | None = None
    proxy: dict[str, Any] = field(default_factory=dict)
    guard: dict[str, Any] = field(default_factory=dict)
    alerts: dict[str, Any] = field(default_factory=dict)
    subscriptions: dict[str, Any] = field(default_factory=dict)
    autostart: dict[str, Any] = field(default_factory=dict)
    update_check: dict[str, Any] = field(default_factory=dict)


# ---------------------------------------------------------------------------
# 路径与默认值
# ---------------------------------------------------------------------------


def env_value(name: str) -> str | None:
    value = os.environ.get(name)
    if value is None:
        return None
    value = value.strip()
    return value or None


def default_data_dir() -> Path:
    override = env_value("CVTM_DATA_DIR")
    if override:
        return Path(override).expanduser()
    if sys.platform == "darwin":
        return Path.home() / "Library" / "Application Support" / APP_ID
    if os.name == "nt":
        base = env_value("LOCALAPPDATA") or env_value("APPDATA")
        if base:
            return Path(base) / APP_ID
        return Path.home() / "AppData" / "Local" / APP_ID
    base = env_value("XDG_DATA_HOME") or str(Path.home() / ".local" / "share")
    return Path(base) / APP_ID


def candidate_clash_dirs() -> list[Path]:
    """按优先级列出 Clash Verge 的可能配置目录。"""
    home = Path.home()
    dirs: list[Path] = []
    if sys.platform == "darwin":
        support = home / "Library" / "Application Support"
        dirs += [
            support / "io.github.clash-verge-rev.clash-verge-rev",
            support / "io.github.clash-verge-rev.clash-verge",
            support / "clash-verge-rev",
            support / "clash-verge",
        ]
    elif os.name == "nt":
        appdata = env_value("APPDATA")
        local = env_value("LOCALAPPDATA")
        for base in (appdata, local):
            if base:
                dirs += [
                    Path(base) / "io.github.clash-verge-rev.clash-verge-rev",
                    Path(base) / "io.github.clash-verge-rev.clash-verge",
                    Path(base) / "clash-verge",
                ]
    else:
        xdg_data = env_value("XDG_DATA_HOME") or str(home / ".local" / "share")
        xdg_config = env_value("XDG_CONFIG_HOME") or str(home / ".config")
        dirs += [
            Path(xdg_data) / "io.github.clash-verge-rev.clash-verge-rev",
            Path(xdg_config) / "io.github.clash-verge-rev.clash-verge-rev",
            Path(xdg_config) / "clash-verge",
            Path(xdg_data) / "clash-verge",
        ]
    # 去重并保持顺序
    seen: set[str] = set()
    unique: list[Path] = []
    for path in dirs:
        key = str(path)
        if key not in seen:
            seen.add(key)
            unique.append(path)
    return unique


def _looks_like_clash_dir(path: Path) -> bool:
    if not path.is_dir():
        return False
    return any((path / name).is_file() for name in ("clash-verge.yaml", "config.yaml", "profiles.yaml"))


def detect_clash_dir(explicit: str | Path | None = None) -> Path | None:
    """定位 Clash Verge 配置目录。显式指定但不存在时抛出 ConfigError。"""
    if explicit is not None and str(explicit).strip():
        path = Path(explicit).expanduser()
        if not path.exists():
            raise ConfigError(f"Clash Verge 配置目录不存在：{path}")
        if not path.is_dir():
            raise ConfigError(f"Clash Verge 配置路径不是目录：{path}")
        if not _looks_like_clash_dir(path):
            raise ConfigError(f"目录中未找到 clash-verge.yaml / config.yaml / profiles.yaml：{path}")
        return path.resolve()
    env_dir = env_value("CVTM_CLASH_DIR")
    if env_dir:
        return detect_clash_dir(env_dir)
    for candidate in candidate_clash_dirs():
        if _looks_like_clash_dir(candidate):
            return candidate.resolve()
    return None


# ---------------------------------------------------------------------------
# 应用配置文件
# ---------------------------------------------------------------------------


def _validate_app_config(raw: Any, config_path: Path) -> dict[str, Any]:
    if raw is None:
        return {}
    if not isinstance(raw, dict):
        raise ConfigError(f"配置文件顶层必须是 JSON 对象：{config_path}")
    unknown = sorted(set(raw) - CONFIG_FILE_KEYS)
    if unknown:
        raise ConfigError(f"配置文件包含未知配置项 {', '.join(unknown)}：{config_path}")
    result: dict[str, Any] = {}
    for key, value in raw.items():
        if value is None:
            continue
        if key in ("clash_dir", "controller", "web_host"):
            if not isinstance(value, str) or not value.strip():
                raise ConfigError(f"配置项 {key} 必须是非空字符串：{config_path}")
            if key in ("clash_dir",) and not Path(value).expanduser().is_absolute():
                value = str((config_path.parent / value).resolve())
            result[key] = value.strip() if key != "clash_dir" else value
        elif key == "db_path":
            if not isinstance(value, str) or not value.strip():
                raise ConfigError(f"配置项 db_path 必须是非空字符串：{config_path}")
            path = Path(value).expanduser()
            if not path.is_absolute():
                path = (config_path.parent / path).resolve()
            result[key] = str(path)
        elif key == "poll_interval":
            if isinstance(value, bool) or not isinstance(value, (int, float)):
                raise ConfigError(f"配置项 poll_interval 必须是数字：{config_path}")
            result[key] = float(value)
        elif key == "retention_days":
            if isinstance(value, bool) or not isinstance(value, int):
                raise ConfigError(f"配置项 retention_days 必须是整数：{config_path}")
            result[key] = value
        elif key == "web_port":
            if isinstance(value, bool) or not isinstance(value, int):
                raise ConfigError(f"配置项 web_port 必须是整数：{config_path}")
            result[key] = value
        elif key == "process_matching":
            if not isinstance(value, bool):
                raise ConfigError(f"配置项 process_matching 必须是布尔值：{config_path}")
            result[key] = value
        elif key == "proxy":
            result[key] = _validate_proxy_config(value, config_path)
        elif key == "guard":
            result[key] = _validate_guard_config(value, config_path)
        elif key == "alerts":
            result[key] = _validate_alerts_config(value, config_path)
        elif key == "subscriptions":
            result[key] = _validate_subscriptions_config(value, config_path)
        elif key == "autostart":
            result[key] = _validate_autostart_config(value, config_path)
        elif key == "update_check":
            result[key] = _validate_update_check_config(value, config_path)
    return result


def _validate_proxy_config(raw: Any, config_path: Path) -> dict[str, Any]:
    if not isinstance(raw, dict):
        raise ConfigError(f"配置块 proxy 必须是对象：{config_path}")
    unknown = sorted(set(raw) - set(PROXY_DEFAULTS))
    if unknown:
        raise ConfigError(f"配置块 proxy 包含未知项 {', '.join(unknown)}：{config_path}")
    result = dict(PROXY_DEFAULTS)
    mode = str(raw.get("mode", PROXY_DEFAULTS["mode"])).strip().lower()
    if mode not in ("attached", "managed"):
        raise ConfigError(f"配置项 proxy.mode 只能是 attached 或 managed：{config_path}")
    result["mode"] = mode
    kernel_path = raw.get("kernel_path", PROXY_DEFAULTS["kernel_path"])
    if not isinstance(kernel_path, str):
        raise ConfigError(f"配置项 proxy.kernel_path 必须是字符串：{config_path}")
    result["kernel_path"] = kernel_path.strip()
    preferred_region = raw.get("preferred_region", PROXY_DEFAULTS["preferred_region"])
    if not isinstance(preferred_region, str):
        raise ConfigError(f"配置项 proxy.preferred_region 必须是字符串：{config_path}")
    result["preferred_region"] = preferred_region.strip()
    return result


def _validate_number(
    section: str, key: str, value: Any, low: float, high: float, config_path: Path, *, integer: bool = False
) -> float | int:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        kind = "整数" if integer else "数字"
        raise ConfigError(f"配置项 {section}.{key} 必须是{kind}：{config_path}")
    if integer and not isinstance(value, int):
        raise ConfigError(f"配置项 {section}.{key} 必须是整数：{config_path}")
    if not low <= float(value) <= high:
        raise ConfigError(f"配置项 {section}.{key} 必须在 {low:g} 到 {high:g} 之间：{config_path}")
    return value if integer else float(value)


def _validate_bool(section: str, key: str, value: Any, config_path: Path) -> bool:
    if not isinstance(value, bool):
        raise ConfigError(f"配置项 {section}.{key} 必须是布尔值：{config_path}")
    return value


def _validate_alerts_config(raw: Any, config_path: Path) -> dict[str, Any]:
    """校验 config.json 的 alerts 配置块。"""
    if not isinstance(raw, dict):
        raise ConfigError(f"配置项 alerts 必须是 JSON 对象：{config_path}")
    unknown = sorted(set(raw) - set(ALERTS_DEFAULTS))
    if unknown:
        raise ConfigError(f"配置项 alerts 包含未知字段 {', '.join(unknown)}：{config_path}")
    result: dict[str, Any] = {}
    for key, value in raw.items():
        if value is None:
            continue
        if key in ("enabled", "notify_guard", "notify_actions", "system_notifications"):
            result[key] = _validate_bool("alerts", key, value, config_path)
        elif key == "low_quota_ratio":
            result[key] = _validate_number("alerts", key, value, 0.01, 0.9, config_path)
        elif key == "expire_days":
            result[key] = _validate_number("alerts", key, value, 1, 60, config_path, integer=True)
    return result


def _validate_subscriptions_config(raw: Any, config_path: Path) -> dict[str, Any]:
    """校验 config.json 的 subscriptions 配置块。"""
    if not isinstance(raw, dict):
        raise ConfigError(f"配置项 subscriptions 必须是 JSON 对象：{config_path}")
    unknown = sorted(set(raw) - set(SUBSCRIPTIONS_DEFAULTS))
    if unknown:
        raise ConfigError(f"配置项 subscriptions 包含未知字段 {', '.join(unknown)}：{config_path}")
    result: dict[str, Any] = {}
    for key, value in raw.items():
        if value is None:
            continue
        if key == "auto_update_enabled":
            result[key] = _validate_bool("subscriptions", key, value, config_path)
        elif key in ("auto_update_check_interval", "auto_update_retry_delay"):
            result[key] = _validate_number("subscriptions", key, value, 5, 3600, config_path)
        elif key == "snapshot_interval":
            result[key] = _validate_number("subscriptions", key, value, 30, 86400, config_path)
    return result


def _validate_guard_policy_config(raw: Any, config_path: Path) -> dict[str, Any]:
    """校验 config.json 的 guard.policy 配置块。"""
    if not isinstance(raw, dict):
        raise ConfigError(f"配置项 guard.policy 必须是 JSON 对象：{config_path}")
    unknown = sorted(set(raw) - set(GUARD_POLICY_DEFAULTS))
    if unknown:
        raise ConfigError(f"配置项 guard.policy 包含未知字段 {', '.join(unknown)}：{config_path}")
    result: dict[str, Any] = {}
    for key, value in raw.items():
        if value is None:
            continue
        if key in ("auto_ensure", "auto_fix", "respect_manual_stop"):
            result[key] = _validate_bool("guard.policy", key, value, config_path)
        elif key == "fix_trigger":
            if value not in ("offline", "slow", "never"):
                raise ConfigError(
                    f"配置项 guard.policy.fix_trigger 必须是 offline / slow / never 之一：{config_path}"
                )
            result[key] = value
        elif key == "bad_stable_seconds":
            result[key] = _validate_number("guard.policy", key, value, 0, 3600, config_path)
        elif key == "fix_cooldown_seconds":
            result[key] = _validate_number("guard.policy", key, value, 30, 3600, config_path)
        elif key == "max_fixes_per_hour":
            result[key] = _validate_number(
                "guard.policy", key, value, 1, 20, config_path, integer=True
            )
    return result


def _validate_guard_config(raw: Any, config_path: Path) -> dict[str, Any]:
    """校验 config.json 的 guard 配置块（仅接受已知字段与合法范围）。"""
    if not isinstance(raw, dict):
        raise ConfigError(f"配置项 guard 必须是 JSON 对象：{config_path}")
    unknown = sorted(set(raw) - set(GUARD_DEFAULTS) - {"policy"})
    if unknown:
        raise ConfigError(f"配置项 guard 包含未知字段 {', '.join(unknown)}：{config_path}")
    result: dict[str, Any] = {}
    for key, value in raw.items():
        if value is None:
            continue
        if key in ("enabled", "online_probe"):
            if not isinstance(value, bool):
                raise ConfigError(f"配置项 guard.{key} 必须是布尔值：{config_path}")
            result[key] = value
        elif key == "interval":
            if isinstance(value, bool) or not isinstance(value, (int, float)):
                raise ConfigError(f"配置项 guard.interval 必须是数字：{config_path}")
            if not 5 <= float(value) <= 600:
                raise ConfigError(f"配置项 guard.interval 必须在 5 到 600 秒之间：{config_path}")
            result[key] = float(value)
        elif key in ("latency_threshold_ms", "probe_timeout_ms", "mixed_port", "delay_sample_interval"):
            if isinstance(value, bool) or not isinstance(value, int):
                raise ConfigError(f"配置项 guard.{key} 必须是整数：{config_path}")
            limits = {
                "latency_threshold_ms": (100, 60000),
                "probe_timeout_ms": (500, 30000),
                "mixed_port": (0, 65535),
                "delay_sample_interval": (60, 3600),
            }[key]
            if not limits[0] <= value <= limits[1]:
                raise ConfigError(
                    f"配置项 guard.{key} 必须在 {limits[0]} 到 {limits[1]} 之间：{config_path}"
                )
            result[key] = value
        elif key == "test_url":
            if not isinstance(value, str) or not value.strip().startswith(("http://", "https://")):
                raise ConfigError(f"配置项 guard.test_url 必须是 http(s) 地址：{config_path}")
            result[key] = value.strip()
        elif key in ("selector_group", "app_path"):
            if not isinstance(value, str):
                raise ConfigError(f"配置项 guard.{key} 必须是字符串：{config_path}")
            result[key] = value.strip()
        elif key == "policy":
            result[key] = _validate_guard_policy_config(value, config_path)
    return result


def _validate_autostart_config(raw: Any, config_path: Path) -> dict[str, Any]:
    """校验 config.json 的 autostart 配置块。"""
    if not isinstance(raw, dict):
        raise ConfigError(f"配置项 autostart 必须是 JSON 对象：{config_path}")
    unknown = sorted(set(raw) - set(AUTOSTART_DEFAULTS))
    if unknown:
        raise ConfigError(f"配置项 autostart 包含未知字段 {', '.join(unknown)}：{config_path}")
    result: dict[str, Any] = {}
    for key, value in raw.items():
        if value is None:
            continue
        if key == "enabled":
            result[key] = _validate_bool("autostart", key, value, config_path)
    return result


def _validate_update_check_config(raw: Any, config_path: Path) -> dict[str, Any]:
    """校验 config.json 的 update_check 配置块。"""
    if not isinstance(raw, dict):
        raise ConfigError(f"配置项 update_check 必须是 JSON 对象：{config_path}")
    unknown = sorted(set(raw) - set(UPDATE_CHECK_DEFAULTS))
    if unknown:
        raise ConfigError(f"配置项 update_check 包含未知字段 {', '.join(unknown)}：{config_path}")
    result: dict[str, Any] = {}
    for key, value in raw.items():
        if value is None:
            continue
        if key == "enabled":
            result[key] = _validate_bool("update_check", key, value, config_path)
        elif key == "check_interval_hours":
            result[key] = _validate_number(
                "update_check", key, value, 1, 168, config_path, integer=True
            )
    return result


def load_app_config(config_path: Path | None, *, must_exist: bool = False) -> dict[str, Any]:
    """读取 JSON 应用配置；默认路径不存在时返回空配置。"""
    if config_path is None:
        return {}
    path = Path(config_path).expanduser()
    if not path.exists():
        if must_exist:
            raise ConfigError(f"应用配置文件不存在：{path}")
        return {}
    try:
        text = path.read_text(encoding="utf-8")
    except OSError as exc:
        raise ConfigError(f"无法读取应用配置文件 {path}：{exc}") from exc
    try:
        raw = json.loads(text) if text.strip() else {}
    except json.JSONDecodeError as exc:
        raise ConfigError(f"应用配置文件不是合法 JSON（第 {exc.lineno} 行）：{path}") from exc
    return _validate_app_config(raw, path.resolve())


def update_proxy_preference(config_path: Path | None, preferred_region: str) -> None:
    """原地更新 config.json 的 proxy.preferred_region，保留其余配置不变。"""
    path = Path(config_path).expanduser() if config_path is not None else default_data_dir() / "config.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    raw: dict[str, Any] = {}
    if path.exists():
        try:
            loaded = json.loads(path.read_text(encoding="utf-8") or "{}")
            if not isinstance(loaded, dict):
                raise ConfigError(f"应用配置文件顶层必须是对象：{path}")
            raw = loaded
        except (OSError, json.JSONDecodeError) as exc:
            raise ConfigError(f"无法读取应用配置文件 {path}：{exc}") from exc
    proxy = dict(raw.get("proxy") or {})
    proxy["preferred_region"] = str(preferred_region or "").strip()
    _validate_proxy_config(proxy, path.resolve())
    raw["proxy"] = proxy
    fd, tmp_name = tempfile.mkstemp(dir=str(path.parent), prefix=f".{path.name}.", suffix=".tmp")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            json.dump(raw, handle, ensure_ascii=False, indent=2)
            handle.write("\n")
        os.chmod(tmp_name, 0o600)
        os.replace(tmp_name, path)
    except BaseException:
        try:
            os.unlink(tmp_name)
        except OSError:
            pass
        raise


def resolve_settings(args: Any | None = None) -> MonitorSettings:
    """合并配置来源，优先级：CLI > 环境变量 > 应用配置 > 默认值。"""
    get = (lambda name: getattr(args, name, None)) if args is not None else (lambda _name: None)

    data_dir = default_data_dir().expanduser()
    explicit_config = get("config") or env_value("CVTM_CONFIG")
    if explicit_config:
        config_path: Path | None = Path(explicit_config).expanduser()
        if not config_path.is_absolute():
            config_path = (Path.cwd() / config_path).resolve()
    else:
        candidate = data_dir / "config.json"
        config_path = candidate if candidate.exists() else None
    file_cfg = load_app_config(config_path, must_exist=bool(explicit_config))

    clash_dir: Path | None
    clash_explicit = get("clash_dir") or env_value("CVTM_CLASH_DIR") or file_cfg.get("clash_dir")
    try:
        clash_dir = detect_clash_dir(clash_explicit)
    except ConfigError:
        raise
    if clash_dir is None:
        clash_dir = None  # 数据导出/仅看板命令可在没有 Clash 的机器上运行

    controller = get("controller") or env_value("CVTM_CONTROLLER") or file_cfg.get("controller")
    secret = env_value("CVTM_SECRET")

    db_raw = get("db") or file_cfg.get("db_path")
    db_path = Path(db_raw).expanduser() if db_raw else data_dir / "traffic.db"
    if not db_path.is_absolute():
        db_path = (Path.cwd() / db_path).resolve()

    poll_interval = get("interval") if get("interval") is not None else file_cfg.get("poll_interval", 1.0)
    retention_days = get("retention_days") if get("retention_days") is not None else file_cfg.get("retention_days", 90)
    web_host = get("host") or file_cfg.get("web_host") or "127.0.0.1"
    web_port = get("port") if get("port") is not None else file_cfg.get("web_port", 8787)
    process_matching = (
        get("process_matching") if get("process_matching") is not None else file_cfg.get("process_matching", True)
    )

    try:
        poll_interval = float(poll_interval)
        retention_days = int(retention_days)
        web_port = int(web_port)
    except (TypeError, ValueError) as exc:
        raise ConfigError("poll_interval / retention_days / web_port 类型不合法") from exc

    if not 0.2 <= poll_interval <= 60:
        raise ConfigError("poll_interval 必须在 0.2 到 60 秒之间")
    if retention_days < 0:
        raise ConfigError("retention_days 不能为负数（0 表示不自动清理）")
    if not 1 <= web_port <= 65535:
        raise ConfigError("web_port 必须在 1 到 65535 之间")
    if not isinstance(web_host, str) or not web_host.strip():
        raise ConfigError("web_host 不能为空")
    if not isinstance(process_matching, bool):
        raise ConfigError("process_matching 必须是布尔值")

    proxy = dict(PROXY_DEFAULTS)
    proxy.update(file_cfg.get("proxy") or {})
    guard = dict(GUARD_DEFAULTS)
    file_guard = dict(file_cfg.get("guard") or {})
    guard_policy = dict(GUARD_POLICY_DEFAULTS)
    guard_policy.update(file_guard.get("policy") or {})
    guard.update(file_guard)
    guard["policy"] = guard_policy
    alerts = dict(ALERTS_DEFAULTS)
    alerts.update(file_cfg.get("alerts") or {})
    subscriptions = dict(SUBSCRIPTIONS_DEFAULTS)
    subscriptions.update(file_cfg.get("subscriptions") or {})
    autostart = dict(AUTOSTART_DEFAULTS)
    autostart.update(file_cfg.get("autostart") or {})
    update_check = dict(UPDATE_CHECK_DEFAULTS)
    update_check.update(file_cfg.get("update_check") or {})

    return MonitorSettings(
        data_dir=data_dir,
        db_path=db_path,
        clash_dir=clash_dir,
        poll_interval=poll_interval,
        retention_days=retention_days,
        web_host=web_host.strip(),
        web_port=web_port,
        process_matching=process_matching,
        explicit_controller=str(controller).strip() if controller else None,
        explicit_secret=secret,
        config_path=config_path,
        proxy=proxy,
        guard=guard,
        alerts=alerts,
        subscriptions=subscriptions,
        autostart=autostart,
        update_check=update_check,
    )


# ---------------------------------------------------------------------------
# Clash Verge 配置读取
# ---------------------------------------------------------------------------


def load_yaml_file(path: Path) -> Any:
    try:
        text = path.read_text(encoding="utf-8")
    except OSError as exc:
        raise ConfigError(f"无法读取 YAML 文件 {path}：{exc}") from exc
    try:
        return yaml.safe_load(text)
    except yaml.YAMLError as exc:
        raise ConfigError(f"YAML 解析失败：{path}") from exc


def read_runtime_configs(clash_dir: Path) -> dict[str, dict[str, Any]]:
    """读取运行配置候选文件；单个文件损坏时跳过并记录警告。"""
    configs: dict[str, dict[str, Any]] = {}
    for name in CLASH_RUNTIME_FILES:
        path = clash_dir / name
        if not path.is_file():
            continue
        try:
            data = load_yaml_file(path)
        except ConfigError as exc:
            logger.warning("%s，已跳过该文件", exc)
            continue
        if isinstance(data, dict):
            configs[name] = data
        elif data is not None:
            logger.warning("运行配置 %s 顶层不是映射，已跳过", path)
    return configs


def normalize_controller(value: Any) -> str | None:
    """把 external-controller 配置规范化为 URL，便于本机客户端访问。"""
    if value is None:
        return None
    text = str(value).strip().strip("'\"")
    if not text:
        return None
    if not text.startswith("unix://"):
        text = text.rstrip("/")
        if not text:
            return None
    if text.startswith("unix://"):
        path = text[len("unix://") :]
        return f"unix://{path}" if path else None
    if text.startswith(("http://", "https://")):
        return text.rstrip("/")
    text = text.lstrip("/")
    if text.startswith(":"):
        text = "127.0.0.1" + text
    if ":" not in text:
        return f"http://{text}"
    host, port = text.rsplit(":", 1)
    host = host.strip().strip("[]")
    if host in ("", "*", "0.0.0.0", "::"):
        host = "127.0.0.1"
    if ":" in host and not host.startswith("["):
        host = f"[{host}]"
    return f"http://{host}:{port}"


def _read_secret(configs: dict[str, dict[str, Any]]) -> str:
    for name in CLASH_RUNTIME_FILES:
        cfg = configs.get(name)
        if cfg and cfg.get("secret") is not None:
            secret = str(cfg.get("secret")).strip()
            if secret:
                return secret
    return ""


def _service_socket_candidates() -> list[Path]:
    if os.name != "posix" or not hasattr(os, "getuid"):
        return []
    uid = os.getuid()
    result: list[Path] = []
    for root in ("/var/run/clash-verge-service", "/run/clash-verge-service"):
        path = Path(root) / "users" / str(uid) / "verge-mihomo.sock"
        if path.exists() and path not in result:
            result.append(path)
    return result


def discover_endpoints(
    clash_dir: Path,
    explicit_controller: str | None = None,
    explicit_secret: str | None = None,
) -> list[ClashEndpoint]:
    """生成按优先级排列的控制接口候选。

    顺序：显式 controller > 服务模式 Unix 套接字 > 配置中的 Unix 套接字 > 配置中的 TCP 控制器。
    """
    configs = read_runtime_configs(clash_dir)
    if explicit_secret is not None and explicit_secret != "":
        secret = explicit_secret
    else:
        secret = _read_secret(configs)

    if explicit_controller:
        controller = normalize_controller(explicit_controller)
        if not controller:
            raise ConfigError("controller 地址为空或格式不合法")
        if controller.startswith("unix://"):
            return [ClashEndpoint("unix", controller[len("unix://") :], secret)]
        return [ClashEndpoint("http", controller, secret)]

    endpoints: list[ClashEndpoint] = []
    seen: set[tuple[str, str]] = set()

    def add(kind: str, address: str) -> None:
        key = (kind, address)
        if key not in seen:
            seen.add(key)
            endpoints.append(ClashEndpoint(kind, address, secret))

    for sock in _service_socket_candidates():
        add("unix", str(sock))

    # 兼容 unix:///path 写在外层配置中的情况
    for name in CLASH_RUNTIME_FILES:
        cfg = configs.get(name) or {}
        raw = cfg.get("external-controller-unix")
        if isinstance(raw, str):
            raw = raw.strip()
            if raw.startswith("unix://"):
                raw = raw[len("unix://") :]
            if raw:
                path = Path(raw).expanduser()
                if path.exists():
                    add("unix", str(path))

    for name in CLASH_RUNTIME_FILES:
        cfg = configs.get(name) or {}
        url = normalize_controller(cfg.get("external-controller"))
        if url and not url.startswith("unix://"):
            add("http", url)

    return endpoints


def controller_source_hint(clash_dir: Path) -> str:
    """用于 doctor 输出：说明是否检测到服务模式套接字。"""
    sockets = _service_socket_candidates()
    if sockets:
        return "Clash Verge 服务模式（Unix 套接字）"
    return "Clash Verge 普通模式 / 外部控制端口"

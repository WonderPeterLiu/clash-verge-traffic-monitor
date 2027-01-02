"""代理守护：检测 Clash Verge 代理状态，并在用户显式触发时执行开启 / 修复节点 / 关闭。

判定与技能 clash-plus-monitor 保持一致，并扩展两种“已开启”判定：
    port_listening   混合端口在监听（内核已加载配置）
    system_proxy_on  系统代理指向混合端口
    vpn_on           port_listening and system_proxy_on
    tun_active       /configs 中 tun.enable=true 且内核正在运行（TUN 模式）
    proxy_active     vpn_on or tun_active
    online           经代理访问 test_url 得到 204
    ok               proxy_active and online

默认策略由 guard.policy 控制（auto_ensure / auto_fix / 防抖 / 冷却 / 上限），
手动关闭标记持久化到 meta（guard_manual_stop），系统状态探测异常时不执行自动动作；
不修改任何 Clash 配置文件。
"""
from __future__ import annotations

import copy
import logging
import os
import re
import threading
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable

from .clash_api import ClashAPIError, ClashClient, ClashControllerError, discover_controller
from .config import (
    GUARD_DEFAULTS,
    GUARD_POLICY_DEFAULTS,
    PROXY_DEFAULTS,
    ClashEndpoint,
    ConfigError,
    MonitorSettings,
    load_yaml_file,
    normalize_controller,
    read_runtime_configs,
    update_proxy_preference,
)
from .config_gen import (
    SubscriptionProvider,
    read_kernel_info,
    write_kernel_config,
)
from .kernel import KernelError, KernelManager
from .kernel_fetch import KernelFetchError, fetch_kernel
from .storage import Storage, StorageError
from .subscriptions import load_subscription_index
from .system_control import MacSystemController

logger = logging.getLogger(__name__)

DEFAULT_MIXED_PORT = 7897
SWITCH_COOLDOWN_SECONDS = 120.0
MAX_SWITCHES_PER_HOUR = 3
MAX_EVENTS_IN_STATUS = 5

GROUP_BUILTIN_NAMES = frozenset(
    {
        "GLOBAL",
        "DIRECT",
        "REJECT",
        "REJECT-DROP",
        "REJECT-TINYGIF",
        "PASS",
        "COMPATIBLE",
        "自动选择",
        "故障转移",
        "url-test",
        "fallback",
    }
)
NODE_EXCLUDED_NAMES = frozenset(
    {
        "GLOBAL",
        "DIRECT",
        "REJECT",
        "REJECT-DROP",
        "REJECT-TINYGIF",
        "PASS",
        "COMPATIBLE",
        "自动选择",
        "故障转移",
    }
)
AD_KEYWORDS = (
    "流量",
    "重置",
    "到期",
    "过期",
    "教程",
    "官网",
    "客户端",
    "安卓",
    "第三方",
    "订阅",
    "套餐",
    "下载",
    "解决",
    "舍弃",
    "剩余",
    "expire",
    "remaining",
    "traffic",
)

# (匹配关键词, 规范地区名)；按关键词长度倒序匹配，优先匹配更具体的地名。
# 同时支持中文地名与常见的英文国家/城市缩写（英文按词边界匹配，避免误伤）。
_REGION_KEYWORDS: tuple[tuple[str, str], ...] = tuple(
    sorted(
        [
            ("香港", "香港"),
            ("Hong Kong", "香港"),
            ("HKG", "香港"),
            ("HK", "香港"),
            ("澳门", "澳门"),
            ("Macau", "澳门"),
            ("台湾", "中国台湾"),
            ("Taipei", "中国台湾"),
            ("TWN", "中国台湾"),
            ("TW", "中国台湾"),
            ("日本", "日本"),
            ("Japan", "日本"),
            ("Tokyo", "日本"),
            ("Osaka", "日本"),
            ("JPN", "日本"),
            ("JP", "日本"),
            ("韩国", "韩国"),
            ("Seoul", "韩国"),
            ("KOR", "韩国"),
            ("KR", "韩国"),
            ("新加坡", "新加坡"),
            ("狮城", "新加坡"),
            ("Singapore", "新加坡"),
            ("SGP", "新加坡"),
            ("SG", "新加坡"),
            ("马来西亚", "马来"),
            ("马来", "马来"),
            ("Malaysia", "马来"),
            ("印度尼西亚", "印尼"),
            ("印尼", "印尼"),
            ("美国", "美国"),
            ("America", "美国"),
            ("Los Angeles", "美国"),
            ("California", "美国"),
            ("USA", "美国"),
            ("US", "美国"),
            ("LA", "美国"),
            ("英国", "英国"),
            ("London", "英国"),
            ("Britain", "英国"),
            ("UK", "英国"),
            ("德国", "德国"),
            ("Frankfurt", "德国"),
            ("Germany", "德国"),
            ("DEU", "德国"),
            ("DE", "德国"),
            ("法国", "法国"),
            ("Paris", "法国"),
            ("France", "法国"),
            ("FRA", "法国"),
            ("FR", "法国"),
            ("荷兰", "荷兰"),
            ("Amsterdam", "荷兰"),
            ("Netherlands", "荷兰"),
            ("NLD", "荷兰"),
            ("NL", "荷兰"),
            ("加拿大", "加拿大"),
            ("Toronto", "加拿大"),
            ("Canada", "加拿大"),
            ("CAN", "加拿大"),
            ("CA", "加拿大"),
            ("澳大利亚", "澳大利亚"),
            ("澳洲", "澳大利亚"),
            ("Sydney", "澳大利亚"),
            ("Australia", "澳大利亚"),
            ("AUS", "澳大利亚"),
            ("AU", "澳大利亚"),
            ("新西兰", "新西兰"),
            ("New Zealand", "新西兰"),
            ("NZL", "新西兰"),
            ("NZ", "新西兰"),
            ("土耳其", "土耳其"),
            ("Istanbul", "土耳其"),
            ("Turkey", "土耳其"),
            ("TR", "土耳其"),
            ("越南", "越南"),
            ("Vietnam", "越南"),
            ("VN", "越南"),
            ("泰国", "泰国"),
            ("Bangkok", "泰国"),
            ("Thailand", "泰国"),
            ("TH", "泰国"),
            ("瑞典", "瑞典"),
            ("Sweden", "瑞典"),
            ("SE", "瑞典"),
            ("菲律宾", "菲律宾"),
            ("Philippines", "菲律宾"),
            ("PH", "菲律宾"),
            ("印度", "印度"),
            ("Mumbai", "印度"),
            ("India", "印度"),
            ("俄罗斯", "俄罗斯"),
            ("Moscow", "俄罗斯"),
            ("Russia", "俄罗斯"),
            ("RU", "俄罗斯"),
            ("巴西", "巴西"),
            ("Brazil", "巴西"),
            ("BR", "巴西"),
            ("阿根廷", "阿根廷"),
            ("Argentina", "阿根廷"),
            ("AR", "阿根廷"),
            ("阿联酋", "阿联酋"),
            ("迪拜", "阿联酋"),
            ("Dubai", "阿联酋"),
            ("UAE", "阿联酋"),
            ("意大利", "意大利"),
            ("Italy", "意大利"),
            ("IT", "意大利"),
            ("西班牙", "西班牙"),
            ("Spain", "西班牙"),
            ("ES", "西班牙"),
            ("瑞士", "瑞士"),
            ("Switzerland", "瑞士"),
            ("CH", "瑞士"),
            ("波兰", "波兰"),
            ("Poland", "波兰"),
            ("PL", "波兰"),
            ("乌克兰", "乌克兰"),
            ("Ukraine", "乌克兰"),
            ("UA", "乌克兰"),
            ("以色列", "以色列"),
            ("Israel", "以色列"),
            ("IL", "以色列"),
        ],
        key=lambda item: len(item[0]),
        reverse=True,
    )
)
_REGION_CANONICAL: frozenset[str] = frozenset(canonical for _, canonical in _REGION_KEYWORDS)


class GuardError(RuntimeError):
    """代理守护不可用或操作被拒绝。"""

    def __init__(self, message: str, *, code: str = "error"):
        super().__init__(message)
        self.code = code


@dataclass
class GuardActionResult:
    ok: bool
    code: str
    message: str
    detail: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return {"ok": self.ok, "code": self.code, "message": self.message, "detail": dict(self.detail)}


def _strip_leading_symbols(name: str) -> str:
    index = 0
    while index < len(name):
        ch = name[index]
        if ch.isalnum() or "\u4e00" <= ch <= "\u9fff":
            break
        index += 1
    return name[index:].strip()


def _keyword_matches(text: str, keyword: str, *, prefix_only: bool) -> bool:
    if keyword.isascii():
        pattern = r"(?<![A-Za-z0-9])" + re.escape(keyword) + r"(?![A-Za-z0-9])"
        if prefix_only:
            pattern = r"^" + pattern
        return bool(re.search(pattern, text, re.IGNORECASE))
    if prefix_only:
        return text.startswith(keyword)
    return keyword in text


def node_region(name: str) -> str:
    """从节点名识别地区（支持国旗 emoji、中英文地名与常见缩写）；无法识别返回空字符串。"""
    text = str(name or "").strip()
    if not text:
        return ""
    cleaned = _strip_leading_symbols(text)
    for keyword, canonical in _REGION_KEYWORDS:
        if _keyword_matches(cleaned, keyword, prefix_only=True) or _keyword_matches(
            text, keyword, prefix_only=True
        ):
            return canonical
    for keyword, canonical in _REGION_KEYWORDS:
        if _keyword_matches(cleaned, keyword, prefix_only=False):
            return canonical
    return ""


def is_candidate_node(name: str) -> bool:
    """是否为可切换的真实代理节点（排除内置目标、自动组、信息/广告节点）。"""
    text = str(name or "").strip()
    if not text:
        return False
    if text.upper() in NODE_EXCLUDED_NAMES or text in NODE_EXCLUDED_NAMES:
        return False
    lowered = text.lower()
    for keyword in AD_KEYWORDS:
        if keyword.isascii():
            if keyword in lowered:
                return False
        elif keyword in text:
            return False
    return True


# 托管模式 config_gen.py 使用的固定策略组名；attached 模式下仅作参考。
PROXY_GROUP_NAME = "代理"
AUTO_GROUP_NAME = "自动选择"
MANUAL_GROUP_NAME = "手动选择"
_SELECTOR_TYPES = frozenset({"Selector", "URLTest", "Fallback", "LoadBalance"})


@dataclass(frozen=True)
class SelectionInfo:
    """沿策略组链解析出的实际出口节点与选择方式。"""

    group: str
    current: str
    actual_node: str
    region: str
    selection_mode: str  # auto / manual / direct / unknown
    chain: tuple[str, ...] = ()


def pick_selector_group(
    proxies: dict[str, Any], explicit: str = ""
) -> tuple[str, dict[str, Any], str | None]:
    """选出用于展示/切换的策略组：显式指定优先，否则取节点最多的 Selector。"""
    name = str(explicit or "").strip()
    if name:
        info = proxies.get(name)
        if isinstance(info, dict) and info.get("type") == "Selector":
            return name, info, None
        return "", {}, f"未找到可用的 Selector 策略组「{name}」"
    candidates: list[tuple[str, dict[str, Any]]] = []
    for key, info in proxies.items():
        if not isinstance(info, dict) or info.get("type") != "Selector":
            continue
        if not info.get("all"):
            continue
        if key in GROUP_BUILTIN_NAMES or key.upper() in GROUP_BUILTIN_NAMES:
            continue
        candidates.append((key, info))
    if not candidates:
        return "", {}, "未找到可用的 Selector 策略组"
    candidates.sort(key=lambda item: -len(item[1].get("all") or []))
    name, info = candidates[0]
    return name, info, None


def resolve_selection(proxies: dict[str, Any], group: str = "") -> SelectionInfo:
    """把策略组的 `now` 逐层解析到真实出口节点，避免把策略组名误当成节点名。"""
    if not isinstance(proxies, dict):
        return SelectionInfo("", "", "", "", "unknown")
    root = str(group or "").strip() or PROXY_GROUP_NAME
    if root not in proxies:
        root, _, _ = pick_selector_group(proxies)
    if not root:
        return SelectionInfo("", "", "", "", "unknown")
    chain: list[str] = [root]
    seen: set[str] = set()
    current = root
    auto_seen = False
    while len(chain) <= 8:
        info = proxies.get(current)
        if not isinstance(info, dict) or info.get("type") not in _SELECTOR_TYPES:
            break
        if info.get("type") != "Selector":
            auto_seen = True
        nxt = str(info.get("now") or "").strip()
        if not nxt or nxt in seen:
            break
        seen.add(nxt)
        if nxt == AUTO_GROUP_NAME:
            auto_seen = True
        chain.append(nxt)
        current = nxt
    actual = chain[-1]
    if actual.upper() in ("DIRECT", "REJECT", "REJECT-DROP"):
        mode = "direct"
    elif auto_seen:
        mode = "auto"
    elif len(chain) > 1:
        mode = "manual"
    else:
        mode = "unknown"
    return SelectionInfo(
        group=root,
        current=str(proxies.get(root, {}).get("now") or ""),
        actual_node=actual,
        region=node_region(actual),
        selection_mode=mode,
        chain=tuple(chain),
    )


def selector_group_for_node(proxies: dict[str, Any], node: str) -> tuple[str, bool]:
    """返回可直接选中 node 的 Selector 组名，以及是否需要先把「代理」指向「手动选择」。"""
    if not isinstance(proxies, dict) or not node:
        return "", False
    proxy_info = proxies.get(PROXY_GROUP_NAME)
    if (
        isinstance(proxy_info, dict)
        and proxy_info.get("type") == "Selector"
        and node in (proxy_info.get("all") or [])
    ):
        return PROXY_GROUP_NAME, False
    manual_info = proxies.get(MANUAL_GROUP_NAME)
    if (
        isinstance(manual_info, dict)
        and manual_info.get("type") == "Selector"
        and node in (manual_info.get("all") or [])
    ):
        need_parent = bool(
            isinstance(proxy_info, dict)
            and proxy_info.get("type") == "Selector"
            and proxy_info.get("now") != MANUAL_GROUP_NAME
        )
        return MANUAL_GROUP_NAME, need_parent
    for name, info in proxies.items():
        if (
            isinstance(info, dict)
            and info.get("type") == "Selector"
            and name not in GROUP_BUILTIN_NAMES
            and node in (info.get("all") or [])
        ):
            return name, False
    return "", False


def default_proxy_status(enabled: bool = True, mixed_port: int = DEFAULT_MIXED_PORT) -> dict[str, Any]:
    """无守护运行时的基础状态结构（供 Web / 菜单栏读取）。"""
    return {
        "running": False,
        "enabled": bool(enabled),
        "mode": "monitor",
        "checked_at": None,
        "level": "unknown",
        "summary": "代理守护未运行",
        "hint": "代理守护仅在 run / app 模式下运行，并持续检测 Clash 代理状态。",
        "gui_running": False,
        "core_running": False,
        "port_listening": False,
        "system_proxy_on": False,
        "system_proxy_services": [],
        "api_listening": False,
        "online": False,
        "http_code": None,
        "latency_ms": -1,
        "vpn_on": False,
        "tun_enabled": False,
        "tun_active": False,
        "proxy_active": False,
        "ok": False,
        "degraded": False,
        "degraded_reason": None,
        "mixed_port": int(mixed_port or DEFAULT_MIXED_PORT),
        "selector_group": "",
        "current_node": "",
        "current_selector": "",
        "current_region": "",
        "current_status": "unknown",
        "current_latency_ms": None,
        "selection_mode": "unknown",
        "preferred_region": "",
        "regions": [],
        "node_count": 0,
        "suppressed": False,
        "error": None,
        "action": None,
        "last_action": None,
    }


def _safe_timeout(value: Any, default: float, low: float, high: float) -> float:
    try:
        number = float(value)
    except (TypeError, ValueError):
        return default
    if isinstance(value, bool) or not (low <= number <= high):
        return default
    return number


class ProxyGuard:
    """代理状态采样与手动动作执行器。"""

    def __init__(
        self,
        settings: MonitorSettings,
        storage: Storage,
        *,
        controller: Any | None = None,
        client_factory: Callable[[], Any] | None = None,
        alerts: Any | None = None,
        kernel: Any | None = None,
    ):
        self.settings = settings
        self.storage = storage
        self.alerts = alerts
        guard_cfg = dict(GUARD_DEFAULTS)
        guard_cfg.update(settings.guard or {})
        self.enabled = bool(guard_cfg.get("enabled", True))
        self.interval = _safe_timeout(guard_cfg.get("interval"), 30.0, 5.0, 600.0)
        self.online_probe = bool(guard_cfg.get("online_probe", True))
        self.test_url = str(guard_cfg.get("test_url") or GUARD_DEFAULTS["test_url"]).strip()
        self.latency_threshold_ms = int(
            _safe_timeout(guard_cfg.get("latency_threshold_ms"), 3000.0, 100.0, 60000.0)
        )
        self.probe_timeout_ms = int(
            _safe_timeout(guard_cfg.get("probe_timeout_ms"), 5000.0, 500.0, 30000.0)
        )
        self.delay_sample_interval = int(
            _safe_timeout(guard_cfg.get("delay_sample_interval"), 300.0, 60.0, 3600.0)
        )
        self.selector_group = str(guard_cfg.get("selector_group") or "").strip()
        self.app_path = str(guard_cfg.get("app_path") or "").strip()
        try:
            self.override_port = int(guard_cfg.get("mixed_port") or 0)
        except (TypeError, ValueError):
            self.override_port = 0

        proxy_cfg = dict(PROXY_DEFAULTS)
        proxy_cfg.update(getattr(settings, "proxy", None) or {})
        self.proxy_mode = proxy_cfg["mode"] if proxy_cfg["mode"] in ("attached", "managed") else "attached"
        self.kernel_path = str(proxy_cfg.get("kernel_path") or "").strip()
        preferred = str(proxy_cfg.get("preferred_region") or "").strip()
        self.preferred_region = preferred if preferred in _REGION_CANONICAL else ""
        self._last_auto_region_check = 0.0

        policy_cfg = dict(GUARD_POLICY_DEFAULTS)
        policy_cfg.update(guard_cfg.get("policy") or {})
        self.policy: dict[str, Any] = {
            "auto_ensure": bool(policy_cfg.get("auto_ensure", True)),
            "auto_fix": bool(policy_cfg.get("auto_fix", True)),
            "fix_trigger": policy_cfg.get("fix_trigger")
            if policy_cfg.get("fix_trigger") in ("offline", "slow", "never")
            else "slow",
            "bad_stable_seconds": _safe_timeout(
                policy_cfg.get("bad_stable_seconds"), 90.0, 0.0, 3600.0
            ),
            "fix_cooldown_seconds": _safe_timeout(
                policy_cfg.get("fix_cooldown_seconds"), 300.0, 30.0, 3600.0
            ),
            "max_fixes_per_hour": max(1, min(20, int(policy_cfg.get("max_fixes_per_hour") or 3))),
            "respect_manual_stop": bool(policy_cfg.get("respect_manual_stop", True)),
        }

        if controller is None:
            if not MacSystemController.is_supported():
                raise GuardError(
                    "代理守护仅支持 macOS；其他平台请继续使用流量统计功能。",
                    code="unsupported_platform",
                )
            controller = MacSystemController(app_path=self.app_path)
        self.controller = controller
        # 托管模式：内核生命周期由本进程管理；attached 模式不创建 KernelManager
        if self.proxy_mode == "managed":
            self.kernel = kernel or KernelManager(
                settings, alerts=alerts, binary_path=self.kernel_path or None
            )
        else:
            self.kernel = None
        self._client_factory = client_factory or self._discover_client
        self._client: Any | None = None

        # 行为参数（测试可覆盖）
        self.ensure_timeout_seconds = 45.0
        self.stop_timeout_seconds = 20.0
        self.switch_cooldown_seconds = SWITCH_COOLDOWN_SECONDS
        self.max_switches_per_hour = MAX_SWITCHES_PER_HOUR

        self._state_lock = threading.RLock()
        self._sample_lock = threading.Lock()
        self._delay_lock = threading.Lock()
        self._last_delay_sample: float | None = None
        self._action_lock = threading.Lock()
        self._action_thread: threading.Thread | None = None
        self._wake_condition = threading.Condition()
        self._check_pending = False
        self._stop_event: threading.Event | None = None
        self._started = False
        self._last_level: str | None = None
        self._suppressed = self._load_manual_stop()
        self._last_action: dict[str, Any] | None = None
        self._action: dict[str, Any] | None = None
        self._file_port: int | None = None
        self._switch_history: list[float] = self._load_switch_history()
        self._bad_since: float | None = None
        self._auto_history: list[float] = []
        self._limit_alerted_at: float | None = None
        self._snapshot: dict[str, Any] = default_proxy_status(self.enabled, self._initial_port_hint())
        self._snapshot["suppressed"] = self._suppressed
        self._snapshot["hint"] = (
            "尚未完成首次检测。" if self.enabled else "代理守护已关闭（guard.enabled=false）。"
        )
        self._snapshot["summary"] = "等待检测" if self.enabled else "代理守护已关闭"

        self._clock: Callable[[], float] = time.time
        self._monotonic: Callable[[], float] = time.monotonic
        self._sleep_impl: Callable[[float], None] | None = None

    # ------------------------------------------------------------------
    # 基础辅助
    # ------------------------------------------------------------------

    @staticmethod
    def _now_ms() -> int:
        return int(time.time() * 1000)

    def _sleep(self, seconds: float) -> None:
        seconds = max(0.0, float(seconds))
        if self._stop_event is not None:
            self._stop_event.wait(seconds)
        elif self._sleep_impl is not None:
            self._sleep_impl(seconds)
        else:
            time.sleep(seconds)

    def _stop_requested(self) -> bool:
        return bool(self._stop_event is not None and self._stop_event.is_set())

    def _initial_port_hint(self) -> int:
        if self.override_port > 0:
            return self.override_port
        if self.proxy_mode == "managed" and self.kernel is not None:
            managed = self.kernel.managed_port()
            if managed:
                return managed
        return self._config_file_port() or DEFAULT_MIXED_PORT

    def _config_file_port(self) -> int | None:
        if self._file_port is not None:
            return self._file_port
        port: int | None = None
        clash_dir = self.settings.clash_dir
        if clash_dir is not None:
            try:
                configs = read_runtime_configs(clash_dir)
            except Exception:  # noqa: BLE001
                configs = {}
            for name in ("clash-verge.yaml", "config.yaml"):
                cfg = configs.get(name) or {}
                for key in ("mixed-port", "port"):
                    value = cfg.get(key)
                    if isinstance(value, int) and not isinstance(value, bool) and value > 0:
                        port = value
                        break
                if port:
                    break
            if port is None:
                verge = clash_dir / "verge.yaml"
                if verge.is_file():
                    try:
                        data = load_yaml_file(verge)
                    except ConfigError:
                        data = None
                    if isinstance(data, dict):
                        value = data.get("verge_mixed_port")
                        if isinstance(value, int) and not isinstance(value, bool) and value > 0:
                            port = value
        if port is not None:
            self._file_port = int(port)
        return self._file_port

    def _verge_system_proxy_disabled(self) -> bool:
        clash_dir = self.settings.clash_dir
        if clash_dir is None:
            return False
        verge = clash_dir / "verge.yaml"
        if not verge.is_file():
            return False
        try:
            data = load_yaml_file(verge)
        except ConfigError:
            return False
        if not isinstance(data, dict):
            return False
        value = data.get("enable_system_proxy")
        if value is False:
            return True
        if isinstance(value, str) and value.strip().lower() == "false":
            return True
        return False

    def _load_manual_stop(self) -> bool:
        """读取持久化的「手动关闭」标记（跨重启保留 respect_manual_stop 语义）。"""
        try:
            return bool(self.storage.get_meta("guard_manual_stop"))
        except StorageError:
            return False

    def _set_suppressed(self, value: bool) -> None:
        value = bool(value)
        self._suppressed = value
        with self._state_lock:
            self._snapshot["suppressed"] = value
        try:
            self.storage.set_meta("guard_manual_stop", value)
        except StorageError:
            logger.warning("保存手动关闭标记失败", exc_info=False)

    def _load_switch_history(self) -> list[float]:
        try:
            raw = self.storage.get_meta("guard_switch_history")
        except StorageError:
            return []
        now = time.time()
        if not isinstance(raw, list):
            return []
        history: list[float] = []
        for item in raw:
            if isinstance(item, (int, float)) and not isinstance(item, bool):
                value = float(item)
                if now - 3600.0 <= value <= now + 60.0:
                    history.append(value)
        history.sort()
        return history

    def _save_switch_history(self) -> None:
        self._prune_switch_history(self._clock())
        try:
            self.storage.set_meta("guard_switch_history", list(self._switch_history))
        except StorageError:
            logger.warning("保存节点切换记录失败", exc_info=False)

    def _prune_switch_history(self, now_wall: float) -> None:
        cutoff = now_wall - 3600.0
        self._switch_history = [item for item in self._switch_history if item >= cutoff]

    # ------------------------------------------------------------------
    # 控制接口与状态采样
    # ------------------------------------------------------------------

    def _discover_client(self) -> Any:
        if self.proxy_mode == "managed" and self.kernel is not None:
            try:
                endpoint = self.kernel.control_endpoint()
            except KernelError as exc:
                raise ClashControllerError(str(exc)) from exc
            return ClashClient(endpoint, timeout=2.0)
        if self.settings.clash_dir is not None:
            discovered = discover_controller(
                self.settings.clash_dir,
                self.settings.explicit_controller,
                self.settings.explicit_secret,
                timeout=2.0,
            )
            return discovered.client
        explicit = self.settings.explicit_controller
        if explicit:
            url = normalize_controller(explicit)
            if not url:
                raise ClashControllerError("控制接口地址为空或格式不合法")
            if url.startswith("unix://"):
                endpoint = ClashEndpoint("unix", url[len("unix://") :], self.settings.explicit_secret or "")
            else:
                endpoint = ClashEndpoint("http", url, self.settings.explicit_secret or "")
            return ClashClient(endpoint, timeout=2.0)
        raise ClashControllerError("未找到 Clash Verge 配置目录，无法访问控制接口")

    def _probe_api(self) -> tuple[bool, dict[str, Any] | None, str | None]:
        if self._client is None:
            try:
                self._client = self._client_factory()
            except Exception as exc:  # noqa: BLE001
                return False, None, str(exc) or "Clash 控制接口不可用"
        try:
            configs = self._client.get_configs()
        except ClashAPIError as exc:
            self._client = None
            return False, None, str(exc)
        except Exception as exc:  # noqa: BLE001
            self._client = None
            return False, None, str(exc)
        if not isinstance(configs, dict):
            configs = {}
        return True, configs, None

    def _resolve_port(self, configs: dict[str, Any] | None) -> int:
        if self.override_port > 0:
            return self.override_port
        if self.proxy_mode == "managed" and self.kernel is not None:
            managed = self.kernel.managed_port()
            if managed:
                return managed
        if isinstance(configs, dict):
            value = configs.get("mixed-port")
            if isinstance(value, (int, float)) and not isinstance(value, bool) and value > 0:
                return int(value)
        return self._config_file_port() or DEFAULT_MIXED_PORT

    def _pick_group(
        self, proxies: dict[str, Any], group_override: str = ""
    ) -> tuple[str, dict[str, Any], str | None]:
        return pick_selector_group(proxies, group_override or self.selector_group)

    @staticmethod
    def _tun_enabled(configs: Any) -> bool:
        if not isinstance(configs, dict):
            return False
        tun = configs.get("tun")
        return bool(isinstance(tun, dict) and tun.get("enable") is True)

    def _classify(self, snapshot: dict[str, Any]) -> tuple[str, str, str]:
        if not self.enabled:
            return "unknown", "代理守护已关闭", "配置 guard.enabled=false，已停止检测。"
        if snapshot.get("degraded"):
            reason = snapshot.get("degraded_reason") or "未知错误"
            return (
                "unknown",
                "监控探测异常",
                f"系统状态探测失败（{reason}）；已暂停自动守护，请检查本机系统命令是否可用。",
            )
        port = snapshot["mixed_port"]
        latency = snapshot["latency_ms"]
        if snapshot["ok"]:
            extra = f"（{int(latency)} ms）" if isinstance(latency, (int, float)) and latency >= 0 else ""
            if snapshot.get("tun_active"):
                return "ok", "代理正常", f"TUN 模式已生效，经内核联网正常{extra}。"
            return "ok", "代理正常", f"系统代理已生效，经代理联网正常{extra}。"
        if snapshot.get("proxy_active"):
            code = snapshot["http_code"]
            reason = f"HTTP {code}" if code else "连接失败或超时"
            if snapshot.get("tun_active"):
                return (
                    "offline",
                    "已开启但无法联网",
                    f"TUN 模式已开启，但经内核访问测试地址失败（{reason}）。可尝试一键修复节点。",
                )
            return (
                "offline",
                "已开启但无法联网",
                f"系统代理已开启，但经代理访问测试地址失败（{reason}）。可尝试一键修复节点。",
            )
        listening = bool(snapshot["port_listening"])
        proxy_on = bool(snapshot["system_proxy_on"])
        gui = bool(snapshot["gui_running"])
        if not gui and not listening and not proxy_on:
            hint = "Clash Verge 未运行，系统代理也未指向 Clash 端口。"
        elif listening and not proxy_on:
            hint = f"Clash 内核端口 {port} 在监听，但系统代理未指向该端口且未开启 TUN 模式。"
        elif proxy_on and not listening:
            hint = f"系统代理已指向 Clash 端口 {port}，但内核端口未监听。"
        elif gui and not listening and not proxy_on:
            hint = "Clash Verge 正在运行，但代理尚未开启。"
        else:
            hint = "代理未开启。"
        return "off", "代理未开启", hint

    def sample(self, probe_online: bool | None = None, persist: bool = True) -> dict[str, Any]:
        """执行一次完整检测并返回状态快照。"""
        with self._sample_lock:
            now = self._now_ms()
            api_ok, configs, api_error = self._probe_api()
            port = self._resolve_port(configs)
            degraded = False
            degraded_reason: str | None = None
            try:
                gui = bool(self.controller.gui_running())
                core = bool(self.controller.core_running())
                listening = bool(self.controller.port_listening(port))
                services = list(self.controller.system_proxy_services(port))
            except Exception as exc:  # noqa: BLE001
                logger.exception("探测系统代理状态失败")
                api_error = api_error or f"系统状态探测失败：{exc}"
                gui = core = listening = False
                services = []
                degraded = True
                degraded_reason = str(exc) or "未知错误"
            tun_enabled = bool(api_ok and self._tun_enabled(configs))
            proxy_on = bool(services)
            vpn_on = bool(listening and proxy_on)
            tun_active = bool(tun_enabled and (core or listening))
            proxy_active = bool(vpn_on or tun_active)

            online = False
            http_code: int | None = None
            latency_ms = -1
            do_probe = self.online_probe if probe_online is None else bool(probe_online)
            if listening and do_probe:
                try:
                    http_code, latency_ms = self.controller.probe_online(
                        "127.0.0.1", port, self.test_url, self.probe_timeout_ms
                    )
                except Exception:  # noqa: BLE001
                    http_code, latency_ms = None, -1
                online = http_code == 204

            group = ""
            current = ""
            current_selector = ""
            current_region = ""
            current_status = "unknown"
            current_latency_ms: int | None = None
            selection_mode = "unknown"
            regions: list[dict[str, Any]] = []
            node_count = 0
            group_error: str | None = None
            if api_ok and self._client is not None:
                try:
                    proxies = self._client.get_proxies()
                    group, info, group_error = self._pick_group(proxies)
                    if group:
                        root_group = (
                            self.selector_group
                            or (PROXY_GROUP_NAME if PROXY_GROUP_NAME in proxies else group)
                        )
                        selection = resolve_selection(proxies, root_group)
                        group = selection.group or group
                        current = selection.actual_node
                        current_selector = selection.current
                        current_region = selection.region
                        selection_mode = selection.selection_mode
                    node_names: list[str] = []
                    for name, item in proxies.items():
                        if not isinstance(item, dict) or item.get("type") in _SELECTOR_TYPES:
                            continue
                        if isinstance(name, str) and is_candidate_node(name) and name not in node_names:
                            node_names.append(name)
                    node_count = len(node_names)
                    try:
                        delays = self.storage.latest_node_delays(now - 24 * 3600 * 1000)
                    except Exception:  # noqa: BLE001
                        delays = {}
                    latest = delays.get(current)
                    if latest is not None:
                        delay = int(latest["delay_ms"])
                        current_latency_ms = delay if delay > 0 else None
                        if selection_mode == "direct":
                            current_status = "direct"
                        elif 0 < delay <= self.latency_threshold_ms:
                            current_status = "online"
                        else:
                            current_status = "offline"
                    elif selection_mode == "direct":
                        current_status = "direct"
                    elif api_ok and online:
                        current_status = "online"
                    by_region: dict[str, dict[str, Any]] = {}
                    for name in node_names:
                        region = node_region(name)
                        if not region:
                            continue
                        entry = by_region.setdefault(
                            region, {"region": region, "count": 0, "ok_count": 0, "best_ms": None}
                        )
                        entry["count"] += 1
                        sample = delays.get(name)
                        if sample is not None and 0 < int(sample["delay_ms"]) <= self.latency_threshold_ms:
                            delay = int(sample["delay_ms"])
                            entry["ok_count"] += 1
                            if entry["best_ms"] is None or delay < entry["best_ms"]:
                                entry["best_ms"] = delay
                    regions = sorted(
                        by_region.values(), key=lambda item: (-item["ok_count"], item["region"])
                    )
                except Exception as exc:  # noqa: BLE001
                    api_ok = False
                    self._client = None
                    api_error = str(exc) or "读取节点状态失败"
                    group_error = None

            ok = bool(proxy_active and online)
            snapshot: dict[str, Any] = {
                "running": self._started,
                "enabled": self.enabled,
                "mode": "monitor",
                "proxy_mode": self.proxy_mode,
                "checked_at": now,
                "level": "unknown",
                "summary": "",
                "hint": "",
                "gui_running": gui,
                "core_running": core,
                "port_listening": listening,
                "system_proxy_on": proxy_on,
                "system_proxy_services": services,
                "api_listening": bool(api_ok),
                "online": online,
                "http_code": http_code,
                "latency_ms": latency_ms,
                "vpn_on": vpn_on,
                "tun_enabled": tun_enabled,
                "tun_active": tun_active,
                "proxy_active": proxy_active,
                "ok": ok,
                "degraded": degraded,
                "degraded_reason": degraded_reason,
                "mixed_port": port,
                "selector_group": group,
                "current_node": current,
                "current_selector": current_selector,
                "current_region": current_region,
                "current_status": current_status,
                "current_latency_ms": current_latency_ms,
                "selection_mode": selection_mode,
                "preferred_region": self.preferred_region,
                "regions": regions,
                "node_count": node_count,
                "suppressed": self._suppressed,
                "error": group_error or api_error,
                "action": copy.deepcopy(self._action),
                "last_action": copy.deepcopy(self._last_action),
            }
            level, summary, hint = self._classify(snapshot)
            snapshot["level"] = level
            snapshot["summary"] = summary
            snapshot["hint"] = hint
            snapshot["policy"] = dict(self.policy)
            if ok and self._suppressed:
                self._set_suppressed(False)
                snapshot["suppressed"] = False
            with self._state_lock:
                self._snapshot = snapshot
            if persist:
                self._persist_snapshot(snapshot)
            if level != self._last_level:
                prev_level = self._last_level
                logger.info(
                    "代理状态：%s（vpn_on=%s online=%s 端口=%s 系统代理=%s 节点=%s）",
                    summary,
                    vpn_on,
                    online,
                    port,
                    "、".join(services) or "无",
                    current or "—",
                )
                self._last_level = level
                if self.alerts is not None and prev_level is not None:
                    try:
                        self.alerts.handle_guard_level(prev_level, snapshot)
                    except Exception:  # noqa: BLE001
                        logger.warning("记录代理状态提醒失败", exc_info=False)
            return copy.deepcopy(snapshot)

    def _persist_snapshot(self, snapshot: dict[str, Any]) -> None:
        try:
            self.storage.set_meta("guard_status", snapshot)
        except StorageError:
            logger.debug("写入代理守护状态失败", exc_info=False)

    def sample_delays(self) -> dict[str, Any] | None:
        """对当前策略组的候选节点逐个测速并写入延迟历史（保留 7 天）。

        控制接口不可用或未找到可用策略组时返回 None；否则返回本轮采样摘要，
        其中 delay_ms=-1 表示测速超时或失败。
        """
        with self._delay_lock:
            api_ok, _configs, _error = self._probe_api()
            if not api_ok or self._client is None:
                return None
            client = self._client
            try:
                proxies = client.get_proxies()
            except Exception:  # noqa: BLE001
                self._client = None
                return None
            group, info, _group_error = self._pick_group(proxies)
            if not group or not isinstance(info, dict):
                return None
            nodes: list[str] = []
            for node in info.get("all") or []:
                if isinstance(node, str) and is_candidate_node(node) and node not in nodes:
                    nodes.append(node)
            checked_at = int(self._clock() * 1000)
            if not nodes:
                return {"checked_at": checked_at, "group": group, "nodes": []}
            delays = self._measure_all(client, nodes)
            rows = [(name, group, delays.get(name, -1)) for name in nodes]
            try:
                self.storage.add_node_delays(rows, at_ms=checked_at)
            except StorageError:
                logger.warning("写入节点延迟历史失败", exc_info=False)
            summary_nodes = []
            for name in nodes:
                delay = max(-1, int(delays.get(name, -1)))
                summary_nodes.append(
                    {"name": name, "delay_ms": delay, "ok": 0 < delay <= self.latency_threshold_ms}
                )
            return {"checked_at": checked_at, "group": group, "nodes": summary_nodes}

    # ------------------------------------------------------------------
    # 节点选择与优先地区
    # ------------------------------------------------------------------

    def _require_client(self) -> Any:
        api_ok, _configs, error = self._probe_api()
        if not api_ok or self._client is None:
            raise GuardError(error or "无法连接 Clash 控制接口", code="api_unavailable")
        return self._client

    @staticmethod
    def _real_nodes(proxies: dict[str, Any]) -> list[str]:
        nodes: list[str] = []
        for name, info in proxies.items():
            if not isinstance(name, str) or not isinstance(info, dict):
                continue
            if info.get("type") in _SELECTOR_TYPES:
                continue
            if is_candidate_node(name) and name not in nodes:
                nodes.append(name)
        return nodes

    def _delay_map(self) -> dict[str, dict[str, Any]]:
        try:
            return self.storage.latest_node_delays(int(self._clock() * 1000) - 24 * 3600 * 1000)
        except Exception:  # noqa: BLE001
            return {}

    def _rank_nodes(self, names: list[str], delays: dict[str, dict[str, Any]]) -> list[str]:
        threshold = self.latency_threshold_ms

        def key(name: str) -> tuple[int, int, str]:
            sample = delays.get(name)
            delay = int(sample["delay_ms"]) if sample is not None else None
            if delay is not None and 0 < delay <= threshold:
                return (0, delay, name)
            if delay is None:
                return (1, 10**9, name)
            return (2, 10**9, name)

        return sorted(names, key=key)

    def _set_selected_node(
        self, client: Any, proxies: dict[str, Any], node: str
    ) -> dict[str, Any]:
        group, need_parent = selector_group_for_node(proxies, node)
        if not group:
            raise GuardError(f"当前策略组中没有节点「{node}」", code="node_not_found")
        if need_parent:
            client.select_proxy(PROXY_GROUP_NAME, MANUAL_GROUP_NAME)
        client.select_proxy(group, node)
        return {"group": group, "node": node, "region": node_region(node) or None}

    def select_node(self, node: str) -> dict[str, Any]:
        """手动选中具体节点（自动确保总代理指向可承载该节点的 Selector）。"""
        name = str(node or "").strip()
        if not name:
            raise GuardError("请选择要切换的节点", code="bad_node")
        client = self._require_client()
        proxies = client.get_proxies()
        if name not in self._real_nodes(proxies):
            raise GuardError(f"当前策略组中没有可用节点「{name}」", code="node_not_found")
        result = self._set_selected_node(client, proxies, name)
        self._record_selection("select_node", result)
        self.request_check()
        return result

    def select_region(self, region: str) -> dict[str, Any]:
        """按国家/地区手动选择：挑该地区延迟最低的可用节点。"""
        canonical = str(region or "").strip()
        if canonical not in _REGION_CANONICAL:
            raise GuardError(f"未知地区「{canonical}」", code="bad_region")
        client = self._require_client()
        proxies = client.get_proxies()
        nodes = [n for n in self._real_nodes(proxies) if node_region(n) == canonical]
        if not nodes:
            raise GuardError(f"当前订阅中暂无「{canonical}」节点", code="region_empty")
        delays = self._delay_map()
        best = self._rank_nodes(nodes, delays)[0]
        result = self._set_selected_node(client, proxies, best)
        result["region"] = canonical
        result["fallback"] = delays.get(best) is None
        self._record_selection("select_region", result)
        self.request_check()
        return result

    def restore_auto(self) -> dict[str, Any]:
        """恢复 mihomo 自动选择（若设置了优先地区，则按优先地区自动选点）。"""
        client = self._require_client()
        proxies = client.get_proxies()
        group, info, _error = pick_selector_group(proxies, PROXY_GROUP_NAME)
        if not group:
            group, info, _error = pick_selector_group(proxies, "")
        if group and isinstance(info, dict) and AUTO_GROUP_NAME in (info.get("all") or []):
            client.select_proxy(group, AUTO_GROUP_NAME)
        self._record_selection("restore_auto", {"group": group, "node": AUTO_GROUP_NAME})
        if self.preferred_region:
            self.apply_preferred_region(force=True)
        self.request_check()
        return {"group": group, "node": AUTO_GROUP_NAME, "preferred_region": self.preferred_region}

    def set_preferred_region(self, region: str) -> dict[str, Any]:
        """设置自动选择优先地区，立即写入 config.json 并生效。"""
        canonical = str(region or "").strip()
        if canonical and canonical not in _REGION_CANONICAL:
            raise GuardError(f"不支持的优先地区「{canonical}」", code="bad_region")
        update_proxy_preference(self.settings.config_path, canonical)
        self.preferred_region = canonical
        proxy_cfg = dict(self.settings.proxy or {})
        proxy_cfg["preferred_region"] = canonical
        self.settings.proxy = proxy_cfg
        if not canonical:
            result: dict[str, Any] = {"preferred_region": "", "fallback": True}
            result.update(self.restore_auto())
            return result
        applied = self.apply_preferred_region(force=True)
        return applied or {"preferred_region": canonical, "fallback": True}

    def apply_preferred_region(self, *, force: bool = False) -> dict[str, Any] | None:
        """优先地区自动选点：出口地区不符时切到该地区最快可用节点；无可用节点则回退。"""
        region = self.preferred_region
        if not region:
            return None
        client = self._require_client()
        proxies = client.get_proxies()
        selection = resolve_selection(proxies)
        if not force and selection.region == region and selection.selection_mode != "auto":
            return None
        nodes = [n for n in self._real_nodes(proxies) if node_region(n) == region]
        if not nodes:
            return {"preferred_region": region, "fallback": True, "reason": "no_region_nodes"}
        delays = self._delay_map()
        ranked = self._rank_nodes(nodes, delays)
        best = ranked[0]
        sample = delays.get(best)
        if sample is not None and not (0 < int(sample["delay_ms"]) <= self.latency_threshold_ms):
            # 该地区所有已测节点均不可用，回退到内核自动选择
            return {"preferred_region": region, "fallback": True, "reason": "no_healthy_node"}
        if not force and selection.actual_node == best and selection.selection_mode != "auto":
            return None
        result = self._set_selected_node(client, proxies, best)
        result.update({"preferred_region": region, "fallback": sample is None})
        self._record_selection("auto_region", result)
        self.request_check()
        return result

    def _record_selection(self, kind: str, detail: dict[str, Any]) -> None:
        try:
            self.storage.add_guard_event(
                kind, True, "ok", f"已选择节点 {detail.get('node') or '—'}", detail
            )
        except Exception:  # noqa: BLE001
            logger.debug("记录节点选择事件失败", exc_info=False)

    def _maybe_sample_delays(self) -> None:
        if not self.enabled or self.delay_sample_interval <= 0:
            return
        now = self._monotonic()
        if (
            self._last_delay_sample is not None
            and now - self._last_delay_sample < self.delay_sample_interval
        ):
            return
        self._last_delay_sample = now
        try:
            self.sample_delays()
        except Exception:  # noqa: BLE001
            logger.warning("节点延迟采样失败", exc_info=False)
        if self.preferred_region:
            try:
                self.apply_preferred_region()
            except Exception:  # noqa: BLE001
                logger.warning("按优先地区自动选点失败", exc_info=False)

    def _loop_sample(self) -> None:
        with self._state_lock:
            if self._action and self._action.get("running"):
                return
        # 托管模式：内核崩溃后由本循环按退避策略自动重启
        if self.proxy_mode == "managed" and self.kernel is not None:
            try:
                self.kernel.ensure_alive()
            except Exception:  # noqa: BLE001
                logger.debug("托管内核保活检查失败", exc_info=True)
        try:
            self.sample()
        except Exception:  # noqa: BLE001
            logger.exception("代理守护采样失败")

    # ------------------------------------------------------------------
    # 自动守护策略
    # ------------------------------------------------------------------

    def _policy_wants(self, snapshot: dict[str, Any]) -> str:
        """根据当前快照与策略判定需要的自动动作：ensure / fix / 空。"""
        policy = self.policy
        if snapshot.get("degraded"):
            return ""
        level = snapshot.get("level")
        if policy["auto_ensure"] and level == "off":
            if policy["respect_manual_stop"] and self._suppressed:
                return ""
            return "ensure"
        if policy["auto_fix"] and policy["fix_trigger"] != "never":
            if level == "offline":
                return "fix"
            if level == "ok" and policy["fix_trigger"] == "slow":
                latency = snapshot.get("latency_ms")
                if isinstance(latency, (int, float)) and latency >= self.latency_threshold_ms:
                    return "fix"
        return ""

    def _prune_auto_history(self, now_wall: float) -> None:
        cutoff = now_wall - 3600.0
        self._auto_history = [item for item in self._auto_history if item >= cutoff]

    def policy_tick(self) -> None:
        """每个采样周期调用一次：异常稳定持续后自动 ensure / fix。

        动作复用 start_action（source="auto"），busy / 冷却 / 限流任一不满足则本轮跳过。
        ensure 与 fix 共用同一份历史：fix_cooldown_seconds 冷却、max_fixes_per_hour
        每小时上限对两者同时生效，避免 ensure 失败后每个周期无限重试。
        """
        if not self.enabled or self._stop_requested():
            return
        policy = self.policy
        if not (policy["auto_ensure"] or policy["auto_fix"]):
            with self._state_lock:
                self._bad_since = None
            return
        with self._state_lock:
            if self._action and self._action.get("running"):
                return
        try:
            snapshot = self.status(include_events=False)
        except Exception:  # noqa: BLE001
            return
        kind = self._policy_wants(snapshot)
        now = self._monotonic()
        if not kind:
            with self._state_lock:
                self._bad_since = None
            self._limit_alerted_at = None
            return
        with self._state_lock:
            if self._bad_since is None:
                self._bad_since = now
                stable_for = 0.0
            else:
                stable_for = now - self._bad_since
        if stable_for < float(policy["bad_stable_seconds"]):
            return
        now_wall = self._clock()
        self._prune_auto_history(now_wall)
        if self._auto_history:
            elapsed = now_wall - self._auto_history[-1]
            if elapsed < float(policy["fix_cooldown_seconds"]):
                return
        if len(self._auto_history) >= int(policy["max_fixes_per_hour"]):
            self._alert_policy_limit(kind, int(policy["max_fixes_per_hour"]), now_wall)
            return
        try:
            started = self.start_action(kind, source="auto")
        except GuardError as exc:
            if exc.code != "busy":
                logger.debug("自动守护动作 %s 未执行：%s", kind, exc.message)
            return
        if started:
            self._auto_history.append(self._clock())
            verb = "切换节点" if kind == "fix" else "开启代理"
            logger.info("自动守护：异常持续 %.0f 秒，自动%s", stable_for, verb)

    def _alert_policy_limit(self, kind: str, limit: int, now_wall: float) -> None:
        """自动动作达到每小时上限时发一次性提醒（同一小时内不重复，避免静默放弃）。"""
        if self._limit_alerted_at is not None and (now_wall - self._limit_alerted_at) < 3600.0:
            return
        self._limit_alerted_at = now_wall
        if self.alerts is None:
            return
        try:
            self.alerts.handle_guard_policy_limit(kind, limit)
        except Exception:  # noqa: BLE001
            logger.warning("记录自动守护上限提醒失败", exc_info=False)

    def update_policy(self, patch: dict[str, Any]) -> dict[str, Any]:
        """热更新守护策略（仅接受已知键，未知键忽略），返回当前策略。"""
        policy = dict(self.policy)
        known_bool = ("auto_ensure", "auto_fix", "respect_manual_stop")
        for key, value in dict(patch or {}).items():
            if key in known_bool and isinstance(value, bool):
                policy[key] = value
            elif key == "fix_trigger" and value in ("offline", "slow", "never"):
                policy[key] = value
            elif key == "bad_stable_seconds" and isinstance(value, (int, float)) and not isinstance(value, bool):
                policy[key] = max(0.0, min(3600.0, float(value)))
            elif key == "fix_cooldown_seconds" and isinstance(value, (int, float)) and not isinstance(value, bool):
                policy[key] = max(30.0, min(3600.0, float(value)))
            elif key == "max_fixes_per_hour" and isinstance(value, int) and not isinstance(value, bool):
                policy[key] = max(1, min(20, value))
        self.policy = policy
        return dict(self.policy)

    # ------------------------------------------------------------------
    # 后台循环
    # ------------------------------------------------------------------

    def run(self, stop_event: threading.Event) -> None:
        self._stop_event = stop_event
        if not self.enabled:
            logger.info("代理守护已关闭（guard.enabled=false），不启动监听")
            return
        self._started = True
        logger.info(
            "代理守护启动（检测间隔 %.0f 秒，延迟采样间隔 %d 秒，在线探测=%s）",
            self.interval,
            self.delay_sample_interval,
            self.online_probe,
        )
        try:
            while not stop_event.is_set():
                self._loop_sample()
                self._maybe_sample_delays()
                try:
                    self.policy_tick()
                except Exception:  # noqa: BLE001
                    logger.exception("自动守护策略执行失败")
                with self._wake_condition:
                    if not stop_event.is_set() and not self._check_pending:
                        self._wake_condition.wait(timeout=self.interval)
                    self._check_pending = False
        finally:
            self._started = False
            logger.info("代理守护已停止")

    def request_check(self) -> None:
        """请求尽快重新检测一次（不阻塞调用方）。"""
        with self._wake_condition:
            self._check_pending = True
            self._wake_condition.notify_all()

    def wake(self) -> None:
        """应用退出时唤醒等待中的守护线程。"""
        with self._wake_condition:
            self._wake_condition.notify_all()

    def wait_idle(self, timeout: float = 5.0) -> bool:
        """等待正在执行的动作线程结束（应用退出时调用）。"""
        thread = self._action_thread
        if thread is not None and thread.is_alive():
            thread.join(timeout=max(0.0, float(timeout)))
        return not (thread is not None and thread.is_alive())

    # ------------------------------------------------------------------
    # 状态读取（供 Web / 菜单栏）
    # ------------------------------------------------------------------

    def status(self, include_events: bool = True) -> dict[str, Any]:
        with self._state_lock:
            data = copy.deepcopy(self._snapshot)
            data["running"] = self._started
            data["action"] = copy.deepcopy(self._action)
            data["suppressed"] = self._suppressed
            data["last_action"] = copy.deepcopy(self._last_action)
        data["policy"] = dict(self.policy)
        if include_events:
            try:
                events = self.storage.recent_guard_events(MAX_EVENTS_IN_STATUS)
            except StorageError:
                events = []
            data["events"] = events
            if events and data.get("last_action") is None:
                data["last_action"] = events[0]
        else:
            data["events"] = []
        return data

    # ------------------------------------------------------------------
    # 动作调度
    # ------------------------------------------------------------------

    def _begin_action(self, kind: str, source: str) -> None:
        action = {
            "running": True,
            "kind": kind,
            "started_at": self._now_ms(),
            "message": None,
            "source": source,
        }
        with self._state_lock:
            self._action = action
            self._snapshot["action"] = copy.deepcopy(action)

    def _finish_action(self, kind: str, result: GuardActionResult, source: str) -> None:
        now = self._now_ms()
        event_id: int | None = None
        try:
            event_id = self.storage.add_guard_event(
                kind, result.ok, result.code, result.message, result.detail, now
            )
        except StorageError:
            logger.warning("写入代理守护事件失败", exc_info=False)
        last = {
            "id": event_id,
            "at_ms": now,
            "kind": kind,
            "ok": bool(result.ok),
            "code": result.code,
            "message": result.message,
            "detail": dict(result.detail),
            "source": source,
        }
        with self._state_lock:
            self._last_action = last
            self._action = None
            self._snapshot["action"] = None
            self._snapshot["last_action"] = copy.deepcopy(last)
            if kind == "stop" and result.ok and result.code in ("stopped", "already_off"):
                self._snapshot["suppressed"] = self._suppressed
        self._persist_snapshot(self._snapshot)
        logger.info("代理操作 %s：%s（%s）", kind, "成功" if result.ok else "失败", result.message)
        if self.alerts is not None:
            try:
                self.alerts.handle_guard_action(kind, result, source)
            except Exception:  # noqa: BLE001
                logger.warning("记录代理操作提醒失败", exc_info=False)

    def _run_and_finish(self, kind: str, source: str) -> GuardActionResult:
        try:
            if kind == "ensure":
                result = self._action_ensure()
            elif kind == "fix":
                result = self._action_fix()
            elif kind == "stop":
                result = self._action_stop()
            else:
                result = GuardActionResult(False, "bad_action", f"不支持的操作：{kind}")
        except Exception as exc:  # noqa: BLE001
            logger.exception("代理守护操作失败：%s", kind)
            result = GuardActionResult(False, "error", f"操作失败：{exc}")
        self._finish_action(kind, result, source)
        return result

    def execute(self, kind: str, *, confirm: bool = True, source: str = "cli") -> GuardActionResult:
        """同步执行一个代理操作（供 CLI 调用）。"""
        if kind not in ("ensure", "fix", "stop"):
            return GuardActionResult(False, "bad_action", f"不支持的操作：{kind}")
        if not self.enabled:
            return GuardActionResult(False, "disabled", "代理守护已关闭（guard.enabled=false）。")
        if kind == "stop" and not confirm:
            return GuardActionResult(False, "confirm_required", "关闭代理需要二次确认（confirm=true）。")
        if not self._action_lock.acquire(blocking=False):
            return GuardActionResult(False, "busy", "已有操作正在进行，请稍候再试。")
        try:
            self._begin_action(kind, source)
            return self._run_and_finish(kind, source)
        finally:
            self._action_lock.release()

    def start_action(self, kind: str, *, confirm: bool = False, source: str = "web") -> bool:
        """后台启动一个代理操作（供 Web / 菜单栏调用），立即返回。"""
        if not self.enabled:
            raise GuardError("代理守护已关闭（guard.enabled=false）", code="disabled")
        if kind == "check":
            self.request_check()
            return True
        if kind not in ("ensure", "fix", "stop"):
            raise GuardError(f"不支持的操作：{kind}", code="bad_action")
        if kind == "stop" and not confirm:
            raise GuardError("关闭代理需要二次确认", code="confirm_required")
        if not self._action_lock.acquire(blocking=False):
            raise GuardError("已有操作正在进行，请稍候再试", code="busy")
        try:
            self._begin_action(kind, source)

            def worker() -> None:
                try:
                    self._run_and_finish(kind, source)
                finally:
                    self._action_lock.release()

            thread = threading.Thread(target=worker, name=f"guard-{kind}", daemon=True)
            self._action_thread = thread
            thread.start()
            return True
        except Exception:
            with self._state_lock:
                self._action = None
                self._snapshot["action"] = None
            self._action_lock.release()
            raise

    # ------------------------------------------------------------------
    # 具体动作
    # ------------------------------------------------------------------

    def _quick_vpn_on(self) -> bool:
        api_ok, configs, _ = self._probe_api()
        port = self._resolve_port(configs if api_ok else None)
        try:
            if not self.controller.port_listening(port):
                return False
            if api_ok and self._tun_enabled(configs):
                return True
            return bool(self.controller.system_proxy_services(port))
        except Exception:  # noqa: BLE001
            return False

    def _action_ensure(self) -> GuardActionResult:
        state = self.sample()
        if state.get("degraded"):
            return GuardActionResult(
                False,
                "probe_degraded",
                "系统状态探测异常，无法确认代理状态；请检查本机系统命令后重试。",
            )
        if state.get("proxy_active"):
            if self._suppressed:
                self._set_suppressed(False)
            return GuardActionResult(True, "already_on", "代理已开启，无需操作。")

        if self.proxy_mode == "managed" and self.kernel is not None:
            return self._action_ensure_managed()

        if self._verge_system_proxy_disabled():
            return GuardActionResult(
                False,
                "system_proxy_disabled",
                "Clash Verge 配置中 enable_system_proxy=false，重启后不会启用系统代理；"
                "请先在 Clash Verge 设置中开启「系统代理」（本程序不会修改你的配置文件）。",
            )
        app = self.controller.app_path
        if not app or not os.path.isdir(app):
            return GuardActionResult(
                False,
                "app_not_found",
                "未找到 Clash Verge 应用；请确认已安装 Clash Verge，或在配置 guard.app_path 指定应用路径。",
            )

        self.controller.quit_gui()
        if self._stop_requested():
            return GuardActionResult(False, "cancelled", "应用正在退出，操作已取消。")
        if not self.controller.start_app():
            return GuardActionResult(False, "launch_failed", f"无法启动 Clash Verge：{app}")

        deadline = self._monotonic() + float(self.ensure_timeout_seconds)
        while self._monotonic() < deadline:
            if self._stop_requested():
                return GuardActionResult(False, "cancelled", "应用正在退出，操作已取消。")
            self._sleep(1.5)
            if self._quick_vpn_on():
                break

        final = self.sample()
        if final.get("proxy_active"):
            if self._suppressed:
                self._set_suppressed(False)
            if final.get("tun_active"):
                message = "代理已开启：TUN 模式已生效，内核端口正在监听。"
            else:
                message = f"代理已开启：系统代理已指向 Clash 端口 {final['mixed_port']}，端口正在监听。"
            return GuardActionResult(
                True,
                "enabled",
                message,
                {
                    "mixed_port": final["mixed_port"],
                    "vpn_on": bool(final["vpn_on"]),
                    "tun_active": bool(final.get("tun_active")),
                    "online": final["online"],
                },
            )
        seconds = int(round(self.ensure_timeout_seconds))
        return GuardActionResult(
            False,
            "ensure_timeout",
            f"已启动 Clash Verge，但 {seconds} 秒内代理仍未生效；"
            "请检查 Clash Verge 是否正常运行、订阅是否已加载。",
        )

    def _collect_subscription_providers(self) -> list[SubscriptionProvider]:
        """从 Clash Verge 订阅索引收集托管内核的 proxy-provider 定义。"""
        if not self.settings.clash_dir:
            return []
        index = load_subscription_index(self.settings.clash_dir)
        providers: list[SubscriptionProvider] = []
        for profile in index.profiles:
            if profile.url:
                providers.append(SubscriptionProvider(name=profile.name, url=profile.url))
        return providers

    def prepare_managed_kernel(self) -> str | None:
        """托管模式启动前准备：按需下载内核二进制并生成内核配置。

        返回 None 表示就绪；否则返回可直接展示的错误信息（不抛异常，
        调用方决定是否阻断启动）。
        """
        kernel = self.kernel
        if kernel is None:
            return None
        try:
            binary = kernel.binary_path
            if not binary.is_file():
                if kernel.has_binary_override:
                    return f"内核不存在：{binary}（proxy.kernel_path 指定的路径）"
                logger.info("托管内核缺失，开始按需下载：%s", binary)
                fetch_kernel(kernel.kernel_dir / "bin", alerts=self.alerts)
            if not kernel.config_path.is_file() or not read_kernel_info(kernel.kernel_dir):
                providers = self._collect_subscription_providers()
                logger.info(
                    "生成托管内核配置（订阅 provider %d 个）：%s", len(providers), kernel.config_path
                )
                write_kernel_config(kernel.kernel_dir, providers)
            return None
        except KernelFetchError as exc:
            logger.warning("托管内核下载失败：%s", exc)
            return str(exc)
        except (ConfigError, OSError) as exc:
            logger.warning("托管内核准备失败：%s", exc)
            return str(exc)

    def _action_ensure_managed(self) -> GuardActionResult:
        """托管模式开启代理：启动/保活内核 → 设置系统代理 → 等待生效。"""
        assert self.kernel is not None
        port = self.kernel.managed_port() or DEFAULT_MIXED_PORT
        if not self.kernel.is_running():
            prep_error = self.prepare_managed_kernel()
            if prep_error:
                return GuardActionResult(
                    False,
                    "kernel_start_failed",
                    f"托管内核启动失败：{prep_error}",
                    {"kernel_code": "prepare_failed"},
                )
            try:
                self.kernel.start()
            except KernelError as exc:
                if exc.code != "already_running":
                    return GuardActionResult(
                        False,
                        "kernel_start_failed",
                        f"托管内核启动失败：{exc}",
                        {"kernel_code": exc.code},
                    )
            if self._stop_requested():
                return GuardActionResult(False, "cancelled", "应用正在退出，操作已取消。")

        try:
            ok_proxy, proxy_msg = self.controller.enable_system_proxy(port)
        except Exception as exc:  # noqa: BLE001
            logger.exception("开启系统代理失败")
            return GuardActionResult(False, "proxy_enable_failed", f"开启系统代理失败：{exc}")
        if not ok_proxy:
            return GuardActionResult(False, "proxy_enable_failed", proxy_msg)

        deadline = self._monotonic() + float(self.ensure_timeout_seconds)
        while self._monotonic() < deadline:
            if self._stop_requested():
                return GuardActionResult(False, "cancelled", "应用正在退出，操作已取消。")
            self._sleep(1.0)
            if self._quick_vpn_on():
                break

        final = self.sample()
        if final.get("proxy_active"):
            if self._suppressed:
                self._set_suppressed(False)
            return GuardActionResult(
                True,
                "enabled",
                f"代理已开启：托管内核（mixed-port {final['mixed_port']}）正在监听，系统代理已设置。",
                {
                    "mixed_port": final["mixed_port"],
                    "online": final["online"],
                },
            )
        seconds = int(round(self.ensure_timeout_seconds))
        return GuardActionResult(
            False,
            "ensure_timeout",
            f"托管内核已启动、系统代理已设置，但 {seconds} 秒内代理仍未生效；"
            "请检查订阅是否已加载（kernel.log 有内核日志）。",
        )

    def _action_stop_managed(self, state: dict[str, Any]) -> GuardActionResult:
        """托管模式关闭代理：先清系统代理（避免悬空指向），再停内核。"""
        assert self.kernel is not None
        port = int(state.get("mixed_port") or DEFAULT_MIXED_PORT)
        try:
            ok_proxy, proxy_msg = self.controller.disable_system_proxy(port)
        except Exception as exc:  # noqa: BLE001
            logger.exception("关闭系统代理失败")
            return GuardActionResult(False, "proxy_disable_failed", f"关闭系统代理失败：{exc}")
        if not ok_proxy:
            return GuardActionResult(False, "proxy_disable_failed", proxy_msg)

        kernel_stopped = True
        if self.kernel.is_running():
            kernel_stopped = self.kernel.stop()
        self._set_suppressed(True)
        suffix = "" if kernel_stopped else "（内核进程未能确认退出）"
        return GuardActionResult(
            True,
            "stopped",
            f"已关闭代理：系统代理已清除，托管内核已停止{suffix}。可随时点击「开启代理」恢复。",
            {"mixed_port": port},
        )

    def _action_stop(self) -> GuardActionResult:
        state = self.sample()
        port = int(state.get("mixed_port") or DEFAULT_MIXED_PORT)
        if state.get("tun_active"):
            return GuardActionResult(
                False,
                "tun_active",
                "当前处于 TUN 模式，本程序不会修改 TUN 配置；请在 Clash Verge 中关闭 TUN 模式后再试。",
            )
        if self.proxy_mode == "managed" and self.kernel is not None:
            return self._action_stop_managed(state)
        if not state["vpn_on"] and not state["system_proxy_on"]:
            self._set_suppressed(True)
            return GuardActionResult(True, "already_off", "代理本就处于关闭状态（系统代理未指向 Clash 端口）。")

        try:
            ok_proxy, proxy_msg = self.controller.disable_system_proxy(port)
        except Exception as exc:  # noqa: BLE001
            logger.exception("关闭系统代理失败")
            return GuardActionResult(False, "proxy_disable_failed", f"关闭系统代理失败：{exc}")
        if not ok_proxy:
            return GuardActionResult(False, "proxy_disable_failed", proxy_msg)

        self.controller.quit_gui()
        deadline = self._monotonic() + float(self.stop_timeout_seconds)
        while self._monotonic() < deadline:
            if self._stop_requested():
                return GuardActionResult(False, "cancelled", "应用正在退出，操作已取消。")
            # 只要系统代理不再指向 Clash 端口，流量就不再走代理（vpn_on=false）；
            # root 内核服务可能稍后才释放端口，无需为此等到超时。
            try:
                still_proxy = bool(self.controller.system_proxy_services(port))
            except Exception:  # noqa: BLE001
                still_proxy = False
            if not still_proxy:
                break
            if not self.controller.port_listening(port):
                break
            self._sleep(1.0)

        final = self.sample()
        if not final["vpn_on"]:
            self._set_suppressed(True)
            suffix = "" if final["gui_running"] else "，并已退出 Clash Verge"
            return GuardActionResult(
                True,
                "stopped",
                f"已关闭代理：{proxy_msg}{suffix}。可随时点击「开启代理」恢复。",
                {
                    "mixed_port": port,
                    "system_proxy_services": state.get("system_proxy_services", []),
                },
            )
        return GuardActionResult(
            False,
            "stop_timeout",
            "已执行关闭操作，但系统代理仍指向 Clash 端口；请检查 Clash Verge 或手动关闭系统代理。",
        )

    def _measure_one(self, client: Any, name: str) -> int:
        try:
            delay = client.get_delay(name, self.test_url, self.probe_timeout_ms)
        except Exception:  # noqa: BLE001
            return -1
        if isinstance(delay, bool) or not isinstance(delay, (int, float)):
            return -1
        return int(delay)

    def _measure_all(self, client: Any, names: list[str]) -> dict[str, int]:
        """并发测量节点延迟，返回全部节点的结果（失败/超时为 -1）。"""
        if not names:
            return {}
        results: dict[str, int] = {}
        workers = min(6, len(names))
        with ThreadPoolExecutor(max_workers=workers, thread_name_prefix="guard-delay") as pool:
            futures = {pool.submit(self._measure_one, client, name): name for name in names}
            for future in as_completed(futures):
                name = futures[future]
                try:
                    delay = int(future.result())
                except Exception:  # noqa: BLE001
                    delay = -1
                results[name] = delay
        return results

    def _measure_many(self, client: Any, names: list[str]) -> dict[str, int]:
        return {
            name: delay
            for name, delay in self._measure_all(client, names).items()
            if 0 < delay <= self.latency_threshold_ms
        }

    def _action_fix(self) -> GuardActionResult:
        state = self.sample()
        if not state["api_listening"] or self._client is None:
            detail = f"（{state['error']}）" if state.get("error") else ""
            return GuardActionResult(
                False, "api_unavailable", f"Clash 控制接口不可用{detail}，无法检测或切换节点。"
            )
        if not state.get("proxy_active"):
            return GuardActionResult(False, "vpn_off", "代理未开启，请先开启代理，再修复节点。")
        client = self._client
        try:
            proxies = client.get_proxies()
        except Exception as exc:  # noqa: BLE001
            return GuardActionResult(False, "api_unavailable", f"读取节点信息失败：{exc}")
        group, info, group_error = self._pick_group(proxies)
        if not group:
            return GuardActionResult(False, "group_not_found", group_error or "未找到可用的策略组。")
        current = str(info.get("now") or "")
        all_nodes = [node for node in (info.get("all") or []) if isinstance(node, str) and node.strip()]
        if not current or not is_candidate_node(current):
            return GuardActionResult(
                False,
                "not_proxy_node",
                f"策略组「{group}」当前选中的「{current or '未知'}」不是代理节点，无需修复。",
            )

        current_delay = self._measure_one(client, current)
        if 0 < current_delay <= self.latency_threshold_ms:
            return GuardActionResult(
                True,
                "healthy",
                f"当前节点「{current}」正常（{current_delay} ms），无需切换。",
                {"group": group, "current": current, "delay_ms": current_delay},
            )

        now_wall = self._clock()
        self._prune_switch_history(now_wall)
        if self._switch_history:
            elapsed = now_wall - self._switch_history[-1]
            if elapsed < self.switch_cooldown_seconds:
                wait = max(1, int(self.switch_cooldown_seconds - elapsed) + 1)
                return GuardActionResult(
                    False,
                    "cooldown",
                    f"距上次切换节点不足 {int(self.switch_cooldown_seconds)} 秒，请 {wait} 秒后再试。",
                )
        if len(self._switch_history) >= self.max_switches_per_hour:
            return GuardActionResult(
                False,
                "rate_limited",
                f"过去 1 小时内已切换 {len(self._switch_history)} 次，达到上限"
                f"（{self.max_switches_per_hour} 次）；请稍后再试或手动切换。",
            )

        candidates = [node for node in all_nodes if node != current and is_candidate_node(node)]
        if not candidates:
            return GuardActionResult(False, "no_candidates", f"策略组「{group}」中没有可切换的代理节点。")

        current_region = node_region(current)
        same_region = [node for node in candidates if current_region and node_region(node) == current_region]
        other_region = [node for node in candidates if node not in same_region]

        chosen: tuple[str, int] | None = None
        tested = 0
        for batch in (same_region, other_region):
            if not batch:
                continue
            healthy = self._measure_many(client, batch)
            tested += len(batch)
            if healthy:
                best_name = min(healthy, key=lambda name: (healthy[name], batch.index(name)))
                chosen = (best_name, healthy[best_name])
                break
            if self._stop_requested():
                return GuardActionResult(False, "cancelled", "应用正在退出，操作已取消。")
        if chosen is None:
            return GuardActionResult(
                False,
                "all_timeout",
                f"所有候选节点（{len(candidates)} 个）均未通过延迟检测，未切换节点。",
                {"group": group, "current": current, "tested": tested},
            )

        target, target_delay = chosen
        try:
            client.select_proxy(group, target)
            after = client.get_proxy(group)
        except Exception as exc:  # noqa: BLE001
            return GuardActionResult(False, "switch_failed", f"切换节点失败：{exc}")
        now_current = str(after.get("now") or "") if isinstance(after, dict) else ""
        if now_current != target:
            return GuardActionResult(
                False,
                "switch_unverified",
                f"已请求切换到「{target}」，但策略组当前节点为「{now_current or '未知'}」，请重试。",
            )
        self._switch_history.append(now_wall)
        self._save_switch_history()
        same = bool(current_region and node_region(target) == current_region)
        message = f"已从「{current}」切换到「{target}」（{target_delay} ms{'，同地区' if same else ''}）。"
        self.sample()
        return GuardActionResult(
            True,
            "switched",
            message,
            {
                "group": group,
                "from": current,
                "to": target,
                "delay_ms": target_delay,
                "same_region": same,
                "current_delay_ms": current_delay,
                "tested": tested,
            },
        )

    # ------------------------------------------------------------------
    # CLI 辅助：节点列表、延迟与手动切换
    # ------------------------------------------------------------------

    def _require_client(self) -> Any:
        api_ok, _configs, error = self._probe_api()
        if not api_ok or self._client is None:
            raise GuardError(f"Clash 控制接口不可用：{error or '未知错误'}", code="api_unavailable")
        return self._client

    def describe_group(self, group_name: str = "") -> tuple[str, str, list[dict[str, Any]]]:
        client = self._require_client()
        try:
            proxies = client.get_proxies()
        except Exception as exc:  # noqa: BLE001
            raise GuardError(f"读取节点信息失败：{exc}", code="api_unavailable") from exc
        if group_name:
            info = proxies.get(group_name)
            if not isinstance(info, dict):
                raise GuardError(f"未找到策略组：{group_name}", code="group_not_found")
            group = group_name
        else:
            group, info, error = self._pick_group(proxies)
            if not group:
                raise GuardError(error or "未找到可用的策略组", code="group_not_found")
        current = str(info.get("now") or "")
        nodes: list[dict[str, Any]] = []
        for name in info.get("all") or []:
            if not isinstance(name, str) or not name.strip():
                continue
            nodes.append(
                {
                    "name": name,
                    "region": node_region(name) or None,
                    "candidate": is_candidate_node(name),
                    "current": name == current,
                }
            )
        if group_name and info.get("type") != "Selector":
            raise GuardError(f"策略组「{group}」不是 Selector 类型，无法切换节点", code="not_selector")
        return group, current, nodes

    def delay_node(self, name: str) -> int:
        client = self._require_client()
        return self._measure_one(client, name)

    def switch_node(self, name: str, group_name: str = "") -> str:
        if not name or not name.strip():
            raise GuardError("请指定要切换到的节点名称。", code="bad_argument")
        client = self._require_client()
        try:
            proxies = client.get_proxies()
        except Exception as exc:  # noqa: BLE001
            raise GuardError(f"读取节点信息失败：{exc}", code="api_unavailable") from exc
        if group_name:
            info = proxies.get(group_name)
            if not isinstance(info, dict):
                raise GuardError(f"未找到策略组：{group_name}", code="group_not_found")
            group = group_name
        else:
            group, info, error = self._pick_group(proxies)
            if not group:
                raise GuardError(error or "未找到可用的策略组", code="group_not_found")
        if info.get("type") != "Selector":
            raise GuardError(f"策略组「{group}」不是 Selector 类型，无法切换节点", code="not_selector")
        available = [n for n in (info.get("all") or []) if isinstance(n, str)]
        if name not in available:
            raise GuardError(f"策略组「{group}」中不存在节点「{name}」", code="node_not_found")
        try:
            client.select_proxy(group, name)
            after = client.get_proxy(group)
        except Exception as exc:  # noqa: BLE001
            raise GuardError(f"切换节点失败：{exc}", code="switch_failed") from exc
        if str(after.get("now") or "") != name:
            raise GuardError(f"切换未生效：当前节点为「{after.get('now')}」", code="switch_unverified")
        message = f"已将策略组「{group}」切换到「{name}」。"
        try:
            self.storage.add_guard_event(
                "switch", True, "switched", message, {"group": group, "to": name}, self._now_ms()
            )
        except StorageError:
            logger.warning("写入节点切换记录失败", exc_info=False)
        self.sample()
        return message

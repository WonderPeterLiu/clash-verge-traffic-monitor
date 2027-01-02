"""Clash Verge 订阅管理：读取、新增、更新、切换、删除。

设计要点：
- 数据源是 Clash Verge 的 ``profiles.yaml`` 与 ``profiles/*.yaml``（只处理 remote / local 订阅，
  merge / script / rules 等片段原样保留）。
- ``profiles.yaml`` 可能包含订阅地址（含访问令牌），地址只在内存中使用：
  不写入日志、不写入返回给前端的 JSON、不写入应用数据库。返回给前端的只有 ``url_host``。
- Clash Verge 启动时把 profiles 读入内存，之后每次变更会整份写回磁盘。因此任何磁盘修改都要
  「先退出 GUI → 备份并原子写入 → 再启动 GUI」，否则会被 GUI 的旧内存副本覆盖。
  Clash Verge 未运行时只写盘，在下次启动时生效。
- 每个动作执行前把 ``profiles.yaml`` 备份到应用数据目录的 ``profile-backups/``（保留最近若干份）。
"""
from __future__ import annotations

import logging
import os
import re
import secrets
import shutil
import string
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path
from typing import Any, Callable

import yaml

from .config import ALERTS_DEFAULTS, SUBSCRIPTIONS_DEFAULTS, ConfigError, MonitorSettings, load_yaml_file
from .storage import StorageError
from .system_control import MacSystemController

logger = logging.getLogger(__name__)

DEFAULT_USER_AGENT = "clash.meta"
DEFAULT_UPDATE_INTERVAL = 1440
MAX_URL_LENGTH = 2048
MAX_NAME_LENGTH = 80
MAX_UA_LENGTH = 256
MAX_SUBSCRIPTION_BYTES = 8 * 1024 * 1024
FETCH_TIMEOUT_SECONDS = 15.0
_UID_ALPHABET = string.ascii_letters + string.digits
_UID_LENGTH = 12
_CONTROL_RE = re.compile(r"[\x00-\x1f\x7f]")
_BACKUP_NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,180}$")
_BACKUP_FILE_RE = re.compile(r"^(?P<stem>.+)-(?P<ms>\d{10,})-(?P<seq>\d+)(?P<suffix>\.ya?ml)$")
_PLACEHOLDER_NODE_RE = re.compile(
    r"^(剩余流量|套餐到期|距离下次|到期时间|官网|流量重置|expire|remaining|traffic)", re.IGNORECASE
)
ACTIONS = ("add", "update", "activate", "delete", "restore")
FORECAST_WINDOW_DAYS = 7
FORECAST_HISTORY_DAYS = 30
FORECAST_MIN_SPAN_SECONDS = 3600
FORECAST_MAX_POINTS = 40
_PROFILE_TYPES = ("remote", "local")
_PARSE_CACHE: dict[str, tuple[int, int, dict[str, int]]] = {}


class ProfilesError(RuntimeError):
    """订阅管理失败；code 用于 Web API 映射与前端提示。"""

    def __init__(self, message: str, code: str = "error"):
        super().__init__(message)
        self.code = code


def _now_ms() -> int:
    return int(time.time() * 1000)


def _safe_int(value: Any, default: int = 0) -> int:
    if isinstance(value, bool):
        return default
    if isinstance(value, int):
        return value
    if isinstance(value, float) and value.is_integer():
        return int(value)
    if isinstance(value, str) and value.strip().isdigit():
        return int(value.strip())
    return default


def _safe_bool(value: Any, default: bool = False) -> bool:
    if isinstance(value, bool):
        return value
    if isinstance(value, (int, float)):
        return bool(value)
    if isinstance(value, str):
        text = value.strip().lower()
        if text in ("true", "yes", "1"):
            return True
        if text in ("false", "no", "0"):
            return False
    return default


def _display_name(raw_name: Any, fallback: str) -> str:
    name = str(raw_name).strip() if raw_name is not None else ""
    name = re.sub(r"\.ya?ml$", "", name, flags=re.IGNORECASE).strip()
    return name or fallback


def url_host(url: Any) -> str:
    """只返回订阅地址的主机名，避免把路径 / 查询串中的令牌暴露给前端或日志。"""
    if not isinstance(url, str) or not url.strip():
        return ""
    try:
        parsed = urllib.parse.urlsplit(url.strip())
        host = parsed.hostname or ""
        port = parsed.port
    except ValueError:
        return ""
    if port:
        return f"{host}:{port}"
    return host


def validate_profile_name(value: Any) -> str:
    if not isinstance(value, str):
        raise ProfilesError("订阅名称必须是字符串", "bad_params")
    name = value.strip()
    if not name:
        raise ProfilesError("请填写订阅名称", "bad_params")
    if len(name) > MAX_NAME_LENGTH:
        raise ProfilesError(f"订阅名称不能超过 {MAX_NAME_LENGTH} 个字符", "bad_params")
    if _CONTROL_RE.search(name):
        raise ProfilesError("订阅名称不能包含控制字符", "bad_params")
    return name


def validate_subscription_url(value: Any) -> str:
    if not isinstance(value, str):
        raise ProfilesError("订阅地址必须是字符串", "bad_params")
    url = value.strip()
    if not url:
        raise ProfilesError("请填写订阅地址", "bad_params")
    if len(url) > MAX_URL_LENGTH:
        raise ProfilesError(f"订阅地址不能超过 {MAX_URL_LENGTH} 个字符", "bad_params")
    if _CONTROL_RE.search(url):
        raise ProfilesError("订阅地址不能包含控制字符", "bad_params")
    try:
        parsed = urllib.parse.urlsplit(url)
    except ValueError as exc:
        raise ProfilesError("订阅地址格式不合法", "bad_params") from exc
    if parsed.scheme not in ("http", "https") or not parsed.hostname:
        raise ProfilesError("订阅地址必须是 http(s) 链接", "bad_params")
    return url


def validate_user_agent(value: Any) -> str:
    if value is None:
        return ""
    if not isinstance(value, str):
        raise ProfilesError("User-Agent 必须是字符串", "bad_params")
    text = value.strip()
    if len(text) > MAX_UA_LENGTH:
        raise ProfilesError(f"User-Agent 不能超过 {MAX_UA_LENGTH} 个字符", "bad_params")
    if _CONTROL_RE.search(text):
        raise ProfilesError("User-Agent 不能包含控制字符", "bad_params")
    return text


def validate_uid(value: Any) -> str:
    if not isinstance(value, str) or not value.strip():
        raise ProfilesError("缺少订阅标识 uid", "bad_params")
    uid = value.strip()
    if len(uid) > 128 or _CONTROL_RE.search(uid):
        raise ProfilesError("订阅标识 uid 不合法", "bad_params")
    return uid


def validate_backup_name(value: Any) -> str:
    if not isinstance(value, str) or not value.strip():
        raise ProfilesError("缺少备份文件名", "bad_params")
    name = value.strip()
    if (
        "/" in name
        or "\\" in name
        or ".." in name
        or not _BACKUP_NAME_RE.fullmatch(name)
        or not _BACKUP_FILE_RE.fullmatch(name)
    ):
        raise ProfilesError("备份文件名不合法", "bad_params")
    return name


# ---------------------------------------------------------------------------
# 流量消耗预测（纯函数）
# ---------------------------------------------------------------------------


def _downsample_points(
    points: list[tuple[int, int]], limit: int = FORECAST_MAX_POINTS
) -> list[tuple[int, int]]:
    if len(points) <= limit:
        return list(points)
    last_idx = len(points) - 1
    result: list[tuple[int, int]] = []
    for i in range(limit):
        idx = round(i * last_idx / (limit - 1))
        item = points[idx]
        if not result or result[-1] != item:
            result.append(item)
    return result


def usage_forecast(
    points: Any,
    remaining: Any,
    *,
    now_ms: int | None = None,
    window_days: int = FORECAST_WINDOW_DAYS,
    min_span_seconds: int = FORECAST_MIN_SPAN_SECONDS,
) -> dict[str, Any]:
    """根据历史 (时间, 已用字节) 快照计算日均消耗与预计可用天数。

    - 只使用最近 ``window_days`` 天内的数据；若期间数额回退（套餐重置）只保留最后一次回退之后的数据。
    - 时间跨度不足 ``min_span_seconds`` 时不估算速率（避免把短时波动当成日均）。
    - 返回 ``daily_used``（字节/天，无法估算为 None）、``days_left``（剩余天数，无法估算为 None）、
      ``history``（降采样后的历史点）与 ``sample_span_seconds``（有效样本跨度）。
    """
    clean: list[tuple[int, int]] = []
    for entry in points or []:
        try:
            if isinstance(entry, dict):
                at_ms, used = int(entry["at_ms"]), int(entry["used"])
            else:
                at_ms, used = int(entry[0]), int(entry[1])
        except (KeyError, IndexError, TypeError, ValueError):
            continue
        clean.append((at_ms, max(0, used)))
    clean.sort()
    deduped: list[tuple[int, int]] = []
    for item in clean:
        if deduped and deduped[-1][0] == item[0]:
            deduped[-1] = item
        else:
            deduped.append(item)
    history = [{"at_ms": ts, "used": used} for ts, used in _downsample_points(deduped)]
    empty: dict[str, Any] = {
        "daily_used": None,
        "days_left": None,
        "history": history,
        "sample_span_seconds": 0,
    }
    if not deduped:
        return empty
    now_ms = int(time.time() * 1000) if now_ms is None else int(now_ms)
    window_start = now_ms - int(window_days) * 86_400_000
    window = [p for p in deduped if p[0] >= window_start]
    cut = 0
    for i in range(1, len(window)):
        if window[i][1] < window[i - 1][1]:
            cut = i
    window = window[cut:]
    if len(window) < 2:
        return empty
    span_ms = window[-1][0] - window[0][0]
    if span_ms < min_span_seconds * 1000:
        empty["sample_span_seconds"] = int(span_ms // 1000)
        return empty
    delta = window[-1][1] - window[0][1]
    daily = max(0.0, delta * 86_400_000.0 / span_ms)
    days_left: float | None = None
    if remaining is not None and daily > 0:
        try:
            rem = max(0.0, float(remaining))
        except (TypeError, ValueError):
            rem = 0.0
        days_left = round(rem / daily, 1)
    return {
        "daily_used": int(round(daily)),
        "days_left": days_left,
        "history": history,
        "sample_span_seconds": int(span_ms // 1000),
    }


def _updated_seconds(raw: Any) -> int:
    """Clash Verge 的 updated 可能为秒或毫秒，统一为秒。"""
    value = _safe_int(raw)
    if value <= 0:
        return 0
    if value >= 100_000_000_000:
        return value // 1000
    return value


def parse_subscription_userinfo(value: Any) -> dict[str, int]:
    """解析 ``subscription-userinfo`` 响应头，例如 upload=1; download=2; total=3; expire=4。"""
    result: dict[str, int] = {}
    if not isinstance(value, str):
        return result
    for part in value.split(";"):
        if "=" not in part:
            continue
        key, raw = part.split("=", 1)
        key = key.strip().lower()
        raw = raw.strip()
        if key in ("upload", "download", "total", "expire") and raw.isdigit():
            result[key] = int(raw)
    return result


def _count_nodes_and_groups(data: Any) -> tuple[int, int]:
    if not isinstance(data, dict):
        return 0, 0
    nodes: set[str] = set()
    proxies = data.get("proxies")
    if isinstance(proxies, list):
        for proxy in proxies:
            if isinstance(proxy, dict):
                name = proxy.get("name")
                if isinstance(name, str) and name.strip():
                    clean = name.strip()
                    if not _PLACEHOLDER_NODE_RE.match(clean):
                        nodes.add(clean)
    providers = data.get("proxy-providers")
    if isinstance(providers, dict):
        node_count = len(nodes)
    else:
        node_count = len(nodes)
    groups_count = 0
    groups = data.get("proxy-groups")
    if isinstance(groups, list):
        groups_count = sum(1 for g in groups if isinstance(g, dict))
    return node_count, groups_count


class ProfilesService:
    """Clash Verge 订阅管理服务（线程安全，动作后台执行）。"""

    restart_timeout_seconds = 20.0
    restart_poll_seconds = 0.3
    backup_keep = 20

    def __init__(
        self,
        settings: MonitorSettings,
        *,
        controller: Any | None = None,
        fetch: Callable[[str, str], tuple[str, dict[str, str]]] | None = None,
        clock: Callable[[], float] = time.time,
        monotonic: Callable[[], float] = time.monotonic,
        sleep: Callable[[float], None] = time.sleep,
        storage: Any | None = None,
        alerts: Any | None = None,
    ):
        self.settings = settings
        self.clash_dir: Path | None = Path(settings.clash_dir) if settings.clash_dir else None
        self.controller = controller or MacSystemController(app_path=str((settings.guard or {}).get("app_path") or ""))
        self._fetch = fetch or self._default_fetch
        self._clock = clock
        self._monotonic = monotonic
        self._sleep = sleep
        self.storage = storage
        self.alerts = alerts
        sub_cfg = dict(SUBSCRIPTIONS_DEFAULTS)
        sub_cfg.update(getattr(settings, "subscriptions", None) or {})
        self.auto_update_enabled = bool(sub_cfg.get("auto_update_enabled", True))
        self.auto_update_check_interval = max(5.0, float(sub_cfg.get("auto_update_check_interval", 60.0)))
        self.auto_update_retry_delay = max(1.0, float(sub_cfg.get("auto_update_retry_delay", 60.0)))
        self.snapshot_interval = max(10.0, float(sub_cfg.get("snapshot_interval", 300.0)))
        # 测试可覆盖
        self.auto_update_failure_backoff = 1800.0
        self._action_lock = threading.Lock()
        self._state_lock = threading.Lock()
        self._action: dict[str, Any] | None = None
        self._last_action: dict[str, Any] | None = None
        self._backup_seq = 0
        self._snapshot_last: dict[str, tuple[float, tuple[int, int, int]]] = {}
        self._auto_state: dict[str, dict[str, Any]] = {}
        self._scheduler_thread: threading.Thread | None = None
        self._scheduler_stop: threading.Event | None = None

    # ------------------------------------------------------------------
    # 路径与可用性
    # ------------------------------------------------------------------

    @property
    def profiles_path(self) -> Path | None:
        if self.clash_dir is None:
            return None
        return self.clash_dir / "profiles.yaml"

    @property
    def profiles_dir(self) -> Path | None:
        if self.clash_dir is None:
            return None
        return self.clash_dir / "profiles"

    @property
    def backups_dir(self) -> Path:
        return Path(self.settings.data_dir) / "profile-backups"

    def _alerts_config(self) -> dict[str, Any]:
        if self.alerts is not None and hasattr(self.alerts, "public_config"):
            try:
                cfg = self.alerts.public_config()
                if isinstance(cfg, dict):
                    return cfg
            except Exception:  # noqa: BLE001
                pass
        cfg = dict(ALERTS_DEFAULTS)
        cfg.update(getattr(self.settings, "alerts", None) or {})
        return cfg

    def unavailable_reason(self) -> str | None:
        if self.clash_dir is None:
            return "未找到 Clash Verge 配置目录，无法管理订阅"
        if not self.profiles_path or not self.profiles_path.is_file():
            return "未找到 Clash Verge 的 profiles.yaml，无法管理订阅"
        return None

    def _require_available(self) -> None:
        reason = self.unavailable_reason()
        if reason:
            raise ProfilesError(reason, "unavailable")

    def _gui_running(self) -> bool:
        try:
            return bool(self.controller.gui_running())
        except Exception:  # noqa: BLE001
            return False

    def _safe_profile_path(self, filename: Any) -> Path | None:
        if not isinstance(filename, str) or not filename.strip():
            return None
        profiles_dir = self.profiles_dir
        if profiles_dir is None:
            return None
        base = profiles_dir.resolve()
        candidate = (base / filename).resolve()
        try:
            candidate.relative_to(base)
        except ValueError:
            return None
        return candidate

    # ------------------------------------------------------------------
    # 读取
    # ------------------------------------------------------------------

    def _read_doc(self) -> dict[str, Any]:
        self._require_available()
        path = self.profiles_path
        assert path is not None
        try:
            raw = load_yaml_file(path)
        except ConfigError as exc:
            raise ProfilesError(f"读取 profiles.yaml 失败：{exc}", "bad_profiles") from exc
        if raw is None:
            raw = {}
        if not isinstance(raw, dict):
            raise ProfilesError("profiles.yaml 格式异常（顶层不是映射）", "bad_profiles")
        items = raw.get("items")
        if items is None:
            raw["items"] = []
        elif not isinstance(items, list):
            raise ProfilesError("profiles.yaml 格式异常（items 不是列表）", "bad_profiles")
        return raw

    def _profile_file_info(self, path: Path | None) -> tuple[int, int, str | None]:
        """读取订阅 YAML，返回 (节点数, 策略组数, 错误信息)；按文件 mtime/size 简单缓存。"""
        if path is None or not path.is_file():
            return 0, 0, "订阅文件不存在"
        try:
            stat = path.stat()
            key = str(path)
            cached = _PARSE_CACHE.get(key)
            if cached and cached[0] == stat.st_mtime_ns and cached[1] == stat.st_size:
                data = cached[2]
            else:
                raw = load_yaml_file(path)
                node_count, group_count = _count_nodes_and_groups(raw)
                data = {"node_count": node_count, "group_count": group_count}
                _PARSE_CACHE[key] = (stat.st_mtime_ns, stat.st_size, data)
            return data["node_count"], data["group_count"], None
        except ConfigError as exc:
            return 0, 0, str(exc)

    def _build_profile(self, item: dict[str, Any], current_uid: str, order: int) -> dict[str, Any]:
        uid = str(item.get("uid") or item.get("file") or f"profile-{order}")
        file_name = str(item.get("file") or "")
        path = self._safe_profile_path(file_name)
        name = _display_name(item.get("name"), path.stem if path else file_name or uid)
        node_count, group_count, parse_error = self._profile_file_info(path)

        selected: list[dict[str, str]] = []
        raw_selected = item.get("selected")
        if isinstance(raw_selected, list):
            for entry in raw_selected:
                if isinstance(entry, dict):
                    group_name = entry.get("name")
                    now = entry.get("now")
                    if isinstance(group_name, str) and group_name.strip():
                        selected.append(
                            {
                                "name": group_name.strip(),
                                "now": str(now).strip() if isinstance(now, str) else "",
                            }
                        )

        extra = item.get("extra") if isinstance(item.get("extra"), dict) else {}
        upload = max(0, _safe_int(extra.get("upload")))
        download = max(0, _safe_int(extra.get("download")))
        total = max(0, _safe_int(extra.get("total")))
        expire = max(0, _safe_int(extra.get("expire")))
        used = upload + download
        remaining = max(0, total - used) if total > 0 else None

        option = item.get("option") if isinstance(item.get("option"), dict) else {}
        interval = _safe_int(option.get("update_interval"), DEFAULT_UPDATE_INTERVAL)
        if interval < 0:
            interval = DEFAULT_UPDATE_INTERVAL

        return {
            "uid": uid,
            "name": name,
            "type": "remote" if str(item.get("type") or "").lower() == "remote" else "local",
            "is_current": bool(current_uid and uid == current_uid),
            "file": file_name,
            "url_host": url_host(item.get("url")),
            "node_count": node_count,
            "group_count": group_count,
            "selected": selected,
            "upload": upload,
            "download": download,
            "used": used,
            "total": total,
            "remaining": remaining,
            "expire": expire,
            "updated": _safe_int(item.get("updated")),
            "update_interval": interval,
            "allow_auto_update": _safe_bool(option.get("allow_auto_update"), True),
            "parse_error": parse_error,
        }

    def _base_payload(self) -> dict[str, Any]:
        with self._state_lock:
            action = dict(self._action) if self._action else None
            last_action = dict(self._last_action) if self._last_action else None
        return {
            "available": False,
            "reason": None,
            "current_uid": None,
            "clash_running": self._gui_running(),
            "profiles": [],
            "backups": [],
            "alerts": self._alerts_config(),
            "auto_update": {
                "enabled": self.auto_update_enabled,
                "running": self.scheduler_running(),
            },
            "busy": action is not None,
            "action": action,
            "last_action": last_action,
            "generated_at": _now_ms(),
        }

    def status(self) -> dict[str, Any]:
        """返回给看板的订阅状态（绝不包含订阅地址原文）。"""
        payload = self._base_payload()
        reason = self.unavailable_reason()
        if reason:
            payload["reason"] = reason
            return payload
        try:
            doc = self._read_doc()
        except ProfilesError as exc:
            payload["reason"] = str(exc)
            return payload
        current_uid = str(doc.get("current") or "")
        profiles: list[dict[str, Any]] = []
        for order, item in enumerate(doc.get("items") or []):
            if not isinstance(item, dict):
                continue
            item_type = str(item.get("type") or "").strip().lower()
            if item_type not in _PROFILE_TYPES:
                continue
            profiles.append(self._build_profile(item, current_uid, order))
        self._enrich_profiles(profiles)
        payload.update(
            available=True,
            current_uid=current_uid,
            profiles=profiles,
            backups=self.list_backups(),
        )
        return payload

    # ------------------------------------------------------------------
    # 快照、预测与提醒
    # ------------------------------------------------------------------

    def _record_snapshots(self, profiles: list[dict[str, Any]], now_ms: int) -> None:
        if self.storage is None:
            return
        mono = self._monotonic()
        rows: list[tuple[str, int, int, int]] = []
        for profile in profiles:
            uid = str(profile.get("uid") or "")
            total = int(profile.get("total") or 0)
            if not uid or total <= 0:
                continue
            sig = (int(profile.get("used") or 0), total, int(profile.get("expire") or 0))
            last = self._snapshot_last.get(uid)
            if last is not None and last[1] == sig and (mono - last[0]) < self.snapshot_interval:
                continue
            rows.append((uid, sig[0], sig[1], sig[2]))
        if not rows:
            return
        try:
            self.storage.add_subscription_snapshots(rows, at_ms=now_ms)
        except StorageError:
            logger.debug("写入订阅流量快照失败", exc_info=False)
            return
        for uid, used, total, expire in rows:
            self._snapshot_last[uid] = (mono, (used, total, expire))

    def _enrich_profiles(self, profiles: list[dict[str, Any]]) -> None:
        """记录流量快照、计算消耗预测并触发提醒检查（失败不影响状态返回）。"""
        now_s = self._clock()
        now_ms = int(now_s * 1000)
        try:
            self._record_snapshots(profiles, now_ms)
        except Exception:  # noqa: BLE001
            logger.debug("记录订阅流量快照失败", exc_info=False)
        rows: list[dict[str, Any]] = []
        if self.storage is not None and profiles:
            try:
                rows = self.storage.subscription_snapshots(
                    since_ms=now_ms - FORECAST_HISTORY_DAYS * 86_400_000
                )
            except StorageError:
                rows = []
        history: dict[str, list[tuple[int, int]]] = {}
        for row in rows:
            history.setdefault(str(row.get("uid") or ""), []).append(
                (int(row.get("at_ms") or 0), int(row.get("used") or 0))
            )
        cfg = self._alerts_config()
        low_ratio = float(cfg.get("low_quota_ratio", 0.10))
        expire_days = int(cfg.get("expire_days", 3))
        for profile in profiles:
            uid = str(profile.get("uid") or "")
            remaining = profile.get("remaining")
            profile["forecast"] = usage_forecast(history.get(uid, []), remaining, now_ms=now_ms)
            total = int(profile.get("total") or 0)
            profile["low_quota"] = bool(
                total > 0 and remaining is not None and (float(remaining) / total) < low_ratio
            )
            expire = int(profile.get("expire") or 0)
            profile["expiring_soon"] = bool(expire > 0 and (expire - now_s) <= expire_days * 86400)
        if self.alerts is not None and profiles:
            try:
                self.alerts.evaluate_subscriptions(profiles)
            except Exception:  # noqa: BLE001
                logger.warning("订阅提醒检查失败", exc_info=False)

    # ------------------------------------------------------------------
    # 动作校验与调度
    # ------------------------------------------------------------------

    def _validate_payload(self, action: str, payload: dict[str, Any]) -> dict[str, Any]:
        if action not in ACTIONS:
            raise ProfilesError(
                "不支持的订阅操作，仅支持 add / update / activate / delete / restore", "bad_action"
            )
        if action == "add":
            return {
                "name": validate_profile_name(payload.get("name")),
                "url": validate_subscription_url(payload.get("url")),
                "user_agent": validate_user_agent(payload.get("user_agent")),
            }
        if action == "restore":
            backup = validate_backup_name(payload.get("backup"))
            if payload.get("confirm") is not True:
                raise ProfilesError("恢复备份需要确认（confirm=true）", "confirm_required")
            return {"backup": backup}
        uid = validate_uid(payload.get("uid"))
        if action == "delete" and payload.get("confirm") is not True:
            raise ProfilesError("删除订阅需要确认（confirm=true）", "confirm_required")
        return {"uid": uid}

    def start_action(self, action: str, payload: dict[str, Any] | None = None, *, source: str = "web") -> None:
        """校验参数并发起后台动作；立即返回，结果通过 status() 的 last_action 读取。"""
        data = payload if isinstance(payload, dict) else {}
        action = str(action or "").strip()
        validated = self._validate_payload(action, data)
        self._require_available()
        if not self._action_lock.acquire(blocking=False):
            raise ProfilesError("已有订阅操作正在进行，请稍候", "busy")
        with self._state_lock:
            self._action = {
                "kind": action,
                "uid": validated.get("uid"),
                "name": validated.get("name"),
                "source": source,
                "started_at": _now_ms(),
            }
        thread = threading.Thread(
            target=self._run_action,
            args=(action, validated, source),
            name=f"cvtm-profiles-{action}",
            daemon=True,
        )
        thread.start()

    def execute(self, action: str, payload: dict[str, Any] | None = None, *, source: str = "cli") -> dict[str, Any]:
        """同步执行一个动作并返回结果字典（便于测试与命令行）。"""
        data = payload if isinstance(payload, dict) else {}
        action = str(action or "").strip()
        validated = self._validate_payload(action, data)
        self._require_available()
        if not self._action_lock.acquire(blocking=False):
            raise ProfilesError("已有订阅操作正在进行，请稍候", "busy")
        with self._state_lock:
            self._action = {"kind": action, "uid": validated.get("uid"), "name": validated.get("name"), "source": source, "started_at": _now_ms()}
        return self._run_action(action, validated, source)

    def _run_action(self, action: str, payload: dict[str, Any], source: str) -> dict[str, Any]:
        uid = payload.get("uid")
        name = payload.get("name")
        result: dict[str, Any] = {
            "kind": action,
            "ok": False,
            "code": "error",
            "message": "",
            "uid": uid,
            "name": name,
            "source": source,
            "finished_at": 0,
        }
        retrying = False
        try:
            message, out_uid, out_name = getattr(self, f"_do_{action}")(payload)
            result.update(ok=True, code="ok", message=message, uid=out_uid or uid, name=out_name or name)
        except ProfilesError as exc:
            result.update(ok=False, code=exc.code, message=str(exc))
        except Exception:  # noqa: BLE001
            logger.exception("订阅操作失败：%s", action)
            result.update(ok=False, code="error", message="操作失败，请查看应用日志")
        finally:
            result["finished_at"] = _now_ms()
            if source == "auto" and action == "update":
                retrying = self._handle_auto_result(result)
            # 提醒落库必须在释放动作锁之前完成：空闲（锁已释放）即代表提醒已写入，
            # 避免观察线程在释放与提醒之间看到不一致状态。
            if self.alerts is not None and not retrying:
                try:
                    self.alerts.handle_action_result(result)
                except Exception:  # noqa: BLE001
                    logger.warning("记录订阅操作提醒失败", exc_info=False)
            with self._state_lock:
                self._last_action = result
                self._action = None
            self._action_lock.release()
        if result["ok"]:
            logger.info("订阅操作成功：%s（%s）", action, result.get("name") or result.get("uid") or "")
        else:
            logger.warning("订阅操作失败：%s（%s）：%s", action, result.get("code"), result.get("message"))
        return result

    # ------------------------------------------------------------------
    # 自动更新调度
    # ------------------------------------------------------------------

    def _handle_auto_result(self, result: dict[str, Any]) -> bool:
        """更新自动更新状态并返回是否会重试一次（首次失败后等待 retry_delay 再试）。"""
        uid = str(result.get("uid") or "")
        mono = self._monotonic()
        with self._state_lock:
            st = self._auto_state.setdefault(uid, {})
            if result.get("ok"):
                st["failures"] = 0
                st["retry_at"] = None
                st["backoff_until"] = 0.0
                return False
            st["failures"] = int(st.get("failures") or 0) + 1
            if st["failures"] <= 1:
                st["retry_at"] = mono + self.auto_update_retry_delay
                return True
            st["retry_at"] = None
            st["backoff_until"] = mono + self.auto_update_failure_backoff
            return False

    def auto_update_tick(self) -> dict[str, Any]:
        """一次后台巡检：刷新状态（快照 + 预测 + 提醒），并在 Clash Verge 未运行时推进到期的自动更新。"""
        summary: dict[str, Any] = {"triggered": [], "skipped": None}
        try:
            self.status()
        except Exception:  # noqa: BLE001
            logger.debug("订阅状态刷新失败", exc_info=False)
        if not self.auto_update_enabled:
            summary["skipped"] = "disabled"
            return summary
        if self.unavailable_reason():
            summary["skipped"] = "unavailable"
            return summary
        if self._gui_running():
            # Clash Verge 运行期间由其自身负责自动更新，避免与 GUI 的内存副本互相覆盖
            summary["skipped"] = "gui_running"
            return summary
        try:
            doc = self._read_doc()
        except ProfilesError:
            return summary
        now = self._clock()
        mono = self._monotonic()
        for item in doc.get("items") or []:
            if not isinstance(item, dict):
                continue
            if str(item.get("type") or "").strip().lower() != "remote":
                continue
            option = item.get("option") if isinstance(item.get("option"), dict) else {}
            if not _safe_bool(option.get("allow_auto_update"), True):
                continue
            uid = str(item.get("uid") or "")
            if not uid:
                continue
            interval_min = _safe_int(option.get("update_interval"), DEFAULT_UPDATE_INTERVAL)
            if interval_min <= 0:
                continue
            updated = _updated_seconds(item.get("updated"))
            if updated <= 0:
                continue
            with self._state_lock:
                st = dict(self._auto_state.get(uid) or {})
            if mono < float(st.get("backoff_until") or 0.0):
                continue
            retry_at = st.get("retry_at")
            if retry_at is not None and mono < float(retry_at):
                continue  # 首次失败后的重试等待期内不因到期而提前重试
            retry_mode = retry_at is not None
            due = (now - updated) >= interval_min * 60
            if not due and not retry_mode:
                continue
            if not retry_mode:
                with self._state_lock:
                    self._auto_state.setdefault(uid, {})["failures"] = 0
            try:
                self.start_action("update", {"uid": uid}, source="auto")
            except ProfilesError as exc:
                if exc.code == "busy":
                    break
                logger.warning("自动更新订阅发起失败（%s）：%s", uid, exc)
                continue
            summary["triggered"].append(uid)
        return summary

    def scheduler_running(self) -> bool:
        thread = self._scheduler_thread
        return bool(thread is not None and thread.is_alive())

    def start_scheduler(self, stop_event: threading.Event | None = None) -> bool:
        """启动后台线程：定期记录流量快照、触发提醒与自动更新。"""
        with self._state_lock:
            if self._scheduler_thread is not None and self._scheduler_thread.is_alive():
                return False
            self._scheduler_stop = stop_event or threading.Event()
            thread = threading.Thread(
                target=self._scheduler_loop, name="cvtm-profiles-scheduler", daemon=True
            )
            self._scheduler_thread = thread
        thread.start()
        return True

    def stop_scheduler(self, timeout: float = 2.0) -> None:
        with self._state_lock:
            stop = self._scheduler_stop
        if stop is not None:
            stop.set()
        thread = self._scheduler_thread
        if thread is not None and thread.is_alive():
            thread.join(timeout=max(0.0, float(timeout)))

    def _scheduler_loop(self) -> None:
        stop = self._scheduler_stop
        if stop is None:
            return
        interval = max(5.0, float(self.auto_update_check_interval))
        while not stop.is_set():
            try:
                self.auto_update_tick()
            except Exception:  # noqa: BLE001
                logger.exception("订阅后台任务失败")
            if stop.wait(interval):
                break

    # ------------------------------------------------------------------
    # 写入辅助
    # ------------------------------------------------------------------

    def _backup(self, path: Path) -> Path:
        backup_dir = Path(self.settings.data_dir) / "profile-backups"
        try:
            backup_dir.mkdir(parents=True, exist_ok=True)
            self._backup_seq += 1
            stamp = int(self._clock() * 1000)
            target = backup_dir / f"{path.stem}-{stamp}-{self._backup_seq}{path.suffix}"
            shutil.copy2(path, target)
            backups = sorted(backup_dir.glob(f"{path.stem}-*{path.suffix}"))
            for old in backups[: max(0, len(backups) - self.backup_keep)]:
                try:
                    old.unlink()
                except OSError:
                    pass
            return target
        except OSError as exc:
            raise ProfilesError("无法备份配置，已取消修改", "backup_failed") from exc

    @staticmethod
    def _atomic_write_yaml(path: Path, data: Any) -> None:
        text = yaml.safe_dump(data, allow_unicode=True, sort_keys=False, default_flow_style=False)
        tmp = path.with_name(f".{path.name}.cvtm-{os.getpid()}.tmp")
        try:
            tmp.write_text(text, encoding="utf-8")
            os.replace(tmp, path)
            _PARSE_CACHE.pop(str(path), None)
        except OSError as exc:
            try:
                tmp.unlink()
            except OSError:
                pass
            raise ProfilesError(f"写入配置文件失败：{exc}", "write_failed") from exc

    @staticmethod
    def _atomic_write_text(path: Path, text: str) -> None:
        tmp = path.with_name(f".{path.name}.cvtm-{os.getpid()}.tmp")
        try:
            tmp.write_text(text, encoding="utf-8")
            os.replace(tmp, path)
            _PARSE_CACHE.pop(str(path), None)
        except OSError as exc:
            try:
                tmp.unlink()
            except OSError:
                pass
            raise ProfilesError(f"写入配置文件失败：{exc}", "write_failed") from exc

    # ------------------------------------------------------------------
    # 备份列表与恢复
    # ------------------------------------------------------------------

    def list_backups(self, limit: int = 50) -> list[dict[str, Any]]:
        """列出 profile-backups 目录中的备份（新 → 旧）。"""
        backup_dir = self.backups_dir
        try:
            if not backup_dir.is_dir():
                return []
            entries = list(backup_dir.iterdir())
        except OSError:
            return []
        items: list[dict[str, Any]] = []
        for path in entries:
            match = _BACKUP_FILE_RE.match(path.name)
            if not match:
                continue
            try:
                if not path.is_file():
                    continue
                stat = path.stat()
            except OSError:
                continue
            stem = match.group("stem")
            suffix = match.group("suffix")
            kind = "profiles" if stem == "profiles" else "subscription"
            items.append(
                {
                    "name": path.name,
                    "target": "profiles.yaml" if kind == "profiles" else f"{stem}{suffix}",
                    "kind": kind,
                    "stamp_ms": int(match.group("ms")),
                    "mtime": int(stat.st_mtime * 1000),
                    "size": int(stat.st_size),
                }
            )
        items.sort(key=lambda it: (it["stamp_ms"], it["mtime"], it["name"]), reverse=True)
        return items[: max(1, limit)]

    def _resolve_backup(self, name: str) -> tuple[Path, str]:
        """校验备份文件名并返回 (备份文件路径, 类型 profiles|subscription)。"""
        clean = validate_backup_name(name)
        match = _BACKUP_FILE_RE.match(clean)
        if not match:
            raise ProfilesError("备份文件名不合法", "bad_params")
        backup_dir = self.backups_dir
        try:
            base = backup_dir.resolve()
            candidate = (base / clean).resolve()
            candidate.relative_to(base)
        except (OSError, ValueError) as exc:
            raise ProfilesError("备份文件名不合法", "bad_params") from exc
        if not candidate.is_file():
            raise ProfilesError("未找到该备份文件", "not_found")
        kind = "profiles" if match.group("stem") == "profiles" else "subscription"
        return candidate, kind

    def _find_item_by_file_stem(
        self, doc: dict[str, Any], stem: str
    ) -> tuple[dict[str, Any], str] | None:
        for item in doc.get("items") or []:
            if not isinstance(item, dict):
                continue
            file_name = item.get("file")
            if not isinstance(file_name, str) or not file_name.strip():
                continue
            if Path(file_name).stem == stem:
                return item, str(item.get("uid") or stem)
        return None

    def _recover_deleted_item(self, doc: dict[str, Any], stem: str) -> dict[str, Any] | None:
        """在 profiles.yaml 备份（新 → 旧）中查找文件名匹配的被删订阅条目。"""
        backup_dir = self.backups_dir
        for backup in self.list_backups():
            if backup.get("kind") != "profiles":
                continue
            try:
                text = (backup_dir / backup["name"]).read_text(encoding="utf-8")
                data = yaml.safe_load(text)
            except (OSError, yaml.YAMLError):
                continue
            if not isinstance(data, dict):
                continue
            for item in data.get("items") or []:
                if not isinstance(item, dict):
                    continue
                file_name = item.get("file")
                if not isinstance(file_name, str) or not file_name.strip():
                    continue
                if Path(file_name).stem != stem:
                    continue
                if str(item.get("type") or "").strip().lower() not in _PROFILE_TYPES:
                    continue
                return item
        return None

    def _missing_profile_files(self, doc: dict[str, Any]) -> list[str]:
        """返回 profiles 文档中引用了但文件已不存在的订阅文件名。"""
        missing: list[str] = []
        for item in doc.get("items") or []:
            if not isinstance(item, dict):
                continue
            file_name = item.get("file")
            if not isinstance(file_name, str) or not file_name.strip():
                continue
            path = self._safe_profile_path(file_name)
            if path is not None and not path.is_file():
                missing.append(file_name)
        return missing

    def _apply_change(self, mutate: Callable[[], tuple[str, str | None, str | None]]) -> tuple[str, str | None, str | None]:
        """退出 Clash Verge（若运行）→ 执行 mutate → 重新启动 Clash Verge 让修改生效。"""
        was_running = self._gui_running()
        if was_running:
            try:
                self.controller.quit_gui(timeout=8.0)
            except Exception as exc:  # noqa: BLE001
                raise ProfilesError(f"退出 Clash Verge 失败，已取消修改：{exc}", "quit_failed") from exc
            if self._gui_running():
                raise ProfilesError("无法退出 Clash Verge，已取消修改（未改动任何配置）", "quit_failed")
        message, uid, name = mutate()
        if not was_running:
            return message + "（Clash Verge 未运行，修改将在下次启动时生效）", uid, name
        if not self.controller.start_app():
            raise ProfilesError(
                f"修改已写入，但无法启动 Clash Verge，请手动启动：{message}", "restart_failed"
            )
        deadline = self._monotonic() + self.restart_timeout_seconds
        while self._monotonic() < deadline:
            if self._gui_running():
                return message + "；已重启 Clash Verge 使修改生效。", uid, name
            self._sleep(self.restart_poll_seconds)
        raise ProfilesError(
            f"修改已写入，但 Clash Verge 未能在 {int(self.restart_timeout_seconds)} 秒内重新启动，请手动检查。",
            "restart_failed",
        )

    def _find_item(self, doc: dict[str, Any], uid: str) -> tuple[dict[str, Any], int] | None:
        for index, item in enumerate(doc.get("items") or []):
            if not isinstance(item, dict):
                continue
            if str(item.get("uid") or "") != uid:
                continue
            if str(item.get("type") or "").strip().lower() not in _PROFILE_TYPES:
                continue
            return item, index
        return None

    def _new_uid(self, doc: dict[str, Any]) -> str:
        existing = {str(item.get("uid")) for item in doc.get("items") or [] if isinstance(item, dict)}
        profiles_dir = self.profiles_dir
        for _ in range(50):
            uid = "".join(secrets.choice(_UID_ALPHABET) for _ in range(_UID_LENGTH))
            if uid in existing:
                continue
            if profiles_dir is not None and (profiles_dir / f"{uid}.yaml").exists():
                continue
            return uid
        raise ProfilesError("无法生成唯一的订阅标识，请重试", "uid_failed")

    # ------------------------------------------------------------------
    # 订阅内容获取与解析
    # ------------------------------------------------------------------

    @staticmethod
    def _default_fetch(url: str, user_agent: str) -> tuple[str, dict[str, str]]:
        request = urllib.request.Request(
            url,
            headers={"User-Agent": user_agent or DEFAULT_USER_AGENT, "Accept": "*/*"},
            method="GET",
        )
        try:
            with urllib.request.urlopen(request, timeout=FETCH_TIMEOUT_SECONDS) as response:
                raw = response.read(MAX_SUBSCRIPTION_BYTES + 1)
                headers = {str(k).lower(): str(v) for k, v in response.headers.items()}
        except urllib.error.HTTPError as exc:
            raise ProfilesError(f"下载订阅失败：服务器返回 HTTP {exc.code}", "fetch_failed") from exc
        except (urllib.error.URLError, TimeoutError, OSError) as exc:
            reason = getattr(exc, "reason", None) or exc
            if isinstance(reason, TimeoutError):
                raise ProfilesError("下载订阅失败：连接超时", "fetch_failed") from exc
            raise ProfilesError(f"下载订阅失败：{reason}", "fetch_failed") from exc
        if len(raw) > MAX_SUBSCRIPTION_BYTES:
            raise ProfilesError("订阅内容超过 8 MB 上限，已拒绝", "too_large")
        try:
            text = raw.decode("utf-8-sig")
        except UnicodeDecodeError:
            text = raw.decode("utf-8", errors="replace")
        return text, headers

    @staticmethod
    def _parse_subscription(text: str) -> dict[str, Any]:
        try:
            data = yaml.safe_load(text)
        except yaml.YAMLError as exc:
            raise ProfilesError("订阅返回的内容不是合法的 YAML 配置", "bad_content") from exc
        if not isinstance(data, dict):
            raise ProfilesError("订阅返回的内容不是 Clash 配置（顶层不是映射）", "bad_content")
        proxies = data.get("proxies")
        providers = data.get("proxy-providers")
        has_proxies = isinstance(proxies, list) and any(isinstance(p, dict) for p in proxies)
        has_providers = isinstance(providers, dict) and bool(providers)
        if not (has_proxies or has_providers):
            raise ProfilesError("订阅内容中未找到 proxies 或 proxy-providers，可能不是 Clash 订阅", "bad_content")
        return data

    # ------------------------------------------------------------------
    # 四个动作
    # ------------------------------------------------------------------

    def _do_add(self, payload: dict[str, Any]) -> tuple[str, str | None, str | None]:
        url = payload["url"]
        name = payload["name"]
        ua = payload.get("user_agent") or ""
        text, headers = self._fetch(url, ua or DEFAULT_USER_AGENT)
        data = self._parse_subscription(text)
        info = parse_subscription_userinfo(headers.get("subscription-userinfo"))
        now = int(self._clock())

        def mutate() -> tuple[str, str | None, str | None]:
            doc = self._read_doc()
            profiles_path = self.profiles_path
            assert profiles_path is not None
            self._backup(profiles_path)
            uid = self._new_uid(doc)
            profiles_dir = self.profiles_dir
            assert profiles_dir is not None
            try:
                profiles_dir.mkdir(parents=True, exist_ok=True)
            except OSError as exc:
                raise ProfilesError(f"无法创建 profiles 目录：{exc}", "write_failed") from exc
            file_path = profiles_dir / f"{uid}.yaml"
            self._atomic_write_yaml(file_path, data)
            item: dict[str, Any] = {
                "uid": uid,
                "type": "remote",
                "name": name,
                "file": f"{uid}.yaml",
                "url": url,
                "updated": now,
                "extra": {
                    "upload": info.get("upload", 0),
                    "download": info.get("download", 0),
                    "total": info.get("total", 0),
                    "expire": info.get("expire", 0),
                },
                "option": {
                    "update_interval": DEFAULT_UPDATE_INTERVAL,
                    "allow_auto_update": True,
                },
            }
            if ua:
                item["option"]["user_agent"] = ua
            doc["items"].append(item)
            try:
                self._atomic_write_yaml(profiles_path, doc)
            except Exception:
                try:
                    file_path.unlink()
                except OSError:
                    pass
                raise
            return f"已新增订阅「{name}」", uid, name

        message, out_uid, out_name = self._apply_change(mutate)
        return message + "（新订阅默认不切换，点击「设为当前」后生效）", out_uid, out_name

    def _do_update(self, payload: dict[str, Any]) -> tuple[str, str | None, str | None]:
        uid = payload["uid"]
        doc0 = self._read_doc()
        found = self._find_item(doc0, uid)
        if found is None:
            raise ProfilesError("未找到该订阅", "not_found")
        item0, _ = found
        if str(item0.get("type") or "").strip().lower() != "remote":
            raise ProfilesError("本地配置不支持在线更新", "unsupported")
        url = item0.get("url")
        if not isinstance(url, str) or not url.strip():
            raise ProfilesError("该订阅没有可用的订阅地址", "no_url")
        option0 = item0.get("option") if isinstance(item0.get("option"), dict) else {}
        ua = str(option0.get("user_agent") or "").strip() or DEFAULT_USER_AGENT
        name0 = _display_name(item0.get("name"), str(item0.get("file") or uid))
        text, headers = self._fetch(url, ua)
        data = self._parse_subscription(text)
        info = parse_subscription_userinfo(headers.get("subscription-userinfo"))
        now = int(self._clock())

        def mutate() -> tuple[str, str | None, str | None]:
            doc = self._read_doc()
            found2 = self._find_item(doc, uid)
            if found2 is None:
                raise ProfilesError("未找到该订阅", "not_found")
            item, _ = found2
            profiles_path = self.profiles_path
            assert profiles_path is not None
            file_path = self._safe_profile_path(item.get("file")) or (self.profiles_dir / f"{uid}.yaml")  # type: ignore[operator]
            self._backup(profiles_path)
            if file_path.is_file():
                self._backup(file_path)
            try:
                profiles_dir = self.profiles_dir
                assert profiles_dir is not None
                profiles_dir.mkdir(parents=True, exist_ok=True)
            except OSError as exc:
                raise ProfilesError(f"无法写入订阅文件：{exc}", "write_failed") from exc
            self._atomic_write_yaml(file_path, data)
            item["updated"] = now
            if info:
                extra = item.get("extra") if isinstance(item.get("extra"), dict) else {}
                extra = dict(extra)
                extra.update(info)
                item["extra"] = extra
            self._atomic_write_yaml(profiles_path, doc)
            return f"已更新订阅「{name0}」", uid, name0

        message, out_uid, out_name = self._apply_change(mutate)
        return message, out_uid, out_name

    def _do_activate(self, payload: dict[str, Any]) -> tuple[str, str | None, str | None]:
        uid = payload["uid"]
        doc0 = self._read_doc()
        found = self._find_item(doc0, uid)
        if found is None:
            raise ProfilesError("未找到该订阅", "not_found")
        item0, _ = found
        name0 = _display_name(item0.get("name"), str(item0.get("file") or uid))
        if str(doc0.get("current") or "") == uid:
            return f"「{name0}」已是当前订阅，无需切换", uid, name0

        def mutate() -> tuple[str, str | None, str | None]:
            doc = self._read_doc()
            if self._find_item(doc, uid) is None:
                raise ProfilesError("未找到该订阅", "not_found")
            profiles_path = self.profiles_path
            assert profiles_path is not None
            self._backup(profiles_path)
            doc["current"] = uid
            self._atomic_write_yaml(profiles_path, doc)
            return f"已切换当前订阅为「{name0}」", uid, name0

        message, out_uid, out_name = self._apply_change(mutate)
        return message, out_uid, out_name

    def _do_delete(self, payload: dict[str, Any]) -> tuple[str, str | None, str | None]:
        uid = payload["uid"]
        doc0 = self._read_doc()
        found = self._find_item(doc0, uid)
        if found is None:
            raise ProfilesError("未找到该订阅", "not_found")
        item0, _ = found
        name0 = _display_name(item0.get("name"), str(item0.get("file") or uid))
        if str(doc0.get("current") or "") == uid:
            raise ProfilesError("当前正在使用的订阅不能删除，请先切换到其他订阅", "in_use")

        def mutate() -> tuple[str, str | None, str | None]:
            doc = self._read_doc()
            found2 = self._find_item(doc, uid)
            if found2 is None:
                raise ProfilesError("未找到该订阅", "not_found")
            item, index = found2
            if str(doc.get("current") or "") == uid:
                raise ProfilesError("当前正在使用的订阅不能删除，请先切换到其他订阅", "in_use")
            profiles_path = self.profiles_path
            assert profiles_path is not None
            self._backup(profiles_path)
            file_path = self._safe_profile_path(item.get("file"))
            items = doc.get("items") or []
            del items[index]
            self._atomic_write_yaml(profiles_path, doc)
            if file_path is not None and file_path.is_file():
                try:
                    file_path.unlink()
                except OSError as exc:
                    logger.warning("删除订阅文件失败（profiles.yaml 已更新）：%s", exc)
            return f"已删除订阅「{name0}」", uid, name0

        message, out_uid, out_name = self._apply_change(mutate)
        return message, out_uid, out_name

    def _do_restore(self, payload: dict[str, Any]) -> tuple[str, str | None, str | None]:
        backup_path, kind = self._resolve_backup(payload["backup"])
        try:
            text = backup_path.read_text(encoding="utf-8")
        except OSError as exc:
            raise ProfilesError(f"读取备份文件失败：{exc}", "restore_failed") from exc
        try:
            data = yaml.safe_load(text)
        except yaml.YAMLError as exc:
            raise ProfilesError("备份文件已损坏，无法解析", "bad_backup") from exc
        if kind == "profiles":
            if not isinstance(data, dict) or (
                "items" in data and not isinstance(data.get("items"), list)
            ):
                raise ProfilesError("备份文件不是有效的 profiles.yaml", "bad_backup")
        elif not isinstance(data, dict) or not (
            isinstance(data.get("proxies"), list) or isinstance(data.get("proxy-providers"), dict)
        ):
            raise ProfilesError("备份文件不是有效的订阅配置", "bad_backup")
        stamp = backup_path.name

        if kind == "subscription":
            # 条目已被删除时，先确认能否从 profiles.yaml 备份中找回，避免无谓地退出 Clash Verge。
            match0 = _BACKUP_FILE_RE.match(backup_path.name)
            stem0 = match0.group("stem") if match0 else backup_path.stem
            doc0 = self._read_doc()
            if (
                self._find_item_by_file_stem(doc0, stem0) is None
                and self._recover_deleted_item(doc0, stem0) is None
            ):
                raise ProfilesError(
                    "备份对应的订阅已不存在，且未在任何 profiles.yaml 备份中找到该订阅条目，无法恢复其文件；"
                    "可改用 profiles.yaml 备份整体恢复",
                    "not_found",
                )

        def mutate() -> tuple[str, str | None, str | None]:
            doc = self._read_doc()
            profiles_path = self.profiles_path
            assert profiles_path is not None
            if kind == "profiles":
                self._backup(profiles_path)
                self._atomic_write_text(profiles_path, text)
                message = "已从备份恢复 profiles.yaml"
                missing = self._missing_profile_files(data)
                if missing:
                    shown = "、".join(missing[:3]) + ("等" if len(missing) > 3 else "")
                    message += f"（注意：{len(missing)} 个订阅文件缺失：{shown}，可用对应的订阅文件备份恢复）"
                return message, None, "profiles.yaml（" + stamp + "）"
            match = _BACKUP_FILE_RE.match(backup_path.name)
            stem = match.group("stem") if match else backup_path.stem
            found = self._find_item_by_file_stem(doc, stem)
            recovered = ""
            if found is None:
                item = self._recover_deleted_item(doc, stem)
                if item is None:
                    raise ProfilesError(
                        "备份对应的订阅已不存在，且未在任何 profiles.yaml 备份中找到该订阅条目，无法恢复其文件",
                        "not_found",
                    )
                uid = str(item.get("uid") or "")
                if self._find_item(doc, uid) is not None:
                    item = dict(item)
                    item["uid"] = self._new_uid(doc)
                doc.setdefault("items", []).append(item)
                found = (item, str(item.get("uid")))
                recovered = "，并已从 profiles.yaml 备份找回被删除的订阅条目"
            item, uid = found
            name0 = _display_name(item.get("name"), str(item.get("file") or uid))
            file_path = self._safe_profile_path(item.get("file")) or (
                self.profiles_dir / f"{stem}.yaml"  # type: ignore[operator]
            )
            self._backup(profiles_path)
            if file_path.is_file():
                self._backup(file_path)
            self._atomic_write_text(file_path, text)
            if recovered:
                self._atomic_write_yaml(profiles_path, doc)
            return f"已从备份恢复订阅文件「{name0}」{recovered}", uid, name0

        message, out_uid, out_name = self._apply_change(mutate)
        return message, out_uid, out_name

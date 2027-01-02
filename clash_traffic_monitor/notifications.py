"""提醒与通知：订阅余量 / 到期、代理守护状态变化与操作结果。

设计要点：
- 规则判定与通知发送解耦：``AlertCenter`` 负责判定与去重冷却，记录写入 SQLite ``notifications`` 表，
  系统通知由可注入的 ``notifier(title, message)`` 发送（默认 macOS ``osascript``）。
- 去重键 + 冷却时间避免每 5 秒刷新都重复提醒；冷却状态在内存缓存并回退查询数据库（重启后仍生效）。
- 提醒只包含订阅名称、流量数值、时间与中文说明，不包含订阅地址、令牌或节点凭据。
"""
from __future__ import annotations

import logging
import math
import subprocess
import sys
import threading
import time
from typing import Any, Callable

from .config import ALERTS_DEFAULTS
from .storage import Storage, StorageError

logger = logging.getLogger(__name__)

GUARD_LEVEL_TEXT = {"offline": "已开启但无法联网", "off": "未开启", "unknown": "状态未知"}
ACTION_LABELS = {
    "add": "新增订阅",
    "update": "更新订阅",
    "activate": "设为当前",
    "delete": "删除订阅",
    "restore": "恢复备份",
}
GUARD_ACTION_LABELS = {"ensure": "开启代理", "fix": "修复节点", "stop": "关闭代理"}
# 这些结果码属于参数 / 状态类校验失败，不需要发提醒
SKIP_RESULT_CODES = ("busy", "confirm_required", "bad_params", "bad_action", "tun_active")

LOW_QUOTA_COOLDOWN = 12 * 3600.0
EXPIRE_COOLDOWN = 24 * 3600.0
GUARD_TRANSITION_COOLDOWN = 600.0
GUARD_ACTION_COOLDOWN = 300.0
ACTION_COOLDOWN = 120.0
SUMMARY_WARNING_WINDOW_MS = 24 * 3600 * 1000


def format_bytes(value: Any) -> str:
    """把字节数格式化为易读文本（与看板一致，1024 进制）。"""
    try:
        num = float(value or 0)
    except (TypeError, ValueError):
        num = 0.0
    if num < 0:
        num = 0.0
    if num < 1024:
        return f"{int(round(num))} B"
    for unit in ("KB", "MB", "GB", "TB", "PB"):
        num /= 1024.0
        if num < 1024 or unit == "PB":
            if num >= 100:
                return f"{num:.0f} {unit}"
            return f"{num:.1f} {unit}"
    return f"{num:.1f} PB"


def _applescript_quote(text: str) -> str:
    cleaned = str(text).replace("\r", " ").replace("\n", " ").replace("\t", " ")
    cleaned = cleaned.replace("\\", "\\\\").replace('"', '\\"')
    if len(cleaned) > 300:
        cleaned = cleaned[:297] + "…"
    return f'"{cleaned}"'


def _default_notifier(title: str, message: str) -> None:
    """macOS 通知中心提醒（通过 osascript）；非 macOS 或命令不可用时静默跳过。"""
    if sys.platform != "darwin":
        return
    script = (
        f"display notification {_applescript_quote(message)} "
        f"with title {_applescript_quote(title)}"
    )
    try:
        subprocess.run(
            ["osascript", "-e", script],
            timeout=5.0,
            capture_output=True,
            check=False,
        )
    except (OSError, subprocess.SubprocessError):
        logger.debug("调用 osascript 发送系统通知失败", exc_info=False)


class AlertCenter:
    """提醒判定、持久化与系统通知（线程安全）。"""

    def __init__(
        self,
        settings: Any,
        storage: Storage,
        *,
        notifier: Callable[[str, str], None] | None = None,
        clock: Callable[[], float] = time.time,
        monotonic: Callable[[], float] = time.monotonic,
    ):
        cfg = dict(ALERTS_DEFAULTS)
        cfg.update(getattr(settings, "alerts", None) or {})
        self.enabled = bool(cfg.get("enabled", True))
        self.low_quota_ratio = float(cfg.get("low_quota_ratio", 0.10))
        self.expire_days = int(cfg.get("expire_days", 3))
        self.notify_guard = bool(cfg.get("notify_guard", True))
        self.notify_actions = bool(cfg.get("notify_actions", True))
        self.system_notifications = bool(cfg.get("system_notifications", True))
        self.storage = storage
        self._notifier = notifier or _default_notifier
        self._clock = clock
        self._monotonic = monotonic
        self._lock = threading.RLock()
        self._sent: dict[str, float] = {}
        self._summary_cache: tuple[float, dict[str, Any]] | None = None
        self.summary_ttl = 5.0

    # ------------------------------------------------------------------
    # 基础读写
    # ------------------------------------------------------------------

    def public_config(self) -> dict[str, Any]:
        return {
            "enabled": self.enabled,
            "low_quota_ratio": self.low_quota_ratio,
            "expire_days": self.expire_days,
            "notify_guard": self.notify_guard,
            "notify_actions": self.notify_actions,
            "system_notifications": self.system_notifications,
        }

    def list_notifications(self, limit: int = 30) -> list[dict[str, Any]]:
        try:
            return self.storage.recent_notifications(limit)
        except StorageError:
            logger.debug("读取提醒记录失败", exc_info=False)
            return []

    def _in_cooldown(self, dedupe_key: str, now: float, cooldown: float) -> bool:
        with self._lock:
            last = self._sent.get(dedupe_key)
        if last is not None:
            return cooldown > 0 and (now - last) < cooldown
        if cooldown <= 0:
            return False
        try:
            last_ms = self.storage.last_notification_at(dedupe_key)
        except StorageError:
            return False
        if last_ms is None:
            return False
        last_s = last_ms / 1000.0
        with self._lock:
            self._sent[dedupe_key] = last_s
        return (now - last_s) < cooldown

    def record(
        self,
        kind: str,
        level: str,
        title: str,
        message: str,
        *,
        dedupe_key: str = "",
        cooldown_seconds: float = 0.0,
        notify_system: bool = True,
    ) -> dict[str, Any] | None:
        """写入一条提醒并发送系统通知；冷却期内重复的提醒返回 None。"""
        if not self.enabled:
            return None
        now = self._clock()
        with self._lock:
            # 冷却检查 + 写库 + 更新内存去重表在同一临界区内，避免并发巡检重复记录同一条提醒
            if dedupe_key and cooldown_seconds > 0 and self._in_cooldown(dedupe_key, now, cooldown_seconds):
                return None
            item: dict[str, Any] | None = None
            try:
                item = self.storage.add_notification(
                    kind, level, title, message, dedupe_key=dedupe_key, at_ms=int(now * 1000)
                )
            except StorageError:
                logger.warning("写入提醒记录失败", exc_info=False)
            if dedupe_key:
                self._sent[dedupe_key] = now
            self._summary_cache = None
        if notify_system and self.system_notifications:
            try:
                self._notifier(str(title), str(message))
            except Exception:  # noqa: BLE001
                logger.warning("发送系统通知失败", exc_info=False)
        if item is None:
            item = {
                "id": None,
                "at_ms": int(now * 1000),
                "kind": str(kind),
                "level": str(level),
                "title": str(title),
                "message": str(message),
            }
        return item

    # ------------------------------------------------------------------
    # 订阅规则：余量与到期
    # ------------------------------------------------------------------

    def evaluate_subscriptions(self, profiles: list[dict[str, Any]]) -> list[dict[str, Any]]:
        """检查所有订阅的余量与到期时间，返回本次新产生的提醒。"""
        if not self.enabled:
            return []
        now = self._clock()
        created: list[dict[str, Any]] = []
        for profile in profiles or []:
            if not isinstance(profile, dict):
                continue
            uid = str(profile.get("uid") or "")
            name = str(profile.get("name") or uid or "订阅")
            if not uid:
                continue
            total = int(profile.get("total") or 0)
            used = int(profile.get("used") or 0)
            remaining = profile.get("remaining")
            if total > 0 and remaining is not None:
                ratio = max(0.0, float(remaining)) / total
                if ratio < self.low_quota_ratio:
                    item = self.record(
                        "subscription",
                        "warn",
                        f"订阅「{name}」流量余量不足",
                        f"剩余 {format_bytes(remaining)} / 总量 {format_bytes(total)}"
                        f"（剩余 {ratio * 100:.1f}%），已用 {format_bytes(used)}",
                        dedupe_key=f"sub_low:{uid}",
                        cooldown_seconds=LOW_QUOTA_COOLDOWN,
                    )
                    if item:
                        created.append(item)
            expire = int(profile.get("expire") or 0)
            if expire > 0:
                days = (expire - now) / 86400.0
                if days <= self.expire_days:
                    if days < 0:
                        when = f"已过期 {-days:.0f} 天"
                    else:
                        when = f"还剩 {max(0, math.ceil(days))} 天"
                    date_text = time.strftime("%Y-%m-%d", time.localtime(expire))
                    item = self.record(
                        "subscription",
                        "warn",
                        f"订阅「{name}」即将到期",
                        f"到期时间 {date_text}（{when}）",
                        dedupe_key=f"sub_expire:{uid}",
                        cooldown_seconds=EXPIRE_COOLDOWN,
                    )
                    if item:
                        created.append(item)
        return created

    # ------------------------------------------------------------------
    # 代理守护规则
    # ------------------------------------------------------------------

    def handle_guard_level(self, prev_level: str | None, snapshot: dict[str, Any]) -> dict[str, Any] | None:
        """状态等级变化时的提醒：正常 → 异常，异常 → 正常。"""
        if not self.enabled or not self.notify_guard or prev_level is None:
            return None
        level = str(snapshot.get("level") or "unknown")
        if prev_level == level or snapshot.get("suppressed"):
            return None
        if prev_level == "ok" and level != "ok":
            label = GUARD_LEVEL_TEXT.get(level, str(snapshot.get("summary") or level))
            node = str(snapshot.get("current_node") or "").strip()
            detail = f"代理状态从正常变为「{label}」"
            if node:
                detail += f"，当前节点 {node}"
            hint = str(snapshot.get("hint") or "").strip()
            if hint:
                detail += f"。{hint}"
            return self.record(
                "guard",
                "warn",
                "代理状态异常",
                detail,
                dedupe_key=f"guard:{level}",
                cooldown_seconds=GUARD_TRANSITION_COOLDOWN,
            )
        if prev_level in ("off", "offline") and level == "ok":
            node = str(snapshot.get("current_node") or "").strip()
            message = f"代理已恢复正常（节点：{node}）" if node else "代理已恢复正常"
            return self.record(
                "guard",
                "info",
                "代理已恢复正常",
                message,
                dedupe_key="guard:ok",
                cooldown_seconds=GUARD_TRANSITION_COOLDOWN,
            )
        return None

    def handle_guard_action(self, kind: str, result: Any, source: str) -> dict[str, Any] | None:
        """代理守护动作结果：失败提醒；非手动来源（如自动）的成功也提醒。"""
        if not self.enabled or not self.notify_actions:
            return None
        label = GUARD_ACTION_LABELS.get(kind, str(kind))
        ok = bool(getattr(result, "ok", False))
        code = str(getattr(result, "code", "") or "")
        message = str(getattr(result, "message", "") or "")
        if not ok:
            if code in SKIP_RESULT_CODES:
                return None
            return self.record(
                "guard_action",
                "warn",
                f"代理操作失败：{label}",
                message or "操作未成功",
                dedupe_key=f"guard_action:{kind}:fail",
                cooldown_seconds=GUARD_ACTION_COOLDOWN,
            )
        if source == "auto":
            return self.record(
                "guard_action",
                "info",
                f"代理操作完成：{label}",
                message or "操作成功",
                dedupe_key=f"guard_action:{kind}:ok",
                cooldown_seconds=60.0,
            )
        return None

    def handle_guard_policy_limit(self, kind: str, limit: int) -> dict[str, Any] | None:
        """自动守护达到每小时上限：发一次 warn 提醒，避免自动化静默放弃。"""
        if not self.enabled or not self.notify_guard:
            return None
        verb = "切换节点" if kind == "fix" else "开启代理"
        return self.record(
            "guard",
            "warn",
            "自动守护已达每小时上限",
            f"过去 1 小时已自动{verb} {int(limit)} 次，自动守护暂时停止，等待窗口重置后继续；"
            "请检查 Clash Verge 与节点状态，必要时手动处理。",
            dedupe_key=f"guard:policy_limit:{kind}",
            cooldown_seconds=3600.0,
        )

    # ------------------------------------------------------------------

    def handle_action_result(self, result: dict[str, Any]) -> dict[str, Any] | None:
        """订阅操作结果：失败提醒；恢复备份与自动更新成功提醒。"""
        if not self.enabled or not self.notify_actions or not isinstance(result, dict):
            return None
        kind = str(result.get("kind") or "")
        ok = bool(result.get("ok"))
        code = str(result.get("code") or "")
        source = str(result.get("source") or "")
        uid = str(result.get("uid") or "")
        name = str(result.get("name") or "").strip()
        message = str(result.get("message") or "").strip()
        label = ACTION_LABELS.get(kind, kind or "订阅操作")
        target = f"「{name}」" if name else ""
        if ok:
            if kind == "restore":
                return self.record(
                    "subscription_action",
                    "info",
                    "已从备份恢复配置",
                    f"{target}{message}".strip() or "备份已恢复",
                    dedupe_key=f"sub_action:{kind}:{uid or name}:ok",
                    cooldown_seconds=ACTION_COOLDOWN,
                )
            if source == "auto":
                title = "订阅自动更新成功" if kind == "update" else f"自动{label}成功"
                return self.record(
                    "subscription_action",
                    "info",
                    title,
                    f"{target}{message}".strip() or "操作成功",
                    dedupe_key=f"sub_action:{kind}:{uid or name}:ok",
                    cooldown_seconds=ACTION_COOLDOWN,
                )
            return None
        if code in SKIP_RESULT_CODES:
            return None
        if source == "auto" and kind == "update":
            title = "订阅自动更新失败"
        else:
            title = f"{label}失败"
        body = f"{target}：{message}" if target and message else (message or target or "操作未成功")
        return self.record(
            "subscription_action",
            "warn",
            title,
            body,
            dedupe_key=f"sub_action:{kind}:{uid or name}:fail",
            cooldown_seconds=ACTION_COOLDOWN,
        )

    # ------------------------------------------------------------------
    # 菜单栏摘要
    # ------------------------------------------------------------------

    def menubar_summary(self) -> dict[str, Any]:
        """最近 24 小时内的警示级提醒数量与最新标题（供菜单栏状态点使用）。"""
        now_mono = self._monotonic()
        cached = self._summary_cache
        if cached is not None and (now_mono - cached[0]) < self.summary_ttl:
            return dict(cached[1])
        now_ms = int(self._clock() * 1000)
        warnings = [
            item
            for item in self.list_notifications(20)
            if item.get("level") in ("warn", "err")
            and int(item.get("at_ms") or 0) >= now_ms - SUMMARY_WARNING_WINDOW_MS
        ]
        summary = {
            "count": len(warnings),
            "title": str(warnings[0].get("title") or "") if warnings else "",
        }
        self._summary_cache = (now_mono, summary)
        return dict(summary)

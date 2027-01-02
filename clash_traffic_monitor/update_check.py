"""应用内更新检查：查询 GitHub 最新 Release 并与当前版本比较。

原则：
- 只做只读查询并给出提示与 Release 链接，不下载、不替换已安装的 .app；
- 结果按 update_check.check_interval_hours（默认 24 小时）缓存到 meta；
- 网络失败 / 限流 / 解析异常一律静默（返回 ok=False + error），不影响主流程；
- update_check.enabled=false 时不发起任何请求。
"""
from __future__ import annotations

import json
import logging
import re
import threading
import time
import urllib.request
from typing import Any, Callable

from .config import UPDATE_CHECK_DEFAULTS, MonitorSettings, __version__
from .storage import Storage, StorageError

logger = logging.getLogger(__name__)

RELEASES_LATEST_URL = (
    "https://api.github.com/repos/WonderPeterLiu/clash-verge-traffic-monitor/releases/latest"
)
RELEASES_PAGE_URL = "https://github.com/WonderPeterLiu/clash-verge-traffic-monitor/releases"
CACHE_META_KEY = "update_check_cache"
FETCH_TIMEOUT = 5.0


def parse_version(value: Any) -> tuple[int, ...]:
    """从 'v1.2.3' 等字符串提取数字版本元组；无法解析返回空元组。"""
    text = str(value or "").strip().lstrip("vV")
    match = re.match(r"(\d+(?:\.\d+)*)", text)
    if not match:
        return ()
    return tuple(int(part) for part in match.group(1).split("."))


def is_newer(latest: Any, current: Any) -> bool:
    """latest 是否比 current 新（按数字段比较，缺位补 0）。"""
    left = parse_version(latest)
    right = parse_version(current)
    if not left or not right:
        return False
    width = max(len(left), len(right))
    left = left + (0,) * (width - len(left))
    right = right + (0,) * (width - len(right))
    return left > right


def fetch_latest_release(timeout: float = FETCH_TIMEOUT) -> dict[str, Any]:
    """请求 GitHub Releases API 获取最新正式版本元数据。"""
    request = urllib.request.Request(
        RELEASES_LATEST_URL,
        headers={
            "Accept": "application/vnd.github+json",
            "User-Agent": f"ClashTrafficMonitor/{__version__}",
        },
    )
    with urllib.request.urlopen(request, timeout=timeout) as response:  # noqa: S310 (固定 https 地址)
        data = json.load(response)
    if not isinstance(data, dict):
        raise ValueError("GitHub Releases 返回格式异常")
    return {
        "tag_name": str(data.get("tag_name") or ""),
        "html_url": str(data.get("html_url") or "") or RELEASES_PAGE_URL,
        "published_at": data.get("published_at"),
        "name": str(data.get("name") or ""),
    }


class UpdateChecker:
    """带缓存的更新检查器（线程安全）。"""

    def __init__(
        self,
        settings: MonitorSettings,
        storage: Storage,
        *,
        fetcher: Callable[[], dict[str, Any]] | None = None,
        clock: Callable[[], float] = time.time,
    ):
        cfg = dict(UPDATE_CHECK_DEFAULTS)
        cfg.update(getattr(settings, "update_check", None) or {})
        self.enabled = bool(cfg.get("enabled", True))
        try:
            hours = int(cfg.get("check_interval_hours", 24))
        except (TypeError, ValueError):
            hours = 24
        self.interval_seconds = max(1, min(168, hours)) * 3600.0
        self.current = __version__
        self.storage = storage
        self._fetcher = fetcher or fetch_latest_release
        self._clock = clock
        self._lock = threading.Lock()
        self._cache: dict[str, Any] | None = None
        self._cache_loaded = False

    def _base(self) -> dict[str, Any]:
        return {
            "enabled": self.enabled,
            "current": self.current,
            "checked_at": None,
            "has_update": False,
            "latest": None,
            "url": "",
            "published_at": None,
            "error": None,
        }

    def _load_cache(self) -> dict[str, Any] | None:
        if not self._cache_loaded:
            self._cache_loaded = True
            try:
                raw = self.storage.get_meta(CACHE_META_KEY)
            except StorageError:
                raw = None
            if isinstance(raw, dict) and isinstance(raw.get("checked_at"), (int, float)):
                self._cache = raw
        return self._cache

    def _store(self, payload: dict[str, Any]) -> None:
        self._cache = payload
        self._cache_loaded = True
        try:
            self.storage.set_meta(CACHE_META_KEY, payload)
        except StorageError:
            logger.debug("写入更新检查缓存失败", exc_info=False)

    def cached(self) -> dict[str, Any]:
        with self._lock:
            cached = self._load_cache()
            return {**self._base(), **(cached or {})}

    def check(self, *, force: bool = False) -> dict[str, Any]:
        if not self.enabled:
            return {**self._base(), "disabled": True}
        with self._lock:
            cached = self._load_cache()
            now = float(self._clock())
            if not force and cached:
                age = now - float(cached.get("checked_at") or 0)
                if 0.0 <= age < self.interval_seconds:
                    return {**self._base(), **cached, "enabled": True}
            try:
                data = self._fetcher()
                tag = str(data.get("tag_name") or "").strip()
                latest = tag.lstrip("vV")
                if not latest or not parse_version(latest):
                    raise ValueError("返回中缺少可解析的版本号")
                result: dict[str, Any] = {
                    "checked_at": now,
                    "ok": True,
                    "latest": latest,
                    "tag": tag,
                    "has_update": is_newer(latest, self.current),
                    "url": str(data.get("html_url") or "") or RELEASES_PAGE_URL,
                    "published_at": data.get("published_at"),
                    "error": None,
                }
            except Exception as exc:  # noqa: BLE001
                result = {
                    "checked_at": now,
                    "ok": False,
                    "latest": None,
                    "tag": None,
                    "has_update": False,
                    "url": "",
                    "published_at": None,
                    "error": (str(exc) or exc.__class__.__name__)[:200],
                }
            self._store(result)
            return {**self._base(), **result, "enabled": True}

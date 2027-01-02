"""采集循环：轮询 Clash 连接快照 → 规范化 → 增量写入 SQLite。"""
from __future__ import annotations

import logging
import re
import sqlite3
import threading
import time
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path

from .clash_api import ClashAPIError, ClashClient, ClashControllerError, discover_controller
from .config import ClashEndpoint, ConfigError, MonitorSettings, __version__
from .config_gen import read_kernel_info
from .models import ObservedConnection
from .normalize import normalize_app, normalize_site
from .storage import Storage, StorageError
from .subscriptions import UNKNOWN_NODE, SubscriptionIndex, load_subscription_index

logger = logging.getLogger(__name__)

PROCESS_MODE_TARGET = "always"
PROCESS_MODE_RECHECK_SECONDS = 15.0
INDEX_REFRESH_SECONDS = 60.0
RETENTION_INTERVAL_MS = 6 * 3600 * 1000
REDISCOVER_AFTER_FAILURES = 2
MAX_ERROR_LENGTH = 280

_FRACTION_RE = re.compile(r"^(.*\.\d{6})\d+(.*)$")


def now_ms() -> int:
    return int(time.time() * 1000)


def parse_iso_ms(value: object) -> int | None:
    """解析 ISO-8601 时间（含时区偏移），返回 epoch 毫秒。"""
    if not isinstance(value, str) or not value.strip():
        return None
    text = value.strip()
    if text.endswith(("Z", "z")):
        text = text[:-1] + "+00:00"
    text = _FRACTION_RE.sub(r"\1\2", text)
    try:
        parsed = datetime.fromisoformat(text)
    except ValueError:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=datetime.now().astimezone().tzinfo)
    try:
        return int(parsed.timestamp() * 1000)
    except (OverflowError, OSError, ValueError):
        return None


def _to_nonneg_int(value: object) -> int:
    if isinstance(value, bool) or value is None:
        return 0
    try:
        number = int(value)
    except (TypeError, ValueError):
        return 0
    return number if number > 0 else 0


def _clean_token(value: object, max_len: int = 40) -> str:
    if not isinstance(value, str):
        return ""
    text = re.sub(r"[^A-Za-z0-9_.\- ]+", "", value.strip())
    return text[:max_len].strip()


def parse_connection(
    raw: object, now_ms_value: int, index: SubscriptionIndex
) -> ObservedConnection | None:
    """把一个 /connections 元素转换为最小化记录；无流量或格式不合法时返回 None。"""
    if not isinstance(raw, dict):
        return None
    connection_id = raw.get("id")
    if not isinstance(connection_id, str) or not connection_id.strip() or len(connection_id) > 128:
        return None
    metadata = raw.get("metadata")
    if not isinstance(metadata, dict):
        return None
    upload = _to_nonneg_int(raw.get("upload"))
    download = _to_nonneg_int(raw.get("download"))
    if upload + download <= 0:
        return None

    started_at = parse_iso_ms(raw.get("start"))
    if started_at is None or started_at > now_ms_value + 300_000:
        started_at = now_ms_value

    raw_chains = raw.get("chains")
    chains: list[str] = []
    if isinstance(raw_chains, list):
        for element in raw_chains:
            if isinstance(element, str) and element.strip():
                chains.append(element.strip())
                if len(chains) >= 12:
                    break
    node = chains[0] if chains else UNKNOWN_NODE
    proxy_node, proxy_group, subscription = index.resolve(node, chains)

    return ObservedConnection(
        id=connection_id.strip(),
        started_at=started_at,
        last_seen_at=now_ms_value,
        app=normalize_app(metadata.get("processPath"), metadata.get("process")),
        site=normalize_site(
            metadata.get("host"), metadata.get("destinationIP"), metadata.get("sniffHost")
        ),
        proxy_node=proxy_node,
        proxy_group=proxy_group,
        subscription=subscription,
        network=_clean_token(metadata.get("network"), 16).lower(),
        connection_type=_clean_token(metadata.get("type"), 24),
        rule=_clean_token(raw.get("rule"), 40),
        upload_bytes=upload,
        download_bytes=download,
        chains=tuple(chains),
    )


@dataclass(frozen=True)
class PollResult:
    ok: bool
    observed: int = 0
    inserted: int = 0
    closed: int = 0
    skipped: int = 0
    error: str | None = None
    duration_ms: int = 0


class Collector:
    """单个 Clash 控制接口的采集器，内部维护连接状态与失败恢复。"""

    def __init__(self, settings: MonitorSettings, storage: Storage):
        self.settings = settings
        self.storage = storage
        self.clash_dir: Path | None = settings.clash_dir
        self.explicit_controller = settings.explicit_controller
        self.explicit_secret = settings.explicit_secret
        self.managed_kernel_dir: Path | None = (
            settings.data_dir / "kernel" if (settings.proxy or {}).get("mode") == "managed" else None
        )

        self.client: ClashClient | None = None
        self.endpoint: ClashEndpoint | None = None
        self.version: str | None = None
        self.index = SubscriptionIndex()
        self.started_at = now_ms()
        self.process_mode: str | None = None
        self.process_state = "unknown"  # enabled | patched | off | failed | unknown
        self._index_loaded_at = 0.0
        self._last_process_check = 0.0
        self._last_retention = 0
        self._consecutive_failures = 0
        self._rediscover_event = threading.Event()
        self._state_lock = threading.Lock()
        self._state: dict[str, object] = {
            "connected": False,
            "upload_bps": 0,
            "download_bps": 0,
            "last_success_at": None,
        }
        self._rate_sample: tuple[int, int, int] | None = None  # (at_ms, upload_total, download_total)

    # ------------------------------------------------------------------
    # 实时状态（供菜单栏壳等进程内调用方读取）
    # ------------------------------------------------------------------

    def snapshot_state(self) -> dict[str, object]:
        """线程安全地返回当前采集状态与实时速率（字节/秒）。"""
        with self._state_lock:
            return dict(self._state)

    def request_rediscover(self) -> None:
        """请求下一轮循环重新探测控制接口（用于系统休眠唤醒后恢复连接）。"""
        self._rediscover_event.set()

    def _reset_rates(self, connected: bool = False) -> None:
        self._rate_sample = None
        with self._state_lock:
            self._state.update({"connected": connected, "upload_bps": 0, "download_bps": 0})

    def _update_rates_success(self, at_ms: int) -> tuple[int, int]:
        """按两次成功轮询之间全库累计字节的增量计算速率（字节/秒）。"""
        try:
            upload_total, download_total = self.storage.traffic_totals()
        except (StorageError, sqlite3.Error) as exc:
            logger.debug("读取累计流量失败，跳过本轮速率计算：%s", exc)
            rate_up = rate_down = 0
            self._rate_sample = None
        else:
            rate_up = rate_down = 0
            previous = self._rate_sample
            if previous is not None:
                prev_at, prev_up, prev_down = previous
                elapsed = (at_ms - prev_at) / 1000.0
                if elapsed > 0:
                    rate_up = int(max(0, upload_total - prev_up) / elapsed)
                    rate_down = int(max(0, download_total - prev_down) / elapsed)
            self._rate_sample = (at_ms, upload_total, download_total)
        with self._state_lock:
            self._state.update(
                {
                    "connected": True,
                    "upload_bps": rate_up,
                    "download_bps": rate_down,
                    "last_success_at": at_ms,
                }
            )
        return rate_up, rate_down

    # ------------------------------------------------------------------
    # 连接与准备
    # ------------------------------------------------------------------

    def connect_and_prepare(self) -> None:
        if self.managed_kernel_dir is not None:
            self._connect_managed_kernel()
            return
        if self.clash_dir is None:
            raise ClashControllerError(
                "未找到 Clash Verge 配置目录。请确认已安装并运行 Clash Verge，"
                "或使用 --clash-dir / CVTM_CLASH_DIR 指定。"
            )
        discovered = discover_controller(
            self.clash_dir, self.explicit_controller, self.explicit_secret, timeout=3.0
        )
        self.client = discovered.client
        self.endpoint = discovered.endpoint
        self.version = discovered.version
        self._load_index(force=True)
        self._apply_process_matching(initial=True)

    def _connect_managed_kernel(self) -> None:
        """managed 模式下从 kernel-info.json 读取托管内核的控制端点与 secret。

        内核重启后控制器端口/secret 可能变化，因此每次重连都重新读文件。
        """
        assert self.managed_kernel_dir is not None
        info = read_kernel_info(self.managed_kernel_dir)
        if not info:
            raise ClashControllerError("托管内核控制信息尚未就绪（kernel-info.json 缺失）")
        port = info.get("controller_port")
        if not isinstance(port, int) or isinstance(port, bool) or not 1 <= port <= 65535:
            raise ClashControllerError("托管内核控制信息无效（controller_port 缺失）")
        endpoint = ClashEndpoint(
            kind="http",
            address=f"http://127.0.0.1:{port}",
            secret=str(info.get("secret") or ""),
        )
        client = ClashClient(endpoint, timeout=3.0)
        try:
            version = client.get_version()
        except ClashAPIError as exc:
            raise ClashControllerError(f"无法连接托管内核控制接口：{exc}") from exc
        self.client = client
        self.endpoint = endpoint
        self.version = version
        self._load_index(force=True)
        self._apply_process_matching(initial=True)

    def _load_index(self, force: bool = False) -> None:
        if self.clash_dir is None:
            return
        now = time.monotonic()
        if not force and self._index_loaded_at and now - self._index_loaded_at < INDEX_REFRESH_SECONDS:
            return
        try:
            self.index = load_subscription_index(self.clash_dir)
        except ConfigError as exc:
            logger.warning("读取订阅映射失败，保留上一份映射：%s", exc)
        self._index_loaded_at = now

    def _apply_process_matching(self, initial: bool = False) -> None:
        """确保 Mihomo 使用 find-process-mode=always，才能识别发起连接的本地应用。"""
        self._last_process_check = time.monotonic()
        if not self.settings.process_matching:
            self.process_state = "off"
            self.process_mode = None
            return
        if self.client is None:
            return
        previous_state = self.process_state
        try:
            configs = self.client.get_configs()
            mode = str(configs.get("find-process-mode") or "unknown").lower()
            if mode == PROCESS_MODE_TARGET:
                self.process_mode = mode
                self.process_state = "enabled"
                return
            self.client.patch_configs({"find-process-mode": PROCESS_MODE_TARGET})
            try:
                recheck = self.client.get_configs().get("find-process-mode")
                mode = str(recheck or PROCESS_MODE_TARGET).lower()
            except ClashAPIError:
                mode = PROCESS_MODE_TARGET
            self.process_mode = mode
            if mode == PROCESS_MODE_TARGET:
                self.process_state = "patched"
                if initial or previous_state != "patched":
                    logger.info(
                        "已将 Clash 运行时的 find-process-mode 设为 always，用于识别本地应用（重启 Clash 后会自动重设）"
                    )
            else:
                self.process_state = "failed"
                logger.warning("无法开启应用识别：find-process-mode 仍为 %s", mode)
        except ClashAPIError as exc:
            self.process_state = "failed"
            logger.warning("无法检查/开启应用识别（find-process-mode=always）：%s", exc)

    def _base_meta(self, at_ms: int) -> dict[str, object]:
        return {
            "collector_started_at": self.started_at,
            "collector_stopped_at": None,
            "collector_pid": _safe_pid(),
            "monitor_version": __version__,
            "poll_interval": self.settings.poll_interval,
            "retention_days": self.settings.retention_days,
            "process_matching_enabled": self.settings.process_matching,
            "process_mode": self.process_mode,
            "process_matching_state": self.process_state,
            "controller_kind": self.endpoint.kind if self.endpoint else None,
            "clash_version": self.version,
            "subscriptions_loaded": len(self.index.profiles),
            "nodes_mapped": self.index.node_count,
        }

    # ------------------------------------------------------------------
    # 单次采集
    # ------------------------------------------------------------------

    def poll_once(self, at_ms: int | None = None) -> PollResult:
        started = time.monotonic()
        at = now_ms() if at_ms is None else int(at_ms)
        if self.client is None:
            return PollResult(ok=False, error="尚未连接 Clash 控制接口")

        try:
            payload = self.client.get_connections()
        except ClashAPIError as exc:
            duration_ms = int((time.monotonic() - started) * 1000)
            return self._write_failure_meta(at, duration_ms, str(exc))

        self._load_index()
        connections = payload.get("connections") or []
        parsed: list[ObservedConnection] = []
        skipped = 0
        for raw in connections:
            try:
                item = parse_connection(raw, at, self.index)
            except Exception:  # 单条异常数据不应中断整轮采集
                skipped += 1
                continue
            if item is not None:
                parsed.append(item)

        try:
            sync = self.storage.sync_snapshot(parsed, at)
        except (StorageError, sqlite3.Error) as exc:
            duration_ms = int((time.monotonic() - started) * 1000)
            return self._write_failure_meta(at, duration_ms, str(exc))

        rate_up, rate_down = self._update_rates_success(at)
        self._maybe_prune(at)

        # 定期检查 Clash 是否因切换配置/重启把 find-process-mode 重置回 strict。
        if self.settings.process_matching and (
            time.monotonic() - self._last_process_check >= PROCESS_MODE_RECHECK_SECONDS
        ):
            self._apply_process_matching(initial=False)

        duration_ms = int((time.monotonic() - started) * 1000)
        self._consecutive_failures = 0
        meta = self._base_meta(at)
        meta.update(
            {
                "last_poll_at": at,
                "last_poll_ok": True,
                "last_success_at": at,
                "last_error": None,
                "last_error_at": None,
                "consecutive_failures": 0,
                "last_poll_ms": duration_ms,
                "last_observed": len(parsed),
                "last_skipped": skipped,
                "last_inserted": sync.inserted,
                "last_closed": sync.closed,
                "upload_rate_bps": rate_up,
                "download_rate_bps": rate_down,
                "rates_at": at,
            }
        )
        try:
            self.storage.set_meta_many(meta, at)
        except StorageError as exc:
            logger.warning("运行状态写入失败：%s", exc)
        return PollResult(
            ok=True,
            observed=len(parsed),
            inserted=sync.inserted,
            closed=sync.closed,
            skipped=skipped,
            duration_ms=duration_ms,
        )

    def _write_failure_meta(self, at: int, duration_ms: int, error: str) -> PollResult:
        error = error[:MAX_ERROR_LENGTH]
        self._consecutive_failures += 1
        self._reset_rates(connected=False)
        meta = self._base_meta(at)
        meta.update(
            {
                "last_poll_at": at,
                "last_poll_ok": False,
                "last_error": error,
                "last_error_at": at,
                "consecutive_failures": self._consecutive_failures,
                "last_poll_ms": duration_ms,
                "upload_rate_bps": 0,
                "download_rate_bps": 0,
                "rates_at": at,
            }
        )
        try:
            self.storage.set_meta_many(meta, at)
        except StorageError as exc:
            logger.warning("运行状态写入失败：%s", exc)
        return PollResult(ok=False, error=error, duration_ms=duration_ms)

    def _maybe_prune(self, at_ms: int) -> None:
        if self.settings.retention_days <= 0:
            return
        if self._last_retention and at_ms - self._last_retention < RETENTION_INTERVAL_MS:
            return
        try:
            deleted = self.storage.prune(self.settings.retention_days, at_ms)
            self._last_retention = at_ms
            if deleted:
                logger.info("已按 %d 天保留策略清理 %d 条历史记录", self.settings.retention_days, deleted)
        except StorageError as exc:
            logger.warning("清理历史记录失败：%s", exc)

    # ------------------------------------------------------------------
    # 常驻循环
    # ------------------------------------------------------------------

    def _record_connect_failure(self, at: int, error: str) -> None:
        if self._consecutive_failures == 0:
            self._consecutive_failures = 0
        self._reset_rates(connected=False)
        meta = self._base_meta(at)
        meta.update(
            {
                "last_poll_at": at,
                "last_poll_ok": False,
                "last_error": error[:MAX_ERROR_LENGTH],
                "last_error_at": at,
                "consecutive_failures": max(1, self._consecutive_failures),
                "upload_rate_bps": 0,
                "download_rate_bps": 0,
                "rates_at": at,
            }
        )
        try:
            self.storage.set_meta_many(meta, at)
        except StorageError as exc:
            logger.warning("运行状态写入失败：%s", exc)

    def run(self, stop_event: threading.Event) -> None:
        """常驻采集；stop_event 置位后在 1 秒内退出并做收尾。"""
        self.started_at = now_ms()
        self._reset_rates(connected=False)
        logger.info("采集器启动（轮询 %.2fs，保留 %d 天，应用识别 %s）",
                    self.settings.poll_interval,
                    self.settings.retention_days,
                    "开启" if self.settings.process_matching else "关闭")
        try:
            self.storage.set_meta_many(
                {
                    "collector_started_at": self.started_at,
                    "collector_stopped_at": None,
                    "collector_pid": _safe_pid(),
                    "monitor_version": __version__,
                    "poll_interval": self.settings.poll_interval,
                    "retention_days": self.settings.retention_days,
                    "process_matching_enabled": self.settings.process_matching,
                    "process_matching_state": self.process_state,
                    "last_poll_ok": False,
                    "last_error": None,
                    "consecutive_failures": 0,
                    "upload_rate_bps": 0,
                    "download_rate_bps": 0,
                    "rates_at": self.started_at,
                },
                self.started_at,
            )
            closed = self.storage.close_stale_active(self.started_at)
            if closed:
                logger.info("已将上次退出时遗留的 %d 条活跃记录归档", closed)
        except StorageError as exc:
            logger.error("初始化采集状态失败：%s", exc)

        connect_backoff = 0.0
        next_connect_at = 0.0
        failure_log_counter = 0
        try:
            while not stop_event.is_set():
                if self._rediscover_event.is_set():
                    self._rediscover_event.clear()
                    if self.client is not None:
                        logger.info("收到重连请求，重新探测 Clash 控制接口")
                    self.client = None
                    self.endpoint = None
                    self.process_state = "unknown"
                    self.process_mode = None
                    self._reset_rates(connected=False)
                    next_connect_at = 0.0
                if self.client is None:
                    if time.monotonic() < next_connect_at:
                        if stop_event.wait(min(next_connect_at - time.monotonic(), 0.5)):
                            break
                        continue
                    try:
                        self.connect_and_prepare()
                        failure_log_counter = 0
                        connect_backoff = 0.0
                        assert self.endpoint is not None
                        kind = "Unix 套接字" if self.endpoint.kind == "unix" else "HTTP 控制接口"
                        logger.info("已连接 Clash 控制接口（%s，内核 %s）", kind, self.version or "unknown")
                    except ClashControllerError as exc:
                        now = now_ms()
                        self._record_connect_failure(now, str(exc))
                        failure_log_counter += 1
                        if failure_log_counter == 1 or failure_log_counter % 10 == 0:
                            logger.warning("连接 Clash 控制接口失败：%s（自动重试中）", exc)
                        connect_backoff = min(
                            max(self.settings.poll_interval, 1.0) if connect_backoff == 0 else connect_backoff * 1.6,
                            5.0,
                        )
                        next_connect_at = time.monotonic() + connect_backoff
                        continue

                poll_started = time.monotonic()
                result = self.poll_once()
                elapsed = time.monotonic() - poll_started
                if result.ok:
                    if failure_log_counter:
                        logger.info("Clash 数据采集已恢复")
                    failure_log_counter = 0
                    wait = max(0.05, self.settings.poll_interval - elapsed)
                    if stop_event.wait(wait):
                        break
                else:
                    failure_log_counter += 1
                    if failure_log_counter == 1 or failure_log_counter % 10 == 0:
                        logger.warning("采集失败：%s（保留已有数据并自动重试）", result.error)
                    self._consecutive_failures = failure_log_counter
                    if failure_log_counter >= REDISCOVER_AFTER_FAILURES and self.client is not None:
                        logger.info("连续 %d 次采集失败，重新探测 Clash 控制接口", failure_log_counter)
                        self.client = None
                        self.endpoint = None
                        self.process_state = "unknown"
                        self.process_mode = None
                    wait = min(max(self.settings.poll_interval, 1.0) * failure_log_counter, 5.0)
                    next_connect_at = time.monotonic() + wait
                    if stop_event.wait(wait):
                        break
        finally:
            self._reset_rates(connected=False)
            try:
                self.storage.close_stale_active(now_ms())
            except StorageError as exc:
                logger.warning("退出时归档活跃记录失败：%s", exc)
            try:
                stopped_at = now_ms()
                self.storage.set_meta_many(
                    {
                        "collector_stopped_at": stopped_at,
                        "collector_pid": None,
                        "upload_rate_bps": 0,
                        "download_rate_bps": 0,
                        "rates_at": stopped_at,
                    },
                    stopped_at,
                )
            except StorageError:
                pass
            logger.info("采集器已停止")


def _safe_pid() -> int | None:
    try:
        import os

        return os.getpid()
    except Exception:  # pragma: no cover
        return None

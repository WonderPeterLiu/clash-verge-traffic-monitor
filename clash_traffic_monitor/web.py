"""本地 Web 服务：静态看板 + 只读 JSON/CSV API。

默认只监听 127.0.0.1；所有接口只读，不提供修改 Clash 配置或删除数据的入口。
"""
from __future__ import annotations

import hmac
import json
import logging
import os
import secrets
import sqlite3
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, urlsplit

from .analytics import (
    Analytics,
    AnalyticsError,
    local_timezone,
    parse_limit,
    render_report_csv,
    render_report_markdown,
    resolve_filters,
)
from .config import GUARD_DEFAULTS, GUARD_POLICY_DEFAULTS, ConfigError, MonitorSettings, __version__
from .guard import GuardError, default_proxy_status, node_region
from .notifications import AlertCenter
from .profiles import ProfilesError
from .storage import NODE_DELAY_RETENTION_DAYS, Storage, StorageError
from .update_check import UpdateChecker

logger = logging.getLogger(__name__)

CSP = (
    "default-src 'self'; base-uri 'none'; frame-ancestors 'none'; form-action 'self'; "
    "img-src 'self' data:; style-src 'self' 'unsafe-inline'; "
    "script-src 'self' 'unsafe-inline'; connect-src 'self'"
)
STATIC_INDEX = Path(__file__).resolve().parent / "static" / "index.html"


class WebServerError(RuntimeError):
    """看板服务无法启动。"""


def _now_ms() -> int:
    return int(time.time() * 1000)


def format_dashboard_url(host: str, port: int) -> str:
    if host in ("0.0.0.0", "::", "*"):
        host = "127.0.0.1"
    if ":" in host and not host.startswith("["):
        host = f"[{host}]"
    return f"http://{host}:{port}/"


def dashboard_url(settings: MonitorSettings) -> str:
    return format_dashboard_url(settings.web_host, settings.web_port)


def build_status(
    storage: Storage, settings: MonitorSettings, now_ms_value: int | None = None
) -> dict[str, Any]:
    """汇总采集器心跳、Clash 连接、应用识别与存储状态，供看板显示。"""
    now = _now_ms() if now_ms_value is None else int(now_ms_value)
    meta = storage.get_all_meta()
    stats = storage.stats()

    started = meta.get("collector_started_at") if isinstance(meta.get("collector_started_at"), (int, float)) else None
    last_poll = meta.get("last_poll_at") if isinstance(meta.get("last_poll_at"), (int, float)) else None
    stopped = meta.get("collector_stopped_at") if isinstance(meta.get("collector_stopped_at"), (int, float)) else None
    interval_raw = meta.get("poll_interval")
    try:
        interval = float(interval_raw) if interval_raw is not None else float(settings.poll_interval)
    except (TypeError, ValueError):
        interval = float(settings.poll_interval)
    stale_after = max(5000, int(interval * 1000 * 4))
    anchors = [value for value in (started, last_poll) if value is not None]
    anchor = max(anchors) if anchors else None
    was_stopped = stopped is not None and (started is None or stopped >= started)
    alive = bool(anchor is not None and not was_stopped and now - anchor <= stale_after)
    clash_connected = bool(alive and meta.get("last_poll_ok"))

    enabled = meta.get("process_matching_enabled", settings.process_matching)
    enabled = bool(enabled) if isinstance(enabled, bool) else True
    state = str(meta.get("process_matching_state") or "unknown")
    mode = meta.get("process_mode")
    mode = str(mode) if mode is not None else None

    if not alive:
        hint = "采集器未运行，当前展示的是历史数据。"
    elif not enabled:
        hint = "应用识别已关闭，新连接的应用将显示为“未知应用”。"
    elif state == "enabled":
        hint = "应用识别已开启（find-process-mode=always）。"
    elif state == "patched":
        hint = "应用识别已自动开启（find-process-mode=always）；开启前已存在的连接可能仍显示为“未知应用”。"
    elif state == "off":
        hint = "应用识别已关闭，新连接的应用将显示为“未知应用”。"
    else:
        hint = "未能确认应用识别状态。请检查 Clash 控制接口，或将 find-process-mode 设为 always。"

    kind = meta.get("controller_kind") if alive else None
    controller_label = "Unix 套接字" if kind == "unix" else ("HTTP 控制接口" if kind == "http" else "未连接")

    def _rate(key: str) -> int:
        if not (alive and clash_connected):
            return 0
        value = meta.get(key)
        if isinstance(value, bool) or not isinstance(value, (int, float)):
            return 0
        return max(0, int(value))

    return {
        "server_time": now,
        "timezone": str(local_timezone()),
        "monitor_version": __version__,
        "rates": {
            "upload_bps": _rate("upload_rate_bps"),
            "download_bps": _rate("download_rate_bps"),
        },
        "collector": {
            "alive": alive,
            "clash_connected": clash_connected,
            "started_at": started,
            "last_poll_at": last_poll,
            "last_success_at": meta.get("last_success_at"),
            "last_error": meta.get("last_error"),
            "last_error_at": meta.get("last_error_at"),
            "consecutive_failures": int(meta.get("consecutive_failures") or 0) if alive else 0,
            "poll_interval": interval,
            "last_poll_ms": meta.get("last_poll_ms"),
        },
        "clash": {
            "version": meta.get("clash_version"),
            "controller_kind": kind,
            "controller_label": controller_label,
        },
        "process_matching": {
            "enabled": enabled,
            "state": state,
            "mode": mode,
            "ok": bool(alive and enabled and state in ("enabled", "patched")),
            "hint": hint,
        },
        "storage": {
            "total_connections": stats.total_connections,
            "active_connections": stats.active_connections,
            "earliest_started_at": stats.earliest_started_at,
            "latest_started_at": stats.latest_started_at,
            "file_size": stats.file_size,
            "db_path": str(storage.path),
        },
        "retention_days": meta.get("retention_days", settings.retention_days),
    }


def build_proxy_status(storage: Storage, guard: Any | None = None) -> dict[str, Any]:
    """代理守护状态：守护运行时取实时快照；否则回退到 meta 中保存的上次结果。"""
    if guard is not None:
        try:
            payload = guard.status(include_events=True)
            if isinstance(payload, dict):
                if "events" not in payload:
                    payload["events"] = storage.recent_guard_events(5)
                return payload
        except Exception:  # noqa: BLE001
            logger.exception("读取代理守护状态失败，回退到最近保存的状态")
    stored = storage.get_meta("guard_status")
    enabled = bool(GUARD_DEFAULTS["enabled"])
    mixed_port = int(GUARD_DEFAULTS["mixed_port"] or 7897)
    base = default_proxy_status(enabled, mixed_port)
    if isinstance(stored, dict):
        for key in base:
            if key in stored and key not in ("running", "level", "summary", "hint", "action", "events"):
                base[key] = stored[key]
    base["running"] = False
    base["level"] = "unknown"
    base["summary"] = "代理守护未运行"
    if isinstance(stored, dict) and stored.get("checked_at"):
        base["hint"] = "代理守护仅在 run / app 模式下运行；以下为最近一次检测结果。"
    base["action"] = None
    events = storage.recent_guard_events(5)
    base["events"] = events
    if events:
        base["last_action"] = events[0]
    return base


DELAY_BUCKET_MS = 3_600_000


def build_proxy_delays(
    storage: Storage,
    settings: MonitorSettings,
    guard: Any | None = None,
    now_ms_value: int | None = None,
) -> dict[str, Any]:
    """节点延迟面板数据：最近 7 天按小时的聚合历史 + 每节点最新一次采样。"""
    now = _now_ms() if now_ms_value is None else int(now_ms_value)
    since = now - NODE_DELAY_RETENTION_DAYS * 86_400_000

    guard_cfg = settings.guard or {}
    try:
        threshold = int(guard_cfg.get("latency_threshold_ms", 3000))
    except (TypeError, ValueError):
        threshold = 3000
    try:
        interval: int | None = int(guard_cfg.get("delay_sample_interval", 300))
    except (TypeError, ValueError):
        interval = 300
    if guard is not None:
        threshold = int(getattr(guard, "latency_threshold_ms", threshold) or threshold)
        interval = getattr(guard, "delay_sample_interval", interval)

    stored = storage.get_meta("guard_status")
    stored = stored if isinstance(stored, dict) else {}
    group = str(stored.get("selector_group") or "")
    current = str(stored.get("current_node") or "")
    current_region = str(stored.get("current_region") or "") or (node_region(current) if current else "")
    preferred_region = str(stored.get("preferred_region") or "")
    selection_mode = str(stored.get("selection_mode") or "unknown")

    entries: dict[str, dict[str, Any]] = {}
    with storage.reading() as conn:
        stats_rows = conn.execute(
            "SELECT node, COUNT(*) AS total, "
            "SUM(CASE WHEN delay_ms > 0 THEN 1 ELSE 0 END) AS ok, "
            "AVG(CASE WHEN delay_ms > 0 THEN delay_ms END) AS avg_ms, "
            "MIN(CASE WHEN delay_ms > 0 THEN delay_ms END) AS min_ms, "
            "MAX(CASE WHEN delay_ms > 0 THEN delay_ms END) AS max_ms "
            "FROM node_delays WHERE at_ms >= ? GROUP BY node ORDER BY node ASC",
            (since,),
        ).fetchall()
        for row in stats_rows:
            name = str(row["node"])
            total = int(row["total"] or 0)
            ok = int(row["ok"] or 0)
            avg_value = row["avg_ms"]
            entries[name] = {
                "name": name,
                "region": node_region(name) or "",
                "group": "",
                "is_current": bool(current and name == current),
                "latest_ms": -1,
                "latest_at": None,
                "latest_ok": False,
                "samples": total,
                "ok_count": ok,
                "success_rate": round(ok / total, 4) if total else 0.0,
                "avg_ms": int(round(avg_value)) if avg_value is not None else None,
                "min_ms": int(row["min_ms"]) if row["min_ms"] is not None else None,
                "max_ms": int(row["max_ms"]) if row["max_ms"] is not None else None,
                "history": [],
            }
        bucket_rows = conn.execute(
            "SELECT node, (at_ms / ?) * ? AS bucket, COUNT(*) AS total, "
            "SUM(CASE WHEN delay_ms > 0 THEN 1 ELSE 0 END) AS ok, "
            "AVG(CASE WHEN delay_ms > 0 THEN delay_ms END) AS avg_ms, "
            "MIN(CASE WHEN delay_ms > 0 THEN delay_ms END) AS min_ms, "
            "MAX(CASE WHEN delay_ms > 0 THEN delay_ms END) AS max_ms "
            "FROM node_delays WHERE at_ms >= ? "
            "GROUP BY node, bucket ORDER BY node ASC, bucket ASC",
            (DELAY_BUCKET_MS, DELAY_BUCKET_MS, since),
        ).fetchall()
        for row in bucket_rows:
            entry = entries.get(str(row["node"]))
            if entry is None:
                continue
            avg_value = row["avg_ms"]
            entry["history"].append(
                {
                    "bucket": int(row["bucket"]),
                    "count": int(row["total"] or 0),
                    "ok": int(row["ok"] or 0),
                    "avg_ms": int(round(avg_value)) if avg_value is not None else None,
                    "min_ms": int(row["min_ms"]) if row["min_ms"] is not None else None,
                    "max_ms": int(row["max_ms"]) if row["max_ms"] is not None else None,
                }
            )
        latest_rows = conn.execute(
            "SELECT d.node, d.group_name, d.at_ms, d.delay_ms FROM node_delays d "
            "JOIN (SELECT node, MAX(at_ms) AS max_at FROM node_delays WHERE at_ms >= ? GROUP BY node) m "
            "ON d.node = m.node AND d.at_ms = m.max_at WHERE d.at_ms >= ?",
            (since, since),
        ).fetchall()
        for row in latest_rows:
            entry = entries.get(str(row["node"]))
            if entry is None:
                continue
            at_ms = int(row["at_ms"])
            if entry["latest_at"] is None or at_ms >= int(entry["latest_at"]):
                delay = int(row["delay_ms"])
                entry["latest_at"] = at_ms
                entry["latest_ms"] = delay
                entry["latest_ok"] = 0 < delay <= threshold
                entry["group"] = str(row["group_name"] or "")

    nodes = sorted(
        entries.values(),
        key=lambda item: (
            0 if item["latest_ok"] else 1,
            item["latest_ms"] if item["latest_ok"] else 10**9,
            item["name"],
        ),
    )
    return {
        "available": guard is not None,
        "retention_days": NODE_DELAY_RETENTION_DAYS,
        "since": since,
        "until": now,
        "bucket_ms": DELAY_BUCKET_MS,
        "sample_interval_seconds": interval,
        "latency_threshold_ms": threshold,
        "group": group,
        "current_node": current,
        "current_region": current_region,
        "preferred_region": preferred_region,
        "selection_mode": selection_mode,
        "nodes": nodes,
        "generated_at": now,
    }


class MonitorHTTPServer(ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = True

    def __init__(
        self,
        server_address: tuple[str, int],
        handler_cls: type[BaseHTTPRequestHandler],
        *,
        analytics: Analytics,
        storage: Storage,
        settings: MonitorSettings,
        index_html: bytes,
        guard: Any | None = None,
        profiles: Any | None = None,
        alerts: Any | None = None,
        csrf_token: str | None = None,
        updates: Any | None = None,
    ):
        self.analytics = analytics
        self.storage = storage
        self.settings = settings
        self.index_html = index_html
        self.guard = guard
        self.profiles = profiles
        self.alerts = alerts or AlertCenter(settings, storage)
        self.updates = updates or UpdateChecker(settings, storage)
        self.csrf_token = csrf_token or secrets.token_urlsafe(24)
        super().__init__(server_address, handler_cls)


class DashboardHandler(BaseHTTPRequestHandler):
    server: MonitorHTTPServer
    server_version = f"ClashTrafficMonitor/{__version__}"
    sys_version = ""

    def log_message(self, fmt: str, *args: Any) -> None:  # noqa: A003
        logger.debug("web: " + fmt, *args)

    # ------------------------------------------------------------------
    # 响应辅助
    # ------------------------------------------------------------------

    def _send(
        self,
        status: int,
        body: bytes,
        content_type: str,
        *,
        cache_control: str = "no-store",
        csp: bool = False,
        extra_headers: dict[str, str] | None = None,
    ) -> None:
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", cache_control)
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Referrer-Policy", "no-referrer")
        self.send_header("X-Frame-Options", "DENY")
        if csp:
            self.send_header("Content-Security-Policy", CSP)
        for key, value in (extra_headers or {}).items():
            self.send_header(key, value)
        self.end_headers()
        if body:
            self.wfile.write(body)

    def _json(self, status: int, payload: Any) -> None:
        body = json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
        self._send(status, body, "application/json; charset=utf-8")

    @staticmethod
    def _first(params: dict[str, list[str]], key: str) -> str | None:
        values = params.get(key)
        if not values:
            return None
        text = values[0].strip()
        return text or None

    def _filters(self, params: dict[str, list[str]]):
        return resolve_filters(params, _now_ms(), self.server.analytics.tz)

    # ------------------------------------------------------------------
    # 路由
    # ------------------------------------------------------------------

    def do_GET(self) -> None:  # noqa: N802
        parsed = urlsplit(self.path)
        path = parsed.path
        params = parse_qs(parsed.query, keep_blank_values=False)
        try:
            if path in ("/", "/index.html"):
                html = self.server.index_html.replace(b"__CVTM_TOKEN__", self.server.csrf_token.encode("ascii"))
                self._send(200, html, "text/html; charset=utf-8", csp=True)
                return
            if path == "/favicon.ico":
                self._send(204, b"", "image/x-icon")
                return
            if path == "/api/status":
                self._json(200, build_status(self.server.storage, self.server.settings))
                return
            if path == "/api/proxy/status":
                self._json(200, build_proxy_status(self.server.storage, self.server.guard))
                return
            if path == "/api/proxy/delays":
                self._json(
                    200,
                    build_proxy_delays(
                        self.server.storage, self.server.settings, self.server.guard
                    ),
                )
                return
            if path == "/api/subscriptions":
                self._json(200, self._subscriptions_status())
                return
            if path == "/api/notifications":
                self._json(200, self._notifications_payload())
                return
            if path == "/api/update":
                self._json(200, self.server.updates.check())
                return
            if path == "/api/options":
                self._json(200, self.server.analytics.options())
                return
            if path == "/api/overview":
                self._json(200, self.server.analytics.overview(self._filters(params)))
                return
            if path == "/api/trend":
                interval = self._first(params, "interval") or "auto"
                compare_raw = (self._first(params, "compare") or "").lower()
                compare = compare_raw in ("1", "true", "yes", "on")
                self._json(
                    200,
                    self.server.analytics.trend(self._filters(params), interval, compare=compare),
                )
                return
            if path == "/api/rankings":
                limit = parse_limit(self._first(params, "limit"), 10, 100)
                self._json(200, self.server.analytics.rankings(self._filters(params), limit))
                return
            if path == "/api/details":
                page = parse_limit(self._first(params, "page"), 1, 100_000_000, "page")
                page_size = parse_limit(self._first(params, "page_size"), 25, 200, "page_size")
                sort = self._first(params, "sort") or "time"
                order = self._first(params, "order") or "desc"
                self._json(
                    200,
                    self.server.analytics.details(self._filters(params), page, page_size, sort, order),
                )
                return
            if path == "/api/report":
                kind = self._first(params, "kind") or "day"
                anchor = self._first(params, "date") or self._first(params, "anchor")
                top = parse_limit(self._first(params, "top"), 5, 20, "top")
                report = self.server.analytics.report(kind, anchor, top)
                fmt = (self._first(params, "format") or "json").lower()
                if fmt == "json":
                    self._json(200, report)
                    return
                if fmt in ("md", "csv"):
                    if fmt == "md":
                        body = render_report_markdown(report).encode("utf-8")
                        content_type = "text/markdown; charset=utf-8"
                    else:
                        body = ("\ufeff" + render_report_csv(report)).encode("utf-8")
                        content_type = "text/csv; charset=utf-8"
                    filename = f"clash-traffic-report-{report['label']}.{fmt}"
                    self._send(
                        200,
                        body,
                        content_type,
                        extra_headers={"Content-Disposition": f'attachment; filename="{filename}"'},
                    )
                    return
                raise AnalyticsError(f"不支持的报表格式：{fmt}（仅支持 json / md / csv）")
            if path == "/api/export.csv":
                sort = self._first(params, "sort") or "time"
                order = self._first(params, "order") or "desc"
                csv_text = self.server.analytics.export_csv(self._filters(params), sort, order)
                body = ("\ufeff" + csv_text).encode("utf-8")
                filename = time.strftime("clash-traffic-%Y%m%d-%H%M%S.csv")
                self._send(
                    200,
                    body,
                    "text/csv; charset=utf-8",
                    extra_headers={"Content-Disposition": f'attachment; filename="{filename}"'},
                )
                return
            if path.startswith("/api/"):
                self._json(404, {"error": "接口不存在"})
                return
            self._send(404, "未找到该页面".encode("utf-8"), "text/plain; charset=utf-8")
        except AnalyticsError as exc:
            self._json(400, {"error": str(exc)})
        except StorageError as exc:
            logger.error("读取本地数据失败：%s", exc)
            self._json(503, {"error": "本地数据存储暂时不可用，请稍后重试"})
        except sqlite3.Error as exc:
            logger.error("数据库查询失败：%s", exc)
            self._json(503, {"error": "本地数据存储暂时不可用，请稍后重试"})
        except (BrokenPipeError, ConnectionResetError):
            return
        except Exception:  # noqa: BLE001
            logger.exception("处理请求失败：%s", path)
            try:
                self._json(500, {"error": "服务器内部错误"})
            except (BrokenPipeError, ConnectionResetError):
                return

    def _subscriptions_status(self) -> dict[str, Any]:
        service = self.server.profiles
        if service is None:
            return {
                "available": False,
                "reason": "订阅管理未启用：未找到 Clash Verge 配置目录",
                "current_uid": None,
                "clash_running": False,
                "profiles": [],
                "backups": [],
                "alerts": {},
                "auto_update": {"enabled": False, "running": False},
                "busy": False,
                "action": None,
                "last_action": None,
                "generated_at": _now_ms(),
            }
        return service.status()

    def _notifications_payload(self) -> dict[str, Any]:
        alerts = self.server.alerts
        if alerts is None:
            return {"enabled": False, "items": [], "generated_at": _now_ms()}
        try:
            items = alerts.list_notifications(30)
        except Exception:  # noqa: BLE001
            logger.warning("读取提醒列表失败", exc_info=False)
            items = []
        return {
            "enabled": bool(getattr(alerts, "enabled", True)),
            "items": items,
            "generated_at": _now_ms(),
        }

    def _method_not_allowed(self) -> None:
        self._send(
            405,
            json.dumps({"error": "只支持只读 GET 请求"}, ensure_ascii=False).encode("utf-8"),
            "application/json; charset=utf-8",
            extra_headers={"Allow": "GET"},
        )

    # ------------------------------------------------------------------
    # 代理操作（唯一允许的写接口）
    # ------------------------------------------------------------------

    def _action_allowed_origins(self) -> set[str]:
        port = int(self.server.server_address[1])
        return {
            f"http://127.0.0.1:{port}",
            f"http://localhost:{port}",
            f"http://[::1]:{port}",
        }

    def _read_json_body(self, limit: int = 4096) -> tuple[dict[str, Any] | None, int, str | None]:
        length_text = self.headers.get("Content-Length")
        try:
            length = int(length_text or "")
        except ValueError:
            return None, 400, "缺少或无效的 Content-Length"
        if length <= 0:
            return None, 400, "请求体不能为空"
        if length > limit:
            return None, 413, "请求体过大"
        raw = self.rfile.read(length)
        try:
            data = json.loads(raw.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError):
            return None, 400, "请求体不是合法 JSON"
        if not isinstance(data, dict):
            return None, 400, "请求体必须是 JSON 对象"
        return data, 200, None

    def _validate_write_request(self) -> tuple[dict[str, Any] | None, int, str | None]:
        """校验所有写接口共用的安全条件：会话令牌、来源、Sec-Fetch-Site、Content-Type 与 JSON 请求体。"""
        token = self.headers.get("X-CVTM-Token") or ""
        expected = self.server.csrf_token
        if not token or not expected or not hmac.compare_digest(token, expected):
            return None, 403, "请求校验失败：缺少或无效的 X-CVTM-Token"
        origin = self.headers.get("Origin")
        if origin is not None and origin.strip() not in self._action_allowed_origins():
            return None, 403, "请求来源不被允许"
        fetch_site = (self.headers.get("Sec-Fetch-Site") or "").strip().lower()
        if fetch_site and fetch_site not in ("same-origin", "none"):
            return None, 403, "请求来源不被允许"
        content_type = (self.headers.get("Content-Type") or "").split(";")[0].strip().lower()
        if content_type != "application/json":
            return None, 415, "Content-Type 必须为 application/json"
        return self._read_json_body()

    def _handle_proxy_action(self) -> None:
        data, status, error = self._validate_write_request()
        if data is None:
            self._json(status, {"error": error or "请求体无效"})
            return

        guard = self.server.guard
        if guard is None:
            self._json(503, {"error": "代理守护未在运行，请使用 run 或 app 命令启动"})
            return
        action = str(data.get("action") or "").strip()
        if action not in ("check", "ensure", "fix", "stop"):
            self._json(400, {"error": "不支持的操作，仅支持 check / ensure / fix / stop"})
            return
        confirm = data.get("confirm") is True
        try:
            if action == "check":
                guard.request_check()
            else:
                guard.start_action(action, confirm=confirm, source="web")
        except GuardError as exc:
            code = 409 if exc.code == "busy" else 400
            self._json(code, {"error": str(exc), "code": exc.code})
            return
        self._json(202, {"accepted": True, "action": action})

    def _handle_proxy_select(self) -> None:
        data, status, error = self._validate_write_request()
        if data is None:
            self._json(status, {"error": error or "请求体无效"})
            return
        guard = self.server.guard
        if guard is None:
            self._json(503, {"error": "代理守护未在运行，请使用 run 或 app 命令启动"})
            return
        if not isinstance(data, dict):
            self._json(400, {"error": "请求体必须是 JSON 对象", "code": "bad_params"})
            return
        try:
            if data.get("auto") is True:
                result = guard.restore_auto()
            elif isinstance(data.get("node"), str) and data["node"].strip():
                result = guard.select_node(data["node"].strip())
            elif isinstance(data.get("region"), str) and data["region"].strip():
                result = guard.select_region(data["region"].strip())
            else:
                self._json(400, {"error": "请指定 node、region 或 auto=true", "code": "bad_params"})
                return
        except GuardError as exc:
            code = 404 if exc.code == "node_not_found" else 400
            self._json(code, {"error": str(exc), "code": exc.code})
            return
        self._json(200, {"ok": True, **result})

    def _handle_proxy_preference(self) -> None:
        data, status, error = self._validate_write_request()
        if data is None:
            self._json(status, {"error": error or "请求体无效"})
            return
        guard = self.server.guard
        if guard is None:
            self._json(503, {"error": "代理守护未在运行，请使用 run 或 app 命令启动"})
            return
        if not isinstance(data, dict) or not isinstance(data.get("preferred_region"), str):
            self._json(400, {"error": "preferred_region 必须是字符串", "code": "bad_params"})
            return
        try:
            result = guard.set_preferred_region(data["preferred_region"])
        except (GuardError, ConfigError) as exc:
            self._json(400, {"error": str(exc), "code": "bad_region"})
            return
        self._json(200, {"ok": True, **result})

    def _handle_guard_policy(self) -> None:
        data, status, error = self._validate_write_request()
        if data is None:
            self._json(status, {"error": error or "请求体无效"})
            return
        guard = self.server.guard
        if guard is None:
            self._json(503, {"error": "代理守护未在运行，请使用 run 或 app 命令启动"})
            return
        if not isinstance(data, dict):
            self._json(400, {"error": "请求体必须是 JSON 对象", "code": "bad_params"})
            return
        unknown = sorted(set(data) - set(GUARD_POLICY_DEFAULTS))
        if unknown:
            self._json(400, {"error": f"不支持的策略字段：{', '.join(unknown)}", "code": "bad_params"})
            return
        for key in ("auto_ensure", "auto_fix", "respect_manual_stop"):
            if key in data and not isinstance(data[key], bool):
                self._json(400, {"error": f"策略字段 {key} 必须是布尔值", "code": "bad_params"})
                return
        if "fix_trigger" in data and data["fix_trigger"] not in ("offline", "slow", "never"):
            self._json(
                400,
                {"error": "策略字段 fix_trigger 必须是 offline / slow / never 之一", "code": "bad_params"},
            )
            return
        for key, low, high in (
            ("bad_stable_seconds", 0, 3600),
            ("fix_cooldown_seconds", 30, 3600),
        ):
            if key in data:
                value = data[key]
                if isinstance(value, bool) or not isinstance(value, (int, float)) or not low <= value <= high:
                    self._json(
                        400,
                        {"error": f"策略字段 {key} 必须在 {low} 到 {high} 之间", "code": "bad_params"},
                    )
                    return
        if "max_fixes_per_hour" in data:
            value = data["max_fixes_per_hour"]
            if isinstance(value, bool) or not isinstance(value, int) or not 1 <= value <= 20:
                self._json(
                    400,
                    {"error": "策略字段 max_fixes_per_hour 必须是 1 到 20 的整数", "code": "bad_params"},
                )
                return
        try:
            policy = guard.update_policy(data)
        except Exception:  # noqa: BLE001
            logger.exception("更新守护策略失败")
            self._json(500, {"error": "更新守护策略失败"})
            return
        self._persist_guard_policy(policy)
        self._json(200, {"policy": policy})

    def _persist_guard_policy(self, policy: dict[str, Any]) -> None:
        """把当前策略写回 config.json（guard.policy 块），失败仅记录日志。"""
        settings = self.server.settings
        path = settings.config_path if settings.config_path is not None else settings.data_dir / "config.json"
        try:
            path = Path(path).expanduser()
            raw: dict[str, Any] = {}
            if path.is_file():
                try:
                    loaded = json.loads(path.read_text(encoding="utf-8"))
                    if isinstance(loaded, dict):
                        raw = loaded
                except ValueError:
                    logger.warning("配置文件 %s 不是合法 JSON，跳过策略持久化", path)
                    return
            guard_cfg = raw.get("guard")
            guard_cfg = dict(guard_cfg) if isinstance(guard_cfg, dict) else {}
            guard_cfg["policy"] = dict(policy)
            raw["guard"] = guard_cfg
            tmp = path.with_suffix(path.suffix + ".tmp")
            tmp.write_text(json.dumps(raw, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
            os.replace(tmp, path)
        except OSError:
            logger.warning("写入守护策略到 %s 失败", path, exc_info=False)

    def _handle_subscription_action(self) -> None:
        data, status, error = self._validate_write_request()
        if data is None:
            self._json(status, {"error": error or "请求体无效"})
            return
        service = self.server.profiles
        if service is None:
            self._json(503, {"error": "订阅管理未启用：未找到 Clash Verge 配置目录"})
            return
        action = str(data.get("action") or "").strip()
        if action not in ("add", "update", "activate", "delete", "restore"):
            self._json(400, {"error": "不支持的订阅操作，仅支持 add / update / activate / delete / restore"})
            return
        try:
            service.start_action(action, data, source="web")
        except ProfilesError as exc:
            if exc.code == "busy":
                code = 409
            elif exc.code == "unavailable":
                code = 503
            else:
                code = 400
            self._json(code, {"error": str(exc), "code": exc.code})
            return
        self._json(202, {"accepted": True, "action": action})

    def do_POST(self) -> None:  # noqa: N802
        parsed = urlsplit(self.path)
        if parsed.path not in (
            "/api/proxy/action",
            "/api/proxy/select",
            "/api/proxy/preference",
            "/api/subscriptions/action",
            "/api/guard/policy",
        ):
            self._method_not_allowed()
            return
        try:
            if parsed.path == "/api/subscriptions/action":
                self._handle_subscription_action()
            elif parsed.path == "/api/guard/policy":
                self._handle_guard_policy()
            elif parsed.path == "/api/proxy/select":
                self._handle_proxy_select()
            elif parsed.path == "/api/proxy/preference":
                self._handle_proxy_preference()
            else:
                self._handle_proxy_action()
        except StorageError as exc:
            logger.error("代理操作写入本地数据失败：%s", exc)
            self._json(503, {"error": "本地数据存储暂时不可用，请稍后重试"})
        except sqlite3.Error as exc:
            logger.error("代理操作数据库错误：%s", exc)
            self._json(503, {"error": "本地数据存储暂时不可用，请稍后重试"})
        except (BrokenPipeError, ConnectionResetError):
            return
        except Exception:  # noqa: BLE001
            logger.exception("处理代理操作请求失败")
            try:
                self._json(500, {"error": "服务器内部错误"})
            except (BrokenPipeError, ConnectionResetError):
                return

    do_PUT = _method_not_allowed  # noqa: N815
    do_PATCH = _method_not_allowed  # noqa: N815
    do_DELETE = _method_not_allowed  # noqa: N815


def create_server(
    settings: MonitorSettings,
    storage: Storage,
    guard: Any | None = None,
    profiles: Any | None = None,
    alerts: Any | None = None,
) -> MonitorHTTPServer:
    """构建看板服务器（端口占用等错误转换为 WebServerError）。"""
    try:
        index_html = STATIC_INDEX.read_bytes()
    except OSError as exc:
        raise WebServerError(f"无法读取看板页面文件 {STATIC_INDEX}：{exc}") from exc
    analytics = Analytics(storage)
    try:
        return MonitorHTTPServer(
            (settings.web_host, settings.web_port),
            DashboardHandler,
            analytics=analytics,
            storage=storage,
            settings=settings,
            index_html=index_html,
            guard=guard,
            profiles=profiles,
            alerts=alerts,
        )
    except OSError as exc:
        raise WebServerError(
            f"无法监听 {settings.web_host}:{settings.web_port}（{getattr(exc, 'strerror', None) or exc}）。"
            "请确认端口未被占用，或使用 --port 更换端口。"
        ) from exc

"""统计计算：汇总、趋势、排行、明细与 CSV 导出。

统计口径（全站统一）：
- 每条连接的全部字节按 ``started_at``（连接建立时间，本地时区）归入时间桶；
  因此趋势各桶之和 = 排行各项之和 = 明细各行之和 = 总流量，便于逐字节对账。
- 记录的字节数是在监控观察期间看到的连接累计值；首次观察时已存在的连接会带上
  其自建立以来的累计字节，之后随连接活跃持续更新。
"""
from __future__ import annotations

import csv
import io
import math
import os
import re
import time
from dataclasses import dataclass
from datetime import date, datetime, timedelta, timezone, tzinfo
from pathlib import Path
from typing import Any, Mapping
from zoneinfo import ZoneInfo

from .normalize import UNKNOWN_APP
from .storage import Storage
from .subscriptions import BLOCKED_SUBSCRIPTION, BUILTIN_NODES, DIRECT_SUBSCRIPTION

RANGE_MS: dict[str, int] = {
    "1h": 3_600_000,
    "6h": 6 * 3_600_000,
    "24h": 24 * 3_600_000,
    "7d": 7 * 86_400_000,
    "30d": 30 * 86_400_000,
    "90d": 90 * 86_400_000,
}
VALID_INTERVALS = ("auto", "5m", "30m", "1h", "6h", "1d")
SORT_COLUMNS = {
    "time": "started_at",
    "upload": "upload_bytes",
    "download": "download_bytes",
    "total": "(upload_bytes + download_bytes)",
}
MAX_BUCKETS = 4000

_SQL_NODES = ",".join(f"'{node}'" for node in BUILTIN_NODES)
PROXIED_SQL = f"UPPER(proxy_node) NOT IN ({_SQL_NODES})"
DIRECT_SQL = "UPPER(proxy_node) IN ('DIRECT','PASS','COMPATIBLE')"
BLOCKED_SQL = "UPPER(proxy_node) IN ('REJECT','REJECT-DROP','REJECT-TINYGIF')"


class AnalyticsError(ValueError):
    """查询参数不合法。"""


@dataclass(frozen=True)
class Filters:
    since_ms: int | None
    until_ms: int
    subscription: str | None = None
    node: str | None = None
    site: str | None = None
    app: str | None = None
    search: str | None = None
    range_key: str = "24h"


def local_timezone() -> tzinfo:
    """尽量取得 IANA 本地时区（支持夏令时）；取不到时回退到当前固定偏移。"""
    tz_env = os.environ.get("TZ")
    if tz_env:
        try:
            return ZoneInfo(tz_env.lstrip(":"))
        except Exception:
            pass
    try:
        resolved = Path("/etc/localtime").resolve()
        parts = resolved.parts
        if "zoneinfo" in parts:
            idx = len(parts) - 1 - parts[::-1].index("zoneinfo")
            name = "/".join(parts[idx + 1 :])
            if name:
                return ZoneInfo(name)
    except (OSError, ValueError, Exception):
        pass
    return datetime.now().astimezone().tzinfo or timezone.utc


def _get_param(params: Mapping[str, Any] | None, key: str) -> str | None:
    if not params:
        return None
    value = params.get(key)
    if isinstance(value, (list, tuple)):
        value = value[0] if value else None
    if value is None:
        return None
    text = str(value).strip()
    return text or None


def parse_time_ms(value: str, tz: tzinfo) -> int:
    """支持 epoch 秒/毫秒与 ISO-8601 时间字符串。"""
    text = value.strip()
    if re.fullmatch(r"-?\d+(?:\.\d+)?", text):
        number = float(text)
        return int(number * 1000) if abs(number) < 1e11 else int(number)
    iso = text
    if iso.endswith(("Z", "z")):
        iso = iso[:-1] + "+00:00"
    try:
        parsed = datetime.fromisoformat(iso)
    except ValueError as exc:
        raise AnalyticsError(f"无法解析时间参数：{value}") from exc
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=tz)
    return int(parsed.timestamp() * 1000)


def resolve_filters(
    params: Mapping[str, Any] | None, now_ms_value: int, tz: tzinfo | None = None
) -> Filters:
    """从查询参数解析时间范围与维度过滤条件。"""
    tz = tz or local_timezone()
    range_raw = (_get_param(params, "range") or "24h").lower()
    since_raw = _get_param(params, "since")
    until_raw = _get_param(params, "until")

    if since_raw is not None or until_raw is not None:
        until_ms = parse_time_ms(until_raw, tz) if until_raw else int(now_ms_value)
        if since_raw:
            since_ms: int | None = parse_time_ms(since_raw, tz)
        elif range_raw == "all":
            since_ms = None
        elif range_raw in RANGE_MS:
            since_ms = until_ms - RANGE_MS[range_raw]
        else:
            raise AnalyticsError(f"不支持的时间范围：{range_raw}")
        range_key = "custom"
    elif range_raw == "all":
        since_ms, until_ms, range_key = None, int(now_ms_value), "all"
    elif range_raw in RANGE_MS:
        until_ms = int(now_ms_value)
        since_ms = until_ms - RANGE_MS[range_raw]
        range_key = range_raw
    else:
        raise AnalyticsError(f"不支持的时间范围：{range_raw}")

    if since_ms is not None and since_ms >= until_ms:
        raise AnalyticsError("开始时间必须早于结束时间")

    filters: dict[str, Any] = {}
    for key in ("subscription", "node", "site", "app"):
        value = _get_param(params, key)
        if value is not None:
            if len(value) > 200:
                raise AnalyticsError(f"过滤条件 {key} 过长")
            filters[key] = value
    search = _get_param(params, "search")
    if search is not None:
        filters["search"] = search[:100]
    return Filters(since_ms=since_ms, until_ms=until_ms, range_key=range_key, **filters)


def parse_limit(value: Any, default: int, maximum: int, name: str = "limit") -> int:
    if value is None or value == "":
        return default
    try:
        number = int(str(value))
    except (TypeError, ValueError) as exc:
        raise AnalyticsError(f"参数 {name} 必须是整数") from exc
    if number < 1 or number > maximum:
        raise AnalyticsError(f"参数 {name} 必须在 1 到 {maximum} 之间")
    return number


def _share(part: int, total: int) -> float:
    return round(part / total, 6) if total > 0 else 0.0


def _replace_window(filters: Filters, since_ms: int | None, until_ms: int) -> Filters:
    return Filters(
        since_ms=since_ms,
        until_ms=until_ms,
        subscription=filters.subscription,
        node=filters.node,
        site=filters.site,
        app=filters.app,
        search=filters.search,
        range_key=filters.range_key,
    )


def _iso_local(ms: int | None, tz: tzinfo) -> str:
    if ms is None:
        return ""
    return datetime.fromtimestamp(ms / 1000.0, tz=tz).isoformat(timespec="seconds")


def _csv_safe(value: Any) -> str:
    text = "" if value is None else str(value)
    if text[:1] in ("=", "+", "-", "@", "\t", "\r"):
        return "'" + text
    return text


def _auto_interval(span_ms: int) -> str:
    if span_ms <= 2 * 3_600_000:
        return "5m"
    if span_ms <= 12 * 3_600_000:
        return "30m"
    if span_ms <= 48 * 3_600_000:
        return "1h"
    if span_ms <= 14 * 86_400_000:
        return "6h"
    return "1d"


def _floor_local(ms: int, interval: str, tz: tzinfo) -> int:
    dt = datetime.fromtimestamp(ms / 1000.0, tz=tz)
    if interval == "5m":
        dt = dt.replace(minute=(dt.minute // 5) * 5, second=0, microsecond=0)
    elif interval == "30m":
        dt = dt.replace(minute=(dt.minute // 30) * 30, second=0, microsecond=0)
    elif interval == "1h":
        dt = dt.replace(minute=0, second=0, microsecond=0)
    elif interval == "6h":
        dt = dt.replace(hour=(dt.hour // 6) * 6, minute=0, second=0, microsecond=0)
    elif interval == "1d":
        dt = dt.replace(hour=0, minute=0, second=0, microsecond=0)
    return int(dt.timestamp() * 1000)


def _bucket_sequence(start_key: int, end_key: int, interval: str, tz: tzinfo) -> list[int]:
    """枚举 [start_key, end_key] 之间与 ``_floor_local`` 口径一致的真实时间桶。

    以本地“墙上时间”步进，并同时检查夏令时 fold=0 / fold=1 两个可能时刻，
    再用 ``_floor_local`` 回算校验：这样春令时跳过的本地时间不会生成空桶，
    秋令时重复的本地小时会生成两个不同时间戳的桶，保证趋势总和始终等于总流量。
    """
    step = {
        "5m": timedelta(minutes=5),
        "30m": timedelta(minutes=30),
        "1h": timedelta(hours=1),
        "6h": timedelta(hours=6),
        "1d": timedelta(days=1),
    }[interval]
    start_local = datetime.fromtimestamp(start_key / 1000.0, tz=tz)
    end_local = datetime.fromtimestamp(end_key / 1000.0, tz=tz)
    naive = start_local.replace(tzinfo=None)
    end_naive = end_local.replace(tzinfo=None)
    keys: set[int] = set()
    while naive <= end_naive:
        for fold in (0, 1):
            ts = int(naive.replace(tzinfo=tz, fold=fold).timestamp() * 1000)
            if ts < start_key or ts > end_key:
                continue
            if _floor_local(ts, interval, tz) != ts:
                continue
            keys.add(ts)
            if len(keys) > MAX_BUCKETS:
                raise AnalyticsError("时间跨度过大，当前粒度会生成过多数据点，请选择更粗的时间粒度")
        naive += step
    return sorted(keys)


class Analytics:
    """所有统计查询都走这里，保证 Web API、CLI 导出使用同一口径。"""

    def __init__(self, storage: Storage, tz: tzinfo | None = None):
        self.storage = storage
        self.tz = tz or local_timezone()

    # ------------------------------------------------------------------
    # 查询条件
    # ------------------------------------------------------------------

    def _where(self, filters: Filters) -> tuple[str, list[Any]]:
        clauses: list[str] = []
        params: list[Any] = []
        if filters.since_ms is not None:
            clauses.append("started_at >= ?")
            params.append(int(filters.since_ms))
        clauses.append("started_at < ?")
        params.append(int(filters.until_ms))
        for column, value in (
            ("subscription", filters.subscription),
            ("proxy_node", filters.node),
            ("site", filters.site),
            ("app", filters.app),
        ):
            if value is not None:
                clauses.append(f"{column} = ?")
                params.append(value)
        if filters.search:
            term = filters.search.lower()
            clauses.append(
                "(instr(lower(app), ?) > 0 OR instr(lower(site), ?) > 0 "
                "OR instr(lower(proxy_node), ?) > 0 OR instr(lower(subscription), ?) > 0)"
            )
            params.extend([term, term, term, term])
        return " AND ".join(clauses), params

    # ------------------------------------------------------------------
    # 总览 + 订阅分布
    # ------------------------------------------------------------------

    def overview(self, filters: Filters) -> dict[str, Any]:
        where, params = self._where(filters)
        sql = f"""
            SELECT
                COUNT(*) AS connections,
                COALESCE(SUM(active), 0) AS active,
                COALESCE(SUM(upload_bytes), 0) AS upload,
                COALESCE(SUM(download_bytes), 0) AS download,
                COALESCE(SUM(CASE WHEN {PROXIED_SQL} THEN upload_bytes ELSE 0 END), 0) AS proxied_upload,
                COALESCE(SUM(CASE WHEN {PROXIED_SQL} THEN download_bytes ELSE 0 END), 0) AS proxied_download,
                COALESCE(SUM(CASE WHEN {PROXIED_SQL} THEN 1 ELSE 0 END), 0) AS proxied_connections,
                COUNT(DISTINCT CASE WHEN {PROXIED_SQL} THEN proxy_node END) AS proxied_nodes,
                COALESCE(SUM(CASE WHEN {DIRECT_SQL} THEN upload_bytes ELSE 0 END), 0) AS direct_upload,
                COALESCE(SUM(CASE WHEN {DIRECT_SQL} THEN download_bytes ELSE 0 END), 0) AS direct_download,
                COALESCE(SUM(CASE WHEN {DIRECT_SQL} THEN 1 ELSE 0 END), 0) AS direct_connections,
                COALESCE(SUM(CASE WHEN {BLOCKED_SQL} THEN upload_bytes ELSE 0 END), 0) AS blocked_upload,
                COALESCE(SUM(CASE WHEN {BLOCKED_SQL} THEN download_bytes ELSE 0 END), 0) AS blocked_download,
                COALESCE(SUM(CASE WHEN {BLOCKED_SQL} THEN 1 ELSE 0 END), 0) AS blocked_connections,
                COALESCE(SUM(CASE WHEN app = ? THEN upload_bytes ELSE 0 END), 0) AS unknown_upload,
                COALESCE(SUM(CASE WHEN app = ? THEN download_bytes ELSE 0 END), 0) AS unknown_download,
                COALESCE(SUM(CASE WHEN app = ? THEN 1 ELSE 0 END), 0) AS unknown_connections
            FROM connections
            WHERE {where}
        """
        with self.storage.reading() as conn:
            row = conn.execute(sql, [UNKNOWN_APP, UNKNOWN_APP, UNKNOWN_APP, *params]).fetchone()
            sub_rows = conn.execute(
                f"""
                SELECT subscription AS key, COUNT(*) AS connections, COALESCE(SUM(active), 0) AS active,
                       COALESCE(SUM(upload_bytes), 0) AS upload, COALESCE(SUM(download_bytes), 0) AS download,
                       COALESCE(SUM(upload_bytes), 0) + COALESCE(SUM(download_bytes), 0) AS total
                FROM connections
                WHERE {where}
                GROUP BY subscription
                ORDER BY total DESC, connections DESC, key ASC
                """,
                params,
            ).fetchall()

        upload = int(row["upload"])
        download = int(row["download"])
        total = upload + download
        proxied_upload, proxied_download = int(row["proxied_upload"]), int(row["proxied_download"])
        direct_upload, direct_download = int(row["direct_upload"]), int(row["direct_download"])
        blocked_upload, blocked_download = int(row["blocked_upload"]), int(row["blocked_download"])
        unknown_upload, unknown_download = int(row["unknown_upload"]), int(row["unknown_download"])
        proxied_total = proxied_upload + proxied_download
        direct_total = direct_upload + direct_download
        blocked_total = blocked_upload + blocked_download
        unknown_total = unknown_upload + unknown_download

        subscriptions = [
            {
                "key": sub["key"],
                "connections": int(sub["connections"]),
                "active": int(sub["active"]),
                "upload": int(sub["upload"]),
                "download": int(sub["download"]),
                "total": int(sub["total"]),
                "share": _share(int(sub["total"]), total),
                "is_proxied": sub["key"] not in (DIRECT_SUBSCRIPTION, BLOCKED_SUBSCRIPTION),
            }
            for sub in sub_rows
        ]

        return {
            "range": {"since": filters.since_ms, "until": filters.until_ms},
            "totals": {
                "upload": upload,
                "download": download,
                "total": total,
                "connections": int(row["connections"]),
                "active": int(row["active"]),
            },
            "proxied": {
                "upload": proxied_upload,
                "download": proxied_download,
                "total": proxied_total,
                "connections": int(row["proxied_connections"]),
                "nodes": int(row["proxied_nodes"]),
                "share": _share(proxied_total, total),
            },
            "direct": {
                "upload": direct_upload,
                "download": direct_download,
                "total": direct_total,
                "connections": int(row["direct_connections"]),
                "share": _share(direct_total, total),
            },
            "blocked": {
                "upload": blocked_upload,
                "download": blocked_download,
                "total": blocked_total,
                "connections": int(row["blocked_connections"]),
                "share": _share(blocked_total, total),
            },
            "unknown_app": {
                "upload": unknown_upload,
                "download": unknown_download,
                "total": unknown_total,
                "connections": int(row["unknown_connections"]),
                "share": _share(unknown_total, total),
            },
            "subscriptions": subscriptions,
        }

    # ------------------------------------------------------------------
    # 排行
    # ------------------------------------------------------------------

    def _group(
        self,
        conn: Any,
        where: str,
        params: list[Any],
        key_expr: str,
        extra_select: str = "",
        group_expr: str | None = None,
    ) -> list[dict[str, Any]]:
        extra = f", {extra_select}" if extra_select else ""
        group = group_expr or key_expr
        rows = conn.execute(
            f"""
            SELECT {key_expr} AS key{extra},
                   COUNT(*) AS connections,
                   COALESCE(SUM(active), 0) AS active,
                   COALESCE(SUM(upload_bytes), 0) AS upload,
                   COALESCE(SUM(download_bytes), 0) AS download,
                   COALESCE(SUM(upload_bytes), 0) + COALESCE(SUM(download_bytes), 0) AS total
            FROM connections
            WHERE {where}
            GROUP BY {group}
            ORDER BY total DESC, connections DESC, key ASC
            """,
            params,
        ).fetchall()
        return [dict(row) for row in rows]

    def rankings(self, filters: Filters, limit: int = 10) -> dict[str, Any]:
        if isinstance(limit, bool) or not isinstance(limit, int) or limit < 1 or limit > 100:
            raise AnalyticsError("排行条数必须在 1 到 100 之间")
        where, params = self._where(filters)
        prev_available = filters.since_ms is not None and filters.until_ms > filters.since_ms
        prev: dict[str, dict[Any, int]] = {}
        if prev_available:
            span = filters.until_ms - filters.since_ms
            prev_where, prev_params = self._where(
                _replace_window(filters, filters.since_ms - span, filters.since_ms)
            )
        with self.storage.reading() as conn:
            totals_row = conn.execute(
                f"SELECT COUNT(*) AS connections, COALESCE(SUM(upload_bytes), 0) AS upload, "
                f"COALESCE(SUM(download_bytes), 0) AS download, "
                f"COALESCE(SUM(upload_bytes), 0) + COALESCE(SUM(download_bytes), 0) AS total "
                f"FROM connections WHERE {where}",
                params,
            ).fetchone()
            subs = self._group(conn, where, params, "subscription")
            nodes = self._group(conn, where, params, "proxy_node", "subscription", "proxy_node, subscription")
            sites = self._group(conn, where, params, "site")
            apps = self._group(conn, where, params, "app")
            if prev_available:
                prev_subs = self._group(conn, prev_where, prev_params, "subscription")
                prev_nodes = self._group(
                    conn, prev_where, prev_params, "proxy_node", "subscription", "proxy_node, subscription"
                )
                prev_sites = self._group(conn, prev_where, prev_params, "site")
                prev_apps = self._group(conn, prev_where, prev_params, "app")
                prev = {
                    "subscriptions": {row["key"]: int(row["total"]) for row in prev_subs},
                    "nodes": {
                        (row["key"], row.get("subscription")): int(row["total"]) for row in prev_nodes
                    },
                    "sites": {row["key"]: int(row["total"]) for row in prev_sites},
                    "apps": {row["key"]: int(row["total"]) for row in prev_apps},
                }

        total = int(totals_row["total"])

        def finish(
            rows: list[dict[str, Any]], dim: str
        ) -> tuple[list[dict[str, Any]], dict[str, Any]]:
            prev_map = prev.get(dim) if prev_available else None
            result = []
            for item in rows[:limit]:
                item_total = int(item["total"])
                connections = int(item["connections"])
                entry: dict[str, Any] = {
                    "key": item["key"],
                    "subscription": item.get("subscription"),
                    "connections": connections,
                    "active": int(item["active"]),
                    "upload": int(item["upload"]),
                    "download": int(item["download"]),
                    "total": item_total,
                    "share": _share(item_total, total),
                    "avg_bytes": int(round(item_total / connections)) if connections > 0 else 0,
                    "prev_total": None,
                    "delta_bytes": None,
                    "delta_ratio": None,
                }
                if prev_map is not None:
                    lookup: Any = (
                        (item["key"], item.get("subscription")) if dim == "nodes" else item["key"]
                    )
                    prev_total = int(prev_map.get(lookup, 0))
                    delta_bytes = item_total - prev_total
                    entry["prev_total"] = prev_total
                    entry["delta_bytes"] = delta_bytes
                    entry["delta_ratio"] = (
                        None if prev_total <= 0 else round(delta_bytes / prev_total, 4)
                    )
                result.append(entry)
            rest = rows[limit:]
            others_upload = sum(int(r["upload"]) for r in rest)
            others_download = sum(int(r["download"]) for r in rest)
            others_total = others_upload + others_download
            others = {
                "count": len(rest),
                "connections": sum(int(r["connections"]) for r in rest),
                "upload": others_upload,
                "download": others_download,
                "total": others_total,
                "share": _share(others_total, total),
            }
            return result, others

        sub_items, sub_others = finish(subs, "subscriptions")
        node_items, node_others = finish(nodes, "nodes")
        site_items, site_others = finish(sites, "sites")
        app_items, app_others = finish(apps, "apps")

        return {
            "totals": {
                "connections": int(totals_row["connections"]),
                "upload": int(totals_row["upload"]),
                "download": int(totals_row["download"]),
                "total": total,
            },
            "subscriptions": sub_items,
            "nodes": node_items,
            "sites": site_items,
            "apps": app_items,
            "others": {
                "subscriptions": sub_others,
                "nodes": node_others,
                "sites": site_others,
                "apps": app_others,
            },
        }

    # ------------------------------------------------------------------
    # 趋势
    # ------------------------------------------------------------------

    def _window_totals(self, filters: Filters, since_ms: int | None, until_ms: int) -> dict[str, int]:
        """统计指定时间窗口内（沿用维度筛选）的上传/下载/总量与连接数。"""
        where, params = self._where(_replace_window(filters, since_ms, until_ms))
        with self.storage.reading() as conn:
            row = conn.execute(
                f"SELECT COUNT(*) AS connections, COALESCE(SUM(upload_bytes), 0) AS upload, "
                f"COALESCE(SUM(download_bytes), 0) AS download, "
                f"COALESCE(SUM(upload_bytes), 0) + COALESCE(SUM(download_bytes), 0) AS total "
                f"FROM connections WHERE {where}",
                params,
            ).fetchone()
        return {
            "upload": int(row["upload"]),
            "download": int(row["download"]),
            "total": int(row["total"]),
            "connections": int(row["connections"]),
        }

    def trend(self, filters: Filters, interval: str = "auto", compare: bool = False) -> dict[str, Any]:
        interval = (interval or "auto").lower()
        if interval not in VALID_INTERVALS:
            raise AnalyticsError(f"不支持的时间粒度：{interval}")
        where, params = self._where(filters)

        actual_since = filters.since_ms
        if actual_since is None:
            # “全部”范围从筛选后最早一条记录开始补零，保证趋势总和与总览一致。
            unbounded = _replace_window(filters, None, filters.until_ms)
            where0, params0 = self._where(unbounded)
            with self.storage.reading() as conn:
                first = conn.execute(
                    f"SELECT MIN(started_at) AS earliest FROM connections WHERE {where0}", params0
                ).fetchone()
            if first is None or first["earliest"] is None:
                return {
                    "interval": interval if interval != "auto" else "1h",
                    "requested_interval": interval,
                    "since": None,
                    "until": filters.until_ms,
                    "points": [],
                    "peak": None,
                    "compare": None,
                }
            actual_since = int(first["earliest"])

        span = max(0, filters.until_ms - actual_since)
        chosen = _auto_interval(span) if interval == "auto" else interval

        compare_data: dict[str, Any] | None = None
        if compare:
            prev_since = actual_since - span
            current_totals = self._window_totals(filters, actual_since, filters.until_ms)
            previous_totals = self._window_totals(filters, prev_since, actual_since)
            delta_bytes = current_totals["total"] - previous_totals["total"]
            delta_ratio = (
                None
                if previous_totals["total"] <= 0
                else round(delta_bytes / previous_totals["total"], 4)
            )
            compare_data = {
                "start_ms": prev_since,
                "end_ms": actual_since,
                "totals": previous_totals,
                "delta_bytes": delta_bytes,
                "delta_ratio": delta_ratio,
            }

        with self.storage.reading() as conn:
            rows = conn.execute(
                f"SELECT started_at, upload_bytes, download_bytes FROM connections WHERE {where}",
                params,
            ).fetchall()

        buckets: dict[int, list[int]] = {}
        for row in rows:
            key = _floor_local(int(row["started_at"]), chosen, self.tz)
            slot = buckets.setdefault(key, [0, 0])
            slot[0] += int(row["upload_bytes"])
            slot[1] += int(row["download_bytes"])

        start_key = _floor_local(actual_since, chosen, self.tz)
        end_key = _floor_local(filters.until_ms, chosen, self.tz)
        points: list[dict[str, int]] = []
        for key in _bucket_sequence(start_key, end_key, chosen, self.tz):
            upload, download = buckets.get(key, (0, 0))
            points.append(
                {"bucket": key, "upload": int(upload), "download": int(download), "total": int(upload) + int(download)}
            )
        if not points:
            points.append({"bucket": end_key, "upload": 0, "download": 0, "total": 0})

        peak = max(points, key=lambda p: (p["total"], p["bucket"]))
        peak_point = peak if peak["total"] > 0 else None
        return {
            "interval": chosen,
            "requested_interval": interval,
            "since": actual_since,
            "until": filters.until_ms,
            "points": points,
            "peak": peak_point,
            "compare": compare_data,
        }

    # ------------------------------------------------------------------
    # 明细 / 导出
    # ------------------------------------------------------------------

    def _validate_sort(self, sort: str, order: str) -> tuple[str, str]:
        sort = (sort or "time").lower()
        order = (order or "desc").lower()
        if sort not in SORT_COLUMNS:
            raise AnalyticsError(f"不支持的排序字段：{sort}")
        if order not in ("asc", "desc"):
            raise AnalyticsError("排序方向必须是 asc 或 desc")
        return SORT_COLUMNS[sort], order.upper()

    def details(
        self,
        filters: Filters,
        page: int = 1,
        page_size: int = 25,
        sort: str = "time",
        order: str = "desc",
    ) -> dict[str, Any]:
        expr, direction = self._validate_sort(sort, order)
        page = max(1, int(page))
        page_size = max(1, int(page_size))
        where, params = self._where(filters)

        with self.storage.reading() as conn:
            total = int(conn.execute(f"SELECT COUNT(*) FROM connections WHERE {where}", params).fetchone()[0])
            pages = max(1, math.ceil(total / page_size))
            current = min(page, pages)
            offset = (current - 1) * page_size
            rows = conn.execute(
                f"""
                SELECT started_at, app, site, proxy_node, subscription, upload_bytes, download_bytes,
                       active, ended_at, last_seen_at, network, connection_type, rule
                FROM connections
                WHERE {where}
                ORDER BY {expr} {direction}, started_at DESC, id ASC
                LIMIT ? OFFSET ?
                """,
                [*params, page_size, offset],
            ).fetchall()

        items = [
            {
                "started_at": int(row["started_at"]),
                "app": row["app"],
                "site": row["site"],
                "proxy_node": row["proxy_node"],
                "subscription": row["subscription"],
                "upload": int(row["upload_bytes"]),
                "download": int(row["download_bytes"]),
                "total": int(row["upload_bytes"]) + int(row["download_bytes"]),
                "active": bool(row["active"]),
                "ended_at": int(row["ended_at"]) if row["ended_at"] is not None else None,
                "last_seen_at": int(row["last_seen_at"]),
                "network": row["network"],
                "connection_type": row["connection_type"],
                "rule": row["rule"],
            }
            for row in rows
        ]
        return {
            "items": items,
            "total": total,
            "page": current,
            "page_size": page_size,
            "pages": pages,
            "sort": sort.lower(),
            "order": order.lower(),
        }

    def export_csv(self, filters: Filters, sort: str = "time", order: str = "desc") -> str:
        expr, direction = self._validate_sort(sort, order)
        where, params = self._where(filters)
        with self.storage.reading() as conn:
            rows = conn.execute(
                f"""
                SELECT started_at, app, site, proxy_node, subscription, upload_bytes, download_bytes,
                       active, ended_at, network, connection_type, rule
                FROM connections
                WHERE {where}
                ORDER BY {expr} {direction}, started_at DESC, id ASC
                """,
                params,
            ).fetchall()

        buffer = io.StringIO(newline="")
        writer = csv.writer(buffer)
        writer.writerow(
            [
                "时间",
                "应用/工具",
                "访问网站",
                "代理节点",
                "订阅",
                "上传(字节)",
                "下载(字节)",
                "合计(字节)",
                "状态",
                "网络",
                "连接类型",
                "规则",
                "结束时间",
            ]
        )
        for row in rows:
            upload, download = int(row["upload_bytes"]), int(row["download_bytes"])
            writer.writerow(
                [
                    _iso_local(int(row["started_at"]), self.tz),
                    _csv_safe(row["app"]),
                    _csv_safe(row["site"]),
                    _csv_safe(row["proxy_node"]),
                    _csv_safe(row["subscription"]),
                    upload,
                    download,
                    upload + download,
                    "活跃" if row["active"] else "已结束",
                    _csv_safe(row["network"]),
                    _csv_safe(row["connection_type"]),
                    _csv_safe(row["rule"]),
                    _iso_local(int(row["ended_at"]), self.tz) if row["ended_at"] is not None else "",
                ]
            )
        return buffer.getvalue()

    # ------------------------------------------------------------------
    # 日报 / 周报
    # ------------------------------------------------------------------

    def report(self, kind: str = "day", anchor: str | None = None, top_n: int = 5) -> dict[str, Any]:
        """按本地时区生成自然日 / 自然周流量报表（周一为一周起点），并附上一周期环比。"""
        if isinstance(top_n, bool) or not isinstance(top_n, int) or top_n < 1 or top_n > 20:
            raise AnalyticsError("报表 TopN 必须在 1 到 20 之间")
        kind = (kind or "day").strip().lower()
        label, start_ms, end_ms = resolve_period(kind, anchor, self.tz)
        span = end_ms - start_ms
        current_filters = Filters(since_ms=start_ms, until_ms=end_ms, range_key="custom")
        previous_filters = Filters(since_ms=start_ms - span, until_ms=start_ms, range_key="custom")
        current = self.overview(current_filters)
        previous = self.overview(previous_filters)
        rankings = self.rankings(current_filters, top_n)

        def totals_of(overview: dict[str, Any]) -> dict[str, int]:
            item = overview["totals"]
            return {
                "upload": item["upload"],
                "download": item["download"],
                "total": item["total"],
                "connections": item["connections"],
            }

        cur_totals = totals_of(current)
        prev_totals = totals_of(previous)
        delta_bytes = cur_totals["total"] - prev_totals["total"]
        delta_ratio = (
            None if prev_totals["total"] <= 0 else round(delta_bytes / prev_totals["total"], 4)
        )
        return {
            "kind": kind,
            "label": label,
            "period": {
                "kind": kind,
                "label": label,
                "start_ms": start_ms,
                "end_ms": end_ms,
                "start": _iso_local(start_ms, self.tz),
                "end": _iso_local(end_ms, self.tz),
                "timezone": str(self.tz),
            },
            "totals": cur_totals,
            "compare": {
                "start_ms": start_ms - span,
                "end_ms": start_ms,
                "totals": prev_totals,
                "delta_bytes": delta_bytes,
                "delta_ratio": delta_ratio,
            },
            "subscriptions": [
                {
                    "key": item["key"],
                    "upload": item["upload"],
                    "download": item["download"],
                    "total": item["total"],
                    "connections": item["connections"],
                    "share": item["share"],
                }
                for item in current["subscriptions"]
            ],
            "apps": rankings["apps"],
            "sites": rankings["sites"],
            "nodes": rankings["nodes"],
            "generated_at": int(time.time() * 1000),
        }

    # ------------------------------------------------------------------
    # 下拉筛选项
    # ------------------------------------------------------------------

    def options(self) -> dict[str, list[dict[str, Any]]]:
        def distinct(column: str, limit: int | None = None) -> list[dict[str, Any]]:
            sql = (
                f"SELECT {column} AS value, COALESCE(SUM(upload_bytes), 0) + COALESCE(SUM(download_bytes), 0) AS total "
                f"FROM connections GROUP BY {column} ORDER BY total DESC, value ASC"
            )
            params: list[Any] = []
            if limit is not None:
                sql += " LIMIT ?"
                params.append(limit)
            with self.storage.reading() as conn:
                rows = conn.execute(sql, params).fetchall()
            return [{"value": row["value"], "total": int(row["total"])} for row in rows]

        return {
            "subscriptions": distinct("subscription", 100),
            "nodes": distinct("proxy_node", 200),
            "sites": distinct("site", 300),
            "apps": distinct("app", 200),
        }


# ---------------------------------------------------------------------------
# 日报 / 周报：周期解析与渲染（Markdown / CSV）
# ---------------------------------------------------------------------------

REPORT_KINDS = ("day", "week")


def resolve_period(kind: str, anchor: str | None, tz: tzinfo) -> tuple[str, int, int]:
    """把 day / week + 锚点日期（YYYY-MM-DD，默认今天）解析为本地自然周期 [start_ms, end_ms)。"""
    kind = (kind or "day").strip().lower()
    if kind not in REPORT_KINDS:
        raise AnalyticsError(f"不支持的报表周期：{kind}（仅支持 day / week）")
    day: date | None = None
    if anchor is not None and str(anchor).strip():
        text = str(anchor).strip()
        try:
            day = date.fromisoformat(text)
        except ValueError as exc:
            raise AnalyticsError(f"无法解析日期参数：{anchor}（应为 YYYY-MM-DD）") from exc
    if day is None:
        day = datetime.now(tz).date()
    if kind == "day":
        start_day = day
        end_day = day + timedelta(days=1)
        label = start_day.isoformat()
    else:
        start_day = day - timedelta(days=day.weekday())
        end_day = start_day + timedelta(days=7)
        iso = start_day.isocalendar()
        label = f"{iso[0]}-W{iso[1]:02d}"
    start = datetime(start_day.year, start_day.month, start_day.day, tzinfo=tz)
    end = datetime(end_day.year, end_day.month, end_day.day, tzinfo=tz)
    return label, int(start.timestamp() * 1000), int(end.timestamp() * 1000)


def _format_bytes(value: Any) -> str:
    number = float(value or 0)
    units = ["B", "KB", "MB", "GB", "TB"]
    idx = 0
    while number >= 1024 and idx < len(units) - 1:
        number /= 1024.0
        idx += 1
    return f"{number:.0f} {units[idx]}" if idx == 0 else f"{number:.2f} {units[idx]}"


def _md_cell(value: Any) -> str:
    return str(value if value is not None else "").replace("|", "\\|").replace("\n", " ")


def _md_rank_table(title: str, key_label: str, rows: list[dict[str, Any]]) -> list[str]:
    lines = [
        f"## {title}",
        "",
        f"| {key_label} | 总量 | 上传 | 下载 | 占比 | 连接数 |",
        "| --- | ---: | ---: | ---: | ---: | ---: |",
    ]
    if not rows:
        lines.append(f"| （无数据） | 0 B | 0 B | 0 B | — | 0 |")
    for item in rows:
        share = item.get("share")
        share_text = f"{float(share) * 100:.1f}%" if isinstance(share, (int, float)) else "—"
        lines.append(
            f"| {_md_cell(item.get('key', ''))} | {_format_bytes(item.get('total'))} | "
            f"{_format_bytes(item.get('upload'))} | {_format_bytes(item.get('download'))} | "
            f"{share_text} | {int(item.get('connections') or 0)} |"
        )
    lines.append("")
    return lines


def render_report_markdown(report: dict[str, Any]) -> str:
    """把 report() 结果渲染为 Markdown 文本。"""
    kind = report.get("kind")
    title = "流量周报" if kind == "week" else "流量日报"
    period = report.get("period") or {}
    totals = report.get("totals") or {}
    compare = report.get("compare") or {}
    delta_bytes = int(compare.get("delta_bytes") or 0)
    ratio = compare.get("delta_ratio")
    if ratio is None:
        compare_text = "上一周期无数据"
    else:
        sign = "+" if delta_bytes >= 0 else "-"
        compare_text = f"较上一周期 {sign}{abs(float(ratio)) * 100:.1f}%（{sign}{_format_bytes(abs(delta_bytes))}）"
    lines = [
        f"# {title} · {report.get('label', '')}",
        "",
        f"- 统计区间：{period.get('start', '')} ~ {period.get('end', '')}（{period.get('timezone', '')}）",
        f"- 总流量：{_format_bytes(totals.get('total'))}（上传 {_format_bytes(totals.get('upload'))} / "
        f"下载 {_format_bytes(totals.get('download'))}，连接 {int(totals.get('connections') or 0)} 条）",
        f"- 环比：{compare_text}",
        "",
    ]
    lines += _md_rank_table("订阅用量", "订阅", list(report.get("subscriptions") or []))
    lines += _md_rank_table("应用 Top", "应用", list(report.get("apps") or []))
    lines += _md_rank_table("网站 Top", "网站", list(report.get("sites") or []))
    lines += _md_rank_table("节点 Top", "节点", list(report.get("nodes") or []))
    lines.append("> 由 Clash Verge 流量监控自动生成；统计口径与看板一致（按连接建立时间归属）。")
    return "\n".join(lines) + "\n"


def render_report_csv(report: dict[str, Any]) -> str:
    """把 report() 结果渲染为便于表格软件处理的 CSV（section 列区分区块）。"""
    buffer = io.StringIO()
    writer = csv.writer(buffer, lineterminator="\n")
    writer.writerow(
        ["section", "name", "upload_bytes", "download_bytes", "total_bytes", "connections", "share"]
    )
    totals = report.get("totals") or {}
    writer.writerow(
        [
            "totals",
            _csv_safe(str(report.get("label", ""))),
            totals.get("upload", 0),
            totals.get("download", 0),
            totals.get("total", 0),
            totals.get("connections", 0),
            "",
        ]
    )
    compare = report.get("compare") or {}
    prev = compare.get("totals") or {}
    writer.writerow(
        [
            "previous_totals",
            _csv_safe(f"{report.get('label', '')} 上一周期"),
            prev.get("upload", 0),
            prev.get("download", 0),
            prev.get("total", 0),
            prev.get("connections", 0),
            compare.get("delta_ratio") if compare.get("delta_ratio") is not None else "",
        ]
    )
    for section in ("subscriptions", "apps", "sites", "nodes"):
        for item in report.get(section) or []:
            writer.writerow(
                [
                    section,
                    _csv_safe(str(item.get("key", ""))),
                    item.get("upload", 0),
                    item.get("download", 0),
                    item.get("total", 0),
                    item.get("connections", 0),
                    item.get("share", ""),
                ]
            )
    return buffer.getvalue()

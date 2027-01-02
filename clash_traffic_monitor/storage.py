"""SQLite 持久化：连接元数据、累计流量与运行状态。"""
from __future__ import annotations

import json
import sqlite3
import threading
import time
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Iterable, Iterator

from .models import ObservedConnection

SCHEMA_VERSION = 2
NODE_DELAY_RETENTION_DAYS = 7


class StorageError(RuntimeError):
    """本地数据库不可用或写入失败。"""


@dataclass(frozen=True)
class SyncResult:
    observed: int
    inserted: int
    closed: int


@dataclass(frozen=True)
class StorageStats:
    total_connections: int
    active_connections: int
    earliest_started_at: int | None
    latest_started_at: int | None
    file_size: int


_SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS connections (
    id               TEXT PRIMARY KEY,
    started_at       INTEGER NOT NULL,
    first_seen_at    INTEGER NOT NULL,
    last_seen_at     INTEGER NOT NULL,
    ended_at         INTEGER,
    active           INTEGER NOT NULL DEFAULT 1 CHECK (active IN (0, 1)),
    app              TEXT NOT NULL,
    site             TEXT NOT NULL,
    proxy_node       TEXT NOT NULL,
    proxy_group      TEXT NOT NULL DEFAULT '',
    subscription     TEXT NOT NULL,
    network          TEXT NOT NULL DEFAULT '',
    connection_type  TEXT NOT NULL DEFAULT '',
    rule             TEXT NOT NULL DEFAULT '',
    chains_json      TEXT NOT NULL DEFAULT '[]',
    upload_bytes     INTEGER NOT NULL DEFAULT 0 CHECK (upload_bytes >= 0),
    download_bytes   INTEGER NOT NULL DEFAULT 0 CHECK (download_bytes >= 0),
    updated_at       INTEGER NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_connections_started ON connections (started_at);
CREATE INDEX IF NOT EXISTS idx_connections_subscription ON connections (subscription);
CREATE INDEX IF NOT EXISTS idx_connections_node ON connections (proxy_node);
CREATE INDEX IF NOT EXISTS idx_connections_site ON connections (site);
CREATE INDEX IF NOT EXISTS idx_connections_app ON connections (app);
CREATE INDEX IF NOT EXISTS idx_connections_active_seen ON connections (active, last_seen_at);

CREATE TABLE IF NOT EXISTS meta (
    key         TEXT PRIMARY KEY,
    value       TEXT NOT NULL,
    updated_at  INTEGER NOT NULL
);

CREATE TABLE IF NOT EXISTS guard_events (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    at_ms       INTEGER NOT NULL,
    kind        TEXT NOT NULL,
    ok          INTEGER NOT NULL CHECK (ok IN (0, 1)),
    code        TEXT NOT NULL DEFAULT '',
    message     TEXT NOT NULL,
    detail_json TEXT NOT NULL DEFAULT '{}'
);
CREATE INDEX IF NOT EXISTS idx_guard_events_at ON guard_events (at_ms);

CREATE TABLE IF NOT EXISTS subscription_snapshots (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    uid         TEXT NOT NULL,
    at_ms       INTEGER NOT NULL,
    used        INTEGER NOT NULL CHECK (used >= 0),
    total       INTEGER NOT NULL CHECK (total >= 0),
    expire      INTEGER NOT NULL DEFAULT 0,
    UNIQUE(uid, at_ms)
);
CREATE INDEX IF NOT EXISTS idx_sub_snapshots_uid_at ON subscription_snapshots (uid, at_ms);

CREATE TABLE IF NOT EXISTS notifications (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    at_ms       INTEGER NOT NULL,
    kind        TEXT NOT NULL,
    level       TEXT NOT NULL DEFAULT 'info' CHECK (level IN ('info', 'warn', 'err')),
    title       TEXT NOT NULL,
    message     TEXT NOT NULL,
    dedupe_key  TEXT NOT NULL DEFAULT ''
);
CREATE INDEX IF NOT EXISTS idx_notifications_at ON notifications (at_ms);
CREATE INDEX IF NOT EXISTS idx_notifications_dedupe ON notifications (dedupe_key, at_ms);

CREATE TABLE IF NOT EXISTS node_delays (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    at_ms       INTEGER NOT NULL,
    node        TEXT NOT NULL,
    group_name  TEXT NOT NULL DEFAULT '',
    delay_ms    INTEGER NOT NULL CHECK (delay_ms >= -1),
    UNIQUE(at_ms, node, group_name)
);
CREATE INDEX IF NOT EXISTS idx_node_delays_at ON node_delays (at_ms);
CREATE INDEX IF NOT EXISTS idx_node_delays_node_at ON node_delays (node, at_ms);
"""

_UPSERT_SQL = """
INSERT INTO connections (
    id, started_at, first_seen_at, last_seen_at, ended_at, active,
    app, site, proxy_node, proxy_group, subscription, network,
    connection_type, rule, chains_json, upload_bytes, download_bytes, updated_at
) VALUES (?, ?, ?, ?, NULL, 1, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
ON CONFLICT(id) DO UPDATE SET
    started_at      = MIN(connections.started_at, excluded.started_at),
    last_seen_at    = excluded.last_seen_at,
    ended_at        = NULL,
    active          = 1,
    app             = excluded.app,
    site            = excluded.site,
    proxy_node      = excluded.proxy_node,
    proxy_group     = excluded.proxy_group,
    subscription    = excluded.subscription,
    network         = excluded.network,
    connection_type = excluded.connection_type,
    rule            = excluded.rule,
    chains_json     = excluded.chains_json,
    upload_bytes    = MAX(connections.upload_bytes, excluded.upload_bytes),
    download_bytes  = MAX(connections.download_bytes, excluded.download_bytes),
    updated_at      = excluded.updated_at
"""


def _now_ms() -> int:
    return int(time.time() * 1000)


class Storage:
    """线程安全（单进程内）的 SQLite 封装。

    WAL 模式允许采集进程与看板进程同时访问同一数据库文件。
    """

    def __init__(self, db_path: str | Path):
        self.path = Path(db_path).expanduser()
        self._lock = threading.RLock()
        self._conn: sqlite3.Connection | None = None
        self._open()

    def _open(self) -> None:
        try:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            conn = sqlite3.connect(str(self.path), timeout=5.0, check_same_thread=False)
        except (OSError, sqlite3.Error) as exc:
            raise StorageError(f"无法打开数据库 {self.path}：{exc}") from exc
        try:
            conn.row_factory = sqlite3.Row
            conn.execute("PRAGMA journal_mode=WAL")
            conn.execute("PRAGMA synchronous=NORMAL")
            conn.execute("PRAGMA busy_timeout=5000")
            conn.execute("PRAGMA foreign_keys=ON")
            self._conn = conn
            self._migrate()
        except StorageError:
            conn.close()
            raise
        except sqlite3.Error as exc:
            conn.close()
            raise StorageError(f"数据库初始化失败（{self.path}）：{exc}") from exc

    def _migrate(self) -> None:
        assert self._conn is not None
        with self._conn:
            self._conn.executescript(_SCHEMA_SQL)
            row = self._conn.execute("SELECT value FROM meta WHERE key = 'schema_version'").fetchone()
            if row is None:
                self._conn.execute(
                    "INSERT INTO meta (key, value, updated_at) VALUES ('schema_version', ?, ?)",
                    (json.dumps(SCHEMA_VERSION), _now_ms()),
                )
            else:
                try:
                    version = int(json.loads(row["value"]))
                except (TypeError, ValueError, json.JSONDecodeError):
                    version = 0
                if version > SCHEMA_VERSION:
                    raise StorageError(f"数据库结构版本 {version} 高于当前程序支持的版本 {SCHEMA_VERSION}")
                if version < SCHEMA_VERSION:
                    self._conn.execute(
                        "UPDATE meta SET value = ?, updated_at = ? WHERE key = 'schema_version'",
                        (json.dumps(SCHEMA_VERSION), _now_ms()),
                    )

    def close(self) -> None:
        with self._lock:
            if self._conn is not None:
                try:
                    self._conn.close()
                finally:
                    self._conn = None

    @contextmanager
    def reading(self) -> Iterator[sqlite3.Connection]:
        """在持锁状态下提供只读查询连接，供统计分析模块使用。"""
        with self._lock:
            if self._conn is None:
                raise StorageError("数据库已关闭")
            yield self._conn

    def ping(self) -> bool:
        with self.reading() as conn:
            conn.execute("SELECT 1").fetchone()
        return True

    # ------------------------------------------------------------------
    # 连接记录写入
    # ------------------------------------------------------------------

    def sync_snapshot(self, observed: Iterable[ObservedConnection], now_ms: int) -> SyncResult:
        """写入一次完整快照：新增/更新仍活跃的连接，并把消失的连接标记为已结束。"""
        snapshot: dict[str, ObservedConnection] = {}
        for item in observed:
            if item.id and (item.upload_bytes + item.download_bytes) > 0:
                snapshot[item.id] = item
        items = list(snapshot.values())
        now_ms = int(now_ms)
        with self._lock:
            if self._conn is None:
                raise StorageError("数据库已关闭")
            conn = self._conn
            try:
                with conn:
                    before = int(conn.execute("SELECT COUNT(*) FROM connections").fetchone()[0])
                    rows = [
                        (
                            item.id,
                            int(item.started_at),
                            now_ms,
                            int(item.last_seen_at),
                            item.app,
                            item.site,
                            item.proxy_node,
                            item.proxy_group,
                            item.subscription,
                            item.network,
                            item.connection_type,
                            item.rule,
                            json.dumps(list(item.chains), ensure_ascii=False),
                            int(item.upload_bytes),
                            int(item.download_bytes),
                            now_ms,
                        )
                        for item in items
                    ]
                    if rows:
                        conn.executemany(_UPSERT_SQL, rows)
                    observed_ids = set(snapshot)
                    active_rows = conn.execute("SELECT id FROM connections WHERE active = 1").fetchall()
                    closed_ids = [row["id"] for row in active_rows if row["id"] not in observed_ids]
                    if closed_ids:
                        conn.executemany(
                            "UPDATE connections SET active = 0, ended_at = last_seen_at, updated_at = ? "
                            "WHERE id = ? AND active = 1",
                            [(now_ms, cid) for cid in closed_ids],
                        )
                    after = int(conn.execute("SELECT COUNT(*) FROM connections").fetchone()[0])
            except sqlite3.Error as exc:
                raise StorageError(f"写入连接记录失败：{exc}") from exc
        return SyncResult(observed=len(items), inserted=after - before, closed=len(closed_ids))

    def close_stale_active(self, now_ms: int | None = None) -> int:
        """把所有仍标记为 active 的记录置为已结束（用于启动恢复/采集器干净退出）。"""
        now_ms = _now_ms() if now_ms is None else int(now_ms)
        with self._lock:
            if self._conn is None:
                raise StorageError("数据库已关闭")
            try:
                with self._conn:
                    cursor = self._conn.execute(
                        "UPDATE connections SET active = 0, ended_at = last_seen_at, updated_at = ? WHERE active = 1",
                        (now_ms,),
                    )
                    return int(cursor.rowcount)
            except sqlite3.Error as exc:
                raise StorageError(f"更新连接状态失败：{exc}") from exc

    def prune(self, retention_days: int, now_ms: int | None = None) -> int:
        """清理超过保留期且已结束的记录。retention_days<=0 表示不清理。"""
        if retention_days <= 0:
            return 0
        now_ms = _now_ms() if now_ms is None else int(now_ms)
        cutoff = now_ms - int(retention_days) * 86_400_000
        with self._lock:
            if self._conn is None:
                raise StorageError("数据库已关闭")
            try:
                with self._conn:
                    cursor = self._conn.execute(
                        "DELETE FROM connections WHERE active = 0 AND last_seen_at < ?", (cutoff,)
                    )
                    self._conn.execute("DELETE FROM guard_events WHERE at_ms < ?", (cutoff,))
                    self._conn.execute("DELETE FROM subscription_snapshots WHERE at_ms < ?", (cutoff,))
                    self._conn.execute("DELETE FROM notifications WHERE at_ms < ?", (cutoff,))
                    self._conn.execute(
                        "DELETE FROM notifications WHERE id NOT IN "
                        "(SELECT id FROM notifications ORDER BY id DESC LIMIT 500)"
                    )
                    self._conn.execute(
                        "DELETE FROM node_delays WHERE at_ms < ?",
                        (now_ms - NODE_DELAY_RETENTION_DAYS * 86_400_000,),
                    )
                    return int(cursor.rowcount)
            except sqlite3.Error as exc:
                raise StorageError(f"清理历史记录失败：{exc}") from exc

    # ------------------------------------------------------------------
    # 运行状态 meta
    # ------------------------------------------------------------------

    def set_meta_many(self, values: dict[str, Any], now_ms: int | None = None) -> None:
        now_ms = _now_ms() if now_ms is None else int(now_ms)
        rows = [(str(k), json.dumps(v, ensure_ascii=False), now_ms) for k, v in values.items()]
        if not rows:
            return
        with self._lock:
            if self._conn is None:
                raise StorageError("数据库已关闭")
            try:
                with self._conn:
                    self._conn.executemany(
                        "INSERT INTO meta (key, value, updated_at) VALUES (?, ?, ?) "
                        "ON CONFLICT(key) DO UPDATE SET value = excluded.value, updated_at = excluded.updated_at",
                        rows,
                    )
            except sqlite3.Error as exc:
                raise StorageError(f"写入运行状态失败：{exc}") from exc

    def set_meta(self, key: str, value: Any, now_ms: int | None = None) -> None:
        self.set_meta_many({key: value}, now_ms=now_ms)

    def get_meta(self, key: str, default: Any = None) -> Any:
        with self.reading() as conn:
            row = conn.execute("SELECT value FROM meta WHERE key = ?", (key,)).fetchone()
        if row is None:
            return default
        try:
            return json.loads(row["value"])
        except (TypeError, json.JSONDecodeError):
            return default

    def get_all_meta(self) -> dict[str, Any]:
        with self.reading() as conn:
            rows = conn.execute("SELECT key, value FROM meta").fetchall()
        result: dict[str, Any] = {}
        for row in rows:
            try:
                result[row["key"]] = json.loads(row["value"])
            except (TypeError, json.JSONDecodeError):
                continue
        return result

    # ------------------------------------------------------------------
    # 代理守护事件
    # ------------------------------------------------------------------

    def add_guard_event(
        self,
        kind: str,
        ok: bool,
        code: str,
        message: str,
        detail: dict[str, Any] | None = None,
        now_ms: int | None = None,
    ) -> int:
        """记录一次代理守护操作（仅动作类型、结果与节点等元数据，不含敏感信息）。"""
        at_ms = _now_ms() if now_ms is None else int(now_ms)
        try:
            detail_json = json.dumps(detail or {}, ensure_ascii=False, sort_keys=True)
        except (TypeError, ValueError):
            detail_json = "{}"
        with self._lock:
            if self._conn is None:
                raise StorageError("数据库已关闭")
            try:
                with self._conn:
                    cursor = self._conn.execute(
                        "INSERT INTO guard_events (at_ms, kind, ok, code, message, detail_json) "
                        "VALUES (?, ?, ?, ?, ?, ?)",
                        (at_ms, str(kind), 1 if ok else 0, str(code or ""), str(message), detail_json),
                    )
                    return int(cursor.lastrowid)
            except sqlite3.Error as exc:
                raise StorageError(f"写入代理守护记录失败：{exc}") from exc

    def recent_guard_events(self, limit: int = 10) -> list[dict[str, Any]]:
        """返回最近的代理守护事件（新 → 旧）。"""
        size = max(1, min(100, int(limit)))
        with self.reading() as conn:
            rows = conn.execute(
                "SELECT id, at_ms, kind, ok, code, message, detail_json FROM guard_events "
                "ORDER BY id DESC LIMIT ?",
                (size,),
            ).fetchall()
        events: list[dict[str, Any]] = []
        for row in rows:
            try:
                detail = json.loads(row["detail_json"]) if row["detail_json"] else {}
            except (TypeError, json.JSONDecodeError):
                detail = {}
            if not isinstance(detail, dict):
                detail = {}
            events.append(
                {
                    "id": int(row["id"]),
                    "at_ms": int(row["at_ms"]),
                    "kind": str(row["kind"]),
                    "ok": bool(row["ok"]),
                    "code": str(row["code"] or ""),
                    "message": str(row["message"]),
                    "detail": detail,
                }
            )
        return events

    # ------------------------------------------------------------------
    # 订阅流量快照
    # ------------------------------------------------------------------

    def add_subscription_snapshots(
        self, rows: Iterable[tuple[str, int, int, int]], at_ms: int | None = None
    ) -> int:
        """记录订阅流量快照 (uid, used, total, expire)；同一 uid + 毫秒时间只保留一条。"""
        ts = _now_ms() if at_ms is None else int(at_ms)
        payload = [
            (str(uid), ts, max(0, int(used)), max(0, int(total)), max(0, int(expire)))
            for uid, used, total, expire in rows
        ]
        if not payload:
            return 0
        with self._lock:
            if self._conn is None:
                raise StorageError("数据库已关闭")
            try:
                with self._conn:
                    before = int(self._conn.execute("SELECT COUNT(*) FROM subscription_snapshots").fetchone()[0])
                    self._conn.executemany(
                        "INSERT OR IGNORE INTO subscription_snapshots (uid, at_ms, used, total, expire) "
                        "VALUES (?, ?, ?, ?, ?)",
                        payload,
                    )
                    after = int(self._conn.execute("SELECT COUNT(*) FROM subscription_snapshots").fetchone()[0])
                    return after - before
            except sqlite3.Error as exc:
                raise StorageError(f"写入订阅流量快照失败：{exc}") from exc

    def subscription_snapshots(
        self, since_ms: int | None = None, uid: str | None = None, limit: int = 5000
    ) -> list[dict[str, Any]]:
        """按时间升序返回订阅流量快照。"""
        size = max(1, min(20000, int(limit)))
        clauses: list[str] = []
        params: list[Any] = []
        if since_ms is not None:
            clauses.append("at_ms >= ?")
            params.append(int(since_ms))
        if uid is not None:
            clauses.append("uid = ?")
            params.append(str(uid))
        where = (" WHERE " + " AND ".join(clauses)) if clauses else ""
        sql = (
            "SELECT uid, at_ms, used, total, expire FROM subscription_snapshots"
            + where
            + " ORDER BY at_ms ASC, id ASC LIMIT ?"
        )
        params.append(size)
        with self.reading() as conn:
            rows = conn.execute(sql, params).fetchall()
        return [
            {
                "uid": str(row["uid"]),
                "at_ms": int(row["at_ms"]),
                "used": int(row["used"]),
                "total": int(row["total"]),
                "expire": int(row["expire"]),
            }
            for row in rows
        ]

    # ------------------------------------------------------------------
    # 节点延迟采样（保留 7 天）
    # ------------------------------------------------------------------

    def add_node_delays(
        self, rows: Iterable[tuple[str, str, int]], at_ms: int | None = None
    ) -> int:
        """记录一轮节点延迟采样 (node, group_name, delay_ms)；delay_ms=-1 表示测速超时/失败。

        写入时顺带清理超过 7 天的旧样本，使延迟历史始终只保留最近 NODE_DELAY_RETENTION_DAYS 天。
        """
        ts = _now_ms() if at_ms is None else int(at_ms)
        payload: list[tuple[str, str, int, int]] = []
        seen: set[tuple[str, str]] = set()
        for node, group_name, delay_ms in rows:
            name = str(node or "").strip()
            if not name:
                continue
            group = str(group_name or "").strip()
            key = (name, group)
            if key in seen:
                continue
            seen.add(key)
            try:
                delay = int(delay_ms)
            except (TypeError, ValueError):
                delay = -1
            payload.append((ts, name, group, max(-1, delay)))
        if not payload:
            return 0
        with self._lock:
            if self._conn is None:
                raise StorageError("数据库已关闭")
            try:
                with self._conn:
                    before = int(self._conn.execute("SELECT COUNT(*) FROM node_delays").fetchone()[0])
                    self._conn.executemany(
                        "INSERT OR IGNORE INTO node_delays (at_ms, node, group_name, delay_ms) "
                        "VALUES (?, ?, ?, ?)",
                        payload,
                    )
                    self._conn.execute(
                        "DELETE FROM node_delays WHERE at_ms < ?",
                        (ts - NODE_DELAY_RETENTION_DAYS * 86_400_000,),
                    )
                    after = int(self._conn.execute("SELECT COUNT(*) FROM node_delays").fetchone()[0])
                    return max(0, after - before)
            except sqlite3.Error as exc:
                raise StorageError(f"写入节点延迟采样失败：{exc}") from exc

    def node_delay_samples(
        self,
        since_ms: int | None = None,
        until_ms: int | None = None,
        *,
        node: str | None = None,
        group_name: str | None = None,
        limit: int = 50_000,
    ) -> list[dict[str, Any]]:
        """按时间升序返回节点延迟样本。"""
        size = max(1, min(100_000, int(limit)))
        clauses: list[str] = []
        params: list[Any] = []
        if since_ms is not None:
            clauses.append("at_ms >= ?")
            params.append(int(since_ms))
        if until_ms is not None:
            clauses.append("at_ms <= ?")
            params.append(int(until_ms))
        if node is not None:
            clauses.append("node = ?")
            params.append(str(node))
        if group_name is not None:
            clauses.append("group_name = ?")
            params.append(str(group_name))
        where = (" WHERE " + " AND ".join(clauses)) if clauses else ""
        sql = (
            "SELECT at_ms, node, group_name, delay_ms FROM node_delays"
            + where
            + " ORDER BY at_ms ASC, id ASC LIMIT ?"
        )
        params.append(size)
        with self.reading() as conn:
            rows = conn.execute(sql, params).fetchall()
        return [
            {
                "at_ms": int(row["at_ms"]),
                "node": str(row["node"]),
                "group_name": str(row["group_name"]),
                "delay_ms": int(row["delay_ms"]),
            }
            for row in rows
        ]

    def latest_node_delays(self, since_ms: int | None = None) -> dict[str, dict[str, Any]]:
        """返回每个节点最近一次延迟采样 {node: {at_ms, delay_ms}}，供优先地区选点使用。"""
        clauses = []
        params: list[Any] = []
        if since_ms is not None:
            clauses.append("at_ms >= ?")
            params.append(int(since_ms))
        where = (" WHERE " + " AND ".join(clauses)) if clauses else ""
        sql = (
            "SELECT d.node, d.at_ms, d.delay_ms FROM node_delays d "
            "JOIN (SELECT node, MAX(at_ms) AS max_at FROM node_delays" + where + " GROUP BY node) m "
            "ON d.node = m.node AND d.at_ms = m.max_at"
        )
        with self.reading() as conn:
            rows = conn.execute(sql, params).fetchall()
        result: dict[str, dict[str, Any]] = {}
        for row in rows:
            result[str(row["node"])] = {
                "at_ms": int(row["at_ms"]),
                "delay_ms": int(row["delay_ms"]),
            }
        return result

    def prune_node_delays(self, now_ms: int | None = None) -> int:
        """清理超过 7 天的节点延迟样本，返回删除条数。"""
        now = _now_ms() if now_ms is None else int(now_ms)
        with self._lock:
            if self._conn is None:
                raise StorageError("数据库已关闭")
            try:
                with self._conn:
                    cursor = self._conn.execute(
                        "DELETE FROM node_delays WHERE at_ms < ?",
                        (now - NODE_DELAY_RETENTION_DAYS * 86_400_000,),
                    )
                    return int(cursor.rowcount)
            except sqlite3.Error as exc:
                raise StorageError(f"清理节点延迟历史失败：{exc}") from exc

    # ------------------------------------------------------------------
    # 提醒记录
    # ------------------------------------------------------------------

    def add_notification(
        self,
        kind: str,
        level: str,
        title: str,
        message: str,
        dedupe_key: str = "",
        at_ms: int | None = None,
    ) -> dict[str, Any]:
        ts = _now_ms() if at_ms is None else int(at_ms)
        safe_level = level if level in ("info", "warn", "err") else "info"
        with self._lock:
            if self._conn is None:
                raise StorageError("数据库已关闭")
            try:
                with self._conn:
                    cursor = self._conn.execute(
                        "INSERT INTO notifications (at_ms, kind, level, title, message, dedupe_key) "
                        "VALUES (?, ?, ?, ?, ?, ?)",
                        (ts, str(kind), safe_level, str(title), str(message), str(dedupe_key or "")),
                    )
                    new_id = int(cursor.lastrowid)
            except sqlite3.Error as exc:
                raise StorageError(f"写入提醒记录失败：{exc}") from exc
        return {
            "id": new_id,
            "at_ms": ts,
            "kind": str(kind),
            "level": safe_level,
            "title": str(title),
            "message": str(message),
        }

    def recent_notifications(self, limit: int = 20) -> list[dict[str, Any]]:
        """返回最近的提醒（新 → 旧），不包含内部去重键。"""
        size = max(1, min(200, int(limit)))
        with self.reading() as conn:
            rows = conn.execute(
                "SELECT id, at_ms, kind, level, title, message FROM notifications "
                "ORDER BY id DESC LIMIT ?",
                (size,),
            ).fetchall()
        return [
            {
                "id": int(row["id"]),
                "at_ms": int(row["at_ms"]),
                "kind": str(row["kind"]),
                "level": str(row["level"]),
                "title": str(row["title"]),
                "message": str(row["message"]),
            }
            for row in rows
        ]

    def last_notification_at(self, dedupe_key: str) -> int | None:
        if not dedupe_key:
            return None
        with self.reading() as conn:
            row = conn.execute(
                "SELECT MAX(at_ms) AS latest FROM notifications WHERE dedupe_key = ?", (str(dedupe_key),)
            ).fetchone()
        if row is None or row["latest"] is None:
            return None
        return int(row["latest"])

    # ------------------------------------------------------------------
    # 概览
    # ------------------------------------------------------------------

    def traffic_totals(self) -> tuple[int, int]:
        """全库累计上传/下载字节（只增不减，用于计算实时速率）。"""
        with self.reading() as conn:
            row = conn.execute(
                "SELECT COALESCE(SUM(upload_bytes), 0) AS upload, "
                "COALESCE(SUM(download_bytes), 0) AS download FROM connections"
            ).fetchone()
        return int(row["upload"]), int(row["download"])

    def stats(self) -> StorageStats:
        with self.reading() as conn:
            row = conn.execute(
                "SELECT COUNT(*) AS total, COALESCE(SUM(active), 0) AS active, "
                "MIN(started_at) AS earliest, MAX(started_at) AS latest FROM connections"
            ).fetchone()
        try:
            file_size = self.path.stat().st_size
        except OSError:
            file_size = 0
        return StorageStats(
            total_connections=int(row["total"]),
            active_connections=int(row["active"]),
            earliest_started_at=int(row["earliest"]) if row["earliest"] is not None else None,
            latest_started_at=int(row["latest"]) if row["latest"] is not None else None,
            file_size=file_size,
        )

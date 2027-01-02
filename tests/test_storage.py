from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path

from clash_traffic_monitor.models import ObservedConnection
from clash_traffic_monitor.storage import Storage, StorageError


def conn(cid: str = "c1", started_at: int = 1_700_000_000_000, up: int = 10, down: int = 20, **kw) -> ObservedConnection:
    data = dict(
        id=cid,
        started_at=started_at,
        last_seen_at=started_at + 1000,
        app="Google Chrome",
        site="example.com",
        proxy_node="日本02",
        proxy_group="宝妈云",
        subscription="宝妈云",
        network="tcp",
        connection_type="HTTP",
        rule="Domain",
        upload_bytes=up,
        download_bytes=down,
        chains=("日本02", "宝妈云"),
    )
    data.update(kw)
    return ObservedConnection(**data)


class StorageTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.db = Path(self._tmp.name) / "nested" / "traffic.db"
        self.storage = Storage(self.db)

    def tearDown(self) -> None:
        self.storage.close()
        self._tmp.cleanup()

    def test_creates_parent_dirs_and_schema(self) -> None:
        self.assertTrue(self.db.is_file())
        self.assertEqual(self.storage.get_meta("schema_version"), 2)
        stats = self.storage.stats()
        self.assertEqual((stats.total_connections, stats.active_connections), (0, 0))
        self.assertIsNone(stats.earliest_started_at)

    def test_traffic_totals_sums_all_rows_and_ignores_decreases(self) -> None:
        self.assertEqual(self.storage.traffic_totals(), (0, 0))
        now = 1_700_000_010_000
        self.storage.sync_snapshot([conn("c1", up=100, down=200)], now)
        self.assertEqual(self.storage.traffic_totals(), (100, 200))
        # 累计字节只增不减；已结束记录仍计入全库总量
        self.storage.sync_snapshot([conn("c1", up=150, down=400)], now + 1000)
        self.storage.sync_snapshot([], now + 2000)
        self.assertEqual(self.storage.traffic_totals(), (150, 400))
        self.storage.sync_snapshot([conn("c1", up=10, down=20), conn("c2", up=7, down=8)], now + 3000)
        self.assertEqual(self.storage.traffic_totals(), (157, 408))

    def test_sync_snapshot_insert_update_and_close(self) -> None:
        now = 1_700_000_010_000
        result = self.storage.sync_snapshot(
            [conn("c1", up=100, down=200), conn("c2", up=1, down=2)], now
        )
        self.assertEqual((result.observed, result.inserted, result.closed), (2, 2, 0))

        # 第二次快照：c1 字节增长，c2 消失
        result = self.storage.sync_snapshot([conn("c1", up=150, down=400, last_seen_at=now + 1000)], now + 2000)
        self.assertEqual((result.observed, result.inserted, result.closed), (1, 0, 1))

        with self.storage.reading() as db:
            rows = {r["id"]: dict(r) for r in db.execute("SELECT * FROM connections").fetchall()}
        self.assertEqual((rows["c1"]["upload_bytes"], rows["c1"]["download_bytes"]), (150, 400))
        self.assertEqual((rows["c1"]["active"], rows["c1"]["ended_at"]), (1, None))
        self.assertEqual((rows["c2"]["active"], rows["c2"]["ended_at"]), (0, 1_700_000_001_000))
        # 累计字节只增不减（乱序/回退快照不会把已记录字节改小）
        self.storage.sync_snapshot([conn("c1", up=10, down=20, last_seen_at=now + 3000)], now + 4000)
        with self.storage.reading() as db:
            row = db.execute("SELECT upload_bytes, download_bytes, active FROM connections WHERE id='c1'").fetchone()
        self.assertEqual((row["upload_bytes"], row["download_bytes"], row["active"]), (150, 400, 1))

    def test_zero_traffic_and_duplicate_ids_in_snapshot(self) -> None:
        now = 1_700_000_010_000
        result = self.storage.sync_snapshot(
            [conn("zero", up=0, down=0), conn("c1", up=5, down=5), conn("c1", up=7, down=7, last_seen_at=now)], now
        )
        self.assertEqual((result.observed, result.inserted), (1, 1))
        with self.storage.reading() as db:
            row = db.execute("SELECT upload_bytes FROM connections WHERE id='c1'").fetchone()
        self.assertEqual(row["upload_bytes"], 7)

    def test_started_at_never_moves_later(self) -> None:
        now = 1_700_000_010_000
        self.storage.sync_snapshot([conn("c1", started_at=now - 5000)], now)
        self.storage.sync_snapshot([conn("c1", started_at=now - 1000)], now + 1000)
        with self.storage.reading() as db:
            row = db.execute("SELECT started_at FROM connections WHERE id='c1'").fetchone()
        self.assertEqual(row["started_at"], now - 5000)

    def test_close_stale_active(self) -> None:
        now = 1_700_000_010_000
        self.storage.sync_snapshot([conn("c1"), conn("c2")], now)
        closed = self.storage.close_stale_active(now + 5000)
        self.assertEqual(closed, 2)
        stats = self.storage.stats()
        self.assertEqual((stats.total_connections, stats.active_connections), (2, 0))
        self.assertEqual(self.storage.close_stale_active(now + 6000), 0)
        with self.storage.reading() as db:
            rows = db.execute("SELECT ended_at FROM connections").fetchall()
        self.assertTrue(all(r["ended_at"] == now - 9000 for r in rows))

    def test_prune_only_removes_old_inactive_records(self) -> None:
        old = 1_700_000_000_000
        recent = old + 10 * 86_400_000
        self.storage.sync_snapshot([conn("old-closed", last_seen_at=old), conn("recent-closed", last_seen_at=recent)], recent)
        self.storage.sync_snapshot([conn("recent-active", last_seen_at=recent + 1000)], recent + 2000)
        now = recent + 5000

        self.assertEqual(self.storage.prune(0, now), 0)
        deleted = self.storage.prune(5, now)
        self.assertEqual(deleted, 1)
        with self.storage.reading() as db:
            ids = {r["id"] for r in db.execute("SELECT id FROM connections").fetchall()}
        self.assertEqual(ids, {"recent-closed", "recent-active"})

    def test_meta_roundtrip(self) -> None:
        self.storage.set_meta_many({"a": {"x": 1}, "b": [1, 2], "c": None, "d": True}, now_ms=123)
        self.assertEqual(self.storage.get_meta("a"), {"x": 1})
        self.assertEqual(self.storage.get_meta("b"), [1, 2])
        self.assertIsNone(self.storage.get_meta("c"))
        self.assertTrue(self.storage.get_meta("d"))
        self.assertEqual(self.storage.get_meta("missing", "fallback"), "fallback")
        self.storage.set_meta("a", "replaced")
        self.assertEqual(self.storage.get_meta("a"), "replaced")
        meta = self.storage.get_all_meta()
        self.assertEqual(meta["schema_version"], 2)
        self.assertEqual(meta["a"], "replaced")
        # 损坏的 JSON 值不会让读取失败
        with self.storage.reading() as db:
            db.execute("INSERT OR REPLACE INTO meta (key, value, updated_at) VALUES ('broken', '{oops', 1)")
            db.commit()
        self.assertEqual(self.storage.get_meta("broken", 0), 0)
        self.assertNotIn("broken", self.storage.get_all_meta())

    def test_persistence_across_reopen(self) -> None:
        now = 1_700_000_010_000
        self.storage.sync_snapshot([conn("c1")], now)
        self.storage.set_meta("last_poll_at", now)
        self.storage.close()
        self.storage.close()  # 幂等

        reopened = Storage(self.db)
        try:
            self.assertEqual(reopened.stats().total_connections, 1)
            self.assertEqual(reopened.get_meta("last_poll_at"), now)
            self.assertTrue(reopened.ping())
        finally:
            reopened.close()

    def test_two_connections_see_committed_writes(self) -> None:
        other = Storage(self.db)
        try:
            self.storage.sync_snapshot([conn("c1")], 1_700_000_010_000)
            self.assertEqual(other.stats().total_connections, 1)
            other.set_meta("writer", "other")
            self.assertEqual(self.storage.get_meta("writer"), "other")
        finally:
            other.close()

    def test_newer_schema_version_is_rejected(self) -> None:
        with self.storage.reading() as db:
            db.execute("UPDATE meta SET value = ? WHERE key = 'schema_version'", (json.dumps(99),))
            db.commit()
        with self.assertRaises(StorageError):
            Storage(self.db)

    def test_invalid_database_path_raises_storage_error(self) -> None:
        directory = Path(self._tmp.name) / "as-dir"
        directory.mkdir()
        with self.assertRaises(StorageError):
            Storage(directory)

    def test_closed_storage_raises_storage_error(self) -> None:
        self.storage.close()
        with self.assertRaises(StorageError):
            self.storage.get_meta("x")
        with self.assertRaises(StorageError):
            self.storage.sync_snapshot([conn()], 1)
        with self.assertRaises(StorageError):
            self.storage.add_node_delays([("日本03", "宝妈云", 80)], at_ms=1)

    def test_node_delays_insert_query_and_dedupe(self) -> None:
        ts = 1_700_000_000_000
        inserted = self.storage.add_node_delays(
            [
                ("日本03", "宝妈云", 80),
                ("日本02", "宝妈云", -1),
                ("日本03", "宝妈云", 999),  # 同批重复节点忽略
                ("", "宝妈云", 50),  # 空节点名忽略
                ("香港01", "宝妈云", -20),  # 负值归一为 -1
            ],
            at_ms=ts,
        )
        self.assertEqual(inserted, 3)
        # 同一时间戳重复写入被 UNIQUE 约束忽略
        self.assertEqual(self.storage.add_node_delays([("日本03", "宝妈云", 100)], at_ms=ts), 0)

        rows = self.storage.node_delay_samples(since_ms=ts, until_ms=ts)
        self.assertEqual(
            [(r["node"], r["group_name"], r["delay_ms"]) for r in rows],
            [("日本03", "宝妈云", 80), ("日本02", "宝妈云", -1), ("香港01", "宝妈云", -1)],
        )
        self.assertEqual(self.storage.node_delay_samples(node="日本03", since_ms=ts)[0]["delay_ms"], 80)
        self.assertEqual(self.storage.node_delay_samples(group_name="宝妈云", until_ms=ts), rows)
        self.assertEqual(self.storage.node_delay_samples(since_ms=ts + 1), [])

        ts2 = ts + 60_000
        self.assertEqual(self.storage.add_node_delays([("日本03", "宝妈云", 120)], at_ms=ts2), 1)
        latest = self.storage.node_delay_samples(node="日本03", since_ms=ts)
        self.assertEqual([r["delay_ms"] for r in latest], [80, 120])
        self.assertEqual(latest[1]["at_ms"], ts2)

    def test_node_delays_retention_and_prune(self) -> None:
        day_ms = 86_400_000
        t0 = 1_700_000_000_000
        self.storage.add_node_delays([("日本03", "宝妈云", 80)], at_ms=t0)
        # 8 天后写入新样本时自动清理超过 7 天的旧样本
        t1 = t0 + 8 * day_ms
        self.storage.add_node_delays([("日本03", "宝妈云", 90)], at_ms=t1)
        rows = self.storage.node_delay_samples()
        self.assertEqual([r["at_ms"] for r in rows], [t1])

        # prune_node_delays 清理超过 7 天的样本并返回删除条数
        self.assertEqual(self.storage.prune_node_delays(now_ms=t1 + 6 * day_ms), 0)
        self.assertEqual(self.storage.prune_node_delays(now_ms=t1 + 8 * day_ms), 1)
        self.assertEqual(self.storage.node_delay_samples(), [])

        # prune 也会按固定 7 天保留期清理节点延迟
        self.storage.add_node_delays([("日本02", "宝妈云", 70)], at_ms=t0 + 29 * day_ms)
        self.storage.add_node_delays([("日本01", "宝妈云", 60)], at_ms=t0 + 20 * day_ms)
        self.assertEqual(
            {r["node"] for r in self.storage.node_delay_samples()}, {"日本01", "日本02"}
        )
        self.storage.prune(30, now_ms=t0 + 29 * day_ms)
        names = {r["node"] for r in self.storage.node_delay_samples()}
        self.assertEqual(names, {"日本02"})

    def test_schema_version_migrates_from_v1(self) -> None:
        with self.storage.reading() as db:
            db.execute("UPDATE meta SET value = ? WHERE key = 'schema_version'", (json.dumps(1),))
            db.commit()
        self.storage.close()
        reopened = Storage(self.db)
        try:
            self.assertEqual(reopened.get_meta("schema_version"), 2)
            self.assertEqual(reopened.add_node_delays([("日本03", "宝妈云", 80)], at_ms=123), 1)
        finally:
            reopened.close()
            self.storage = Storage(self.db)


if __name__ == "__main__":
    unittest.main()

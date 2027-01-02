from __future__ import annotations

import tempfile
import threading
import time
import unittest
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

from clash_traffic_monitor import collector as collector_mod
from clash_traffic_monitor.clash_api import (
    ClashAPIError,
    ClashControllerError,
    ClashUnavailableError,
    DiscoveredController,
)
from clash_traffic_monitor.collector import Collector, parse_connection, parse_iso_ms
from clash_traffic_monitor.config import ClashEndpoint, MonitorSettings
from clash_traffic_monitor.storage import Storage, StorageError
from clash_traffic_monitor.normalize import UNKNOWN_APP, UNKNOWN_SITE
from clash_traffic_monitor.subscriptions import load_subscription_index

TZ_OFFSET_MS = 8 * 3600 * 1000


def iso_utc(ms: int) -> str:
    return datetime.fromtimestamp(ms / 1000.0, tz=timezone.utc).isoformat().replace("+00:00", "Z")


def make_raw(
    cid: str = "conn-1",
    *,
    upload: int = 1200,
    download: int = 3400,
    start: str | None = None,
    chains: list | None = None,
    metadata: dict | None = None,
    rule: str = "Domain",
) -> dict:
    meta = {
        "network": "tcp",
        "type": "HTTP",
        "host": "https://user:pw@Example.COM/secret/path?token=abc",
        "destinationIP": "1.2.3.4",
        "sniffHost": "",
        "processPath": "/Applications/Google Chrome.app/Contents/MacOS/Google Chrome",
        "process": "Google Chrome",
    }
    if metadata is not None:
        meta = metadata
    return {
        "id": cid,
        "upload": upload,
        "download": download,
        "start": start or iso_utc(1_798_500_000_000),
        "chains": chains if chains is not None else ["日本02", "宝妈云"],
        "rule": rule,
        "metadata": meta,
    }


class ParseConnectionTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls._tmp = tempfile.TemporaryDirectory()
        root = Path(cls._tmp.name)
        (root / "profiles").mkdir()
        (root / "profiles.yaml").write_text(
            "current: a\nitems:\n  - {uid: a, type: remote, name: 宝妈云, file: a.yaml}\n", encoding="utf-8"
        )
        (root / "profiles" / "a.yaml").write_text(
            "proxies:\n  - {name: 日本02, type: ss, server: 127.0.0.1, port: 1, cipher: aes-128-gcm, password: x}\n"
            "  - {name: 日本03, type: ss, server: 127.0.0.1, port: 2, cipher: aes-128-gcm, password: x}\n",
            encoding="utf-8",
        )
        cls.index = load_subscription_index(root)

    @classmethod
    def tearDownClass(cls) -> None:
        cls._tmp.cleanup()

    def test_parses_and_minimizes_fields(self) -> None:
        now = 1_798_530_000_000
        raw = make_raw(start="2026-12-29T10:00:00.123456789+08:00")
        item = parse_connection(raw, now, self.index)
        self.assertIsNotNone(item)
        assert item is not None
        expected_start = int(datetime(2026, 12, 29, 2, 0, 0, 123456, tzinfo=timezone.utc).timestamp() * 1000)
        self.assertEqual(item.started_at, expected_start)
        self.assertEqual(item.last_seen_at, now)
        self.assertEqual((item.upload_bytes, item.download_bytes), (1200, 3400))
        self.assertEqual(item.app, "Google Chrome")
        self.assertEqual(item.site, "example.com")
        self.assertEqual((item.proxy_node, item.proxy_group, item.subscription), ("日本02", "宝妈云", "宝妈云"))
        self.assertEqual((item.network, item.connection_type, item.rule), ("tcp", "HTTP", "Domain"))
        self.assertEqual(item.chains, ("日本02", "宝妈云"))
        # 不保留 URL 路径、查询串、账号、可执行文件完整路径
        serialized = repr(item)
        for leaked in ("user:pw", "secret", "token=abc", "/Applications", "Example.COM"):
            self.assertNotIn(leaked, serialized)

    def test_falls_back_to_sniff_host_and_destination_ip(self) -> None:
        now = 1_798_530_000_000
        raw = make_raw(metadata={"host": "", "sniffHost": "Sniff.Example.NET", "destinationIP": "1.2.3.4", "network": "tcp", "type": "TLS"})
        item = parse_connection(raw, now, self.index)
        assert item is not None
        self.assertEqual(item.site, "sniff.example.net")

        raw = make_raw(metadata={"host": "", "sniffHost": "", "destinationIP": "203.0.113.9", "network": "udp"})
        item = parse_connection(raw, now, self.index)
        assert item is not None
        self.assertEqual(item.site, "203.0.113.9")
        self.assertEqual(item.app, UNKNOWN_APP)

        raw = make_raw(metadata={})
        item = parse_connection(raw, now, self.index)
        assert item is not None
        self.assertEqual((item.site, item.app, item.network), (UNKNOWN_SITE, UNKNOWN_APP, ""))

    def test_app_from_process_name_when_path_missing(self) -> None:
        now = 1_798_530_000_000
        raw = make_raw(metadata={"process": "Safari", "host": "apple.com"})
        item = parse_connection(raw, now, self.index)
        assert item is not None
        self.assertEqual(item.app, "Safari")

    def test_unmapped_node_and_groups(self) -> None:
        now = 1_798_530_000_000
        raw = make_raw(chains=["DIRECT"])
        item = parse_connection(raw, now, self.index)
        assert item is not None
        self.assertEqual((item.proxy_node, item.proxy_group, item.subscription), ("DIRECT", "", "直连"))

        raw = make_raw(chains=["新节点", "未知组"])
        item = parse_connection(raw, now, self.index)
        assert item is not None
        self.assertEqual((item.proxy_node, item.subscription), ("新节点", "未识别订阅"))

        raw = make_raw(chains=[])
        item = parse_connection(raw, now, self.index)
        assert item is not None
        self.assertEqual(item.proxy_node, "未知节点")

    def test_chains_are_sanitized_and_truncated(self) -> None:
        now = 1_798_530_000_000
        chains = ["日本02"] + [f"G{i}" for i in range(1, 20)] + [None, "", 123]
        item = parse_connection(make_raw(chains=chains), now, self.index)
        assert item is not None
        self.assertEqual(len(item.chains), 12)
        self.assertTrue(all(isinstance(c, str) and c for c in item.chains))

    def test_rule_and_network_are_cleaned(self) -> None:
        now = 1_798_530_000_000
        raw = make_raw(rule="DOMAIN-SUFFIX,example.com; <script>", metadata={"network": "TCP", "type": "HTTP/1.1", "host": "example.com"})
        item = parse_connection(raw, now, self.index)
        assert item is not None
        self.assertEqual(item.network, "tcp")
        self.assertEqual(item.connection_type, "HTTP1.1")
        self.assertLessEqual(len(item.rule), 40)
        self.assertNotIn("<", item.rule)
        self.assertNotIn(",", item.rule)

    def test_timestamps_fall_back_to_now(self) -> None:
        now = 1_798_530_000_000
        item = parse_connection(make_raw(start="not-a-time"), now, self.index)
        assert item is not None
        self.assertEqual(item.started_at, now)
        # 明显位于未来的开始时间（时钟漂移以外的异常）回退为 now
        future = iso_utc(now + 600_000)
        item = parse_connection(make_raw(start=future), now, self.index)
        assert item is not None
        self.assertEqual(item.started_at, now)
        # 轻微时钟漂移（5 分钟内）仍采信原始开始时间
        near_future = iso_utc(now + 60_000)
        item = parse_connection(make_raw(start=near_future), now, self.index)
        assert item is not None
        self.assertEqual(item.started_at, now + 60_000)

    def test_invalid_or_zero_traffic_connections_are_ignored(self) -> None:
        now = 1_798_530_000_000
        bad_inputs = [
            None,
            "string",
            123,
            [],
            {},
            {"id": "c1", "upload": 10, "download": 10},  # 缺 metadata
            {"id": "c1", "upload": 10, "download": 10, "metadata": "nope"},
            {"id": "", "upload": 10, "download": 10, "metadata": {}},
            {"id": "x" * 129, "upload": 10, "download": 10, "metadata": {}},
            make_raw(upload=0, download=0),
            make_raw(upload=-5, download=-5),
            make_raw(upload="oops", download=None),
            make_raw(upload=True, download=False),
        ]
        for raw in bad_inputs:
            self.assertIsNone(parse_connection(raw, now, self.index), msg=repr(raw))

    def test_numeric_strings_are_accepted(self) -> None:
        now = 1_798_530_000_000
        item = parse_connection(make_raw(upload="100", download="250"), now, self.index)
        assert item is not None
        self.assertEqual((item.upload_bytes, item.download_bytes), (100, 250))

    def test_parse_iso_ms_variants(self) -> None:
        self.assertIsNone(parse_iso_ms(None))
        self.assertIsNone(parse_iso_ms(""))
        self.assertIsNone(parse_iso_ms("   "))
        self.assertIsNone(parse_iso_ms(123))
        self.assertIsNone(parse_iso_ms("2026-13-99T00:00:00Z"))
        self.assertEqual(parse_iso_ms("2026-12-29T02:00:00Z"), int(datetime(2026, 12, 29, 2, 0, tzinfo=timezone.utc).timestamp() * 1000))
        expected = int(datetime(2026, 12, 29, 10, 0, tzinfo=timezone.utc).timestamp() * 1000) - TZ_OFFSET_MS
        self.assertEqual(parse_iso_ms("2026-12-29T10:00:00.987654321+08:00"), expected + 987)
        # 无时区信息按本机本地时区解释
        local_expected = int(datetime(2026, 12, 29, 10, 0).astimezone().timestamp() * 1000)
        self.assertEqual(parse_iso_ms("2026-12-29T10:00:00"), local_expected)


class FakeClient:
    """可编程的 ClashClient 替身，记录 PATCH /connections 调用。"""

    def __init__(self, *, find_process_mode: str = "strict", connections: list | None = None):
        self.configs = {"find-process-mode": find_process_mode, "mode": "rule"}
        self.connections = list(connections or [])
        self.patches: list[dict] = []
        self.connection_calls = 0
        self.fail_connections: Exception | None = None
        self.fail_configs: Exception | None = None
        self.fail_patch: Exception | None = None

    def get_version(self) -> dict:
        return {"version": "v9.9.9"}

    def get_configs(self) -> dict:
        if self.fail_configs:
            raise self.fail_configs
        return dict(self.configs)

    def patch_configs(self, payload: dict) -> None:
        if self.fail_patch:
            raise self.fail_patch
        self.patches.append(dict(payload))
        self.configs.update(payload)

    def get_connections(self) -> dict:
        self.connection_calls += 1
        if self.fail_connections:
            raise self.fail_connections
        return {"connections": list(self.connections), "uploadTotal": 0, "downloadTotal": 0}


class CollectorTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        self.clash = self.root / "clash"
        (self.clash / "profiles").mkdir(parents=True)
        (self.clash / "profiles.yaml").write_text(
            "current: a\nitems:\n  - {uid: a, type: remote, name: 宝妈云, file: a.yaml}\n", encoding="utf-8"
        )
        (self.clash / "profiles" / "a.yaml").write_text(
            "proxies:\n  - {name: 日本02, type: ss, server: 127.0.0.1, port: 1, cipher: aes-128-gcm, password: x}\n",
            encoding="utf-8",
        )
        self.settings = MonitorSettings(
            data_dir=self.root,
            db_path=self.root / "traffic.db",
            clash_dir=self.clash,
            poll_interval=0.2,
            retention_days=90,
        )
        self.storage = Storage(self.settings.db_path)

    def tearDown(self) -> None:
        self.storage.close()
        self._tmp.cleanup()

    def _connect(self, fake: FakeClient, settings: MonitorSettings | None = None) -> Collector:
        settings = settings or self.settings
        collector = Collector(settings, self.storage)
        discovered = DiscoveredController(
            client=fake, version="v9.9.9", endpoint=ClashEndpoint("unix", "/tmp/fake.sock"), attempts=()
        )
        with mock.patch.object(collector_mod, "discover_controller", return_value=discovered):
            collector.connect_and_prepare()
        return collector

    # ------------------------- 应用识别开关 -------------------------

    def test_connect_patches_find_process_mode(self) -> None:
        fake = FakeClient(find_process_mode="strict")
        collector = self._connect(fake)
        self.assertEqual(fake.patches, [{"find-process-mode": "always"}])
        self.assertEqual((collector.process_state, collector.process_mode), ("patched", "always"))
        self.assertEqual((collector.version, collector.endpoint.kind), ("v9.9.9", "unix"))
        self.assertEqual(collector.index.node_count, 1)

    def test_connect_when_already_enabled(self) -> None:
        fake = FakeClient(find_process_mode="always")
        collector = self._connect(fake)
        self.assertEqual(fake.patches, [])
        self.assertEqual((collector.process_state, collector.process_mode), ("enabled", "always"))

    def test_connect_process_matching_disabled(self) -> None:
        fake = FakeClient(find_process_mode="strict")
        settings = MonitorSettings(
            data_dir=self.root, db_path=self.root / "traffic.db", clash_dir=self.clash, process_matching=False
        )
        collector = self._connect(fake, settings)
        self.assertEqual(fake.patches, [])
        self.assertEqual((collector.process_state, collector.process_mode), ("off", None))
        result = collector.poll_once()
        self.assertTrue(result.ok)
        meta = self.storage.get_all_meta()
        self.assertFalse(meta["process_matching_enabled"])
        self.assertEqual(meta["process_matching_state"], "off")

    def test_connect_patch_failure_is_recorded_without_aborting(self) -> None:
        fake = FakeClient(find_process_mode="strict")
        fake.fail_patch = ClashAPIError("HTTP 403", status=403)
        collector = self._connect(fake)
        self.assertEqual(collector.process_state, "failed")
        self.assertEqual(fake.patches, [])

    def test_connect_failure_raises_controller_error(self) -> None:
        collector = Collector(self.settings, self.storage)
        with mock.patch.object(
            collector_mod, "discover_controller", side_effect=ClashControllerError("无法连接 Clash 控制接口：x")
        ):
            with self.assertRaises(ClashControllerError):
                collector.connect_and_prepare()
        self.assertIsNone(collector.client)

    # ------------------------- 轮询与存储 -------------------------

    def test_poll_once_inserts_updates_and_closes(self) -> None:
        now = int(time.time() * 1000)
        c1 = make_raw("c1", upload=100, download=200, start=iso_utc(now - 5000))
        fake = FakeClient(connections=[c1])
        collector = self._connect(fake)

        r1 = collector.poll_once()
        self.assertEqual((r1.ok, r1.observed, r1.inserted, r1.closed, r1.skipped), (True, 1, 1, 0, 0))
        meta = self.storage.get_all_meta()
        self.assertTrue(meta["last_poll_ok"])
        self.assertEqual(meta["last_error"], None)
        self.assertEqual(meta["controller_kind"], "unix")
        self.assertEqual(meta["clash_version"], "v9.9.9")
        self.assertEqual(meta["last_observed"], 1)
        self.assertEqual(meta["subscriptions_loaded"], 1)
        self.assertEqual(meta["nodes_mapped"], 1)
        self.assertGreaterEqual(meta["last_poll_ms"], 0)
        self.assertIn("collector_started_at", meta)

        # 同一连接字节增长 + 新连接出现
        c1_more = make_raw("c1", upload=300, download=900, start=iso_utc(now - 5000))
        c2 = make_raw("c2", upload=10, download=20, start=iso_utc(now - 1000), chains=["日本02", "宝妈云"])
        fake.connections = [c1_more, c2]
        r2 = collector.poll_once()
        self.assertEqual((r2.ok, r2.observed, r2.inserted, r2.closed), (True, 2, 1, 0))
        with self.storage.reading() as db:
            rows = {r["id"]: dict(r) for r in db.execute("SELECT * FROM connections").fetchall()}
        self.assertEqual((rows["c1"]["upload_bytes"], rows["c1"]["download_bytes"], rows["c1"]["active"]), (300, 900, 1))
        self.assertEqual(rows["c2"]["app"], "Google Chrome")

        # c1 从快照中消失 → 归档为已结束，c2 保持活跃
        fake.connections = [c2]
        r3 = collector.poll_once()
        self.assertEqual((r3.ok, r3.observed, r3.inserted, r3.closed), (True, 1, 0, 1))
        with self.storage.reading() as db:
            rows = {r["id"]: dict(r) for r in db.execute("SELECT * FROM connections").fetchall()}
        self.assertEqual((rows["c1"]["active"], rows["c1"]["ended_at"]), (0, rows["c1"]["last_seen_at"]))
        self.assertEqual(rows["c2"]["active"], 1)

    def test_poll_once_api_failure_keeps_existing_data(self) -> None:
        now = int(time.time() * 1000)
        fake = FakeClient(connections=[make_raw("c1", start=iso_utc(now - 2000))])
        collector = self._connect(fake)
        self.assertTrue(collector.poll_once().ok)

        fake.fail_connections = ClashUnavailableError("无法连接 Clash 控制接口：连接被拒绝")
        r = collector.poll_once()
        self.assertFalse(r.ok)
        self.assertIn("连接被拒绝", r.error or "")
        meta = self.storage.get_all_meta()
        self.assertFalse(meta["last_poll_ok"])
        self.assertIn("连接被拒绝", meta["last_error"])
        self.assertEqual(meta["consecutive_failures"], 1)
        self.assertIsNotNone(meta["last_error_at"])
        # 失败时不得把仍活跃的连接错误归档
        stats = self.storage.stats()
        self.assertEqual((stats.total_connections, stats.active_connections), (1, 1))

        r = collector.poll_once()
        self.assertFalse(r.ok)
        self.assertEqual(self.storage.get_meta("consecutive_failures"), 2)

        # 恢复后清零失败计数与错误信息
        fake.fail_connections = None
        r = collector.poll_once()
        self.assertTrue(r.ok)
        meta = self.storage.get_all_meta()
        self.assertEqual((meta["last_poll_ok"], meta["last_error"], meta["consecutive_failures"]), (True, None, 0))

    def test_poll_once_storage_failure_is_reported(self) -> None:
        now = int(time.time() * 1000)
        fake = FakeClient(connections=[make_raw("c1", start=iso_utc(now - 2000))])
        collector = self._connect(fake)
        with mock.patch.object(self.storage, "sync_snapshot", side_effect=StorageError("磁盘写入失败")):
            r = collector.poll_once()
        self.assertFalse(r.ok)
        self.assertIn("磁盘写入失败", r.error or "")
        self.assertIn("磁盘写入失败", self.storage.get_meta("last_error"))
        self.assertFalse(self.storage.get_meta("last_poll_ok"))

    def test_poll_once_without_client(self) -> None:
        collector = Collector(self.settings, self.storage)
        r = collector.poll_once()
        self.assertFalse(r.ok)
        self.assertIn("尚未连接", r.error or "")

    def test_malformed_entries_do_not_break_batch(self) -> None:
        now = int(time.time() * 1000)
        good = make_raw("good", start=iso_utc(now - 2000))
        fake = FakeClient(connections=["junk", {"id": "no-meta"}, good, make_raw("zero", upload=0, download=0)])
        collector = self._connect(fake)

        original = collector_mod.parse_connection

        def flaky(raw, now_ms, index):
            if isinstance(raw, dict) and raw.get("id") == "boom":
                raise RuntimeError("意外解析异常")
            return original(raw, now_ms, index)

        fake.connections.append(make_raw("boom", start=iso_utc(now - 1000)))
        with mock.patch.object(collector_mod, "parse_connection", side_effect=flaky):
            r = collector.poll_once()
        self.assertTrue(r.ok)
        self.assertEqual((r.observed, r.inserted, r.skipped), (1, 1, 1))
        self.assertEqual(self.storage.stats().total_connections, 1)

    def test_retention_prunes_old_inactive_rows(self) -> None:
        old = int(time.time() * 1000) - 5 * 86_400_000
        self.storage.sync_snapshot(
            [
                make_observed("old", old),
            ],
            old + 1000,
        )
        self.storage.close_stale_active(old + 2000)
        self.storage.close()
        self.storage = Storage(self.settings.db_path)
        self.assertEqual(self.storage.stats().total_connections, 1)

        settings = MonitorSettings(
            data_dir=self.root, db_path=self.root / "traffic.db", clash_dir=self.clash, retention_days=1
        )
        fake = FakeClient(connections=[])
        collector = self._connect(fake, settings)
        self.assertTrue(collector.poll_once().ok)
        self.assertEqual(self.storage.stats().total_connections, 0)

    # ------------------------- 实时速率 -------------------------

    def test_rates_follow_total_byte_deltas_and_reset_on_failure(self) -> None:
        t0 = 1_798_530_000_000
        fake = FakeClient(connections=[make_raw("c1", upload=100, download=200, start=iso_utc(t0))])
        collector = self._connect(fake)
        self.assertEqual(
            collector.snapshot_state(),
            {"connected": False, "upload_bps": 0, "download_bps": 0, "last_success_at": None},
        )

        # 首轮只建立基线，速率保持 0
        self.assertTrue(collector.poll_once(at_ms=t0).ok)
        state = collector.snapshot_state()
        self.assertEqual((state["upload_bps"], state["download_bps"], state["connected"]), (0, 0, True))
        meta = self.storage.get_all_meta()
        self.assertEqual((meta["upload_rate_bps"], meta["download_rate_bps"], meta["rates_at"]), (0, 0, t0))

        # 1 秒后 c1 字节增长（全库增量 1500/6000），并新增 c2
        fake.connections = [
            make_raw("c1", upload=1100, download=5200, start=iso_utc(t0)),
            make_raw("c2", upload=500, download=1000, start=iso_utc(t0)),
        ]
        self.assertTrue(collector.poll_once(at_ms=t0 + 1000).ok)
        state = collector.snapshot_state()
        self.assertEqual((state["upload_bps"], state["download_bps"]), (1500, 6000))
        self.assertEqual(state["last_success_at"], t0 + 1000)
        meta = self.storage.get_all_meta()
        self.assertEqual(
            (meta["upload_rate_bps"], meta["download_rate_bps"], meta["rates_at"]), (1500, 6000, t0 + 1000)
        )

        # 轮询失败：速率归零并标记未连接，元数据同步归零
        fake.fail_connections = ClashUnavailableError("连接被重置")
        self.assertFalse(collector.poll_once(at_ms=t0 + 2000).ok)
        state = collector.snapshot_state()
        self.assertEqual((state["upload_bps"], state["download_bps"], state["connected"]), (0, 0, False))
        meta = self.storage.get_all_meta()
        self.assertEqual((meta["upload_rate_bps"], meta["download_rate_bps"]), (0, 0))
        self.assertFalse(meta["last_poll_ok"])

        # 恢复后的首次成功轮询重新建立基线，速率从下一轮开始计算
        fake.fail_connections = None
        self.assertTrue(collector.poll_once(at_ms=t0 + 3000).ok)
        state = collector.snapshot_state()
        self.assertEqual((state["upload_bps"], state["download_bps"], state["connected"]), (0, 0, True))
        fake.connections = [
            make_raw("c1", upload=2100, download=8200, start=iso_utc(t0)),
            make_raw("c2", upload=500, download=1000, start=iso_utc(t0)),
        ]
        self.assertTrue(collector.poll_once(at_ms=t0 + 4000).ok)
        state = collector.snapshot_state()
        self.assertEqual((state["upload_bps"], state["download_bps"]), (1000, 3000))

    def test_rates_ignore_archived_connection_disappearance(self) -> None:
        t0 = 1_798_530_000_000
        fake = FakeClient(
            connections=[
                make_raw("c1", upload=100, download=200, start=iso_utc(t0)),
                make_raw("c2", upload=300, download=400, start=iso_utc(t0)),
            ]
        )
        collector = self._connect(fake)
        self.assertTrue(collector.poll_once(at_ms=t0).ok)
        # c2 消失被归档：全库累计字节只增不减，不产生负速率
        fake.connections = [make_raw("c1", upload=100, download=200, start=iso_utc(t0))]
        self.assertTrue(collector.poll_once(at_ms=t0 + 1000).ok)
        state = collector.snapshot_state()
        self.assertEqual((state["upload_bps"], state["download_bps"], state["connected"]), (0, 0, True))
        self.assertEqual(self.storage.stats().active_connections, 1)

    # ------------------------- 常驻循环 -------------------------

    def test_run_loop_rediscover_on_wake_request(self) -> None:
        now = int(time.time() * 1000)
        fake = FakeClient(connections=[make_raw("c1", start=iso_utc(now - 1000))])
        collector = Collector(self.settings, self.storage)
        discovered = DiscoveredController(
            client=fake, version="v9.9.9", endpoint=ClashEndpoint("unix", "/tmp/fake.sock"), attempts=()
        )
        stop = threading.Event()
        with mock.patch.object(collector_mod, "discover_controller", return_value=discovered) as patched:
            thread = threading.Thread(target=collector.run, args=(stop,), daemon=True)
            thread.start()
            deadline = time.time() + 3
            while fake.connection_calls < 1 and time.time() < deadline:
                time.sleep(0.02)
            collector.request_rediscover()
            deadline = time.time() + 4
            while patched.call_count < 2 and time.time() < deadline:
                time.sleep(0.02)
            stop.set()
            thread.join(5)
        self.assertFalse(thread.is_alive())
        self.assertGreaterEqual(patched.call_count, 2)
        self.assertFalse(collector.snapshot_state()["connected"])
        self.assertEqual(self.storage.stats().active_connections, 0)

    def test_run_loop_polls_and_cleans_up_on_stop(self) -> None:
        now = int(time.time() * 1000)
        fake = FakeClient(connections=[make_raw("c1", start=iso_utc(now - 1000))])
        collector = Collector(self.settings, self.storage)
        discovered = DiscoveredController(
            client=fake, version="v9.9.9", endpoint=ClashEndpoint("unix", "/tmp/fake.sock"), attempts=()
        )
        stop = threading.Event()
        with mock.patch.object(collector_mod, "discover_controller", return_value=discovered):
            thread = threading.Thread(target=collector.run, args=(stop,), daemon=True)
            thread.start()
            deadline = time.time() + 3
            while fake.connection_calls < 2 and time.time() < deadline:
                time.sleep(0.05)
            stop.set()
            thread.join(4)
        self.assertFalse(thread.is_alive())
        self.assertGreaterEqual(fake.connection_calls, 2)
        self.assertEqual(fake.patches, [{"find-process-mode": "always"}])
        meta = self.storage.get_all_meta()
        self.assertIsNotNone(meta["collector_started_at"])
        self.assertIsNotNone(meta["collector_stopped_at"])
        self.assertGreaterEqual(meta["collector_stopped_at"], meta["collector_started_at"])
        # 退出时归档活跃连接
        self.assertEqual(self.storage.stats().active_connections, 0)

    def test_run_loop_retries_when_controller_unavailable(self) -> None:
        settings = MonitorSettings(
            data_dir=self.root, db_path=self.root / "retry.db", clash_dir=self.clash, poll_interval=0.2
        )
        storage = Storage(settings.db_path)
        try:
            collector = Collector(settings, storage)
            stop = threading.Event()
            with mock.patch.object(
                collector_mod, "discover_controller", side_effect=ClashControllerError("无法连接 Clash 控制接口：所有候选均不可用")
            ):
                thread = threading.Thread(target=collector.run, args=(stop,), daemon=True)
                thread.start()
                deadline = time.time() + 3
                while time.time() < deadline:
                    meta = storage.get_all_meta()
                    if meta.get("last_error"):
                        break
                    time.sleep(0.05)
                stop.set()
                thread.join(4)
            self.assertFalse(thread.is_alive())
            meta = storage.get_all_meta()
            self.assertIn("所有候选均不可用", meta["last_error"])
            self.assertFalse(meta["last_poll_ok"])
            self.assertIsNotNone(meta["collector_stopped_at"])
        finally:
            storage.close()

    def test_run_loop_rediscovers_after_consecutive_failures(self) -> None:
        now = int(time.time() * 1000)
        fake = FakeClient(connections=[make_raw("c1", start=iso_utc(now - 1000))])
        collector = Collector(self.settings, self.storage)
        discovered = DiscoveredController(
            client=fake, version="v9.9.9", endpoint=ClashEndpoint("unix", "/tmp/fake.sock"), attempts=()
        )
        stop = threading.Event()
        with mock.patch.object(collector_mod, "discover_controller", return_value=discovered) as patched:
            thread = threading.Thread(target=collector.run, args=(stop,), daemon=True)
            thread.start()
            deadline = time.time() + 3
            while fake.connection_calls < 1 and time.time() < deadline:
                time.sleep(0.02)
            fake.fail_connections = ClashUnavailableError("连接被重置")
            deadline = time.time() + 6
            while patched.call_count < 2 and time.time() < deadline:
                time.sleep(0.05)
            stop.set()
            thread.join(5)
        self.assertFalse(thread.is_alive())
        self.assertGreaterEqual(patched.call_count, 2)
        self.assertEqual(self.storage.stats().active_connections, 0)


def make_observed(cid: str, started_at: int):
    from clash_traffic_monitor.models import ObservedConnection

    return ObservedConnection(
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
        upload_bytes=10,
        download_bytes=20,
        chains=("日本02",),
    )


class ManagedCollectorTests(unittest.TestCase):
    """managed 模式下采集器必须连接托管内核的 kernel-info 端点，而非 Clash Verge 旧端口。"""

    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        self.kernel_dir = self.root / "kernel"
        self.kernel_dir.mkdir()
        self.settings = MonitorSettings(
            data_dir=self.root,
            db_path=self.root / "traffic.db",
            clash_dir=None,
            proxy={"mode": "managed", "kernel_path": ""},
            process_matching=False,
        )
        self.storage = Storage(self.settings.db_path)

    def tearDown(self) -> None:
        self.storage.close()
        self._tmp.cleanup()

    def _write_info(self, port: int, secret: str = "s3cr3t") -> None:
        import json

        (self.kernel_dir / "kernel-info.json").write_text(
            json.dumps({"version": 1, "controller_port": port, "secret": secret}),
            encoding="utf-8",
        )

    def test_uses_kernel_info_endpoint_and_secret(self) -> None:
        self._write_info(36641, "my-secret")
        fake = FakeClient(find_process_mode="always")
        collector = Collector(self.settings, self.storage)
        with (
            mock.patch.object(collector_mod, "ClashClient", return_value=fake) as client_cls,
            mock.patch.object(collector_mod, "discover_controller") as discover,
        ):
            collector.connect_and_prepare()
        discover.assert_not_called()
        endpoint = client_cls.call_args.args[0]
        self.assertEqual((endpoint.kind, endpoint.address, endpoint.secret),
                         ("http", "http://127.0.0.1:36641", "my-secret"))
        self.assertIs(collector.client, fake)
        self.assertEqual(collector.endpoint, endpoint)

    def test_missing_kernel_info_raises_without_fallback(self) -> None:
        collector = Collector(self.settings, self.storage)
        with (
            mock.patch.object(collector_mod, "discover_controller") as discover,
            self.assertRaises(ClashControllerError),
        ):
            collector.connect_and_prepare()
        discover.assert_not_called()

    def test_reconnect_reads_new_controller_port(self) -> None:
        self._write_info(36641)
        fake = FakeClient(find_process_mode="always")
        collector = Collector(self.settings, self.storage)
        with mock.patch.object(collector_mod, "ClashClient", return_value=fake) as client_cls:
            collector.connect_and_prepare()
            self.assertEqual(client_cls.call_args.args[0].address, "http://127.0.0.1:36641")
            self._write_info(41234, "rotated")
            collector.connect_and_prepare()
            endpoint = client_cls.call_args.args[0]
            self.assertEqual((endpoint.address, endpoint.secret),
                             ("http://127.0.0.1:41234", "rotated"))


if __name__ == "__main__":
    unittest.main()

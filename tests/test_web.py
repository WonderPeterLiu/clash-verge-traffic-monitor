from __future__ import annotations

import csv
import io
import json
import socket
import tempfile
import threading
import time
import unittest
import urllib.error
import urllib.request
from pathlib import Path
from types import SimpleNamespace

from clash_traffic_monitor.analytics import Analytics
from clash_traffic_monitor.config import MonitorSettings
from clash_traffic_monitor.models import ObservedConnection
from clash_traffic_monitor.storage import Storage
from clash_traffic_monitor.web import (
    STATIC_INDEX,
    WebServerError,
    build_proxy_delays,
    build_status,
    create_server,
    dashboard_url,
)


def observed(cid: str, started_at: int, **kw) -> ObservedConnection:
    data = dict(
        id=cid,
        started_at=started_at,
        last_seen_at=started_at + 500,
        app="Google Chrome",
        site="example.com",
        proxy_node="日本02",
        proxy_group="宝妈云",
        subscription="宝妈云",
        network="tcp",
        connection_type="HTTP",
        rule="Domain",
        upload_bytes=100,
        download_bytes=200,
        chains=("日本02", "宝妈云"),
    )
    data.update(kw)
    return ObservedConnection(**data)


class WebTestBase(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls._tmp = tempfile.TemporaryDirectory()
        cls.root = Path(cls._tmp.name)
        cls.settings = MonitorSettings(data_dir=cls.root, db_path=cls.root / "traffic.db", web_host="127.0.0.1", web_port=0)
        cls.storage = Storage(cls.settings.db_path)
        now = int(time.time() * 1000)
        cls.now = now
        cls.storage.sync_snapshot(
            [
                observed("w1", now - 3_600_000, upload_bytes=1000, download_bytes=2000),
                observed(
                    "w2",
                    now - 1_800_000,
                    app="WorkBuddy",
                    site="www.workbuddy.cn",
                    proxy_node="DIRECT",
                    proxy_group="",
                    subscription="直连",
                    upload_bytes=10,
                    download_bytes=20,
                    last_seen_at=now - 1_700_000,
                ),
            ],
            now - 1000,
        )
        # 只有 w1 继续出现在快照里 → w2 变为已结束
        cls.storage.sync_snapshot(
            [observed("w1", now - 3_600_000, upload_bytes=1500, download_bytes=2500, last_seen_at=now - 500)],
            now,
        )
        cls.server = create_server(cls.settings, cls.storage)
        cls.port = cls.server.server_address[1]
        cls.base = f"http://127.0.0.1:{cls.port}"
        cls.thread = threading.Thread(target=cls.server.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True)
        cls.thread.start()

    @classmethod
    def tearDownClass(cls) -> None:
        cls.server.shutdown()
        cls.server.server_close()
        cls.thread.join(timeout=3)
        cls.storage.close()
        cls._tmp.cleanup()

    def get(self, path: str) -> tuple[int, dict, bytes]:
        req = urllib.request.Request(self.base + path, method="GET")
        try:
            with urllib.request.urlopen(req, timeout=5) as res:
                return res.status, dict(res.headers.items()), res.read()
        except urllib.error.HTTPError as exc:
            try:
                body = exc.read()
                return exc.code, dict(exc.headers.items()), body
            finally:
                exc.close()

    def get_json(self, path: str) -> tuple[int, dict, dict]:
        status, headers, body = self.get(path)
        return status, headers, json.loads(body.decode("utf-8"))


class StaticAndHeadersTests(WebTestBase):
    def test_index_html_is_single_file_dashboard(self) -> None:
        status, headers, body = self.get("/")
        self.assertEqual(status, 200)
        html = body.decode("utf-8")
        self.assertIn("Clash Verge 流量监控", html)
        self.assertIn("<style>", html)
        self.assertIn("<script>", html)
        # 单文件：不引用任何外部脚本/样式/字体/图片
        self.assertNotIn("<script src", html)
        self.assertNotIn("<link rel=\"stylesheet\"", html)
        self.assertNotIn("http://", html)
        self.assertNotIn("https://", html)
        lowered = headers.get("Content-Security-Policy", "")
        self.assertIn("default-src 'self'", lowered)
        self.assertIn("script-src 'self' 'unsafe-inline'", lowered)
        self.assertEqual(headers.get("X-Frame-Options"), "DENY")
        self.assertEqual(headers.get("X-Content-Type-Options"), "nosniff")
        self.assertEqual(headers.get("Cache-Control"), "no-store")
        self.assertEqual(STATIC_INDEX.name, "index.html")

    def test_favicon_and_unknown_paths(self) -> None:
        status, _, body = self.get("/favicon.ico")
        self.assertEqual((status, body), (204, b""))
        status, headers, body = self.get("/nope")
        self.assertEqual(status, 404)
        self.assertIn("text/plain", headers.get("Content-Type", ""))
        status, _, payload = self.get_json("/api/nope")
        self.assertEqual(status, 404)
        self.assertEqual(payload, {"error": "接口不存在"})

    def test_read_only_methods_rejected(self) -> None:
        for method in ("POST", "PUT", "PATCH", "DELETE"):
            req = urllib.request.Request(self.base + "/api/overview", data=b"{}", method=method)
            try:
                urllib.request.urlopen(req, timeout=5)
                self.fail("应当返回 405")
            except urllib.error.HTTPError as exc:
                try:
                    body = exc.read().decode("utf-8")
                    self.assertEqual(exc.code, 405, msg=method)
                    self.assertEqual(exc.headers.get("Allow"), "GET")
                    self.assertIn("只读", body)
                finally:
                    exc.close()


class StatusApiTests(WebTestBase):
    def test_status_shape(self) -> None:
        status, _, data = self.get_json("/api/status")
        self.assertEqual(status, 200)
        self.assertEqual(
            set(data.keys()),
            {"server_time", "timezone", "monitor_version", "rates", "collector", "clash", "process_matching", "storage", "retention_days"},
        )
        self.assertEqual(set(data["collector"].keys()),
                         {"alive", "clash_connected", "started_at", "last_poll_at", "last_success_at", "last_error",
                          "last_error_at", "consecutive_failures", "poll_interval", "last_poll_ms"})
        self.assertEqual(data["rates"], {"upload_bps": 0, "download_bps": 0})
        self.assertFalse(data["collector"]["alive"])
        self.assertEqual(data["storage"]["total_connections"], 2)
        self.assertEqual(data["storage"]["active_connections"], 1)
        self.assertEqual(data["storage"]["db_path"], str(self.settings.db_path))

    def test_build_status_live_stale_failed_and_stopped(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            storage = Storage(Path(tmp) / "status.db")
            settings = MonitorSettings(data_dir=Path(tmp), db_path=Path(tmp) / "status.db")
            try:
                fresh = build_status(storage, settings, now_ms_value=1000)
                self.assertFalse(fresh["collector"]["alive"])
                self.assertIn("采集器未运行", fresh["collector"]["last_error"] or fresh["process_matching"]["hint"])
                self.assertEqual(fresh["process_matching"]["state"], "unknown")
                self.assertEqual(fresh["process_matching"]["mode"], None)
                self.assertEqual(fresh["clash"]["controller_label"], "未连接")

                now = 1_800_000_000_000
                storage.set_meta_many(
                    {
                        "collector_started_at": now - 10_000,
                        "last_poll_at": now - 1000,
                        "last_poll_ok": True,
                        "process_matching_state": "patched",
                        "process_mode": "always",
                        "controller_kind": "unix",
                        "clash_version": "v1.19.35",
                        "poll_interval": 1.0,
                        "last_poll_ms": 4,
                        "last_error": None,
                        "retention_days": 30,
                        "upload_rate_bps": 2048,
                        "download_rate_bps": 10_485_760,
                    },
                    now,
                )
                live = build_status(storage, settings, now_ms_value=now)
                self.assertTrue(live["collector"]["alive"])
                self.assertTrue(live["collector"]["clash_connected"])
                self.assertEqual(live["rates"], {"upload_bps": 2048, "download_bps": 10_485_760})
                self.assertEqual(live["collector"]["last_poll_ms"], 4)
                self.assertEqual(live["clash"]["controller_label"], "Unix 套接字")
                self.assertEqual(live["process_matching"]["mode"], "always")
                self.assertTrue(live["process_matching"]["ok"])
                self.assertIn("find-process-mode=always", live["process_matching"]["hint"])
                self.assertEqual(live["retention_days"], 30)

                # 轮询超时未更新 → 视为未运行
                stale = build_status(storage, settings, now_ms_value=now + 20_000)
                self.assertFalse(stale["collector"]["alive"])
                self.assertFalse(stale["collector"]["clash_connected"])

                # 最近一次采集失败
                storage.set_meta_many(
                    {"last_poll_at": now, "last_poll_ok": False, "last_error": "连接被拒绝", "last_error_at": now, "consecutive_failures": 3},
                    now,
                )
                failed = build_status(storage, settings, now_ms_value=now + 500)
                self.assertTrue(failed["collector"]["alive"])
                self.assertFalse(failed["collector"]["clash_connected"])
                self.assertEqual(failed["collector"]["last_error"], "连接被拒绝")
                self.assertEqual(failed["collector"]["consecutive_failures"], 3)
                # 最近一次轮询失败时不出示旧速率
                self.assertEqual(failed["rates"], {"upload_bps": 0, "download_bps": 0})

                # 采集器正常停止后不显示为存活
                storage.set_meta_many({"collector_stopped_at": now + 1000, "last_poll_at": now, "last_poll_ok": True}, now + 1000)
                stopped = build_status(storage, settings, now_ms_value=now + 1500)
                self.assertFalse(stopped["collector"]["alive"])
                self.assertFalse(stopped["collector"]["clash_connected"])

                # 关闭应用识别
                storage.set_meta_many(
                    {"collector_started_at": now + 2000, "collector_stopped_at": None, "last_poll_at": now + 2100,
                     "last_poll_ok": True, "process_matching_enabled": False, "process_matching_state": "off"},
                    now + 2100,
                )
                disabled = build_status(storage, settings, now_ms_value=now + 2200)
                self.assertTrue(disabled["collector"]["alive"])
                self.assertFalse(disabled["process_matching"]["enabled"])
                self.assertFalse(disabled["process_matching"]["ok"])
                self.assertIn("已关闭", disabled["process_matching"]["hint"])
            finally:
                storage.close()

    def test_dashboard_url(self) -> None:
        common = {"data_dir": self.root, "db_path": self.root / "x.db"}
        self.assertEqual(dashboard_url(MonitorSettings(web_host="127.0.0.1", web_port=8787, **common)), "http://127.0.0.1:8787/")
        self.assertEqual(dashboard_url(MonitorSettings(web_host="0.0.0.0", web_port=8787, **common)), "http://127.0.0.1:8787/")
        self.assertEqual(dashboard_url(MonitorSettings(web_host="::1", web_port=8787, **common)), "http://[::1]:8787/")

    def test_port_in_use_raises_web_server_error(self) -> None:
        busy = MonitorSettings(
            data_dir=self.root, db_path=self.root / "busy.db", web_host="127.0.0.1", web_port=self.port
        )
        with self.assertRaises(WebServerError) as ctx:
            create_server(busy, self.storage)
        self.assertIn("无法监听", str(ctx.exception))


class DataApiTests(WebTestBase):
    def test_overview_matches_seeded_data(self) -> None:
        status, _, data = self.get_json("/api/overview?range=24h")
        self.assertEqual(status, 200)
        self.assertEqual(data["totals"], {"upload": 1510, "download": 2520, "total": 4030, "connections": 2, "active": 1})
        self.assertEqual((data["proxied"]["total"], data["direct"]["total"], data["blocked"]["total"]), (4000, 30, 0))
        self.assertEqual([(s["key"], s["total"]) for s in data["subscriptions"]], [("宝妈云", 4000), ("直连", 30)])

    def test_filters_and_empty_results(self) -> None:
        _, _, filtered = self.get_json("/api/overview?range=24h&subscription=%E7%9B%B4%E8%BF%9E")
        self.assertEqual(filtered["totals"]["connections"], 1)
        self.assertEqual(filtered["totals"]["total"], 30)
        _, _, searched = self.get_json("/api/overview?range=24h&search=workbuddy")
        self.assertEqual(searched["totals"]["total"], 30)
        _, _, empty = self.get_json("/api/overview?range=1h&since=2020-01-01T00:00:00&until=2020-01-02T00:00:00")
        self.assertEqual(empty["totals"]["total"], 0)
        self.assertEqual(empty["subscriptions"], [])
        _, _, all_time = self.get_json("/api/overview?range=all")
        self.assertEqual(all_time["totals"]["total"], 4030)

    def test_trend(self) -> None:
        status, _, data = self.get_json("/api/trend?range=24h&interval=1h")
        self.assertEqual(status, 200)
        self.assertEqual(data["interval"], "1h")
        self.assertEqual(sum(p["total"] for p in data["points"]), 4030)
        self.assertIsNotNone(data["peak"])
        # 两条种子记录可能跨越整点落在同一或相邻小时桶，峰值取各桶最大值
        self.assertEqual(data["peak"]["total"], max(p["total"] for p in data["points"]))
        self.assertGreaterEqual(data["peak"]["total"], 4000)
        self.assertIsNone(data["compare"])
        _, _, compared = self.get_json("/api/trend?range=24h&interval=1h&compare=1")
        self.assertEqual(compared["compare"]["totals"]["total"], 0)
        self.assertEqual(compared["compare"]["delta_bytes"], 4030)
        self.assertIsNone(compared["compare"]["delta_ratio"])
        _, _, bad = self.get_json("/api/trend?range=24h&interval=2m")
        self.assertEqual(bad, {"error": "不支持的时间粒度：2m"})

    def test_rankings(self) -> None:
        status, _, data = self.get_json("/api/rankings?range=24h&limit=1")
        self.assertEqual(status, 200)
        self.assertEqual(len(data["nodes"]), 1)
        self.assertEqual(data["nodes"][0]["key"], "日本02")
        self.assertEqual(data["nodes"][0]["avg_bytes"], 4000)
        self.assertEqual(data["nodes"][0]["prev_total"], 0)
        self.assertIsNone(data["nodes"][0]["delta_ratio"])
        self.assertEqual(data["others"]["nodes"]["count"], 1)
        self.assertEqual(data["others"]["nodes"]["total"], 30)
        self.assertEqual(data["totals"]["total"], 4030)
        status, _, data = self.get_json("/api/rankings?range=24h&limit=500")
        self.assertEqual(status, 400)

    def test_details_sort_paginate_and_errors(self) -> None:
        status, _, data = self.get_json("/api/details?range=24h&page=1&page_size=1&sort=total&order=desc")
        self.assertEqual(status, 200)
        self.assertEqual((data["total"], data["pages"], data["page"], data["page_size"]), (2, 2, 1, 1))
        self.assertEqual(data["items"][0]["app"], "Google Chrome")
        self.assertEqual(data["items"][0]["total"], 4000)
        self.assertTrue(data["items"][0]["active"])
        _, _, page2 = self.get_json("/api/details?range=24h&page=2&page_size=1&sort=total&order=desc")
        self.assertEqual(page2["items"][0]["app"], "WorkBuddy")
        self.assertFalse(page2["items"][0]["active"])
        self.assertIsNotNone(page2["items"][0]["ended_at"])
        _, _, page99 = self.get_json("/api/details?range=24h&page=99&page_size=1&sort=total&order=desc")
        self.assertEqual(page99["page"], 2)

        for query in ("page=0", "page=abc", "page_size=201", "sort=evil", "order=up"):
            status, _, payload = self.get_json("/api/details?range=24h&" + query)
            self.assertEqual(status, 400, msg=query)
            self.assertIn("error", payload)

    def test_options(self) -> None:
        status, _, data = self.get_json("/api/options")
        self.assertEqual(status, 200)
        self.assertEqual(set(data.keys()), {"subscriptions", "nodes", "sites", "apps"})
        self.assertIn({"value": "www.workbuddy.cn", "total": 30}, data["sites"])
        self.assertEqual([x["value"] for x in data["subscriptions"]], ["宝妈云", "直连"])

    def test_csv_export(self) -> None:
        status, headers, body = self.get("/api/export.csv?range=24h&sort=total&order=desc")
        self.assertEqual(status, 200)
        self.assertIn("text/csv", headers.get("Content-Type", ""))
        self.assertIn("attachment", headers.get("Content-Disposition", ""))
        self.assertTrue(body.startswith(b"\xef\xbb\xbf"))
        text = body.decode("utf-8-sig")
        rows = list(csv.reader(io.StringIO(text)))
        self.assertEqual(rows[0][:4], ["时间", "应用/工具", "访问网站", "代理节点"])
        self.assertEqual(len(rows), 3)
        self.assertEqual(rows[1][1:8], ["Google Chrome", "example.com", "日本02", "宝妈云", "1500", "2500", "4000"])
        self.assertEqual(rows[2][1:8], ["WorkBuddy", "www.workbuddy.cn", "DIRECT", "直连", "10", "20", "30"])

    def test_bad_query_parameters_return_400(self) -> None:
        for path in (
            "/api/overview?range=bogus",
            "/api/trend?range=24h&interval=nope",
            "/api/overview?since=2026-12-30T00:00:00&until=2026-12-29T00:00:00",
            "/api/overview?since=not-a-date",
            "/api/details?range=24h&sort=password",
        ):
            status, headers, body = self.get(path)
            self.assertEqual(status, 400, msg=path)
            self.assertIn("application/json", headers.get("Content-Type", ""))
            self.assertIn("error", json.loads(body.decode("utf-8")))


class DelaysApiTests(WebTestBase):
    def test_proxy_delays_endpoint(self) -> None:
        now = int(time.time() * 1000)
        self.storage.add_node_delays(
            [("日本03", "宝妈云", 80), ("日本02", "宝妈云", 150), ("香港01", "宝妈云", -1)],
            at_ms=now - 2 * 3_600_000,
        )
        self.storage.add_node_delays(
            [("日本03", "宝妈云", 120), ("日本02", "宝妈云", 200)],
            at_ms=now - 60_000,
        )
        status, _, data = self.get_json("/api/proxy/delays")
        self.assertEqual(status, 200)
        self.assertEqual(data["retention_days"], 7)
        self.assertEqual(data["bucket_ms"], 3_600_000)
        self.assertEqual(data["latency_threshold_ms"], 3000)
        self.assertEqual(data["sample_interval_seconds"], 300)
        self.assertFalse(data["available"])
        self.assertEqual(data["group"], "")
        self.assertEqual([n["name"] for n in data["nodes"]], ["日本03", "日本02", "香港01"])
        by_name = {n["name"]: n for n in data["nodes"]}
        jp3 = by_name["日本03"]
        self.assertEqual((jp3["latest_ms"], jp3["latest_at"]), (120, now - 60_000))
        self.assertTrue(jp3["latest_ok"])
        self.assertEqual((jp3["samples"], jp3["ok_count"], jp3["success_rate"]), (2, 2, 1.0))
        self.assertEqual((jp3["avg_ms"], jp3["min_ms"], jp3["max_ms"]), (100, 80, 120))
        self.assertEqual(len(jp3["history"]), 2)
        self.assertEqual(sum(h["count"] for h in jp3["history"]), 2)
        self.assertEqual(jp3["group"], "宝妈云")
        hk = by_name["香港01"]
        self.assertEqual(hk["latest_ms"], -1)
        self.assertFalse(hk["latest_ok"])
        self.assertEqual((hk["samples"], hk["ok_count"], hk["success_rate"]), (1, 0, 0.0))
        self.assertIsNone(hk["avg_ms"])
        self.assertIsNone(hk["min_ms"])

    def test_build_proxy_delays_filters_old_samples_and_uses_guard(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            storage = Storage(Path(tmp) / "delays.db")
            try:
                settings = MonitorSettings(
                    data_dir=Path(tmp),
                    db_path=Path(tmp) / "delays.db",
                    guard={"latency_threshold_ms": 600, "delay_sample_interval": 60},
                )
                now = 1_800_000_000_000
                storage.add_node_delays(
                    [("健康", "组A", 50), ("慢", "组A", 900), ("超时", "组A", -1)],
                    at_ms=now - 1000,
                )
                storage.set_meta(
                    "guard_status", {"selector_group": "组A", "current_node": "健康"}, now_ms=now
                )
                with storage.reading() as db:
                    db.execute(
                        "INSERT INTO node_delays (at_ms, node, group_name, delay_ms) VALUES (?, ?, ?, ?)",
                        (now - 8 * 86_400_000, "旧节点", "组A", 30),
                    )
                    db.commit()
                data = build_proxy_delays(storage, settings, None, now_ms_value=now)
                self.assertEqual([n["name"] for n in data["nodes"]], ["健康", "慢", "超时"])
                self.assertNotIn("旧节点", [n["name"] for n in data["nodes"]])
                self.assertFalse(data["available"])
                self.assertEqual(data["latency_threshold_ms"], 600)
                self.assertEqual(data["sample_interval_seconds"], 60)
                self.assertEqual(data["group"], "组A")
                self.assertEqual(data["current_node"], "健康")
                by_name = {n["name"]: n for n in data["nodes"]}
                self.assertEqual(by_name["健康"]["group"], "组A")
                self.assertTrue(by_name["健康"]["is_current"])
                self.assertTrue(by_name["健康"]["latest_ok"])
                self.assertFalse(by_name["慢"]["is_current"])
                self.assertEqual(by_name["慢"]["latest_ms"], 900)
                self.assertFalse(by_name["慢"]["latest_ok"])  # 900 > 600 阈值

                fake_guard = SimpleNamespace(latency_threshold_ms=500, delay_sample_interval=120)
                data2 = build_proxy_delays(storage, settings, fake_guard, now_ms_value=now)
                self.assertTrue(data2["available"])
                self.assertEqual(data2["latency_threshold_ms"], 500)
                self.assertEqual(data2["sample_interval_seconds"], 120)
                by_name2 = {n["name"]: n for n in data2["nodes"]}
                self.assertTrue(by_name2["健康"]["latest_ok"])
                self.assertFalse(by_name2["慢"]["latest_ok"])
            finally:
                storage.close()


class ReportAndUpdateEndpointTests(WebTestBase):
    def test_report_json_md_csv(self) -> None:
        date = time.strftime("%Y-%m-%d", time.localtime(self.now / 1000))
        status, _, data = self.get_json(f"/api/report?kind=day&date={date}&top=2")
        self.assertEqual(status, 200)
        self.assertEqual(data["kind"], "day")
        self.assertEqual(data["label"], date)
        self.assertIn("totals", data)
        self.assertLessEqual(len(data["apps"]), 2)

        status, headers, body = self.get(f"/api/report?kind=week&date={date}&format=md")
        self.assertEqual(status, 200)
        self.assertIn("text/markdown", headers.get("Content-Type", ""))
        self.assertIn("# 流量周报", body.decode("utf-8"))
        self.assertIn("attachment; filename=", headers.get("Content-Disposition", ""))

        status, headers, body = self.get("/api/report?kind=day&format=csv")
        self.assertEqual(status, 200)
        self.assertIn("text/csv", headers.get("Content-Type", ""))
        self.assertTrue(body.decode("utf-8-sig").startswith("section,name"))

        status, _, data = self.get_json("/api/report?kind=month")
        self.assertEqual(status, 400)
        self.assertIn("报表周期", data["error"])
        status, _, data = self.get_json("/api/report?format=xml")
        self.assertEqual(status, 400)
        self.assertIn("报表格式", data["error"])

    def test_update_endpoint_uses_checker(self) -> None:
        class FakeUpdates:
            def check(self) -> dict:
                return {
                    "enabled": True,
                    "current": "1.0.0",
                    "has_update": True,
                    "latest": "9.9.9",
                    "url": "https://example.test/release",
                }

        original = self.server.updates
        self.server.updates = FakeUpdates()
        try:
            status, _, data = self.get_json("/api/update")
        finally:
            self.server.updates = original
        self.assertEqual(status, 200)
        self.assertTrue(data["has_update"])
        self.assertEqual(data["latest"], "9.9.9")


if __name__ == "__main__":
    unittest.main()

from __future__ import annotations

import http.client
import json
import tempfile
import threading
import unittest
from pathlib import Path

from clash_traffic_monitor.config import MonitorSettings
from clash_traffic_monitor.profiles import ProfilesError
from clash_traffic_monitor.storage import Storage
from clash_traffic_monitor.web import STATIC_INDEX, create_server


class FakeProfiles:
    def __init__(self) -> None:
        self.status_payload = {
            "available": True,
            "reason": None,
            "current_uid": "cur1",
            "clash_running": True,
            "profiles": [
                {
                    "uid": "cur1",
                    "name": "宝妈云",
                    "type": "remote",
                    "is_current": True,
                    "file": "cur.yaml",
                    "url_host": "provider.example.com",
                    "node_count": 12,
                    "group_count": 3,
                    "selected": [{"name": "宝妈云", "now": "日本02"}],
                    "upload": 100,
                    "download": 200,
                    "used": 300,
                    "total": 1000,
                    "remaining": 700,
                    "expire": 0,
                    "updated": 1798731025,
                    "update_interval": 1440,
                    "allow_auto_update": True,
                    "parse_error": None,
                }
            ],
            "busy": False,
            "action": None,
            "last_action": None,
            "generated_at": 1_800_000_000_000,
        }
        self.started: list[tuple[str, dict, str]] = []
        self.error: ProfilesError | None = None

    def status(self) -> dict:
        return json.loads(json.dumps(self.status_payload))

    def start_action(self, action: str, payload: dict | None = None, *, source: str = "web") -> None:
        if self.error is not None:
            raise self.error
        data = dict(payload or {})
        if action in ("delete", "restore") and data.get("confirm") is not True:
            raise ProfilesError("该操作需要确认（confirm=true）", "confirm_required")
        self.started.append((action, data, source))


class ProfilesWebBase(unittest.TestCase):
    with_profiles = True

    @classmethod
    def start_server(cls) -> None:
        cls._tmp = tempfile.TemporaryDirectory()
        root = Path(cls._tmp.name)
        cls.settings = MonitorSettings(
            data_dir=root, db_path=root / "traffic.db", web_host="127.0.0.1", web_port=0
        )
        cls.storage = Storage(cls.settings.db_path)
        cls.profiles: FakeProfiles | None = FakeProfiles() if cls.with_profiles else None
        cls.server = create_server(cls.settings, cls.storage, profiles=cls.profiles)
        cls.port = cls.server.server_address[1]
        cls.token = cls.server.csrf_token
        cls.thread = threading.Thread(
            target=cls.server.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True
        )
        cls.thread.start()

    @classmethod
    def stop_server(cls) -> None:
        cls.server.shutdown()
        cls.server.server_close()
        cls.thread.join(timeout=3)
        cls.storage.close()
        cls._tmp.cleanup()

    def setUp(self) -> None:
        if self.profiles is not None:
            self.profiles.started = []
            self.profiles.error = None

    def raw_request(
        self, method: str, path: str, *, body: bytes | None = None, headers: dict[str, str] | None = None
    ) -> tuple[int, dict[str, str], bytes]:
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=5)
        try:
            conn.request(method, path, body=body, headers=headers or {})
            resp = conn.getresponse()
            data = resp.read()
            return resp.status, dict(resp.getheaders()), data
        finally:
            conn.close()

    def get_json(self, path: str) -> tuple[int, dict]:
        status, _, body = self.raw_request("GET", path)
        return status, json.loads(body.decode("utf-8"))

    def action_headers(self, **overrides: str | None) -> dict[str, str]:
        headers: dict[str, str | None] = {
            "X-CVTM-Token": self.token,
            "Content-Type": "application/json",
            "Origin": f"http://127.0.0.1:{self.port}",
        }
        headers.update(overrides)
        return {key: value for key, value in headers.items() if value is not None}

    def post_action(
        self, payload: dict | bytes, *, headers: dict[str, str] | None = None, path: str = "/api/subscriptions/action"
    ) -> tuple[int, dict]:
        body = payload if isinstance(payload, bytes) else json.dumps(payload).encode("utf-8")
        status, _, raw = self.raw_request(
            "POST", path, body=body, headers=self.action_headers() if headers is None else headers
        )
        try:
            data = json.loads(raw.decode("utf-8")) if raw else {}
        except json.JSONDecodeError:
            data = {"_raw": raw.decode("utf-8", "replace")}
        return status, data


class SubscriptionsWebTests(ProfilesWebBase):
    with_profiles = True

    @classmethod
    def setUpClass(cls) -> None:
        cls.start_server()

    @classmethod
    def tearDownClass(cls) -> None:
        cls.stop_server()

    def test_page_has_new_views(self) -> None:
        status, headers, body = self.raw_request("GET", "/")
        self.assertEqual(status, 200)
        html = body.decode("utf-8")
        for needle in (
            "监控面板",
            "订阅管理",
            "流量看板",
            "id=\"viewNav\"",
            "id=\"viewSubscriptions\"",
            "id=\"backupSection\"",
            "id=\"backupList\"",
            "sub-spark",
            "/api/notifications",
        ):
            self.assertIn(needle, html)
        self.assertIn(f'<meta name="cvtm-token" content="{self.token}">', html)

    def test_get_subscriptions_returns_service_payload(self) -> None:
        status, data = self.get_json("/api/subscriptions")
        self.assertEqual(status, 200)
        self.assertTrue(data["available"])
        self.assertEqual(data["current_uid"], "cur1")
        self.assertEqual(data["profiles"][0]["name"], "宝妈云")
        self.assertEqual(data["profiles"][0]["url_host"], "provider.example.com")
        self.assertNotIn("url", data["profiles"][0])
        self.assertNotIn("http", json.dumps(data))

    def test_post_actions_accepted(self) -> None:
        cases = [
            ({"action": "add", "name": "新订阅", "url": "https://a.example/sub"}, "add"),
            ({"action": "update", "uid": "cur1"}, "update"),
            ({"action": "activate", "uid": "cur1"}, "activate"),
            ({"action": "delete", "uid": "cur1", "confirm": True}, "delete"),
        ]
        for payload, action in cases:
            with self.subTest(action=action):
                status, data = self.post_action(payload)
                self.assertEqual((status, data), (202, {"accepted": True, "action": action}))
        self.assertEqual([item[0] for item in self.profiles.started], ["add", "update", "activate", "delete"])
        self.assertTrue(all(item[2] == "web" for item in self.profiles.started))
        self.assertEqual(self.profiles.started[0][1]["url"], "https://a.example/sub")

    def test_delete_requires_confirm(self) -> None:
        status, data = self.post_action({"action": "delete", "uid": "cur1"})
        self.assertEqual(status, 400)
        self.assertEqual(data["code"], "confirm_required")
        self.assertIn("确认", data["error"])
        status, data = self.post_action({"action": "delete", "uid": "cur1", "confirm": "yes"})
        self.assertEqual(status, 400)
        self.assertEqual(self.profiles.started, [])

    def test_bad_action_and_service_errors(self) -> None:
        status, data = self.post_action({"action": "drop", "uid": "cur1"})
        self.assertEqual(status, 400)
        self.assertIn("不支持", data["error"])
        self.assertIn("restore", data["error"])
        self.profiles.error = ProfilesError("已有订阅操作正在进行，请稍候", "busy")
        status, data = self.post_action({"action": "update", "uid": "cur1"})
        self.assertEqual(status, 409)
        self.assertEqual(data["code"], "busy")
        self.profiles.error = ProfilesError("未找到该订阅", "not_found")
        status, data = self.post_action({"action": "update", "uid": "nope"})
        self.assertEqual(status, 400)
        self.assertEqual(data["code"], "not_found")

    def test_token_origin_content_type_and_body_validation(self) -> None:
        body = json.dumps({"action": "update", "uid": "cur1"}).encode("utf-8")
        headers = self.action_headers()
        del headers["X-CVTM-Token"]
        status, _, raw = self.raw_request("POST", "/api/subscriptions/action", body=body, headers=headers)
        self.assertEqual(status, 403)
        self.assertIn("X-CVTM-Token", json.loads(raw)["error"])

        status, data = self.post_action(
            {"action": "update", "uid": "cur1"}, headers=self.action_headers(**{"X-CVTM-Token": "bad"})
        )
        self.assertEqual(status, 403)

        for bad_headers in (
            self.action_headers(Origin="http://evil.example"),
            self.action_headers(**{"Sec-Fetch-Site": "cross-site"}),
        ):
            with self.subTest(headers=bad_headers):
                status, data = self.post_action({"action": "update", "uid": "cur1"}, headers=bad_headers)
                self.assertEqual(status, 403)

        status, data = self.post_action(
            {"action": "update", "uid": "cur1"}, headers=self.action_headers(**{"Content-Type": "text/plain"})
        )
        self.assertEqual(status, 415)
        self.assertIn("Content-Type", data["error"])

        for raw_body, expected in (
            (b"not-json", 400),
            (b"[1,2,3]", 400),
            (b"", 400),
            (b'{"action":"add","url":"' + b"a" * 5000 + b'"}', 413),
        ):
            with self.subTest(raw=raw_body[:20]):
                status, _ = self.post_action(raw_body)
                self.assertEqual(status, expected)
        self.assertEqual(self.profiles.started, [])

    def test_restore_requires_confirm_and_accepted(self) -> None:
        payload = {"action": "restore", "backup": "profiles-1800000000000-1.yaml"}
        status, data = self.post_action(payload)
        self.assertEqual(status, 400)
        self.assertEqual(data["code"], "confirm_required")
        status, data = self.post_action({**payload, "confirm": True})
        self.assertEqual((status, data), (202, {"accepted": True, "action": "restore"}))
        self.assertEqual(self.profiles.started[-1][0], "restore")
        self.assertEqual(self.profiles.started[-1][1]["backup"], "profiles-1800000000000-1.yaml")

    def test_notifications_endpoint(self) -> None:
        status, headers, body = self.raw_request("GET", "/api/notifications")
        self.assertEqual(status, 200)
        self.assertEqual(headers.get("Cache-Control"), "no-store")
        data = json.loads(body)
        self.assertTrue(data["enabled"])
        self.assertIn("generated_at", data)
        self.assertIsInstance(data["items"], list)
        self.assertEqual(data["items"], [])
        self.storage.add_notification(
            "subscription", "warn", "订阅「宝妈云」流量余量不足", "剩余 1.0 GB", dedupe_key="secret-key"
        )
        status, data = self.get_json("/api/notifications")
        self.assertEqual(status, 200)
        self.assertEqual(len(data["items"]), 1)
        item = data["items"][0]
        self.assertEqual(item["title"], "订阅「宝妈云」流量余量不足")
        self.assertEqual(item["level"], "warn")
        self.assertEqual(item["kind"], "subscription")
        self.assertNotIn("dedupe_key", item)
        self.assertNotIn("secret-key", json.dumps(data, ensure_ascii=False))

    def test_other_methods_still_405(self) -> None:
        for method in ("PUT", "PATCH", "DELETE"):
            with self.subTest(method=method):
                status, headers, _ = self.raw_request(method, "/api/subscriptions/action")
                self.assertEqual(status, 405)
                self.assertEqual(headers.get("Allow"), "GET")
        status, _, raw = self.raw_request(
            "POST", "/api/overview", body=b"{}", headers=self.action_headers()
        )
        self.assertEqual(status, 405)
        self.assertIn("只读", json.loads(raw)["error"])

    def test_proxy_isolation(self) -> None:
        # 代理守护未启用时，代理写接口仍返回 503；订阅接口独立可用
        status, data = self.post_action({"action": "check"}, path="/api/proxy/action")
        self.assertEqual(status, 503)
        status, data = self.get_json("/api/subscriptions")
        self.assertEqual(status, 200)
        self.assertTrue(data["available"])


class SubscriptionsWebNoServiceTests(ProfilesWebBase):
    with_profiles = False

    @classmethod
    def setUpClass(cls) -> None:
        cls.start_server()

    @classmethod
    def tearDownClass(cls) -> None:
        cls.stop_server()

    def test_get_without_service(self) -> None:
        status, data = self.get_json("/api/subscriptions")
        self.assertEqual(status, 200)
        self.assertFalse(data["available"])
        self.assertIn("未找到 Clash Verge 配置目录", data["reason"])
        self.assertEqual(data["profiles"], [])
        self.assertFalse(data["busy"])

    def test_notifications_available_without_service(self) -> None:
        status, data = self.get_json("/api/notifications")
        self.assertEqual(status, 200)
        self.assertTrue(data["enabled"])
        self.assertEqual(data["items"], [])
        self.assertEqual(data["generated_at"] > 0, True)

    def test_post_without_service(self) -> None:
        # 无 token 仍是 403（校验优先于服务可用性）
        status, _ = self.post_action(
            {"action": "update", "uid": "x"}, headers=self.action_headers(**{"X-CVTM-Token": "bad"})
        )
        self.assertEqual(status, 403)
        status, data = self.post_action({"action": "update", "uid": "x"})
        self.assertEqual(status, 503)
        self.assertIn("订阅管理未启用", data["error"])


if __name__ == "__main__":
    unittest.main()

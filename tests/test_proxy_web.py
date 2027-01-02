from __future__ import annotations

import http.client
import json
import tempfile
import threading
import unittest
from pathlib import Path
from typing import Any

from clash_traffic_monitor.config import MonitorSettings
from clash_traffic_monitor.guard import GuardError, default_proxy_status
from clash_traffic_monitor.storage import Storage
from clash_traffic_monitor.config import GUARD_POLICY_DEFAULTS
from clash_traffic_monitor.web import STATIC_INDEX, create_server


class FakeGuard:
    def __init__(self) -> None:
        self.policy = dict(GUARD_POLICY_DEFAULTS)
        self.status_payload = {
            **default_proxy_status(True, 7897),
            "running": True,
            "level": "ok",
            "summary": "代理正常",
            "hint": "系统代理已生效，经代理联网正常（120 ms）。",
            "gui_running": True,
            "core_running": True,
            "port_listening": True,
            "system_proxy_on": True,
            "system_proxy_services": ["Ethernet"],
            "api_listening": True,
            "online": True,
            "http_code": 204,
            "latency_ms": 120,
            "vpn_on": True,
            "ok": True,
            "selector_group": "宝妈云",
            "current_node": "日本03",
            "node_count": 12,
            "events": [
                {"id": 1, "at_ms": 1_700_000_000_000, "kind": "ensure", "ok": True, "code": "enabled", "message": "代理已开启", "detail": {}}
            ],
        }
        self.check_calls = 0
        self.started: list[tuple[str, bool, str]] = []
        self.error: GuardError | None = None
        self.selection_calls: list[tuple[str, Any]] = []
        self.preference_calls: list[str] = []

    def select_node(self, node: str) -> dict:
        if node == "不存在":
            raise GuardError("没有该节点", code="node_not_found")
        self.selection_calls.append(("node", node))
        return {"node": node, "region": "日本"}

    def select_region(self, region: str) -> dict:
        self.selection_calls.append(("region", region))
        return {"node": "日本03", "region": region}

    def restore_auto(self) -> dict:
        self.selection_calls.append(("auto", ""))
        return {"node": "自动选择"}

    def set_preferred_region(self, region: str) -> dict:
        self.preference_calls.append(region)
        return {"preferred_region": region}

    def status(self, include_events: bool = True) -> dict:
        payload = json.loads(json.dumps(self.status_payload))
        payload["policy"] = dict(self.policy)
        if not include_events:
            payload["events"] = []
        return payload

    def request_check(self) -> None:
        self.check_calls += 1

    def start_action(self, kind: str, *, confirm: bool = False, source: str = "web") -> bool:
        if self.error is not None:
            raise self.error
        if kind == "stop" and not confirm:
            raise GuardError("关闭代理需要二次确认", code="confirm_required")
        self.started.append((kind, bool(confirm), source))
        return True

    def update_policy(self, patch: dict) -> dict:
        known_bool = ("auto_ensure", "auto_fix", "respect_manual_stop")
        self.policy_updates.append(dict(patch or {}))
        policy = dict(getattr(self, "policy", {}) or GUARD_POLICY_DEFAULTS)
        for key, value in dict(patch or {}).items():
            if key in known_bool and isinstance(value, bool):
                policy[key] = value
            elif key == "fix_trigger" and value in ("offline", "slow", "never"):
                policy[key] = value
            elif key == "bad_stable_seconds" and isinstance(value, (int, float)) and not isinstance(value, bool) and 0 <= value <= 3600:
                policy[key] = float(value)
            elif key == "fix_cooldown_seconds" and isinstance(value, (int, float)) and not isinstance(value, bool) and 30 <= value <= 3600:
                policy[key] = float(value)
            elif key == "max_fixes_per_hour" and isinstance(value, int) and not isinstance(value, bool) and 1 <= value <= 20:
                policy[key] = value
        self.policy = policy
        return dict(policy)


class ProxyWebBase(unittest.TestCase):
    with_guard = True

    @classmethod
    def start_server(cls) -> None:
        cls._tmp = tempfile.TemporaryDirectory()
        root = Path(cls._tmp.name)
        cls.settings = MonitorSettings(
            data_dir=root, db_path=root / "traffic.db", web_host="127.0.0.1", web_port=0
        )
        cls.storage = Storage(cls.settings.db_path)
        cls.guard: FakeGuard | None = FakeGuard() if cls.with_guard else None
        cls.server = create_server(cls.settings, cls.storage, guard=cls.guard)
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
        if self.guard is not None:
            self.guard.check_calls = 0
            self.guard.started = []
            self.guard.error = None

    # ------------------------------------------------------------------
    # 原始 HTTP 请求辅助（可精确控制请求头，不自动补全 Content-Length）
    # ------------------------------------------------------------------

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
        self, payload: dict | bytes, *, headers: dict[str, str] | None = None
    ) -> tuple[int, dict]:
        body = payload if isinstance(payload, bytes) else json.dumps(payload).encode("utf-8")
        status, _, raw = self.raw_request(
            "POST", "/api/proxy/action", body=body, headers=self.action_headers() if headers is None else headers
        )
        try:
            data = json.loads(raw.decode("utf-8")) if raw else {}
        except json.JSONDecodeError:
            data = {"_raw": raw.decode("utf-8", "replace")}
        return status, data


class ProxyWebGuardTests(ProxyWebBase):
    with_guard = True

    @classmethod
    def setUpClass(cls) -> None:
        cls.start_server()

    @classmethod
    def tearDownClass(cls) -> None:
        cls.stop_server()

    def test_page_injects_csrf_token(self) -> None:
        self.assertIn(b"__CVTM_TOKEN__", STATIC_INDEX.read_bytes())
        status, headers, body = self.raw_request("GET", "/")
        self.assertEqual(status, 200)
        html = body.decode("utf-8")
        self.assertNotIn("__CVTM_TOKEN__", html)
        self.assertIn(f'<meta name="cvtm-token" content="{self.token}">', html)
        self.assertIn("代理守护", html)
        self.assertEqual(headers.get("Cache-Control"), "no-store")
        # 每次启动 token 不同
        self.assertGreaterEqual(len(self.token), 24)

    def test_proxy_status_uses_live_guard(self) -> None:
        status, data = self.get_json("/api/proxy/status")
        self.assertEqual(status, 200)
        self.assertTrue(data["running"])
        self.assertEqual(data["level"], "ok")
        self.assertEqual(data["summary"], "代理正常")
        self.assertEqual(data["current_node"], "日本03")
        self.assertEqual(data["selector_group"], "宝妈云")
        self.assertTrue(data["vpn_on"])
        self.assertTrue(data["online"])
        self.assertEqual(data["latency_ms"], 120)
        self.assertEqual(len(data["events"]), 1)
        self.assertEqual(data["events"][0]["kind"], "ensure")

    def test_status_shape_unchanged(self) -> None:
        status, data = self.get_json("/api/status")
        self.assertEqual(status, 200)
        self.assertEqual(
            set(data.keys()),
            {
                "server_time",
                "timezone",
                "monitor_version",
                "rates",
                "collector",
                "clash",
                "process_matching",
                "storage",
                "retention_days",
            },
        )

    def test_action_check(self) -> None:
        status, data = self.post_action(
            {"action": "check"}, headers=self.action_headers(**{"Sec-Fetch-Site": "same-origin"})
        )
        self.assertEqual(status, 202)
        self.assertEqual(data, {"accepted": True, "action": "check"})
        self.assertEqual(self.guard.check_calls, 1)
        self.assertEqual(self.guard.started, [])

    def test_action_ensure_fix_stop(self) -> None:
        status, data = self.post_action({"action": "ensure"})
        self.assertEqual((status, data), (202, {"accepted": True, "action": "ensure"}))
        status, data = self.post_action({"action": "fix"}, headers=self.action_headers(Origin="http://localhost:%d" % self.port))
        self.assertEqual((status, data), (202, {"accepted": True, "action": "fix"}))
        status, data = self.post_action({"action": "fix"}, headers=self.action_headers(Origin=f"http://[::1]:{self.port}"))
        self.assertEqual(status, 202)
        status, data = self.post_action({"action": "stop", "confirm": True})
        self.assertEqual((status, data), (202, {"accepted": True, "action": "stop"}))
        self.assertEqual(
            self.guard.started,
            [("ensure", False, "web"), ("fix", False, "web"), ("fix", False, "web"), ("stop", True, "web")],
        )

    def test_action_stop_requires_confirm(self) -> None:
        status, data = self.post_action({"action": "stop"})
        self.assertEqual(status, 400)
        self.assertEqual(data["code"], "confirm_required")
        self.assertIn("确认", data["error"])
        status, data = self.post_action({"action": "stop", "confirm": "yes"})
        self.assertEqual(status, 400)
        self.assertEqual(data["code"], "confirm_required")
        self.assertEqual(self.guard.started, [])

    def test_action_requires_token(self) -> None:
        body = json.dumps({"action": "check"}).encode("utf-8")
        headers = self.action_headers()
        del headers["X-CVTM-Token"]
        status, _, raw = self.raw_request("POST", "/api/proxy/action", body=body, headers=headers)
        self.assertEqual(status, 403)
        self.assertIn("X-CVTM-Token", json.loads(raw)["error"])

        headers = self.action_headers(**{"X-CVTM-Token": "wrong-token"})
        status, data = self.post_action({"action": "ensure"}, headers=headers)
        self.assertEqual(status, 403)
        self.assertIn("X-CVTM-Token", data["error"])
        self.assertEqual((self.guard.check_calls, self.guard.started), (0, []))

    def test_action_rejects_bad_origin_and_fetch_site(self) -> None:
        for headers in (
            self.action_headers(Origin="http://evil.example"),
            self.action_headers(Origin="null"),
            self.action_headers(Origin=f"http://127.0.0.1:{self.port + 1}"),
            self.action_headers(**{"Sec-Fetch-Site": "cross-site"}),
            self.action_headers(**{"Sec-Fetch-Site": "same-site"}),
        ):
            with self.subTest(headers=headers):
                status, data = self.post_action({"action": "ensure"}, headers=headers)
                self.assertEqual(status, 403)
                self.assertIn("来源", data["error"])
        self.assertEqual(self.guard.started, [])
        # 没有 Origin（如 curl）且未带 Sec-Fetch-Site 时允许；Sec-Fetch-Site: none 也允许
        status, _ = self.post_action({"action": "ensure"}, headers=self.action_headers(Origin=None))
        self.assertEqual(status, 202)
        status, _ = self.post_action(
            {"action": "ensure"}, headers=self.action_headers(Origin=None, **{"Sec-Fetch-Site": "none"})
        )
        self.assertEqual(status, 202)

    def test_action_requires_json_content_type(self) -> None:
        body = json.dumps({"action": "check"}).encode("utf-8")
        for content_type in ("text/plain", "application/x-www-form-urlencoded", None):
            headers = self.action_headers()
            headers.pop("Content-Type")
            if content_type is not None:
                headers["Content-Type"] = content_type
            with self.subTest(content_type=content_type):
                status, _, raw = self.raw_request("POST", "/api/proxy/action", body=body, headers=headers)
                self.assertEqual(status, 415)
                self.assertIn("Content-Type", json.loads(raw)["error"])
        self.assertEqual(self.guard.started, [])

    def test_action_body_validation(self) -> None:
        status, data = self.post_action(b"{bad json")
        self.assertEqual(status, 400)
        self.assertIn("JSON", data["error"])

        status, data = self.post_action(b"[1, 2]")
        self.assertEqual(status, 400)
        self.assertIn("JSON 对象", data["error"])

        status, data = self.post_action(b"")
        self.assertEqual(status, 400)
        self.assertIn("不能为空", data["error"])

        big = json.dumps({"action": "check", "pad": "x" * 5000}).encode("utf-8")
        status, data = self.post_action(big)
        self.assertEqual(status, 413)
        self.assertIn("过大", data["error"])

        # 缺失 Content-Length
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=5)
        try:
            conn.putrequest("POST", "/api/proxy/action", skip_accept_encoding=True)
            for key, value in self.action_headers().items():
                conn.putheader(key, value)
            conn.endheaders(b'{"action":"check"}')
            resp = conn.getresponse()
            raw = resp.read()
        finally:
            conn.close()
        self.assertEqual(resp.status, 400)
        self.assertIn("Content-Length", json.loads(raw)["error"])
        self.assertEqual((self.guard.check_calls, self.guard.started), (0, []))

    def test_action_unknown_action(self) -> None:
        status, data = self.post_action({"action": "reboot"})
        self.assertEqual(status, 400)
        self.assertIn("check / ensure / fix / stop", data["error"])
        status, data = self.post_action({"confirm": True})
        self.assertEqual(status, 400)
        self.assertEqual(self.guard.started, [])

    def test_action_busy_and_guard_errors(self) -> None:
        self.guard.error = GuardError("已有操作正在进行，请稍候再试", code="busy")
        status, data = self.post_action({"action": "fix"})
        self.assertEqual(status, 409)
        self.assertEqual(data["code"], "busy")
        self.assertIn("正在进行", data["error"])

        self.guard.error = GuardError("代理守护已关闭（guard.enabled=false）", code="disabled")
        status, data = self.post_action({"action": "ensure"})
        self.assertEqual(status, 400)
        self.assertEqual(data["code"], "disabled")
        self.guard.error = None
        self.assertEqual(self.guard.started, [])

    def test_other_write_methods_and_paths_rejected(self) -> None:
        status, data = self.post_action({"action": "check"}, headers=self.action_headers())
        self.assertEqual(status, 202)
        for method in ("PUT", "PATCH", "DELETE"):
            status, headers, raw = self.raw_request(method, "/api/proxy/action", body=b"{}")
            self.assertEqual(status, 405, msg=method)
            self.assertEqual(headers.get("Allow"), "GET")
            self.assertIn("只读", json.loads(raw)["error"])
        # 其他路径的 POST 仍为只读 405
        status, headers, raw = self.raw_request(
            "POST", "/api/overview", body=b"{}", headers={"Content-Type": "application/json"}
        )
        self.assertEqual(status, 405)
        self.assertIn("只读", json.loads(raw)["error"])


class ProxyWebNoGuardTests(ProxyWebBase):
    with_guard = False

    def setUp(self) -> None:
        self.start_server()

    def tearDown(self) -> None:
        self.stop_server()

    def test_proxy_status_fallback_without_guard(self) -> None:
        status, data = self.get_json("/api/proxy/status")
        self.assertEqual(status, 200)
        self.assertFalse(data["running"])
        self.assertEqual(data["enabled"], True)
        self.assertEqual(data["level"], "unknown")
        self.assertEqual(data["summary"], "代理守护未运行")
        self.assertEqual(data["mode"], "monitor")
        self.assertEqual(data["mixed_port"], 7897)
        self.assertEqual(data["events"], [])
        self.assertIsNone(data["action"])
        self.assertIsNone(data["last_action"])
        self.assertIn("run / app", data["hint"])

    def test_proxy_status_fallback_uses_stored_snapshot_and_events(self) -> None:
        stored = default_proxy_status(True, 7897)
        stored.update(
            {
                "running": True,
                "level": "ok",
                "summary": "代理正常",
                "hint": "旧提示",
                "checked_at": 1_700_000_000_000,
                "gui_running": True,
                "current_node": "日本03",
                "selector_group": "宝妈云",
                "level_unused": None,
                "action": {"running": True, "kind": "ensure"},
            }
        )
        self.storage.set_meta("guard_status", stored)
        self.storage.add_guard_event("fix", True, "switched", "已从「日本03」切换到「日本02」（90 ms，同地区）。", {"to": "日本02"})
        status, data = self.get_json("/api/proxy/status")
        self.assertEqual(status, 200)
        self.assertFalse(data["running"])
        self.assertEqual(data["level"], "unknown")
        self.assertEqual(data["summary"], "代理守护未运行")
        self.assertIsNone(data["action"])
        self.assertEqual(data["current_node"], "日本03")
        self.assertEqual(data["selector_group"], "宝妈云")
        self.assertTrue(data["gui_running"])
        self.assertIn("仅在 run / app", data["hint"])
        self.assertEqual(len(data["events"]), 1)
        self.assertEqual(data["events"][0]["kind"], "fix")
        self.assertEqual(data["last_action"]["kind"], "fix")
        self.assertEqual(data["last_action"]["message"], "已从「日本03」切换到「日本02」（90 ms，同地区）。")

    def test_action_returns_503_without_guard(self) -> None:
        status, data = self.post_action({"action": "check"})
        self.assertEqual(status, 503)
        self.assertIn("run 或 app", data["error"])
        status, data = self.post_action({"action": "ensure"})
        self.assertEqual(status, 503)

    def test_action_without_token_still_403_before_503(self) -> None:
        body = json.dumps({"action": "ensure"}).encode("utf-8")
        headers = self.action_headers()
        del headers["X-CVTM-Token"]
        status, _, raw = self.raw_request("POST", "/api/proxy/action", body=body, headers=headers)
        self.assertEqual(status, 403)
        self.assertIn("X-CVTM-Token", json.loads(raw)["error"])


class GuardPolicyWebTests(ProxyWebBase):
    def setUp(self) -> None:
        self.start_server()
        self.guard.policy = dict(GUARD_POLICY_DEFAULTS)
        self.guard.policy_updates = []

    def tearDown(self) -> None:
        self.stop_server()

    def post_policy(self, payload: dict | bytes, *, headers: dict[str, str] | None = None) -> tuple[int, dict]:
        body = payload if isinstance(payload, bytes) else json.dumps(payload).encode("utf-8")
        status, _, raw = self.raw_request(
            "POST", "/api/guard/policy", body=body, headers=self.action_headers() if headers is None else headers
        )
        try:
            data = json.loads(raw.decode("utf-8")) if raw else {}
        except json.JSONDecodeError:
            data = {"_raw": raw.decode("utf-8", "replace")}
        return status, data

    def test_update_policy_roundtrip_and_persist(self) -> None:
        status, data = self.post_policy({"auto_fix": False, "bad_stable_seconds": 120})
        self.assertEqual(status, 200)
        self.assertFalse(data["policy"]["auto_fix"])
        self.assertEqual(data["policy"]["bad_stable_seconds"], 120)
        self.assertEqual(self.guard.policy_updates, [{"auto_fix": False, "bad_stable_seconds": 120}])
        # 写回配置文件（无显式配置路径时落到数据目录 config.json）
        cfg_path = self.settings.config_path or (self.settings.data_dir / "config.json")
        cfg = json.loads(cfg_path.read_text(encoding="utf-8"))
        self.assertFalse(cfg.get("guard", {}).get("policy", {}).get("auto_fix"))

    def test_policy_status_exposed_in_proxy_status(self) -> None:
        status, data = self.get_json("/api/proxy/status")
        self.assertEqual(status, 200)
        self.assertEqual(data["policy"]["auto_ensure"], True)
        self.assertEqual(data["policy"]["fix_trigger"], "slow")

    def test_policy_validation_errors(self) -> None:
        for payload in (
            {"unknown_key": 1},
            {"auto_ensure": "yes"},
            {"fix_trigger": "fast"},
            {"bad_stable_seconds": -1},
            {"bad_stable_seconds": 3601},
            {"fix_cooldown_seconds": 10},
            {"max_fixes_per_hour": 0},
            {"max_fixes_per_hour": 2.5},
        ):
            status, data = self.post_policy(payload)
            self.assertEqual(status, 400, msg=str(payload))
            self.assertEqual(data.get("code"), "bad_params", msg=str(payload))
        self.assertEqual(self.guard.policy_updates, [])

    def test_policy_requires_token(self) -> None:
        status, data = self.post_policy({"auto_fix": False}, headers={"Content-Type": "application/json"})
        self.assertEqual(status, 403)

    def test_policy_other_methods_405(self) -> None:
        status, _, _ = self.raw_request("GET", "/api/guard/policy")
        self.assertIn(status, (404, 405))


class ProxySelectionWebTests(ProxyWebBase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.start_server()

    @classmethod
    def tearDownClass(cls) -> None:
        cls.stop_server()

    def setUp(self) -> None:
        super().setUp()
        self.guard.selection_calls = []
        self.guard.preference_calls = []

    def post_path(self, path: str, payload: dict, *, headers: dict[str, str] | None = None) -> tuple[int, dict]:
        body = json.dumps(payload).encode("utf-8")
        status, _, raw = self.raw_request(
            "POST", path, body=body, headers=self.action_headers() if headers is None else headers
        )
        return status, json.loads(raw.decode("utf-8")) if raw else {}

    def test_select_node_region_auto(self) -> None:
        status, data = self.post_path("/api/proxy/select", {"node": "日本03"})
        self.assertEqual(status, 200)
        self.assertTrue(data["ok"])
        self.assertEqual(data["region"], "日本")
        status, data = self.post_path("/api/proxy/select", {"region": "美国"})
        self.assertEqual(status, 200)
        self.assertEqual(self.guard.selection_calls, [("node", "日本03"), ("region", "美国")])
        status, _ = self.post_path("/api/proxy/select", {"auto": True})
        self.assertEqual(status, 200)
        status, data = self.post_path("/api/proxy/select", {"node": "不存在"})
        self.assertEqual(status, 404)
        self.assertEqual(data["code"], "node_not_found")
        status, _ = self.post_path("/api/proxy/select", {})
        self.assertEqual(status, 400)

    def test_preference_endpoint(self) -> None:
        status, data = self.post_path("/api/proxy/preference", {"preferred_region": "日本"})
        self.assertEqual(status, 200)
        self.assertEqual(data["preferred_region"], "日本")
        self.assertEqual(self.guard.preference_calls, ["日本"])
        status, _ = self.post_path(
            "/api/proxy/preference",
            {"preferred_region": "日本"},
            headers={
                "X-CVTM-Token": self.token,
                "Content-Type": "application/json",
                "Origin": "https://evil.test",
            },
        )
        self.assertEqual(status, 403)  # 非法 Origin
        status, _ = self.post_path(
            "/api/proxy/preference", {"preferred_region": "日本"}, headers={"Content-Type": "application/json"}
        )
        self.assertEqual(status, 403)  # 缺少 token


if __name__ == "__main__":
    unittest.main()

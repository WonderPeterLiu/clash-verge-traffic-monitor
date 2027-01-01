from __future__ import annotations

import json
import tempfile
import threading
import time
import unittest
from pathlib import Path

import yaml

from clash_traffic_monitor.config import MonitorSettings
from clash_traffic_monitor.profiles import (
    ProfilesError,
    ProfilesService,
    parse_subscription_userinfo,
    url_host,
    validate_profile_name,
    validate_subscription_url,
    validate_user_agent,
    validate_uid,
)

NOW = 1_800_000_000


class FakeController:
    def __init__(self, running: bool = True) -> None:
        self.running = running
        self.quit_calls = 0
        self.start_calls = 0
        self.fail_quit = False
        self.fail_start = False
        self.start_effect = True
        self.gui_polls: list[bool] = []

    def gui_running(self) -> bool:
        if self.gui_polls:
            return self.gui_polls.pop(0)
        return self.running

    def quit_gui(self, timeout: float = 8.0) -> None:
        self.quit_calls += 1
        if self.fail_quit:
            return
        self.running = False

    def start_app(self) -> bool:
        self.start_calls += 1
        if self.fail_start:
            return False
        if self.start_effect:
            self.running = True
        return True


class FakeFetcher:
    def __init__(self) -> None:
        self.calls: list[tuple[str, str]] = []
        self.response: tuple[str, dict[str, str]] | None = None
        self.error: Exception | None = None

    def __call__(self, url: str, user_agent: str) -> tuple[str, dict[str, str]]:
        self.calls.append((url, user_agent))
        if self.error is not None:
            raise self.error
        assert self.response is not None
        return self.response


def sample_yaml(nodes: int = 2) -> str:
    data = {
        "proxies": [{"name": f"node-{i}", "type": "ss", "server": "example.com", "port": 443} for i in range(nodes)],
        "proxy-groups": [{"name": "PROXY", "type": "select", "proxies": [f"node-{i}" for i in range(nodes)]}],
        "rules": ["MATCH,PROXY"],
    }
    return yaml.safe_dump(data, allow_unicode=True)


class ProfilesTestBase(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.root = Path(self._tmp.name)
        self.clash_dir = self.root / "clash"
        self.profiles_dir = self.clash_dir / "profiles"
        self.profiles_dir.mkdir(parents=True)
        (self.profiles_dir / "cur.yaml").write_text(
            yaml.safe_dump(
                {
                    "proxies": [{"name": "日本01"}, {"name": "日本02"}, {"name": "剩余流量：10GB"}],
                    "proxy-groups": [{"name": "宝妈云"}, {"name": "自动选择"}],
                },
                allow_unicode=True,
            ),
            encoding="utf-8",
        )
        (self.profiles_dir / "other.yaml").write_text(sample_yaml(1), encoding="utf-8")
        (self.profiles_dir / "local.yaml").write_text(sample_yaml(1), encoding="utf-8")
        self.doc = {
            "current": "cur1",
            "items": [
                {"uid": "Merge", "type": "merge", "name": None, "file": "Merge.yaml", "updated": 1},
                {
                    "uid": "cur1",
                    "type": "remote",
                    "name": "宝妈云",
                    "file": "cur.yaml",
                    "url": "https://provider.example.com/sub?token=secret123",
                    "updated": 1798731025,
                    "extra": {"upload": 100, "download": 200, "total": 1000, "expire": 1800000000},
                    "selected": [{"name": "宝妈云", "now": "日本02"}, {"name": "GLOBAL", "now": "日本03"}],
                    "option": {"update_interval": 1440, "allow_auto_update": True, "user_agent": "CustomUA/1.0"},
                },
                {
                    "uid": "other1",
                    "type": "remote",
                    "name": "备用.yaml",
                    "file": "other.yaml",
                    "url": "https://other.example.net/path/token",
                    "updated": 0,
                    "option": {"update_interval": 360, "allow_auto_update": False},
                },
                {"uid": "loc1", "type": "local", "name": "本地配置", "file": "local.yaml", "updated": 5},
                {"uid": "bad1", "type": "remote", "name": "损坏", "file": "missing.yaml", "url": "https://x.test/"},
            ],
        }
        self.write_doc(self.doc)
        self.settings = MonitorSettings(
            data_dir=self.root / "data",
            db_path=self.root / "data" / "traffic.db",
            clash_dir=self.clash_dir,
        )
        self.controller = FakeController(running=True)
        self.fetcher = FakeFetcher()
        self.service = self.make_service()

    def write_doc(self, doc: dict) -> None:
        (self.clash_dir / "profiles.yaml").write_text(
            yaml.safe_dump(doc, allow_unicode=True, sort_keys=False), encoding="utf-8"
        )

    def read_doc(self) -> dict:
        return yaml.safe_load((self.clash_dir / "profiles.yaml").read_text(encoding="utf-8"))

    def make_service(self, **kwargs) -> ProfilesService:
        params = {
            "controller": self.controller,
            "fetch": self.fetcher,
            "clock": lambda: float(NOW),
            "monotonic": lambda: 0.0,
            "sleep": lambda _s: None,
        }
        params.update(kwargs)
        return ProfilesService(self.settings, **params)


class ValidationTests(unittest.TestCase):
    def test_url_host_hides_path_and_query(self) -> None:
        self.assertEqual(url_host("https://example.com:8443/sub?token=abc"), "example.com:8443")
        self.assertEqual(url_host("https://example.com/sub?token=abc"), "example.com")
        self.assertEqual(url_host(""), "")
        self.assertEqual(url_host("not a url"), "")
        self.assertEqual(url_host("https://example.com:badport/x"), "")

    def test_parse_userinfo(self) -> None:
        parsed = parse_subscription_userinfo("upload=10; download=20; total=100; expire=1700000000; foo=1")
        self.assertEqual(parsed, {"upload": 10, "download": 20, "total": 100, "expire": 1700000000})
        self.assertEqual(parse_subscription_userinfo("upload=x; download=; total=-1"), {})
        self.assertEqual(parse_subscription_userinfo(None), {})

    def test_validate_name(self) -> None:
        self.assertEqual(validate_profile_name("  我的订阅  "), "我的订阅")
        for bad in ("", "  ", 123, None, "a" * 81, "bad\nname"):
            with self.assertRaises(ProfilesError) as ctx:
                validate_profile_name(bad)
            self.assertEqual(ctx.exception.code, "bad_params")

    def test_validate_url(self) -> None:
        self.assertEqual(validate_subscription_url(" https://a.example/sub?x=1 "), "https://a.example/sub?x=1")
        for bad in ("", "ftp://a.example/x", "https://", "file:///etc/passwd", "a.example/x", "https://a.example/" + "x" * 2048, 1):
            with self.assertRaises(ProfilesError) as ctx:
                validate_subscription_url(bad)
            self.assertEqual(ctx.exception.code, "bad_params")

    def test_validate_user_agent(self) -> None:
        self.assertEqual(validate_user_agent(None), "")
        self.assertEqual(validate_user_agent(" clash.meta "), "clash.meta")
        with self.assertRaises(ProfilesError):
            validate_user_agent("a" * 257)
        with self.assertRaises(ProfilesError):
            validate_user_agent("bad\r\nua")

    def test_validate_uid(self) -> None:
        self.assertEqual(validate_uid(" cur1 "), "cur1")
        for bad in ("", "   ", None, 12, "a" * 129, "bad\nuid"):
            with self.assertRaises(ProfilesError) as ctx:
                validate_uid(bad)
            self.assertEqual(ctx.exception.code, "bad_params")


class StatusTests(ProfilesTestBase):
    def test_lists_only_subscriptions_and_never_leaks_url(self) -> None:
        status = self.service.status()
        self.assertTrue(status["available"])
        self.assertEqual(status["current_uid"], "cur1")
        self.assertTrue(status["clash_running"])
        self.assertFalse(status["busy"])
        self.assertIsNone(status["action"])
        names = [p["name"] for p in status["profiles"]]
        self.assertEqual(names, ["宝妈云", "备用", "本地配置", "损坏"])
        self.assertNotIn("Merge", names)
        dumped = json.dumps(status, ensure_ascii=False)
        self.assertNotIn("secret123", dumped)
        self.assertNotIn("/sub", dumped)
        self.assertNotIn("token", dumped)

        cur = status["profiles"][0]
        self.assertEqual(cur["uid"], "cur1")
        self.assertTrue(cur["is_current"])
        self.assertEqual(cur["type"], "remote")
        self.assertEqual(cur["url_host"], "provider.example.com")
        self.assertEqual(cur["node_count"], 2)  # 占位节点被排除
        self.assertEqual(cur["group_count"], 2)
        self.assertEqual(cur["used"], 300)
        self.assertEqual(cur["remaining"], 700)
        self.assertEqual(cur["expire"], 1800000000)
        self.assertEqual(cur["selected"][0], {"name": "宝妈云", "now": "日本02"})
        self.assertEqual(cur["update_interval"], 1440)
        self.assertTrue(cur["allow_auto_update"])
        self.assertIsNone(cur["parse_error"])
        self.assertNotIn("url", cur)

        other = status["profiles"][1]
        self.assertEqual(other["name"], "备用")  # .yaml 后缀被去掉
        self.assertFalse(other["is_current"])
        self.assertEqual(other["url_host"], "other.example.net")
        self.assertEqual(other["node_count"], 1)
        self.assertIsNone(other["remaining"])
        self.assertEqual(other["update_interval"], 360)
        self.assertFalse(other["allow_auto_update"])

        local = status["profiles"][2]
        self.assertEqual(local["type"], "local")
        self.assertEqual(local["url_host"], "")

        broken = status["profiles"][3]
        self.assertEqual(broken["node_count"], 0)
        self.assertEqual(broken["parse_error"], "订阅文件不存在")

    def test_unavailable_without_clash_dir_or_profiles_yaml(self) -> None:
        settings = MonitorSettings(data_dir=self.root / "d", db_path=self.root / "d" / "t.db", clash_dir=None)
        status = ProfilesService(settings, controller=self.controller).status()
        self.assertFalse(status["available"])
        self.assertIn("Clash Verge", status["reason"])
        self.assertEqual(status["profiles"], [])

        empty = self.root / "empty-clash"
        empty.mkdir()
        settings2 = MonitorSettings(data_dir=self.root / "d2", db_path=self.root / "d2" / "t.db", clash_dir=empty)
        status2 = ProfilesService(settings2, controller=self.controller).status()
        self.assertFalse(status2["available"])
        self.assertIn("profiles.yaml", status2["reason"])

    def test_bad_profiles_yaml_reports_reason(self) -> None:
        (self.clash_dir / "profiles.yaml").write_text("- not-a-map\n", encoding="utf-8")
        status = self.service.status()
        self.assertFalse(status["available"])
        self.assertIn("profiles.yaml", status["reason"])

    def test_path_outside_profiles_dir_is_ignored(self) -> None:
        doc = self.read_doc()
        doc["items"].append({"uid": "evil", "type": "remote", "name": "evil", "file": "../profiles.yaml", "url": "https://e.test/"})
        self.write_doc(doc)
        status = self.service.status()
        evil = [p for p in status["profiles"] if p["uid"] == "evil"][0]
        self.assertEqual(evil["node_count"], 0)
        self.assertEqual(evil["parse_error"], "订阅文件不存在")


class AddTests(ProfilesTestBase):
    def test_add_running_quits_writes_and_restarts(self) -> None:
        self.fetcher.response = (
            sample_yaml(3),
            {"subscription-userinfo": "upload=5; download=7; total=100; expire=1790000000"},
        )
        result = self.service.execute(
            "add", {"name": "新订阅", "url": "https://new.example.com/sub?token=abc", "user_agent": "UA/2"}
        )
        self.assertTrue(result["ok"], result)
        self.assertEqual(result["code"], "ok")
        self.assertEqual(self.fetcher.calls, [("https://new.example.com/sub?token=abc", "UA/2")])
        self.assertEqual(self.controller.quit_calls, 1)
        self.assertEqual(self.controller.start_calls, 1)
        self.assertIn("已重启 Clash Verge", result["message"])

        doc = self.read_doc()
        items = [it for it in doc["items"] if it["type"] == "remote"]
        added = items[-1]
        self.assertEqual(added["name"], "新订阅")
        self.assertEqual(len(added["uid"]), 12)
        self.assertEqual(added["file"], added["uid"] + ".yaml")
        self.assertEqual(added["url"], "https://new.example.com/sub?token=abc")
        self.assertEqual(added["updated"], NOW)
        self.assertEqual(added["extra"], {"upload": 5, "download": 7, "total": 100, "expire": 1790000000})
        self.assertEqual(added["option"]["update_interval"], 1440)
        self.assertEqual(added["option"]["user_agent"], "UA/2")
        self.assertEqual(doc["current"], "cur1")  # 新增不切换当前
        self.assertEqual(len(doc["items"]), len(self.doc["items"]) + 1)  # 原有片段保持不变

        saved = yaml.safe_load((self.profiles_dir / added["file"]).read_text(encoding="utf-8"))
        self.assertEqual(len(saved["proxies"]), 3)
        backups = list((self.root / "data" / "profile-backups").glob("profiles-*.yaml"))
        self.assertEqual(len(backups), 1)

    def test_add_fetch_failure_leaves_everything_untouched(self) -> None:
        before = (self.clash_dir / "profiles.yaml").read_text(encoding="utf-8")
        self.fetcher.error = ProfilesError("下载订阅失败：连接超时", "fetch_failed")
        result = self.service.execute("add", {"name": "x", "url": "https://a.example/sub"})
        self.assertFalse(result["ok"])
        self.assertEqual(result["code"], "fetch_failed")
        self.assertEqual((self.clash_dir / "profiles.yaml").read_text(encoding="utf-8"), before)
        self.assertEqual(self.controller.quit_calls, 0)
        self.assertEqual(self.controller.start_calls, 0)
        self.assertEqual(sorted(p.name for p in self.profiles_dir.iterdir()), ["cur.yaml", "local.yaml", "other.yaml"])

    def test_add_rejects_non_clash_content(self) -> None:
        before = (self.clash_dir / "profiles.yaml").read_text(encoding="utf-8")
        for content in ("<html>not yaml: [</html>", "- a list", "foo: bar"):
            self.fetcher.response = (content, {})
            result = self.service.execute("add", {"name": "x", "url": "https://a.example/sub"})
            self.assertFalse(result["ok"])
            self.assertEqual(result["code"], "bad_content")
        self.assertEqual((self.clash_dir / "profiles.yaml").read_text(encoding="utf-8"), before)
        self.assertEqual(self.controller.quit_calls, 0)

    def test_add_providers_only_is_accepted(self) -> None:
        self.fetcher.response = (yaml.safe_dump({"proxy-providers": {"p": {"type": "http", "url": "https://x"}}}), {})
        result = self.service.execute("add", {"name": "provider", "url": "https://a.example/sub"})
        self.assertTrue(result["ok"], result)
        status = self.service.status()
        added = [p for p in status["profiles"] if p["name"] == "provider"][0]
        self.assertEqual(added["total"], 0)
        self.assertEqual(added["remaining"], None)

    def test_add_when_clash_not_running_does_not_restart(self) -> None:
        self.controller.running = False
        self.fetcher.response = (sample_yaml(1), {})
        result = self.service.execute("add", {"name": "离线新增", "url": "https://a.example/sub"})
        self.assertTrue(result["ok"], result)
        self.assertIn("下次启动时生效", result["message"])
        self.assertEqual(self.controller.quit_calls, 0)
        self.assertEqual(self.controller.start_calls, 0)
        self.assertEqual([p["name"] for p in self.service.status()["profiles"]], ["宝妈云", "备用", "本地配置", "损坏", "离线新增"])

    def test_add_start_failure_reports_written_but_not_restarted(self) -> None:
        self.controller.fail_start = True
        self.fetcher.response = (sample_yaml(1), {})
        result = self.service.execute("add", {"name": "启动失败", "url": "https://a.example/sub"})
        self.assertFalse(result["ok"])
        self.assertEqual(result["code"], "restart_failed")
        self.assertIn("修改已写入", result["message"])
        names = [p["name"] for p in self.service.status()["profiles"]]
        self.assertIn("启动失败", names)

    def test_add_restart_timeout(self) -> None:
        self.controller.start_effect = False  # 启动后 GUI 进程一直没出现
        self.fetcher.response = (sample_yaml(1), {})
        now = [0.0]

        def fake_sleep(seconds: float) -> None:
            now[0] += seconds

        service = self.make_service(monotonic=lambda: now[0], sleep=fake_sleep)
        result = service.execute("add", {"name": "超时", "url": "https://a.example/sub"})
        self.assertFalse(result["ok"])
        self.assertEqual(result["code"], "restart_failed")
        self.assertIn("未能", result["message"])
        self.assertGreaterEqual(now[0], 20.0)

    def test_add_aborts_when_quit_fails(self) -> None:
        before = (self.clash_dir / "profiles.yaml").read_text(encoding="utf-8")
        self.controller.fail_quit = True  # gui_running 仍为 True
        self.fetcher.response = (sample_yaml(1), {})
        result = self.service.execute("add", {"name": "x", "url": "https://a.example/sub"})
        self.assertFalse(result["ok"])
        self.assertEqual(result["code"], "quit_failed")
        self.assertEqual((self.clash_dir / "profiles.yaml").read_text(encoding="utf-8"), before)
        self.assertEqual(self.controller.start_calls, 0)


class UpdateTests(ProfilesTestBase):
    def test_update_uses_saved_user_agent_and_refreshes_file_and_extra(self) -> None:
        old_text = (self.profiles_dir / "cur.yaml").read_text(encoding="utf-8")
        self.fetcher.response = (
            sample_yaml(5),
            {"subscription-userinfo": "upload=999; download=1000; total=5000; expire=1810000000"},
        )
        result = self.service.execute("update", {"uid": "cur1"})
        self.assertTrue(result["ok"], result)
        self.assertEqual(self.fetcher.calls, [("https://provider.example.com/sub?token=secret123", "CustomUA/1.0")])
        self.assertEqual(self.controller.quit_calls, 1)
        self.assertEqual(self.controller.start_calls, 1)
        doc = self.read_doc()
        item = [it for it in doc["items"] if it["uid"] == "cur1"][0]
        self.assertEqual(item["updated"], NOW)
        self.assertEqual(item["extra"], {"upload": 999, "download": 1000, "total": 5000, "expire": 1810000000})
        self.assertEqual(item["name"], "宝妈云")
        self.assertEqual(item["option"]["user_agent"], "CustomUA/1.0")
        new_text = (self.profiles_dir / "cur.yaml").read_text(encoding="utf-8")
        self.assertNotEqual(new_text, old_text)
        self.assertIn("node-4", new_text)
        status = self.service.status()
        cur = [p for p in status["profiles"] if p["uid"] == "cur1"][0]
        self.assertEqual(cur["node_count"], 5)
        self.assertEqual(cur["used"], 1999)
        backups = list((self.root / "data" / "profile-backups").glob("cur-*.yaml"))
        self.assertEqual(len(backups), 1)
        self.assertEqual(backups[0].read_text(encoding="utf-8"), old_text)

    def test_update_without_userinfo_keeps_old_extra(self) -> None:
        self.fetcher.response = (sample_yaml(4), {})
        result = self.service.execute("update", {"uid": "other1"})
        self.assertTrue(result["ok"], result)
        self.assertEqual(self.fetcher.calls[0][1], "clash.meta")
        doc = self.read_doc()
        item = [it for it in doc["items"] if it["uid"] == "other1"][0]
        self.assertNotIn("extra", item)

    def test_update_fetch_failure_keeps_old_file_and_no_restart(self) -> None:
        old_text = (self.profiles_dir / "cur.yaml").read_text(encoding="utf-8")
        self.fetcher.error = ProfilesError("下载订阅失败：HTTP 500", "fetch_failed")
        result = self.service.execute("update", {"uid": "cur1"})
        self.assertFalse(result["ok"])
        self.assertEqual(result["code"], "fetch_failed")
        self.assertEqual((self.profiles_dir / "cur.yaml").read_text(encoding="utf-8"), old_text)
        self.assertEqual(self.controller.quit_calls, 0)

    def test_update_local_or_unknown(self) -> None:
        result = self.service.execute("update", {"uid": "loc1"})
        self.assertFalse(result["ok"])
        self.assertEqual(result["code"], "unsupported")
        result = self.service.execute("update", {"uid": "nope"})
        self.assertFalse(result["ok"])
        self.assertEqual(result["code"], "not_found")


class ActivateDeleteTests(ProfilesTestBase):
    def test_activate_switches_current_with_restart(self) -> None:
        result = self.service.execute("activate", {"uid": "other1"})
        self.assertTrue(result["ok"], result)
        doc = self.read_doc()
        self.assertEqual(doc["current"], "other1")
        self.assertEqual(len([it for it in doc["items"] if it["type"] == "merge"]), 1)
        self.assertEqual(self.controller.quit_calls, 1)
        self.assertEqual(self.controller.start_calls, 1)
        status = self.service.status()
        self.assertEqual([p["uid"] for p in status["profiles"] if p["is_current"]], ["other1"])

    def test_activate_current_is_noop(self) -> None:
        result = self.service.execute("activate", {"uid": "cur1"})
        self.assertTrue(result["ok"])
        self.assertIn("无需切换", result["message"])
        self.assertEqual(self.controller.quit_calls, 0)
        self.assertEqual(self.controller.start_calls, 0)

    def test_activate_unknown(self) -> None:
        result = self.service.execute("activate", {"uid": "nope"})
        self.assertFalse(result["ok"])
        self.assertEqual(result["code"], "not_found")

    def test_delete_requires_confirm(self) -> None:
        with self.assertRaises(ProfilesError) as ctx:
            self.service.execute("delete", {"uid": "other1"})
        self.assertEqual(ctx.exception.code, "confirm_required")
        self.file_exists = (self.profiles_dir / "other.yaml").exists()
        self.assertTrue((self.profiles_dir / "other.yaml").exists())

    def test_delete_removes_item_and_file(self) -> None:
        result = self.service.execute("delete", {"uid": "other1", "confirm": True})
        self.assertTrue(result["ok"], result)
        doc = self.read_doc()
        self.assertEqual([it["uid"] for it in doc["items"] if it["type"] in ("remote", "local")], ["cur1", "loc1", "bad1"])
        self.assertFalse((self.profiles_dir / "other.yaml").exists())
        self.assertTrue((self.profiles_dir / "local.yaml").exists())
        self.assertEqual(self.controller.quit_calls, 1)
        self.assertEqual(self.controller.start_calls, 1)
        self.assertEqual(len([it for it in doc["items"] if it["type"] == "merge"]), 1)

    def test_delete_current_refused(self) -> None:
        before = (self.clash_dir / "profiles.yaml").read_text(encoding="utf-8")
        result = self.service.execute("delete", {"uid": "cur1", "confirm": True})
        self.assertFalse(result["ok"])
        self.assertEqual(result["code"], "in_use")
        self.assertEqual((self.clash_dir / "profiles.yaml").read_text(encoding="utf-8"), before)
        self.assertTrue((self.profiles_dir / "cur.yaml").exists())
        self.assertEqual(self.controller.quit_calls, 0)

    def test_delete_unknown(self) -> None:
        result = self.service.execute("delete", {"uid": "nope", "confirm": True})
        self.assertFalse(result["ok"])
        self.assertEqual(result["code"], "not_found")


class DispatchAndBackupTests(ProfilesTestBase):
    def test_bad_action_and_bad_params_raise(self) -> None:
        with self.assertRaises(ProfilesError) as ctx:
            self.service.execute("drop", {})
        self.assertEqual(ctx.exception.code, "bad_action")
        with self.assertRaises(ProfilesError) as ctx:
            self.service.execute("add", {"name": "", "url": "https://a.example/x"})
        self.assertEqual(ctx.exception.code, "bad_params")
        with self.assertRaises(ProfilesError) as ctx:
            self.service.execute("update", {"uid": ""})
        self.assertEqual(ctx.exception.code, "bad_params")

    def test_busy_when_lock_held(self) -> None:
        self.assertTrue(self.service._action_lock.acquire(blocking=False))
        try:
            with self.assertRaises(ProfilesError) as ctx:
                self.service.start_action("activate", {"uid": "other1"})
            self.assertEqual(ctx.exception.code, "busy")
            self.assertFalse(self.service.status()["busy"])
        finally:
            self.service._action_lock.release()

    def test_start_action_runs_in_background(self) -> None:
        self.service.start_action("activate", {"uid": "other1"}, source="web")
        deadline = time.time() + 3.0
        last = None
        while time.time() < deadline:
            last = self.service.status()["last_action"]
            if last and last["finished_at"]:
                break
            time.sleep(0.02)
        self.assertIsNotNone(last)
        self.assertEqual(last["kind"], "activate")
        self.assertTrue(last["ok"], last)
        self.assertEqual(last["source"], "web")
        self.assertEqual(last["uid"], "other1")
        self.assertFalse(self.service.status()["busy"])
        self.assertEqual(self.read_doc()["current"], "other1")

    def test_unavailable_blocks_actions(self) -> None:
        settings = MonitorSettings(data_dir=self.root / "d", db_path=self.root / "d" / "t.db", clash_dir=None)
        service = ProfilesService(settings, controller=self.controller, fetch=self.fetcher)
        with self.assertRaises(ProfilesError) as ctx:
            service.start_action("activate", {"uid": "x"})
        self.assertEqual(ctx.exception.code, "unavailable")

    def test_backup_retention_prunes_old_files(self) -> None:
        self.service.backup_keep = 2
        for _ in range(4):
            result = self.service.execute("activate", {"uid": "other1"})
            self.assertTrue(result["ok"], result)
            result = self.service.execute("activate", {"uid": "cur1"})
            self.assertTrue(result["ok"], result)
        backups = list((self.root / "data" / "profile-backups").glob("profiles-*.yaml"))
        self.assertEqual(len(backups), 2)

    def test_status_includes_action_state_during_run(self) -> None:
        status = self.service.status()
        self.assertFalse(status["busy"])
        self.assertIsNone(status["action"])
        with self.service._state_lock:
            self.service._action = {"kind": "update", "uid": "cur1", "name": "宝妈云", "source": "web", "started_at": 1}
        status = self.service.status()
        self.assertTrue(status["busy"])
        self.assertEqual(status["action"]["kind"], "update")


if __name__ == "__main__":
    unittest.main()

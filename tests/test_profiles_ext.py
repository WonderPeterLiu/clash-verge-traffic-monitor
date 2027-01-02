from __future__ import annotations

import json
import threading
import time
import unittest
from dataclasses import replace

from clash_traffic_monitor.config import MonitorSettings
from clash_traffic_monitor.notifications import AlertCenter
from clash_traffic_monitor.profiles import (
    ProfilesError,
    ProfilesService,
    usage_forecast,
)
from clash_traffic_monitor.storage import Storage
from tests.test_profiles import NOW, ProfilesTestBase, sample_yaml

DAY_MS = 86_400_000
DAY_S = 86_400
GB = 1024 ** 3
NOW_MS = NOW * 1000


class FakeNotifier:
    def __init__(self) -> None:
        self.calls: list[tuple[str, str]] = []

    def __call__(self, title: str, message: str) -> None:
        self.calls.append((title, message))


class ForecastFunctionTests(unittest.TestCase):
    def test_empty_and_single_point(self) -> None:
        empty = usage_forecast([], 100, now_ms=NOW_MS)
        self.assertIsNone(empty["daily_used"])
        self.assertIsNone(empty["days_left"])
        self.assertEqual(empty["history"], [])
        self.assertEqual(empty["sample_span_seconds"], 0)

        single = usage_forecast([{"at_ms": NOW_MS - DAY_MS, "used": 10}], 100, now_ms=NOW_MS)
        self.assertIsNone(single["daily_used"])
        self.assertEqual(len(single["history"]), 1)

    def test_short_span_is_not_estimated(self) -> None:
        pts = [(NOW_MS - 1_800_000, 0), (NOW_MS, GB)]
        result = usage_forecast(pts, 10 * GB, now_ms=NOW_MS)
        self.assertIsNone(result["daily_used"])
        self.assertIsNone(result["days_left"])
        self.assertEqual(result["sample_span_seconds"], 1800)
        self.assertEqual(len(result["history"]), 2)

    def test_daily_usage_and_days_left(self) -> None:
        pts = [(NOW_MS - 2 * DAY_MS, 0), (NOW_MS, 2 * GB)]
        result = usage_forecast(pts, 5 * GB, now_ms=NOW_MS)
        self.assertEqual(result["daily_used"], GB)
        self.assertEqual(result["days_left"], 5.0)
        self.assertEqual(result["sample_span_seconds"], 2 * DAY_S)

    def test_usage_reset_cuts_history(self) -> None:
        pts = [
            (NOW_MS - 3 * DAY_MS, 0),
            (NOW_MS - 2 * DAY_MS, 100 * GB),
            (NOW_MS - DAY_MS, 2 * GB),
            (NOW_MS, 4 * GB),
        ]
        result = usage_forecast(pts, 10 * GB, now_ms=NOW_MS)
        self.assertEqual(result["daily_used"], 2 * GB)
        self.assertEqual(result["days_left"], 5.0)
        self.assertEqual(result["sample_span_seconds"], DAY_S)

    def test_zero_consumption(self) -> None:
        pts = [(NOW_MS - 2 * DAY_MS, 5 * GB), (NOW_MS, 5 * GB)]
        result = usage_forecast(pts, 10 * GB, now_ms=NOW_MS)
        self.assertEqual(result["daily_used"], 0)
        self.assertIsNone(result["days_left"])

    def test_remaining_zero_yields_zero_days(self) -> None:
        pts = [(NOW_MS - 2 * DAY_MS, 0), (NOW_MS, 2 * GB)]
        result = usage_forecast(pts, 0, now_ms=NOW_MS)
        self.assertEqual(result["days_left"], 0.0)

    def test_old_points_outside_window_ignored(self) -> None:
        pts = [(NOW_MS - 20 * DAY_MS, 0), (NOW_MS, GB)]
        result = usage_forecast(pts, 5 * GB, now_ms=NOW_MS)
        self.assertIsNone(result["daily_used"])
        self.assertEqual(len(result["history"]), 2)  # 历史仍展示

    def test_downsampling_keeps_first_and_last(self) -> None:
        pts = [(NOW_MS - (120 - i) * 3600_000, i * 100_000_000) for i in range(120)]
        result = usage_forecast(pts, 100 * GB, now_ms=NOW_MS)
        hist = result["history"]
        self.assertLessEqual(len(hist), 40)
        self.assertEqual(hist[0]["used"], 0)
        self.assertEqual(hist[-1]["used"], pts[-1][1])
        self.assertIsNotNone(result["daily_used"])

    def test_accepts_dicts_and_skips_bad_entries(self) -> None:
        pts = [
            {"at_ms": NOW_MS - 2 * DAY_MS, "used": 0},
            ("bad", 1),
            (None, None),
            {"at_ms": NOW_MS, "used": 2 * GB},
        ]
        result = usage_forecast(pts, 5 * GB, now_ms=NOW_MS)
        self.assertEqual(result["daily_used"], GB)
        self.assertEqual(len(result["history"]), 2)

    def test_duplicate_timestamps_keep_last(self) -> None:
        pts = [(NOW_MS - DAY_MS, 0), (NOW_MS, GB), (NOW_MS, 3 * GB)]
        result = usage_forecast(pts, 10 * GB, now_ms=NOW_MS)
        self.assertEqual(result["daily_used"], 3 * GB)
        self.assertEqual(result["history"][-1]["used"], 3 * GB)


class ProfilesExtBase(ProfilesTestBase):
    def setUp(self) -> None:
        super().setUp()
        self.clock = {"t": float(NOW)}
        self.mono = {"t": 0.0}
        self.storage = Storage(self.root / "ext.db")
        self.addCleanup(self.storage.close)
        self.notifier = FakeNotifier()
        self.alerts = self.make_alerts()

    def make_alerts(self, **cfg: object) -> AlertCenter:
        settings = MonitorSettings(
            data_dir=self.root / "data",
            db_path=self.root / "ext.db",
            clash_dir=self.clash_dir,
            alerts=dict(cfg),
        )
        return AlertCenter(
            settings,
            self.storage,
            notifier=self.notifier,
            clock=lambda: self.clock["t"],
            monotonic=lambda: self.mono["t"],
        )

    def make_ext_service(self, **kwargs: object) -> ProfilesService:
        params: dict[str, object] = {
            "controller": self.controller,
            "fetch": self.fetcher,
            "clock": lambda: self.clock["t"],
            "monotonic": lambda: self.mono["t"],
            "sleep": lambda _s: None,
            "storage": self.storage,
            "alerts": self.alerts,
        }
        params.update(kwargs)
        return ProfilesService(self.settings, **params)  # type: ignore[arg-type]

    def wait_idle(self, service: ProfilesService, timeout: float = 3.0) -> bool:
        deadline = time.time() + timeout
        while time.time() < deadline:
            if not service._action_lock.locked():
                return True
            time.sleep(0.01)
        return False

    def notification_titles(self) -> list[str]:
        return [item["title"] for item in self.storage.recent_notifications(50)]


class SnapshotAndForecastTests(ProfilesExtBase):
    def test_status_records_snapshots_on_first_change_and_interval(self) -> None:
        svc = self.make_ext_service()
        svc.status()
        rows = self.storage.subscription_snapshots()
        self.assertEqual([(r["uid"], r["used"], r["total"]) for r in rows], [("cur1", 300, 1000)])

        svc.status()  # 相同数值 + 冷却期内不重复写
        self.assertEqual(len(self.storage.subscription_snapshots()), 1)

        self.clock["t"] += 60
        self.mono["t"] += 60
        doc = self.read_doc()
        doc["items"][1]["extra"]["download"] = 500
        self.write_doc(doc)
        svc.status()
        rows = self.storage.subscription_snapshots()
        self.assertEqual(len(rows), 2)
        self.assertEqual(rows[-1]["used"], 600)

        self.clock["t"] += 301
        self.mono["t"] += 301
        svc.status()
        self.assertEqual(len(self.storage.subscription_snapshots()), 3)

    def test_forecast_attached_to_status(self) -> None:
        doc = self.read_doc()
        doc["items"][1]["extra"]["expire"] = NOW + 30 * DAY_S
        self.write_doc(doc)
        self.storage.add_subscription_snapshots([("cur1", 0, 1000, 0)], at_ms=(NOW - 2 * DAY_S) * 1000)
        svc = self.make_ext_service()
        status = svc.status()
        cur = status["profiles"][0]
        fc = cur["forecast"]
        self.assertEqual(fc["daily_used"], 150)  # (300 - 0) / 2 天
        self.assertEqual(fc["days_left"], 4.7)  # 剩余 700 / 150
        self.assertEqual(len(fc["history"]), 2)
        self.assertFalse(cur["low_quota"])
        self.assertFalse(cur["expiring_soon"])
        self.assertEqual(status["alerts"]["low_quota_ratio"], 0.1)
        self.assertEqual(status["alerts"]["expire_days"], 3)
        self.assertFalse(status["auto_update"]["running"])
        self.assertIn("backups", status)
        dumped = json.dumps(status, ensure_ascii=False)
        self.assertNotIn("secret123", dumped)
        self.assertNotIn("/sub", dumped)

    def test_low_quota_flag_and_alert_on_status(self) -> None:
        doc = self.read_doc()
        doc["items"][1]["extra"].update({"upload": 100, "download": 900, "total": 1000})
        self.write_doc(doc)
        svc = self.make_ext_service()
        status = svc.status()
        cur = status["profiles"][0]
        self.assertTrue(cur["low_quota"])
        self.assertEqual(cur["remaining"], 0)
        titles = self.notification_titles()
        self.assertTrue(any("宝妈云" in t and "余量不足" in t for t in titles), titles)
        self.assertTrue(any("宝妈云" in t and "即将到期" in t for t in titles), titles)
        self.assertTrue(self.notifier.calls)
        # 再刷一次不重复提醒
        count = len(self.notifier.calls)
        svc.status()
        self.assertEqual(len(self.notifier.calls), count)

    def test_backups_listed_in_status(self) -> None:
        svc = self.make_ext_service()
        self.assertTrue(svc.execute("activate", {"uid": "other1"})["ok"])
        status = svc.status()
        backups = status["backups"]
        self.assertEqual(len(backups), 1)
        item = backups[0]
        self.assertEqual(item["kind"], "profiles")
        self.assertEqual(item["target"], "profiles.yaml")
        self.assertTrue(item["name"].startswith("profiles-"))
        self.assertGreater(item["size"], 0)
        self.assertGreater(item["mtime"], 0)
        self.assertEqual(item["stamp_ms"], NOW * 1000)

    def test_status_without_storage_keeps_empty_forecast(self) -> None:
        status = self.service.status()  # 基类 service 未注入 storage / alerts
        cur = status["profiles"][0]
        self.assertEqual(cur["forecast"]["history"], [])
        self.assertIsNone(cur["forecast"]["daily_used"])
        self.assertEqual(status["backups"], [])
        self.assertEqual(status["alerts"]["low_quota_ratio"], 0.1)


class RestoreTests(ProfilesExtBase):
    def test_restore_requires_confirm_and_valid_name(self) -> None:
        svc = self.make_ext_service()
        with self.assertRaises(ProfilesError) as ctx:
            svc.execute("restore", {"backup": "profiles-1800000000000-1.yaml"})
        self.assertEqual(ctx.exception.code, "confirm_required")
        with self.assertRaises(ProfilesError) as ctx:
            svc.execute("restore", {"backup": "../x.yaml", "confirm": True})
        self.assertEqual(ctx.exception.code, "bad_params")
        with self.assertRaises(ProfilesError) as ctx:
            svc.execute("restore", {"backup": "a/b.yaml", "confirm": True})
        self.assertEqual(ctx.exception.code, "bad_params")
        with self.assertRaises(ProfilesError) as ctx:
            svc.execute("restore", {"backup": "", "confirm": True})
        self.assertEqual(ctx.exception.code, "bad_params")

    def test_restore_unknown_and_non_backup_files(self) -> None:
        svc = self.make_ext_service()
        result = svc.execute("restore", {"backup": "profiles-1800000000000-1.yaml", "confirm": True})
        self.assertFalse(result["ok"])
        self.assertEqual(result["code"], "not_found")
        backup_dir = self.root / "data" / "profile-backups"
        backup_dir.mkdir(parents=True, exist_ok=True)
        (backup_dir / "notes.txt").write_text("hello", encoding="utf-8")
        with self.assertRaises(ProfilesError) as ctx:
            svc.execute("restore", {"backup": "notes.txt", "confirm": True})
        self.assertEqual(ctx.exception.code, "bad_params")

    def test_restore_profiles_backup_roundtrip(self) -> None:
        svc = self.make_ext_service()
        self.assertTrue(svc.execute("activate", {"uid": "other1"})["ok"])
        self.assertEqual(self.read_doc()["current"], "other1")
        self.assertEqual(self.controller.quit_calls, 1)
        self.assertEqual(self.controller.start_calls, 1)
        backup_name = [b for b in svc.list_backups() if b["kind"] == "profiles"][0]["name"]
        before_count = len(svc.list_backups())
        self.clock["t"] += 5
        result = svc.execute("restore", {"backup": backup_name, "confirm": True})
        self.assertTrue(result["ok"], result)
        self.assertIn("已从备份恢复 profiles.yaml", result["message"])
        self.assertIn("已重启 Clash Verge", result["message"])
        self.assertEqual(self.read_doc()["current"], "cur1")
        self.assertEqual(self.controller.quit_calls, 2)
        self.assertEqual(self.controller.start_calls, 2)
        after = svc.list_backups()
        self.assertEqual(len(after), before_count + 1)  # 恢复前先备份当前配置
        titles = self.notification_titles()
        self.assertTrue(any("恢复" in t for t in titles), titles)

    def test_restore_subscription_file_backup(self) -> None:
        svc = self.make_ext_service()
        cur_file = self.profiles_dir / "cur.yaml"
        backup_path = svc._backup(cur_file)
        cur_file.write_text(sample_yaml(5), encoding="utf-8")
        result = svc.execute("restore", {"backup": backup_path.name, "confirm": True})
        self.assertTrue(result["ok"], result)
        self.assertIn("已从备份恢复订阅文件「宝妈云」", result["message"])
        restored = self.read_doc
        data = __import__("yaml").safe_load(cur_file.read_text(encoding="utf-8"))
        self.assertEqual(len(data["proxies"]), 3)  # 原文件含 2 个节点 + 1 个占位
        self.assertEqual(self.controller.quit_calls, 1)
        self.assertEqual(self.controller.start_calls, 1)
        self.assertEqual(result["uid"], "cur1")

    def test_restore_subscription_backup_recovers_deleted_item(self) -> None:
        svc = self.make_ext_service()
        other_file = self.profiles_dir / "other.yaml"
        backup_path = svc._backup(other_file)
        self.assertTrue(svc.execute("delete", {"uid": "other1", "confirm": True})["ok"])
        self.assertFalse(other_file.is_file())
        result = svc.execute("restore", {"backup": backup_path.name, "confirm": True})
        self.assertTrue(result["ok"], result)
        self.assertIn("已从备份恢复订阅文件「", result["message"])
        self.assertIn("找回被删除的订阅条目", result["message"])
        self.assertEqual(result["uid"], "other1")
        doc = self.read_doc()
        uids = [item["uid"] for item in doc["items"]]
        self.assertIn("other1", uids)
        self.assertTrue(other_file.is_file())
        self.assertEqual(doc["current"], "cur1")  # 找回条目不改变当前订阅

    def test_restore_subscription_backup_missing_item_without_profiles_backup(self) -> None:
        svc = self.make_ext_service()
        backup_path = svc._backup(self.profiles_dir / "other.yaml")
        self.assertTrue(svc.execute("delete", {"uid": "other1", "confirm": True})["ok"])
        backup_dir = self.root / "data" / "profile-backups"
        for stale in backup_dir.glob("profiles-*.yaml"):
            stale.unlink()
        quit_before = self.controller.quit_calls  # delete 已产生 1 次 quit
        result = svc.execute("restore", {"backup": backup_path.name, "confirm": True})
        self.assertFalse(result["ok"])
        self.assertEqual(result["code"], "not_found")
        self.assertIn("已不存在", result["message"])
        self.assertIn("profiles.yaml 备份", result["message"])
        self.assertEqual(self.controller.quit_calls, quit_before)  # 预检失败，未再次退出 Clash Verge

    def test_restore_profiles_backup_reports_missing_files(self) -> None:
        svc = self.make_ext_service()
        backup_dir = self.root / "data" / "profile-backups"
        backup_dir.mkdir(parents=True, exist_ok=True)
        doc = self.read_doc()
        doc["items"].append({"uid": "gone1", "type": "remote", "name": "已删订阅", "file": "gone.yaml"})
        (backup_dir / "profiles-1800000000099-3.yaml").write_text(
            __import__("yaml").safe_dump(doc, allow_unicode=True, sort_keys=False), encoding="utf-8"
        )
        result = svc.execute("restore", {"backup": "profiles-1800000000099-3.yaml", "confirm": True})
        self.assertTrue(result["ok"], result)
        self.assertIn("已从备份恢复 profiles.yaml", result["message"])
        self.assertIn("gone.yaml", result["message"])
        self.assertIn("3 个订阅文件缺失", result["message"])  # fixture 自带 Merge.yaml / missing.yaml 两个缺失

    def test_restore_bad_backup_content(self) -> None:
        svc = self.make_ext_service()
        backup_dir = self.root / "data" / "profile-backups"
        backup_dir.mkdir(parents=True, exist_ok=True)
        (backup_dir / "profiles-1800000000000-7.yaml").write_text("a: [unclosed", encoding="utf-8")
        result = svc.execute("restore", {"backup": "profiles-1800000000000-7.yaml", "confirm": True})
        self.assertFalse(result["ok"])
        self.assertEqual(result["code"], "bad_backup")
        (backup_dir / "profiles-1800000000000-8.yaml").write_text("- 1\n- 2\n", encoding="utf-8")
        result = svc.execute("restore", {"backup": "profiles-1800000000000-8.yaml", "confirm": True})
        self.assertEqual(result["code"], "bad_backup")
        (backup_dir / "other-1800000000000-9.yaml").write_text("just: text\n", encoding="utf-8")
        result = svc.execute("restore", {"backup": "other-1800000000000-9.yaml", "confirm": True})
        self.assertEqual(result["code"], "bad_backup")
        original = (self.clash_dir / "profiles.yaml").read_text(encoding="utf-8")
        self.assertEqual(original, (self.clash_dir / "profiles.yaml").read_text(encoding="utf-8"))
        self.assertEqual(self.controller.quit_calls, 0)

    def test_backups_limit_and_ordering(self) -> None:
        svc = self.make_ext_service()
        svc.backup_keep = 3
        paths = [svc._backup(self.service.profiles_path) for _ in range(5)]
        names = [p.name for p in paths]
        remaining = sorted(p.name for p in (self.root / "data" / "profile-backups").glob("profiles-*.yaml"))
        self.assertEqual(len(remaining), 3)
        self.assertEqual(remaining, sorted(names[-3:]))
        listed = svc.list_backups()
        self.assertEqual([b["name"] for b in listed], sorted(remaining, reverse=True)[:3])
        self.assertLessEqual(len(listed), 50)


class AutoUpdateTests(ProfilesExtBase):
    def test_auto_update_due_remote_updates_without_gui(self) -> None:
        self.controller.running = False
        self.clock["t"] = float(NOW + 2 * DAY_S)
        self.fetcher.response = (
            sample_yaml(3),
            {"subscription-userinfo": f"upload=10; download=20; total=500; expire={NOW + 90 * DAY_S}"},
        )
        svc = self.make_ext_service()
        summary = svc.auto_update_tick()
        self.assertEqual(summary["triggered"], ["cur1"])
        self.assertTrue(self.wait_idle(svc))
        doc = self.read_doc()
        cur = doc["items"][1]
        self.assertEqual(cur["updated"], int(self.clock["t"]))
        self.assertEqual(cur["extra"], {"upload": 10, "download": 20, "total": 500, "expire": NOW + 90 * DAY_S})
        self.assertEqual(self.fetcher.calls, [("https://provider.example.com/sub?token=secret123", "CustomUA/1.0")])
        self.assertEqual(self.controller.quit_calls, 0)
        self.assertEqual(self.controller.start_calls, 0)
        last = svc.status()["last_action"]
        self.assertEqual((last["kind"], last["ok"], last["source"]), ("update", True, "auto"))
        self.assertTrue(any("自动更新成功" in t for t, _ in self.notifier.calls), self.notifier.calls)
        # 刚更新完不计到期
        self.assertEqual(svc.auto_update_tick()["triggered"], [])

    def test_auto_update_skipped_when_gui_running(self) -> None:
        self.clock["t"] = float(NOW + 2 * DAY_S)
        svc = self.make_ext_service()  # 基类 controller.running=True
        summary = svc.auto_update_tick()
        self.assertEqual(summary["skipped"], "gui_running")
        self.assertEqual(summary["triggered"], [])
        self.assertEqual(self.fetcher.calls, [])
        self.assertEqual(self.controller.quit_calls, 0)

    def test_auto_update_disabled_in_config(self) -> None:
        settings = replace(self.settings, subscriptions={"auto_update_enabled": False})
        svc = ProfilesService(
            settings,
            controller=self.controller,
            fetch=self.fetcher,
            clock=lambda: self.clock["t"],
            monotonic=lambda: self.mono["t"],
            storage=self.storage,
            alerts=self.alerts,
        )
        self.clock["t"] = float(NOW + 2 * DAY_S)
        self.controller.running = False
        summary = svc.auto_update_tick()
        self.assertEqual(summary["skipped"], "disabled")
        self.assertEqual(self.fetcher.calls, [])

    def test_auto_update_respects_schedule_and_manual_only(self) -> None:
        self.controller.running = False
        doc = self.read_doc()
        doc["items"][1]["updated"] = int(NOW - 100)  # 未到期
        doc["items"][2]["updated"] = int(NOW - 10 * DAY_S)  # 到期但 allow_auto_update=False
        self.write_doc(doc)
        svc = self.make_ext_service()
        self.assertEqual(svc.auto_update_tick()["triggered"], [])
        self.assertEqual(self.fetcher.calls, [])

    def test_auto_update_skips_when_busy(self) -> None:
        self.controller.running = False
        self.clock["t"] = float(NOW + 2 * DAY_S)
        svc = self.make_ext_service()
        self.assertTrue(svc._action_lock.acquire())
        try:
            summary = svc.auto_update_tick()
        finally:
            svc._action_lock.release()
        self.assertEqual(summary["triggered"], [])
        self.assertEqual(self.fetcher.calls, [])

    def test_auto_update_failure_retries_once_then_notifies_and_backs_off(self) -> None:
        self.controller.running = False
        self.clock["t"] = float(NOW + 2 * DAY_S)
        doc = self.read_doc()
        doc["items"][1]["extra"]["expire"] = NOW + 60 * DAY_S  # 避免到期提醒干扰断言
        self.write_doc(doc)
        self.fetcher.error = ProfilesError("下载订阅失败：连接超时", "fetch_failed")
        svc = self.make_ext_service()
        # 第一次失败：安排重试，暂不通知
        self.assertEqual(svc.auto_update_tick()["triggered"], ["cur1"])
        self.assertTrue(self.wait_idle(svc))
        self.assertEqual(len(self.fetcher.calls), 1)
        self.assertEqual(self.notifier.calls, [])
        # 未到重试时间不重复触发
        self.mono["t"] = 10.0
        self.assertEqual(svc.auto_update_tick()["triggered"], [])
        self.assertEqual(len(self.fetcher.calls), 1)
        # 到重试时间触发第二次，失败后通知并进入退避
        self.mono["t"] = svc.auto_update_retry_delay + 1
        self.assertEqual(svc.auto_update_tick()["triggered"], ["cur1"])
        self.assertTrue(self.wait_idle(svc))
        self.assertEqual(len(self.fetcher.calls), 2)
        self.assertEqual(len(self.notifier.calls), 1)
        self.assertIn("自动更新失败", self.notifier.calls[0][0])
        last = svc.status()["last_action"]
        self.assertFalse(last["ok"])
        self.assertEqual(last["code"], "fetch_failed")
        # 退避期内不再发起
        self.assertEqual(svc.auto_update_tick()["triggered"], [])
        self.assertEqual(len(self.fetcher.calls), 2)
        # 退避结束后重新尝试，成功后恢复
        self.mono["t"] = svc.auto_update_retry_delay + 1 + svc.auto_update_failure_backoff + 1
        self.fetcher.error = None
        self.fetcher.response = (sample_yaml(2), {})
        self.assertEqual(svc.auto_update_tick()["triggered"], ["cur1"])
        self.assertTrue(self.wait_idle(svc))
        self.assertEqual(len(self.fetcher.calls), 3)
        self.assertTrue(svc.status()["last_action"]["ok"])
        self.assertTrue(any("自动更新成功" in t for t, _ in self.notifier.calls))

    def test_tick_refreshes_snapshots_and_alerts_without_dashboard(self) -> None:
        doc = self.read_doc()
        doc["items"][1]["extra"].update({"upload": 100, "download": 900, "total": 1000})
        self.write_doc(doc)
        self.controller.running = True  # 自动更新跳过，仅做状态刷新
        svc = self.make_ext_service()
        svc.auto_update_tick()
        self.assertEqual(len(self.storage.subscription_snapshots()), 1)
        titles = self.notification_titles()
        self.assertTrue(any("余量不足" in t for t in titles), titles)

    def test_scheduler_start_stop(self) -> None:
        svc = self.make_ext_service()
        self.assertFalse(svc.scheduler_running())
        event = threading.Event()
        self.assertTrue(svc.start_scheduler(event))
        try:
            self.assertTrue(svc.scheduler_running())
            self.assertFalse(svc.start_scheduler(event))
        finally:
            svc.stop_scheduler(timeout=3.0)
        self.assertFalse(svc.scheduler_running())
        with self.assertRaises(ProfilesError) as ctx:
            svc.execute("restore", {"backup": "not-a-backup", "confirm": True})
        self.assertEqual(ctx.exception.code, "bad_params")


if __name__ == "__main__":
    unittest.main()

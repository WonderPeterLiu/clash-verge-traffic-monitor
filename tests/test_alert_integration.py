from __future__ import annotations

import unittest

from clash_traffic_monitor.cli import _create_alerts
from clash_traffic_monitor.config import MonitorSettings
from clash_traffic_monitor.notifications import AlertCenter
from tests.test_guard import FakeController, GuardTestBase


class FakeNotifier:
    def __init__(self) -> None:
        self.calls: list[tuple[str, str]] = []

    def __call__(self, title: str, message: str) -> None:
        self.calls.append((title, message))


class GuardAlertIntegrationTests(GuardTestBase):
    def setUp(self) -> None:
        super().setUp()
        self.notifier = FakeNotifier()
        self.alert_clock = {"t": float(self.wall)}
        settings = MonitorSettings(data_dir=self.tmp, db_path=self.db_path, alerts={})
        self.alerts = AlertCenter(
            settings,
            self.storage,
            notifier=self.notifier,
            clock=lambda: self.alert_clock["t"],
            monotonic=lambda: 0.0,
        )

    def titles(self) -> list[str]:
        return [item["title"] for item in self.storage.recent_notifications(20)]

    def test_level_transitions_write_notifications(self) -> None:
        controller = FakeController(str(self.app_dir), probe=(502, 60))
        guard, _, _ = self.make_guard(controller=controller)
        guard.alerts = self.alerts
        self.assertEqual(guard.sample()["level"], "offline")
        self.assertEqual(self.storage.recent_notifications(), [])
        self.assertEqual(self.notifier.calls, [])

        controller.probe_result = (204, 120)
        self.assertEqual(guard.sample()["level"], "ok")
        self.assertTrue(any("代理已恢复正常" in t for t in self.titles()), self.titles())
        self.assertEqual(len(self.notifier.calls), 1)
        self.assertIn("日本03", self.notifier.calls[0][1])

        controller.probe_result = (502, 60)
        self.assertEqual(guard.sample()["level"], "offline")
        self.assertTrue(any("代理状态异常" in t for t in self.titles()), self.titles())
        self.assertEqual(len(self.notifier.calls), 2)
        self.assertIn("日本03", self.notifier.calls[1][1])

    def test_action_failure_notifies(self) -> None:
        controller = FakeController(
            str(self.tmp / "missing.app"), gui=False, listening=False, services=[]
        )
        guard, _, _ = self.make_guard(controller=controller)
        guard.alerts = self.alerts
        result = guard.execute("ensure")
        self.assertFalse(result.ok)
        items = self.storage.recent_notifications(20)
        self.assertEqual(len(items), 1)
        self.assertEqual(items[0]["level"], "warn")
        self.assertIn("代理操作失败：开启代理", items[0]["title"])
        self.assertEqual(len(self.notifier.calls), 1)

    def test_manual_success_silent_auto_success_notifies(self) -> None:
        def action_titles(notifier: FakeNotifier) -> list[str]:
            return [title for title, _ in notifier.calls if title.startswith("代理操作")]

        off = FakeController(str(self.app_dir), gui=False, listening=False, services=[])
        guard, _, _ = self.make_guard(controller=off)
        guard.alerts = self.alerts
        ok = guard.execute("ensure")  # 手动成功不写操作提醒（状态恢复提醒不受影响）
        self.assertTrue(ok.ok, ok.message)
        self.assertFalse(any(t.startswith("代理操作") for t in self.titles()), self.titles())
        self.assertEqual(action_titles(self.notifier), [])

        controller = FakeController(str(self.app_dir), gui=False, listening=False, services=[])
        guard2, _, _ = self.make_guard(controller=controller)
        guard2.alerts = self.alerts
        ok2 = guard2.execute("ensure", source="auto")
        self.assertTrue(ok2.ok, ok2.message)
        titles = self.titles()
        self.assertIn("代理操作完成：开启代理", titles)
        self.assertEqual(action_titles(self.notifier), ["代理操作完成：开启代理"])
        done = [i for i in self.storage.recent_notifications(20) if i["title"] == "代理操作完成：开启代理"]
        self.assertEqual(done[0]["level"], "info")

    def test_create_alerts_helper(self) -> None:
        settings = MonitorSettings(data_dir=self.tmp, db_path=self.db_path)
        alerts = _create_alerts(settings, self.storage)
        self.assertIsInstance(alerts, AlertCenter)
        self.assertTrue(alerts.enabled)


if __name__ == "__main__":
    unittest.main()

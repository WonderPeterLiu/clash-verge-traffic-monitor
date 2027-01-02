from __future__ import annotations

import json
import sys
import tempfile
import threading
import unittest
from pathlib import Path
from unittest import mock

from clash_traffic_monitor.config import ConfigError, MonitorSettings, load_app_config
from clash_traffic_monitor.guard import GuardActionResult
from clash_traffic_monitor.menubar import format_status
from clash_traffic_monitor.notifications import AlertCenter, _applescript_quote, _default_notifier
from clash_traffic_monitor.storage import Storage

START = 1_800_000_000.0


class FakeClock:
    def __init__(self, start: float = START) -> None:
        self.now = start

    def __call__(self) -> float:
        return self.now

    def advance(self, seconds: float) -> None:
        self.now += seconds


class FakeNotifier:
    def __init__(self, fail: bool = False) -> None:
        self.calls: list[tuple[str, str]] = []
        self.fail = fail

    def __call__(self, title: str, message: str) -> None:
        if self.fail:
            raise RuntimeError("通知不可用")
        self.calls.append((title, message))


class NotificationTestBase(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.root = Path(self._tmp.name)
        self.storage = Storage(self.root / "traffic.db")
        self.addCleanup(self.storage.close)
        self.clock = FakeClock()
        self.mono = FakeClock(0.0)
        self.notifier = FakeNotifier()

    def make_center(self, **alerts: object) -> AlertCenter:
        settings = MonitorSettings(
            data_dir=self.root, db_path=self.root / "traffic.db", alerts=dict(alerts)
        )
        return AlertCenter(
            settings,
            self.storage,
            notifier=self.notifier,
            clock=self.clock,
            monotonic=self.mono,
        )

    def titles(self) -> list[str]:
        return [item["title"] for item in self.storage.recent_notifications(50)]


class StorageExtTests(NotificationTestBase):
    def test_subscription_snapshot_roundtrip_and_dedupe(self) -> None:
        self.assertEqual(self.storage.add_subscription_snapshots([], at_ms=1000), 0)
        self.assertEqual(
            self.storage.add_subscription_snapshots([("cur1", 10, 100, 0)], at_ms=1000), 1
        )
        # 同一 uid + 毫秒不重复写入
        self.assertEqual(
            self.storage.add_subscription_snapshots([("cur1", 11, 100, 0)], at_ms=1000), 0
        )
        self.assertEqual(
            self.storage.add_subscription_snapshots(
                [("cur1", 20, 100, 0), ("other", 5, 50, 0)], at_ms=2000
            ),
            2,
        )
        rows = self.storage.subscription_snapshots()
        self.assertEqual([r["uid"] for r in rows], ["cur1", "cur1", "other"])
        self.assertEqual(rows[0]["used"], 10)
        self.assertEqual(self.storage.subscription_snapshots(uid="cur1")[-1]["used"], 20)
        self.assertEqual(self.storage.subscription_snapshots(since_ms=1500)[0]["uid"], "cur1")
        self.assertEqual(len(self.storage.subscription_snapshots(since_ms=1500)), 2)

    def test_notifications_roundtrip_dedupe_key_hidden(self) -> None:
        first = self.storage.add_notification(
            "subscription", "warn", "标题一", "内容一", dedupe_key="sub_low:cur1", at_ms=5000
        )
        self.assertIsNotNone(first["id"])
        self.assertEqual(self.storage.last_notification_at("sub_low:cur1"), 5000)
        self.assertIsNone(self.storage.last_notification_at("missing"))
        self.storage.add_notification("guard", "info", "标题二", "内容二", at_ms=6000)
        items = self.storage.recent_notifications(10)
        self.assertEqual([it["title"] for it in items], ["标题二", "标题一"])
        self.assertEqual(items[1]["level"], "warn")
        self.assertNotIn("dedupe_key", json.dumps(items, ensure_ascii=False))
        # 非法级别降级为 info
        bad = self.storage.add_notification("guard", "fatal", "标题三", "内容", at_ms=7000)
        self.assertEqual(bad["level"], "info")

    def test_prune_removes_old_snapshots_and_notifications(self) -> None:
        now_ms = int(START * 1000)
        self.storage.add_subscription_snapshots([("cur1", 1, 10, 0)], at_ms=now_ms - 100 * 86400000)
        self.storage.add_subscription_snapshots([("cur1", 1, 10, 0)], at_ms=now_ms)
        self.storage.add_notification("subscription", "warn", "旧提醒", "x", at_ms=now_ms - 100 * 86400000)
        self.storage.add_notification("subscription", "warn", "新提醒", "x", at_ms=now_ms)
        self.storage.prune(90, now_ms=now_ms)
        self.assertEqual([r["at_ms"] for r in self.storage.subscription_snapshots()], [now_ms])
        self.assertEqual([n["title"] for n in self.storage.recent_notifications()], ["新提醒"])


class SubscriptionAlertTests(NotificationTestBase):
    def test_low_quota_alert_and_cooldown(self) -> None:
        center = self.make_center()
        profiles = [
            {"uid": "cur1", "name": "宝妈云", "used": 950, "total": 1000, "remaining": 50, "expire": 0},
            {"uid": "ok1", "name": "充足", "used": 100, "total": 1000, "remaining": 900, "expire": 0},
            {"uid": "none", "name": "无流量信息", "used": 0, "total": 0, "remaining": None, "expire": 0},
        ]
        created = center.evaluate_subscriptions(profiles)
        self.assertEqual(len(created), 1)
        self.assertEqual(created[0]["level"], "warn")
        self.assertIn("宝妈云", created[0]["title"])
        self.assertIn("余量不足", created[0]["title"])
        self.assertIn("5.0%", created[0]["message"])
        self.assertEqual(len(self.notifier.calls), 1)
        self.assertEqual(self.notifier.calls[0][0], created[0]["title"])

        # 冷却期内不重复
        self.assertEqual(center.evaluate_subscriptions(profiles), [])
        self.clock.advance(11 * 3600)
        self.assertEqual(center.evaluate_subscriptions(profiles), [])
        # 超过 12 小时后再次提醒
        self.clock.advance(3601)
        again = center.evaluate_subscriptions(profiles)
        self.assertEqual(len(again), 1)
        self.assertEqual(len(self.notifier.calls), 2)

    def test_cooldown_persists_across_instances(self) -> None:
        center = self.make_center()
        profiles = [{"uid": "cur1", "name": "宝妈云", "used": 950, "total": 1000, "remaining": 50}]
        self.assertEqual(len(center.evaluate_subscriptions(profiles)), 1)
        other = self.make_center()
        self.assertEqual(other.evaluate_subscriptions(profiles), [])
        self.clock.advance(12 * 3600 + 1)
        self.assertEqual(len(other.evaluate_subscriptions(profiles)), 1)

    def test_custom_low_ratio_threshold(self) -> None:
        center = self.make_center(low_quota_ratio=0.5)
        profiles = [{"uid": "cur1", "name": "宝妈云", "used": 600, "total": 1000, "remaining": 400}]
        self.assertEqual(len(center.evaluate_subscriptions(profiles)), 1)
        strict = self.make_center(low_quota_ratio=0.1)
        self.assertEqual(strict.public_config()["low_quota_ratio"], 0.1)
        # 恰好 10% 不算低于阈值
        self.assertEqual(
            strict.evaluate_subscriptions(
                [{"uid": "strict1", "name": "临界", "used": 900, "total": 1000, "remaining": 100}]
            ),
            [],
        )
        self.assertEqual(
            len(
                strict.evaluate_subscriptions(
                    [{"uid": "strict1", "name": "临界", "used": 910, "total": 1000, "remaining": 90}]
                )
            ),
            1,
        )

    def test_expiring_and_expired_alerts(self) -> None:
        center = self.make_center(expire_days=3)
        expire = int(self.clock.now + 2 * 86400 - 3600)
        profiles = [{"uid": "cur1", "name": "宝妈云", "used": 0, "total": 0, "remaining": None, "expire": expire}]
        created = center.evaluate_subscriptions(profiles)
        self.assertEqual(len(created), 1)
        self.assertIn("即将到期", created[0]["title"])
        self.assertIn("还剩 2 天", created[0]["message"])
        # 24 小时冷却
        self.assertEqual(center.evaluate_subscriptions(profiles), [])
        # 已过期
        center2 = self.make_center()
        self.storage.add_notification("x", "info", "占位", "", dedupe_key="")
        expired = [{"uid": "old1", "name": "旧订阅", "used": 0, "total": 0, "remaining": None, "expire": int(self.clock.now - 2 * 86400)}]
        out = center2.evaluate_subscriptions(expired)
        self.assertEqual(len(out), 1)
        self.assertIn("已过期 2 天", out[0]["message"])
        # 远未到期不提醒
        far = [{"uid": "far1", "name": "远期", "used": 0, "total": 0, "remaining": None, "expire": int(self.clock.now + 30 * 86400)}]
        self.assertEqual(center2.evaluate_subscriptions(far), [])

    def test_disabled_and_system_notification_switch(self) -> None:
        disabled = self.make_center(enabled=False)
        profiles = [{"uid": "cur1", "name": "宝妈云", "used": 950, "total": 1000, "remaining": 50}]
        self.assertEqual(disabled.evaluate_subscriptions(profiles), [])
        self.assertIsNone(disabled.record("subscription", "warn", "标题", "内容"))
        self.assertEqual(self.notifier.calls, [])

        silent = self.make_center(system_notifications=False)
        self.assertEqual(len(silent.evaluate_subscriptions(profiles)), 1)
        self.assertEqual(self.notifier.calls, [])  # 写入记录但不弹系统通知
        self.assertEqual(len(self.storage.recent_notifications()), 1)

    def test_notifier_failure_does_not_lose_record(self) -> None:
        self.notifier.fail = True
        center = self.make_center()
        item = center.record("subscription", "warn", "标题", "内容")
        self.assertIsNotNone(item)
        self.assertIsNotNone(item["id"])
        self.assertEqual(len(self.storage.recent_notifications()), 1)
        self.assertEqual(center.menubar_summary()["count"], 1)


class GuardAlertTests(NotificationTestBase):
    def test_guard_level_transitions(self) -> None:
        center = self.make_center()
        ok_snap = {"level": "ok", "current_node": "日本02", "summary": "代理正常", "hint": "", "suppressed": False}
        bad_snap = {"level": "offline", "current_node": "日本02", "summary": "已开启但无法联网", "hint": "请检查节点", "suppressed": False}
        off_snap = {"level": "off", "summary": "未开启", "hint": "", "suppressed": False}

        # 首次检测（prev=None）不提醒
        self.assertIsNone(center.handle_guard_level(None, ok_snap))
        # 同级不提醒
        self.assertIsNone(center.handle_guard_level("ok", ok_snap))
        # 正常 → 异常
        item = center.handle_guard_level("ok", bad_snap)
        self.assertIsNotNone(item)
        self.assertEqual(item["level"], "warn")
        self.assertEqual(item["title"], "代理状态异常")
        self.assertIn("已开启但无法联网", item["message"])
        self.assertIn("日本02", item["message"])
        self.assertIn("请检查节点", item["message"])
        # 异常 → 正常
        item = center.handle_guard_level("offline", ok_snap)
        self.assertIsNotNone(item)
        self.assertEqual(item["level"], "info")
        self.assertEqual(item["title"], "代理已恢复正常")
        self.assertIn("日本02", item["message"])
        # off → ok 也恢复正常；ok → off 异常（避开 guard 冷却时间）
        self.clock.advance(601)
        self.assertIsNotNone(center.handle_guard_level("off", ok_snap))
        self.assertIsNotNone(center.handle_guard_level("ok", off_snap))
        # 手动关闭后 suppressed 不提醒
        self.assertIsNone(center.handle_guard_level("ok", {**off_snap, "suppressed": True}))
        # unknown → offline 不提醒
        self.assertIsNone(center.handle_guard_level("unknown", bad_snap))

    def test_guard_policy_limit_alert_once_per_hour(self) -> None:
        center = self.make_center()
        item = center.handle_guard_policy_limit("fix", 3)
        self.assertIsNotNone(item)
        self.assertEqual(item["level"], "warn")
        self.assertEqual(item["title"], "自动守护已达每小时上限")
        self.assertIn("切换节点", item["message"])
        self.assertIn("3", item["message"])
        # 同一小时内同类提醒不重复
        self.assertIsNone(center.handle_guard_policy_limit("fix", 3))
        # 另一种动作独立计数
        self.assertIsNotNone(center.handle_guard_policy_limit("ensure", 3))
        # 超过冷却后可再次提醒
        self.clock.advance(3601)
        self.assertIsNotNone(center.handle_guard_policy_limit("fix", 3))

    def test_guard_level_cooldown(self) -> None:
        center = self.make_center()
        ok_snap = {"level": "ok", "summary": "代理正常", "suppressed": False}
        bad_snap = {"level": "offline", "summary": "已开启但无法联网", "suppressed": False}
        self.assertIsNotNone(center.handle_guard_level("ok", bad_snap))
        # 冷却期内重复异常不提醒
        self.assertIsNone(center.handle_guard_level("ok", bad_snap))
        self.clock.advance(601)
        self.assertIsNotNone(center.handle_guard_level("ok", bad_snap))

    def test_guard_action_results(self) -> None:
        center = self.make_center()
        fail = GuardActionResult(False, "error", "切换节点失败")
        ok = GuardActionResult(True, "started", "已开启代理")
        item = center.handle_guard_action("ensure", fail, "web")
        self.assertIsNotNone(item)
        self.assertEqual(item["title"], "代理操作失败：开启代理")
        self.assertIn("切换节点失败", item["message"])
        self.assertEqual(center.handle_guard_action("ensure", fail, "web"), None)  # 冷却
        self.assertIsNone(center.handle_guard_action("fix", GuardActionResult(False, "busy", "忙"), "auto"))
        self.assertIsNone(center.handle_guard_action("ensure", ok, "web"))  # 手动成功不发通知
        auto_ok = center.handle_guard_action("fix", GuardActionResult(True, "switched", "已切换"), "auto")
        self.assertIsNotNone(auto_ok)
        self.assertEqual(auto_ok["level"], "info")
        self.assertIn("修复节点", auto_ok["title"])

        disabled = self.make_center(notify_guard=False, notify_actions=False)
        self.assertIsNone(disabled.handle_guard_level("ok", {"level": "off", "summary": "x"}))
        self.assertIsNone(disabled.handle_guard_action("ensure", fail, "web"))


class ActionAlertTests(NotificationTestBase):
    def test_subscription_action_failures_and_successes(self) -> None:
        center = self.make_center()
        failed = {"kind": "update", "ok": False, "code": "fetch_failed", "message": "连接超时", "name": "宝妈云", "uid": "cur1", "source": "web"}
        item = center.handle_action_result(failed)
        self.assertIsNotNone(item)
        self.assertEqual(item["title"], "更新订阅失败")
        self.assertIn("宝妈云", item["message"])
        self.assertIn("连接超时", item["message"])

        auto_failed = {**failed, "source": "auto", "uid": "cur2"}
        item = center.handle_action_result(auto_failed)
        self.assertIsNotNone(item)
        self.assertEqual(item["title"], "订阅自动更新失败")

        # 校验类失败不提醒
        for code in ("busy", "confirm_required", "bad_params", "bad_action"):
            self.assertIsNone(
                center.handle_action_result({**failed, "code": code, "uid": "x" + code})
            )

        # 普通手动成功不提醒
        self.assertIsNone(
            center.handle_action_result({"kind": "update", "ok": True, "code": "ok", "message": "已更新", "name": "宝妈云", "uid": "cur1", "source": "web"})
        )
        # 自动更新成功提醒（info）
        auto_ok = {"kind": "update", "ok": True, "code": "ok", "message": "已更新", "name": "宝妈云", "uid": "cur1", "source": "auto"}
        item = center.handle_action_result(auto_ok)
        self.assertIsNotNone(item)
        self.assertEqual(item["level"], "info")
        self.assertEqual(item["title"], "订阅自动更新成功")
        self.assertIn("宝妈云", item["message"])

        # 恢复备份成功提醒
        restored = {"kind": "restore", "ok": True, "code": "ok", "message": "已从备份恢复 profiles.yaml", "name": "profiles.yaml", "uid": None, "source": "web"}
        item = center.handle_action_result(restored)
        self.assertIsNotNone(item)
        self.assertEqual(item["level"], "info")
        self.assertIn("恢复", item["title"])

    def test_notify_actions_disabled(self) -> None:
        center = self.make_center(notify_actions=False)
        failed = {"kind": "delete", "ok": False, "code": "in_use", "message": "当前订阅不能删除", "name": "宝妈云", "uid": "cur1", "source": "web"}
        self.assertIsNone(center.handle_action_result(failed))
        self.assertEqual(self.notifier.calls, [])


class MenubarSummaryTests(NotificationTestBase):
    def test_summary_counts_warnings_only_and_caches(self) -> None:
        center = self.make_center()
        self.assertEqual(center.menubar_summary(), {"count": 0, "title": ""})
        center.record("guard", "info", "普通提醒", "内容")
        self.assertEqual(center.menubar_summary()["count"], 0)
        center.record("subscription", "warn", "订阅余量不足", "剩余 5%")
        center.record("guard", "warn", "代理状态异常", "无法联网")
        summary = center.menubar_summary()
        self.assertEqual(summary["count"], 2)
        self.assertEqual(summary["title"], "代理状态异常")
        # 5 秒缓存期内不重新查询
        with mock.patch.object(self.storage, "recent_notifications", side_effect=AssertionError("不应查询")):
            self.assertEqual(center.menubar_summary()["count"], 2)
        self.mono.advance(6)
        # 超过 24 小时的警示不再计入
        self.clock.advance(25 * 3600)
        self.assertEqual(center.menubar_summary(), {"count": 0, "title": ""})

    def test_concurrent_identical_alerts_recorded_once(self) -> None:
        center = self.make_center()
        barrier = threading.Barrier(6)
        results: list[object] = []

        def worker() -> None:
            barrier.wait()
            results.append(
                center.record(
                    "subscription",
                    "warn",
                    "订阅余量不足",
                    "剩余 5%",
                    dedupe_key="sub_low:cur1",
                    cooldown_seconds=3600,
                )
            )

        threads = [threading.Thread(target=worker) for _ in range(6)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join()
        self.assertEqual(len(self.storage.recent_notifications()), 1)
        self.assertEqual(len(self.notifier.calls), 1)
        self.assertEqual(sum(1 for item in results if item is not None), 1)

    def test_format_status_with_alert_mark(self) -> None:
        state = {"connected": True, "upload_bps": 1024, "download_bps": 2048}
        title, tooltip = format_status(state)
        self.assertEqual(title, "↑1K ↓2K")
        self.assertNotIn("⚠", title)
        title, tooltip = format_status(state, {"count": 2, "title": "订阅余量不足"})
        self.assertEqual(title, "↑1K ↓2K ⚠")
        self.assertIn("2 条提醒", tooltip)
        self.assertIn("订阅余量不足", tooltip)
        title, tooltip = format_status({"connected": False}, {"count": 1, "title": "代理状态异常"})
        self.assertEqual(title, "Clash 未连接 ⚠")
        self.assertIn("1 条提醒", tooltip)
        # 异常输入不影响原有输出
        self.assertEqual(
            format_status(state, {"count": "bad"}),
            ("↑1K ↓2K", "上传 1.0 KB/s · 下载 2.0 KB/s"),
        )


class DefaultNotifierTests(unittest.TestCase):
    def test_applescript_quote_escapes_and_truncates(self) -> None:
        self.assertEqual(_applescript_quote('a "b" \\ c\n'), '"a \\"b\\" \\\\ c "')
        long_text = "x" * 400
        quoted = _applescript_quote(long_text)
        self.assertLessEqual(len(quoted), 304)
        self.assertTrue(quoted.endswith('…"'))

    def test_default_notifier_only_on_macos(self) -> None:
        with mock.patch.object(sys, "platform", "linux"), mock.patch("subprocess.run") as run:
            _default_notifier("标题", "内容")
            run.assert_not_called()
        with mock.patch.object(sys, "platform", "darwin"), mock.patch("subprocess.run") as run:
            _default_notifier("标题", "内容")
            run.assert_called_once()
            args = run.call_args.args[0]
            self.assertEqual(args[0], "osascript")
            self.assertEqual(args[1], "-e")
            self.assertIn("display notification", args[2])
            self.assertIn('with title "标题"', args[2])
        with mock.patch.object(sys, "platform", "darwin"), mock.patch(
            "subprocess.run", side_effect=OSError("missing")
        ):
            _default_notifier("标题", "内容")  # 不抛异常


class ConfigTests(unittest.TestCase):
    def write_config(self, payload: dict) -> ConfigError | dict:
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "config.json"
            path.write_text(json.dumps(payload), encoding="utf-8")
            try:
                return load_app_config(path, must_exist=True)
            except ConfigError as exc:
                return exc

    def test_valid_alerts_and_subscriptions(self) -> None:
        cfg = self.write_config(
            {"alerts": {"low_quota_ratio": 0.2, "expire_days": 7}, "subscriptions": {"auto_update_enabled": False}}
        )
        self.assertIsInstance(cfg, dict)
        self.assertEqual(cfg["alerts"], {"low_quota_ratio": 0.2, "expire_days": 7})
        self.assertEqual(cfg["subscriptions"], {"auto_update_enabled": False})

    def test_invalid_alerts_and_subscriptions(self) -> None:
        bad_payloads = [
            {"alerts": []},
            {"alerts": {"unknown": 1}},
            {"alerts": {"enabled": "yes"}},
            {"alerts": {"low_quota_ratio": 0}},
            {"alerts": {"low_quota_ratio": 1.5}},
            {"alerts": {"expire_days": 0}},
            {"alerts": {"expire_days": 3.5}},
            {"subscriptions": "on"},
            {"subscriptions": {"bogus": True}},
            {"subscriptions": {"auto_update_enabled": 1}},
            {"subscriptions": {"auto_update_check_interval": 1}},
            {"subscriptions": {"auto_update_retry_delay": "60"}},
            {"subscriptions": {"snapshot_interval": 10}},
        ]
        for payload in bad_payloads:
            with self.subTest(payload=payload):
                self.assertIsInstance(self.write_config(payload), ConfigError)


if __name__ == "__main__":
    unittest.main()

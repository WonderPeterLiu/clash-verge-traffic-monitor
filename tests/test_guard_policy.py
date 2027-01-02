"""自动守护策略（guard.policy）单元测试：防抖、触发、冷却限流与热更新。"""
from __future__ import annotations

import sys
import tempfile
import time
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from clash_traffic_monitor.config import GUARD_POLICY_DEFAULTS
from tests.test_guard import FakeClient, FakeController, GuardTestBase


def make_recorder(guard) -> list[tuple[str, str]]:
    """替换 start_action 为记录器，避免真实动作线程。"""
    calls: list[tuple[str, str]] = []

    def fake_start(kind: str, *, source: str = "web") -> bool:
        calls.append((kind, source))
        return True

    guard.start_action = fake_start  # type: ignore[method-assign]
    return calls


class FakeAlerts:
    def __init__(self) -> None:
        self.limits: list[tuple[str, int]] = []

    def handle_guard_policy_limit(self, kind: str, limit: int) -> dict:
        self.limits.append((kind, limit))
        return {"kind": kind}


def sample_snapshot(guard, controller, client) -> None:
    guard.sample(persist=False)


class GuardPolicyTests(GuardTestBase):
    def test_status_payload_contains_policy(self) -> None:
        guard, controller, client = self.make_guard()
        snap = guard.sample(persist=False)
        self.assertEqual(snap["policy"], dict(GUARD_POLICY_DEFAULTS))
        self.assertEqual(guard.status(include_events=False)["policy"], dict(GUARD_POLICY_DEFAULTS))

    def test_debounce_then_auto_ensure(self) -> None:
        controller = FakeController(str(self.app_dir), gui=False, listening=False, services=[])
        guard, controller, client = self.make_guard(
            controller=controller,
            guard_cfg={"policy": {"bad_stable_seconds": 90}},
        )
        calls = make_recorder(guard)
        sample_snapshot(guard, controller, client)
        guard.policy_tick()
        self.assertEqual(calls, [])
        self.assertIsNotNone(guard._bad_since)
        self.mono += 91
        guard.policy_tick()
        self.assertEqual(calls, [("ensure", "auto")])

    def test_bad_state_reset_when_level_recovers(self) -> None:
        controller = FakeController(str(self.app_dir), gui=False, listening=False, services=[])
        guard, controller, client = self.make_guard(
            controller=controller,
            guard_cfg={"policy": {"bad_stable_seconds": 90}},
        )
        calls = make_recorder(guard)
        sample_snapshot(guard, controller, client)
        guard.policy_tick()
        controller.gui = True
        controller.listening = True
        controller.services = ["Ethernet"]
        sample_snapshot(guard, controller, client)
        guard.policy_tick()
        self.assertIsNone(guard._bad_since)
        self.mono += 3600
        guard.policy_tick()
        self.assertEqual(calls, [])

    def test_respect_manual_stop(self) -> None:
        controller = FakeController(str(self.app_dir), gui=False, listening=False, services=[])
        guard, controller, client = self.make_guard(
            controller=controller,
            guard_cfg={"policy": {"bad_stable_seconds": 0}},
        )
        calls = make_recorder(guard)
        guard._suppressed = True
        sample_snapshot(guard, controller, client)
        guard.policy_tick()
        self.mono += 100
        guard.policy_tick()
        self.assertEqual(calls, [])
        guard.update_policy({"respect_manual_stop": False})
        guard.policy_tick()
        self.assertEqual(calls, [("ensure", "auto")])

    def test_auto_fix_on_offline_level(self) -> None:
        controller = FakeController(str(self.app_dir), probe=(None, -1))
        guard, controller, client = self.make_guard(
            controller=controller,
            guard_cfg={"policy": {"bad_stable_seconds": 0, "fix_cooldown_seconds": 300}},
        )
        calls = make_recorder(guard)
        sample_snapshot(guard, controller, client)
        self.assertEqual(guard.status(include_events=False)["level"], "offline")
        guard.policy_tick()
        self.assertEqual(calls, [("fix", "auto")])
        # 冷却期内不重复触发
        self.mono += 100
        self.wall += 100
        guard.policy_tick()
        self.assertEqual(calls, [("fix", "auto")])
        # 超过冷却后允许再次触发
        self.wall += 400
        self.mono += 400
        guard.policy_tick()
        self.assertEqual(calls, [("fix", "auto"), ("fix", "auto")])

    def test_auto_fix_hourly_limit(self) -> None:
        controller = FakeController(str(self.app_dir), probe=(None, -1))
        guard, controller, client = self.make_guard(
            controller=controller,
            guard_cfg={"policy": {"bad_stable_seconds": 0, "max_fixes_per_hour": 2}},
        )
        calls = make_recorder(guard)
        guard._auto_history = [self.wall - 10, self.wall - 5]
        sample_snapshot(guard, controller, client)
        guard.policy_tick()
        self.assertEqual(calls, [])

    def test_auto_ensure_cooldown_and_hourly_limit(self) -> None:
        controller = FakeController(str(self.app_dir), gui=False, listening=False, services=[])
        guard, controller, client = self.make_guard(
            controller=controller,
            guard_cfg={
                "policy": {
                    "bad_stable_seconds": 0,
                    "fix_cooldown_seconds": 300,
                    "max_fixes_per_hour": 2,
                }
            },
        )
        calls = make_recorder(guard)
        sample_snapshot(guard, controller, client)
        guard.policy_tick()
        self.assertEqual(calls, [("ensure", "auto")])
        # 冷却期内不重复触发
        self.mono += 100
        self.wall += 100
        guard.policy_tick()
        self.assertEqual(calls, [("ensure", "auto")])
        # 超过冷却后允许再次触发
        self.mono += 400
        self.wall += 400
        guard.policy_tick()
        self.assertEqual(calls, [("ensure", "auto"), ("ensure", "auto")])
        # 达到每小时上限后停止重试
        self.mono += 400
        self.wall += 400
        guard.policy_tick()
        self.assertEqual(calls, [("ensure", "auto"), ("ensure", "auto")])

    def test_fix_trigger_variants(self) -> None:
        # never：离线也不自动切换
        controller = FakeController(str(self.app_dir), probe=(None, -1))
        guard, controller, client = self.make_guard(
            controller=controller,
            guard_cfg={"policy": {"bad_stable_seconds": 0, "fix_trigger": "never"}},
        )
        calls = make_recorder(guard)
        sample_snapshot(guard, controller, client)
        guard.policy_tick()
        self.assertEqual(calls, [])
        # offline：延迟超标但不离线时不触发
        controller2 = FakeController(str(self.app_dir), probe=(204, 5000))
        guard2, controller2, client2 = self.make_guard(
            controller=controller2,
            guard_cfg={"policy": {"bad_stable_seconds": 0, "fix_trigger": "offline"}},
        )
        calls2 = make_recorder(guard2)
        sample_snapshot(guard2, controller2, client2)
        guard2.policy_tick()
        self.assertEqual(calls2, [])

    def test_slow_trigger_on_high_latency_ok_level(self) -> None:
        controller = FakeController(str(self.app_dir), probe=(204, 5000))
        guard, controller, client = self.make_guard(
            controller=controller,
            guard_cfg={"policy": {"bad_stable_seconds": 0}},
        )
        calls = make_recorder(guard)
        sample_snapshot(guard, controller, client)
        self.assertEqual(guard.status(include_events=False)["level"], "ok")
        guard.policy_tick()
        self.assertEqual(calls, [("fix", "auto")])

    def test_low_latency_ok_level_no_fix(self) -> None:
        controller = FakeController(str(self.app_dir), probe=(204, 120))
        guard, controller, client = self.make_guard(
            controller=controller,
            guard_cfg={"policy": {"bad_stable_seconds": 0}},
        )
        calls = make_recorder(guard)
        sample_snapshot(guard, controller, client)
        guard.policy_tick()
        self.assertEqual(calls, [])
        self.assertIsNone(guard._bad_since)

    def test_policy_disabled_no_actions(self) -> None:
        controller = FakeController(str(self.app_dir), gui=False, listening=False, services=[])
        guard, controller, client = self.make_guard(
            controller=controller,
            guard_cfg={"policy": {"auto_ensure": False, "auto_fix": False, "bad_stable_seconds": 0}},
        )
        calls = make_recorder(guard)
        sample_snapshot(guard, controller, client)
        guard.policy_tick()
        self.mono += 100
        guard.policy_tick()
        self.assertEqual(calls, [])
        self.assertIsNone(guard._bad_since)

    def test_update_policy_clamps_and_ignores_unknown(self) -> None:
        guard, _, _ = self.make_guard()
        policy = guard.update_policy(
            {
                "auto_ensure": False,
                "auto_fix": True,
                "fix_trigger": "offline",
                "bad_stable_seconds": 9999,
                "fix_cooldown_seconds": 5,
                "max_fixes_per_hour": 99,
                "respect_manual_stop": False,
                "unknown_key": 1,
            }
        )
        self.assertFalse(policy["auto_ensure"])
        self.assertTrue(policy["auto_fix"])
        self.assertEqual(policy["fix_trigger"], "offline")
        self.assertEqual(policy["bad_stable_seconds"], 3600)
        self.assertEqual(policy["fix_cooldown_seconds"], 30)
        self.assertEqual(policy["max_fixes_per_hour"], 20)
        self.assertFalse(policy["respect_manual_stop"])
        self.assertNotIn("unknown_key", policy)
        self.assertEqual(guard.policy["bad_stable_seconds"], 3600)

    def test_manual_stop_persists_across_restart(self) -> None:
        controller = FakeController(str(self.app_dir), gui=True, listening=True, services=["Ethernet"])
        guard, controller, client = self.make_guard(
            controller=controller,
            guard_cfg={"policy": {"bad_stable_seconds": 0}},
        )
        result = guard.execute("stop", confirm=True)
        self.assertTrue(result.ok, result.message)
        self.assertTrue(guard._suppressed)
        self.assertTrue(self.storage.get_meta("guard_manual_stop"))

        off = FakeController(str(self.app_dir), gui=False, listening=False, services=[])
        guard2, off, client2 = self.make_guard(
            controller=off,
            guard_cfg={"policy": {"bad_stable_seconds": 0}},
        )
        self.assertTrue(guard2.status(include_events=False)["suppressed"])
        calls = make_recorder(guard2)
        sample_snapshot(guard2, off, client2)
        guard2.policy_tick()
        self.mono += 100
        guard2.policy_tick()
        self.assertEqual(calls, [])

        result = guard2.execute("ensure")
        self.assertTrue(result.ok, result.message)
        self.assertFalse(guard2._suppressed)
        self.assertFalse(self.storage.get_meta("guard_manual_stop"))
        self.assertEqual(guard2.status(include_events=False)["level"], "ok")

    def test_probe_failure_marks_degraded_and_skips_auto(self) -> None:
        controller = FakeController(str(self.app_dir), gui=False, listening=False, services=[])

        def boom(*args, **kwargs):
            raise RuntimeError("ps 不可用")

        controller.gui_running = boom  # type: ignore[method-assign]
        guard, controller, client = self.make_guard(
            controller=controller,
            guard_cfg={"policy": {"bad_stable_seconds": 0}},
        )
        calls = make_recorder(guard)
        snap = guard.sample(persist=False)
        self.assertTrue(snap["degraded"])
        self.assertEqual(snap["degraded_reason"], "ps 不可用")
        self.assertEqual(snap["level"], "unknown")
        self.assertIn("监控探测异常", snap["summary"])
        guard.policy_tick()
        self.mono += 100
        guard.policy_tick()
        self.assertEqual(calls, [])
        self.assertIsNone(guard._bad_since)
        result = guard.execute("ensure")
        self.assertFalse(result.ok)
        self.assertEqual(result.code, "probe_degraded")

    def test_tun_mode_detected_as_active(self) -> None:
        controller = FakeController(
            str(self.app_dir), gui=True, listening=True, services=[], probe=(204, 120)
        )
        client = FakeClient(tun_enable=True)
        guard, controller, client = self.make_guard(
            controller=controller,
            client=client,
            guard_cfg={"policy": {"bad_stable_seconds": 0}},
        )
        calls = make_recorder(guard)
        snap = guard.sample(persist=False)
        self.assertTrue(snap["tun_enabled"])
        self.assertTrue(snap["tun_active"])
        self.assertTrue(snap["proxy_active"])
        self.assertFalse(snap["vpn_on"])
        self.assertEqual(snap["level"], "ok")
        guard.policy_tick()
        self.mono += 100
        guard.policy_tick()
        self.assertEqual(calls, [])

        result = guard.execute("stop", confirm=True)
        self.assertFalse(result.ok)
        self.assertEqual(result.code, "tun_active")

    def test_tun_mode_offline_triggers_fix(self) -> None:
        controller = FakeController(
            str(self.app_dir), gui=True, listening=True, services=[], probe=(None, -1)
        )
        client = FakeClient(tun_enable=True)
        guard, controller, client = self.make_guard(
            controller=controller,
            client=client,
            guard_cfg={"policy": {"bad_stable_seconds": 0}},
        )
        calls = make_recorder(guard)
        snap = guard.sample(persist=False)
        self.assertTrue(snap["tun_active"])
        self.assertEqual(snap["level"], "offline")
        guard.policy_tick()
        self.assertEqual(calls, [("fix", "auto")])

    def test_hourly_limit_alert_once_and_reset(self) -> None:
        controller = FakeController(str(self.app_dir), probe=(None, -1))
        guard, controller, client = self.make_guard(
            controller=controller,
            guard_cfg={"policy": {"bad_stable_seconds": 0, "max_fixes_per_hour": 2}},
        )
        alerts = FakeAlerts()
        guard.alerts = alerts
        calls = make_recorder(guard)
        guard._auto_history = [self.wall - 1000, self.wall - 400]
        sample_snapshot(guard, controller, client)
        guard.policy_tick()
        self.assertEqual(calls, [])
        self.assertEqual(alerts.limits, [("fix", 2)])
        self.mono += 30
        self.wall += 30
        guard.policy_tick()
        self.assertEqual(alerts.limits, [("fix", 2)])

        controller.probe_result = (204, 120)
        sample_snapshot(guard, controller, client)
        guard.policy_tick()
        self.assertIsNone(guard._limit_alerted_at)

        controller.probe_result = (None, -1)
        guard._auto_history = [self.wall - 1000, self.wall - 400]
        sample_snapshot(guard, controller, client)
        self.mono += 10
        guard.policy_tick()
        self.assertEqual(alerts.limits, [("fix", 2), ("fix", 2)])

    def test_busy_guard_skips_policy_tick(self) -> None:
        controller = FakeController(str(self.app_dir), gui=False, listening=False, services=[])
        guard, controller, client = self.make_guard(
            controller=controller,
            guard_cfg={"policy": {"bad_stable_seconds": 0}},
        )
        calls = make_recorder(guard)
        sample_snapshot(guard, controller, client)
        guard._action = {"running": True, "kind": "stop", "started_at": 0, "message": None, "source": "web"}
        guard.policy_tick()
        self.assertEqual(calls, [])


if __name__ == "__main__":
    unittest.main()

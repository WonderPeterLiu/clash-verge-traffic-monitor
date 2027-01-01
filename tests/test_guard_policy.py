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

"""kernel.py（托管模式内核生命周期）测试：全部使用注入的假进程/假客户端，不依赖真内核。"""
from __future__ import annotations

import os
import tempfile
import unittest
from pathlib import Path

from clash_traffic_monitor.config import MonitorSettings
from clash_traffic_monitor.config_gen import SubscriptionProvider, write_kernel_config
from clash_traffic_monitor.instance import SingleInstanceLock
from clash_traffic_monitor.kernel import KERNEL_LOG_NAME, KernelError, KernelManager


class FakeProc:
    """假内核进程：behavior = stay（一直运行）/ exit（立即退出）/ exit_on_terminate。"""

    def __init__(self, behavior: str = "stay", returncode: int = 0, pid: int = 4321):
        self.behavior = behavior
        self.pid = pid
        self.returncode = None if behavior != "exit" else returncode
        self.terminated = False
        self.killed = False
        self.waited = False

    def poll(self) -> int | None:
        if self.behavior == "exit":
            return self.returncode
        if self.behavior == "exit_on_terminate" and self.terminated:
            return self.returncode
        return None

    def terminate(self) -> None:
        self.terminated = True

    def kill(self) -> None:
        self.killed = True

    def wait(self, timeout: float | None = None) -> int | None:
        self.waited = True
        return self.returncode


class StubAlerts:
    def __init__(self) -> None:
        self.calls: list[dict] = []

    def record(self, kind, level, title, message, **kwargs):
        self.calls.append({"kind": kind, "level": level, "title": title, "message": message, **kwargs})
        return {"id": 1}


class FakeClock:
    def __init__(self) -> None:
        self.now = 1000.0

    def __call__(self) -> float:
        return self.now


def healthy_client_factory(endpoint):
    class _C:
        def get_version(self):
            return {"version": "v1.19.17"}

    return _C()


class KernelTestBase(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.data_dir = Path(self._tmp.name)
        self.kernel_dir = self.data_dir / "kernel"
        self.kernel_dir.mkdir(parents=True)
        self.binary = self.kernel_dir / "bin" / "mihomo-test"
        self.binary.parent.mkdir(parents=True)
        self.binary.write_bytes(b"#!/bin/sh\n")
        os.chmod(self.binary, 0o755)
        self.settings = MonitorSettings(data_dir=self.data_dir, db_path=self.data_dir / "traffic.db")
        self.popen_calls: list[dict] = []
        self.sigterm_pids: list[int] = []
        self.sigkill_pids: list[int] = []
        self.clock = FakeClock()
        self.alerts = StubAlerts()

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def write_config(self) -> None:
        write_kernel_config(
            self.kernel_dir,
            [SubscriptionProvider(name="测试", url="https://example.test/sub.yaml")],
            mixed_port=7899,
            controller_port=23456,
            secret="test-secret",
        )

    def make_manager(self, *, popen=None, client_factory=None, start_timeout=None, **kwargs) -> KernelManager:
        manager = KernelManager(
            self.settings,
            alerts=self.alerts,
            binary_path=self.binary,
            client_factory=client_factory or healthy_client_factory,
            popen_factory=popen or self._popen,
            sigterm_impl=self._sigterm,
            sigkill_impl=self._sigkill,
            monotonic=self.clock,
            sleep_impl=self._sleep,
            **kwargs,
        )
        if start_timeout is not None:
            manager.start_timeout_seconds = start_timeout
        return manager

    def _sleep(self, seconds: float) -> None:
        self.clock.now += seconds  # 假时钟随 sleep 前进，模拟真实时间流逝

    def _popen(self, cmd, **kwargs):
        self.popen_calls.append({"cmd": cmd, **kwargs})
        self.proc = FakeProc(
            behavior=self._popen_behavior, returncode=getattr(self, "_popen_returncode", 0)
        )
        return self.proc

    _popen_behavior = "stay"

    def _sigterm(self, pid: int) -> None:
        self.sigterm_pids.append(pid)
        self.proc.terminated = True

    def _sigkill(self, pid: int) -> None:
        self.sigkill_pids.append(pid)


class StartStopTests(KernelTestBase):
    def test_is_running_is_method_contract(self) -> None:
        """契约：is_running 必须是方法（guard/cli 均按 is_running() 调用，FakeKernel 亦然）。"""
        manager = self.make_manager()
        self.assertTrue(callable(manager.is_running))
        self.assertFalse(manager.is_running())

    def test_start_requires_binary(self) -> None:
        self.write_config()
        self.binary.unlink()
        manager = self.make_manager()
        with self.assertRaises(KernelError) as ctx:
            manager.start()
        self.assertEqual(ctx.exception.code, "kernel_missing")
        # 失败后锁必须已释放
        self.assertTrue(SingleInstanceLock(self.data_dir, name="kernel.lock").acquire())

    def test_start_requires_generated_config(self) -> None:
        manager = self.make_manager()
        with self.assertRaises(KernelError) as ctx:
            manager.start()
        self.assertEqual(ctx.exception.code, "no_config")

    def test_start_spawns_and_healthchecks(self) -> None:
        self.write_config()
        manager = self.make_manager()
        status = manager.start()
        self.assertTrue(status["running"])
        self.assertEqual(status["pid"], 4321)
        self.assertEqual(status["mixed_port"], 7899)
        self.assertEqual(status["controller_port"], 23456)
        call = self.popen_calls[0]
        self.assertEqual(call["cmd"][1:3], ["-d", str(self.kernel_dir)])
        self.assertEqual(call["cmd"][3:5], ["-f", str(self.kernel_dir / "config.yaml")])
        self.assertTrue(call["start_new_session"])
        # kernel.lock 被持有
        self.assertFalse(SingleInstanceLock(self.data_dir, name="kernel.lock").acquire())
        # 停止后锁释放、进程收到 SIGTERM
        self.assertTrue(manager.stop())
        self.assertEqual(self.sigterm_pids, [4321])
        self.assertTrue(SingleInstanceLock(self.data_dir, name="kernel.lock").acquire())
        self.assertFalse(manager.status()["running"])

    def test_start_process_exits_immediately(self) -> None:
        self.write_config()
        self._popen_behavior = "exit"
        self._popen_returncode = 3
        manager = self.make_manager()
        with self.assertRaises(KernelError) as ctx:
            manager.start()
        self.assertEqual(ctx.exception.code, "start_failed")
        self.assertIn("code 3", str(ctx.exception))
        self.assertTrue(SingleInstanceLock(self.data_dir, name="kernel.lock").acquire())

    def test_start_health_check_timeout(self) -> None:
        self.write_config()

        def broken_client(_endpoint):
            raise RuntimeError("not ready")

        manager = self.make_manager(client_factory=broken_client, start_timeout=0.05)
        with self.assertRaises(KernelError) as ctx:
            manager.start()
        self.assertEqual(ctx.exception.code, "start_timeout")
        self.assertTrue(SingleInstanceLock(self.data_dir, name="kernel.lock").acquire())

    def test_start_rejects_when_lock_held(self) -> None:
        self.write_config()
        holder = SingleInstanceLock(self.data_dir, name="kernel.lock")
        self.assertTrue(holder.acquire())
        manager = self.make_manager()
        with self.assertRaises(KernelError) as ctx:
            manager.start()
        self.assertEqual(ctx.exception.code, "already_running")
        self.assertIn("pid", str(ctx.exception))
        holder.release()

    def test_kernel_log_rotated_on_start(self) -> None:
        self.write_config()
        log_path = self.kernel_dir / KERNEL_LOG_NAME
        log_path.write_bytes(b"x" * 1_100_000)
        (self.kernel_dir / (KERNEL_LOG_NAME + ".1")).write_bytes(b"old-1")
        manager = self.make_manager()
        manager.start()
        self.assertTrue((self.kernel_dir / (KERNEL_LOG_NAME + ".1")).stat().st_size > 1_000_000)
        self.assertTrue((self.kernel_dir / (KERNEL_LOG_NAME + ".2")).read_bytes() == b"old-1")
        self.assertTrue(log_path.is_file())
        manager.stop()


class EnsureAliveTests(KernelTestBase):
    def _start_then_kill(self, manager: KernelManager, proc: FakeProc) -> None:
        manager.start()
        # 模拟内核崩溃
        proc.behavior = "exit"
        proc.returncode = 1

    def test_no_auto_restart_after_manual_stop(self) -> None:
        self.write_config()
        manager = self.make_manager()
        manager.start()
        manager.stop()
        self.assertFalse(manager.ensure_alive())  # 手动停止后不自动重启
        self.assertEqual(self.popen_calls_count(), 1)

    def popen_calls_count(self) -> int:
        return len(self.popen_calls)

    def test_restart_with_backoff_and_alerts(self) -> None:
        self.write_config()
        # 初始 start 成功（第 1 次 spawn），第 2~4 次 spawn 失败（OSError），第 5 次恢复
        attempts = {"count": 0}

        def flaky_popen(cmd, **kwargs):
            attempts["count"] += 1
            if attempts["count"] in (2, 3, 4):
                raise OSError("boom")
            self.popen_calls.append({"cmd": cmd, **kwargs})
            self.proc = FakeProc()
            return self.proc

        manager = self.make_manager(popen=flaky_popen)
        manager.start()
        base_proc = manager._process
        base_proc.behavior = "exit"  # type: ignore[union-attr]
        base_proc.returncode = 1  # type: ignore[union-attr]

        # 第 1 次失败（退避 2 秒）
        self.assertFalse(manager.ensure_alive())
        self.assertEqual(manager.status()["consecutive_failures"], 1)
        # 退避期内不重试
        self.assertFalse(manager.ensure_alive())
        self.clock.now += 2.1
        # 第 2 次失败（退避 4 秒）
        self.assertFalse(manager.ensure_alive())
        self.assertEqual(manager.status()["consecutive_failures"], 2)
        self.clock.now += 4.1
        # 第 3 次失败 → err 提醒
        self.assertFalse(manager.ensure_alive())
        self.assertEqual(manager.status()["consecutive_failures"], 3)
        errs = [c for c in self.alerts.calls if c["level"] == "err" and c["dedupe_key"] == "kernel_down"]
        self.assertEqual(len(errs), 1)
        self.assertIn("3", errs[0]["message"])
        # 恢复
        self.clock.now += 8.1
        self.assertTrue(manager.ensure_alive())
        self.assertEqual(manager.status()["restarts"], 1)
        self.assertEqual(manager.status()["consecutive_failures"], 0)
        recovered = [c for c in self.alerts.calls if c["dedupe_key"] == "kernel_recovered"]
        self.assertEqual(len(recovered), 1)
        self.assertEqual(recovered[0]["level"], "info")


class CliLifecycleTests(unittest.TestCase):
    """CLI 托管内核启动/退出联动 helper（_managed_kernel_startup/_shutdown）。"""

    class _Kernel:
        def __init__(self) -> None:
            self.start_calls = 0
            self.stop_calls = 0
            self._running = False

        def is_running(self) -> bool:
            return self._running

        def start(self) -> None:
            self.start_calls += 1
            self._running = True

        def stop(self, *, timeout=None) -> bool:
            self.stop_calls += 1
            self._running = False
            return True

        def managed_port(self):
            return None  # 跳过系统代理清理分支，避免测试触达 networksetup

    def test_startup_and_shutdown(self) -> None:
        from types import SimpleNamespace

        from clash_traffic_monitor import cli

        kernel = self._Kernel()
        guard = SimpleNamespace(kernel=kernel, prepare_managed_kernel=lambda: None)
        cli._managed_kernel_startup(guard)
        self.assertEqual(kernel.start_calls, 1)
        cli._managed_kernel_startup(guard)  # 已运行时不重复启动
        self.assertEqual(kernel.start_calls, 1)
        cli._managed_kernel_startup(None)  # guard 为 None 时不崩溃
        cli._managed_kernel_shutdown(guard)
        self.assertEqual(kernel.stop_calls, 1)
        cli._managed_kernel_shutdown(None)
        cli._managed_kernel_shutdown(SimpleNamespace(kernel=None))


if __name__ == "__main__":
    unittest.main()

from __future__ import annotations

import os
import signal
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path

from clash_traffic_monitor.instance import SingleInstanceLock, notify_show_request


class SingleInstanceLockTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_acquire_blocks_second_lock_until_release(self) -> None:
        first = SingleInstanceLock(self.root / "nested")
        second = SingleInstanceLock(self.root / "nested")
        try:
            self.assertTrue(first.acquire())
            self.assertTrue(first.path.is_file())
            self.assertEqual(first.holder_pid(), os.getpid())
            # 同一进程内另一把锁（独立文件描述符）同样被拒绝
            self.assertFalse(second.acquire())
            self.assertEqual(second.holder_pid(), os.getpid())
            self.assertTrue(first.acquire())  # 重复获取保持成功
            first.release()
            first.release()  # 幂等
            self.assertTrue(second.acquire())
            self.assertEqual(second.holder_pid(), os.getpid())
        finally:
            first.release()
            second.release()

    def test_holder_pid_rejects_invalid_content(self) -> None:
        lock = SingleInstanceLock(self.root)
        lock.path.write_text("", encoding="ascii")
        self.assertIsNone(lock.holder_pid())
        lock.path.write_text("abc", encoding="ascii")
        self.assertIsNone(lock.holder_pid())
        lock.path.write_text("-5", encoding="ascii")
        self.assertIsNone(lock.holder_pid())
        lock.path.write_text(" 4321 ", encoding="ascii")
        self.assertEqual(lock.holder_pid(), 4321)
        lock.path.unlink()
        self.assertIsNone(lock.holder_pid())


@unittest.skipUnless(hasattr(signal, "SIGUSR1"), "POSIX signal required")
class NotifyShowRequestTests(unittest.TestCase):
    def test_rejects_missing_or_self_pid(self) -> None:
        self.assertFalse(notify_show_request(None))
        self.assertFalse(notify_show_request(0))
        self.assertFalse(notify_show_request(-1))
        self.assertFalse(notify_show_request(os.getpid()))

    def test_delivers_sigusr1_to_other_process(self) -> None:
        script = (
            "import signal, sys, time\n"
            "got = []\n"
            "signal.signal(signal.SIGUSR1, lambda *a: got.append(1))\n"
            "print('ready', flush=True)\n"
            "deadline = time.time() + 5\n"
            "while not got and time.time() < deadline:\n"
            "    time.sleep(0.02)\n"
            "print('shown' if got else 'timeout', flush=True)\n"
            "sys.exit(0 if got else 3)\n"
        )
        proc = subprocess.Popen(
            [sys.executable, "-c", script],
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
        )
        try:
            assert proc.stdout is not None
            self.assertEqual(proc.stdout.readline().strip(), "ready")
            self.assertTrue(notify_show_request(proc.pid))
            out, _ = proc.communicate(timeout=8)
            self.assertEqual(proc.returncode, 0)
            self.assertIn("shown", out)
        finally:
            if proc.poll() is None:
                proc.kill()
                proc.wait(timeout=5)

    def test_nonexistent_pid_returns_false(self) -> None:
        self.assertFalse(notify_show_request(2_000_000_000))


if __name__ == "__main__":
    unittest.main()

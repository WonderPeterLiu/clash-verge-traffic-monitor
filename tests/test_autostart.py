"""开机自启（autostart.py LaunchAgent 管理）单元测试。"""
from __future__ import annotations

import plistlib
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from clash_traffic_monitor import autostart


def fake_runner(log: list[list[str]], fail_commands: tuple[str, ...] = ()):
    def run(cmd: list[str]) -> subprocess.CompletedProcess[str]:
        log.append(list(cmd))
        failed = any(str(part).endswith(fail_commands) for part in () ) or (
            bool(fail_commands) and cmd and cmd[-1] in fail_commands
        )
        code = 1 if failed else 0
        return subprocess.CompletedProcess(cmd, code, "", "boom" if failed else "")
    return run


class AutostartTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.home = Path(self._tmp.name)
        self.log: list[list[str]] = []

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def runner(self, fail_tail: tuple[str, ...] = ()):
        return fake_runner(self.log, fail_tail)

    def test_paths_and_defaults(self) -> None:
        self.assertEqual(
            autostart.plist_path(self.home),
            self.home / "Library" / "LaunchAgents" / autostart.PLIST_FILENAME,
        )
        args = autostart.default_program_arguments()
        self.assertTrue(args[-1] == "app")
        self.assertIn("clash_traffic_monitor", " ".join(args))

    def test_build_plist_shape(self) -> None:
        data = autostart.build_plist(["/Applications/Clash 流量监控.app/Contents/MacOS/bin", "app"])
        self.assertEqual(data["Label"], autostart.LABEL)
        self.assertTrue(data["RunAtLoad"])
        self.assertEqual(data["KeepAlive"], {"SuccessfulExit": False})
        self.assertEqual(data["ProgramArguments"][-1], "app")

    def test_status_not_installed(self) -> None:
        state = autostart.status(self.home, runner=self.runner())
        self.assertFalse(state["installed"])
        self.assertFalse(state["loaded"])
        self.assertFalse(state["valid"])
        self.assertIn("LaunchAgents", state["plist_path"])

    def test_install_writes_and_bootstraps(self) -> None:
        result = autostart.install(
            ["/Applications/Clash 流量监控.app/Contents/MacOS/bin", "app"],
            home=self.home,
            runner=self.runner(),
        )
        self.assertTrue(result["installed"])
        self.assertTrue(result["loaded"])
        path = autostart.plist_path(self.home)
        self.assertTrue(path.is_file())
        data = plistlib.loads(path.read_bytes())
        self.assertEqual(data["ProgramArguments"], ["/Applications/Clash 流量监控.app/Contents/MacOS/bin", "app"])
        cmds = [c[0] + " " + " ".join(c[1:]) for c in self.log]
        self.assertTrue(any("bootout" in c for c in cmds))
        self.assertTrue(any("bootstrap" in c for c in cmds))
        self.assertTrue(any("launchctl print" in c for c in cmds))
        state = autostart.status(self.home, runner=self.runner())
        self.assertTrue(state["installed"])
        self.assertTrue(state["loaded"])
        self.assertTrue(state["valid"])
        self.assertEqual(state["program"][-1], "app")

    def test_install_rejects_empty_program(self) -> None:
        with self.assertRaises(autostart.AutostartError) as ctx:
            autostart.install([""], home=self.home, runner=self.runner())
        self.assertEqual(ctx.exception.code, "bad_program")

    def test_install_write_failure(self) -> None:
        # LaunchAgents 是文件而非目录时写入失败
        agents = self.home / "Library" / "LaunchAgents"
        agents.parent.mkdir(parents=True, exist_ok=True)
        agents.write_text("not a dir", encoding="utf-8")
        with self.assertRaises(autostart.AutostartError) as ctx:
            autostart.install(["/bin/x", "app"], home=self.home, runner=self.runner())
        self.assertEqual(ctx.exception.code, "write_failed")

    def test_uninstall_idempotent_and_removes(self) -> None:
        result = autostart.uninstall(home=self.home, runner=self.runner())
        self.assertFalse(result["installed"])
        autostart.install(["/bin/x", "app"], home=self.home, runner=self.runner())
        result = autostart.uninstall(home=self.home, runner=self.runner())
        self.assertFalse(result["installed"])
        self.assertFalse(autostart.plist_path(self.home).exists())
        self.assertTrue(any("bootout" in " ".join(c) for c in self.log))

    def test_read_plist_invalid_content(self) -> None:
        path = autostart.plist_path(self.home)
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(b"not a plist")
        self.assertIsNone(autostart.read_plist(self.home))
        state = autostart.status(self.home, runner=self.runner())
        self.assertTrue(state["installed"])
        self.assertFalse(state["valid"])


if __name__ == "__main__":
    unittest.main()

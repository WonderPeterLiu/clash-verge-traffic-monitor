from __future__ import annotations

import contextlib
import io
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from clash_traffic_monitor import menubar
from clash_traffic_monitor.cli import build_parser, cmd_app
from clash_traffic_monitor.config import MonitorSettings
from clash_traffic_monitor.instance import SingleInstanceLock


class FormatTests(unittest.TestCase):
    def test_format_rate_compact(self) -> None:
        cases = {
            0: "0B",
            -10: "0B",
            1: "1B",
            512: "512B",
            1023: "1023B",
            1024: "1K",
            1536: "1.5K",
            10 * 1024: "10K",
            102400: "100K",
            262144: "256K",
            1024 * 1024: "1M",
            5 * 1024 * 1024: "5M",
            1024**3: "1G",
            1024**4: "1T",
        }
        for value, expected in cases.items():
            with self.subTest(value=value):
                self.assertEqual(menubar.format_rate_compact(value), expected)
        self.assertEqual(menubar.format_rate_compact(None), "0B")  # type: ignore[arg-type]
        self.assertEqual(menubar.format_rate_compact("bad"), "0B")  # type: ignore[arg-type]

    def test_format_rate_full(self) -> None:
        self.assertEqual(menubar.format_rate_full(0), "0 B/s")
        self.assertEqual(menubar.format_rate_full(-1), "0 B/s")
        self.assertEqual(menubar.format_rate_full(512), "512 B/s")
        self.assertEqual(menubar.format_rate_full(1536), "1.5 KB/s")
        self.assertEqual(menubar.format_rate_full(12.3 * 1024), "12.3 KB/s")
        self.assertEqual(menubar.format_rate_full(2 * 1024 * 1024), "2.0 MB/s")
        self.assertEqual(menubar.format_rate_full(150 * 1024 * 1024), "150 MB/s")
        self.assertEqual(menubar.format_rate_full("bad"), "0 B/s")  # type: ignore[arg-type]

    def test_format_status(self) -> None:
        title, tooltip = menubar.format_status(None)
        self.assertEqual(title, "Clash 未连接")
        self.assertIn("自动重试", tooltip)

        title, tooltip = menubar.format_status({"connected": False, "upload_bps": 9999, "download_bps": 9999})
        self.assertEqual(title, "Clash 未连接")

        title, tooltip = menubar.format_status({"connected": True, "upload_bps": 1536, "download_bps": 2_097_152})
        self.assertEqual(title, "↑1.5K ↓2M")
        self.assertEqual(tooltip, "上传 1.5 KB/s · 下载 2.0 MB/s")

        title, tooltip = menubar.format_status({"connected": True})
        self.assertEqual(title, "↑0B ↓0B")
        self.assertEqual(tooltip, "上传 0 B/s · 下载 0 B/s")

    def test_format_guard_menu(self) -> None:
        model = menubar.format_guard_menu(None)
        self.assertEqual(model["title"], "代理守护未运行")
        self.assertEqual(
            (model["check"], model["ensure"], model["fix"], model["stop"]), (False, False, False, False)
        )

        model = menubar.format_guard_menu({"enabled": False, "running": False})
        self.assertEqual(model["title"], "代理守护已关闭")
        self.assertFalse(model["check"])

        ok_state = {
            "enabled": True,
            "running": True,
            "level": "ok",
            "vpn_on": True,
            "system_proxy_on": True,
            "online": True,
            "current_node": "日本03",
            "action": None,
        }
        self.assertEqual(
            menubar.format_guard_menu(ok_state),
            {"title": "代理状态：正常（日本03）", "check": True, "ensure": False, "fix": False, "stop": True},
        )
        self.assertEqual(
            menubar.format_guard_menu({**ok_state, "current_node": ""})["title"], "代理状态：正常"
        )

        offline = {**ok_state, "level": "offline", "online": False}
        model = menubar.format_guard_menu(offline)
        self.assertEqual(model["title"], "代理状态：已开启但无法联网")
        self.assertTrue(model["check"])
        self.assertFalse(model["ensure"])
        self.assertTrue(model["fix"])
        self.assertTrue(model["stop"])

        off = {
            "enabled": True,
            "running": True,
            "level": "off",
            "vpn_on": False,
            "system_proxy_on": False,
            "online": False,
            "current_node": "",
            "action": None,
        }
        self.assertEqual(
            menubar.format_guard_menu(off),
            {"title": "代理状态：未开启", "check": True, "ensure": True, "fix": False, "stop": False},
        )
        proxy_only = {**off, "system_proxy_on": True}
        model = menubar.format_guard_menu(proxy_only)
        self.assertTrue(model["ensure"])
        self.assertTrue(model["stop"])
        self.assertFalse(model["fix"])

        busy = {**ok_state, "action": {"running": True, "kind": "ensure"}}
        model = menubar.format_guard_menu(busy)
        self.assertEqual(model["title"], "代理状态：正在开启代理…")
        self.assertFalse(any(model[key] for key in ("check", "ensure", "fix", "stop")))

        self.assertEqual(
            menubar.format_guard_menu({**off, "level": "unknown"})["title"], "代理状态：未知"
        )


class MenubarEntryTests(unittest.TestCase):
    def test_run_app_without_pyobjc_raises_menubar_error(self) -> None:
        with mock.patch.dict(sys.modules, {"AppKit": None}):
            with self.assertRaises(menubar.MenubarError):
                menubar.run_app(url="http://127.0.0.1:1/", status_provider=dict, quit_callback=lambda: None)

    def test_parser_supports_app_subcommand(self) -> None:
        parser = build_parser()
        args = parser.parse_args(["app", "--hidden", "--interval", "2"])
        self.assertEqual(args.command, "app")
        self.assertTrue(args.hidden)
        self.assertEqual(args.interval, 2.0)
        defaults = parser.parse_args(["app"])
        self.assertFalse(defaults.hidden)
        self.assertFalse(defaults.window)
        window_args = parser.parse_args(["app", "--window"])
        self.assertTrue(window_args.window)
        self.assertFalse(window_args.hidden)
        with contextlib.redirect_stderr(io.StringIO()):
            with self.assertRaises(SystemExit):
                parser.parse_args(["app", "--window", "--hidden"])

    @unittest.skipUnless(sys.platform == "darwin", "macOS only")
    def test_second_instance_exits_without_starting_gui(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            settings = MonitorSettings(data_dir=root, db_path=root / "traffic.db", clash_dir=None)
            lock = SingleInstanceLock(root)
            self.assertTrue(lock.acquire())
            try:
                out = io.StringIO()
                with contextlib.redirect_stdout(out):
                    code = cmd_app(settings, hidden=True)
            finally:
                lock.release()
        self.assertEqual(code, 0)
        self.assertIn("应用已在运行", out.getvalue())
        self.assertIn("菜单栏", out.getvalue())

    @unittest.skipUnless(sys.platform == "darwin", "macOS only")
    def test_app_blocked_when_collector_lock_held_by_other_instance(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            settings = MonitorSettings(data_dir=root, db_path=root / "traffic.db", clash_dir=None)
            collector_lock = SingleInstanceLock(root, name="collector.lock")
            self.assertTrue(collector_lock.acquire())
            try:
                out = io.StringIO()
                with contextlib.redirect_stdout(out):
                    code = cmd_app(settings, hidden=True)
                self.assertEqual(code, 1)
                self.assertIn("采集器已在运行", out.getvalue())
                self.assertFalse((root / "traffic.db").exists())
                # 启动失败时 app.lock 已释放，不会阻塞下一次启动
                app_lock = SingleInstanceLock(root)
                self.assertTrue(app_lock.acquire())
                app_lock.release()
            finally:
                collector_lock.release()

    def test_app_subcommand_rejected_on_non_macos(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            settings = MonitorSettings(data_dir=root, db_path=root / "traffic.db")
            with mock.patch.object(sys, "platform", "linux"):
                with self.assertRaises(Exception) as ctx:
                    cmd_app(settings)
                self.assertIn("仅支持 macOS", str(ctx.exception))


if __name__ == "__main__":
    unittest.main()

from __future__ import annotations

import contextlib
import io
import json
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from clash_traffic_monitor import cli
from clash_traffic_monitor.cli import build_parser, cmd_proxy
from clash_traffic_monitor.config import MonitorSettings
from clash_traffic_monitor.guard import GuardActionResult, GuardError, default_proxy_status
from clash_traffic_monitor.storage import Storage


def ok_status(**overrides) -> dict:
    data = default_proxy_status(True, 7897)
    data.update(
        {
            "running": False,
            "level": "ok",
            "summary": "代理正常",
            "checked_at": 1_700_000_000_000,
            "gui_running": True,
            "core_running": True,
            "port_listening": True,
            "system_proxy_on": True,
            "system_proxy_services": ["Ethernet"],
            "api_listening": True,
            "online": True,
            "http_code": 204,
            "latency_ms": 120,
            "vpn_on": True,
            "ok": True,
            "selector_group": "宝妈云",
            "current_node": "日本03",
            "node_count": 12,
            "hint": "系统代理已生效，经代理联网正常（120 ms）。",
            "last_action": {"at_ms": 1_700_000_000_000, "message": "代理已开启：测试"},
        }
    )
    data.update(overrides)
    return data


class FakeGuard:
    def __init__(self) -> None:
        self.interval = 30.0
        self.latency_threshold_ms = 3000
        self.sample_result: dict = ok_status()
        self.sample_calls: list[tuple] = []
        self.status_result: dict = ok_status()
        self.execute_result = GuardActionResult(True, "enabled", "代理已开启：测试")
        self.execute_calls: list[tuple] = []
        self.describe_result = (
            "宝妈云",
            "日本03",
            [
                {"name": "日本03", "region": "日本", "candidate": True, "current": True},
                {"name": "DIRECT", "region": None, "candidate": False, "current": False},
            ],
        )
        self.describe_calls: list[str] = []
        self.delay_result = 88
        self.delay_calls: list[str] = []
        self.switch_result = "已将策略组「宝妈云」切换到「日本02」。"
        self.switch_calls: list[tuple] = []
        self.raise_on: dict[str, Exception] = {}

    def sample(self, probe_online=None, persist=True):
        self.sample_calls.append((probe_online, persist))
        if "sample" in self.raise_on:
            raise self.raise_on["sample"]
        return dict(self.sample_result)

    def status(self, include_events=True):
        return dict(self.status_result)

    def execute(self, kind, *, confirm=True, source="cli"):
        self.execute_calls.append((kind, confirm))
        return self.execute_result

    def describe_group(self, group_name=""):
        self.describe_calls.append(group_name)
        if "describe_group" in self.raise_on:
            raise self.raise_on["describe_group"]
        return self.describe_result

    def delay_node(self, name):
        self.delay_calls.append(name)
        if "delay_node" in self.raise_on:
            raise self.raise_on["delay_node"]
        return self.delay_result

    def switch_node(self, name, group_name=""):
        self.switch_calls.append((name, group_name))
        if "switch_node" in self.raise_on:
            raise self.raise_on["switch_node"]
        return self.switch_result


class ProxyCommandTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.tmp = Path(self._tmp.name)
        self.settings = MonitorSettings(data_dir=self.tmp, db_path=self.tmp / "traffic.db")

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def run_cmd(self, argv: list[str], fake: FakeGuard | None = None, *, ctor_error: Exception | None = None):
        args = build_parser().parse_args(argv)
        fake = fake or FakeGuard()
        out, err = io.StringIO(), io.StringIO()
        if ctor_error is not None:
            patch = mock.patch.object(cli, "ProxyGuard", side_effect=ctor_error)
        else:
            patch = mock.patch.object(cli, "ProxyGuard", return_value=fake)
        with patch, contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = cmd_proxy(self.settings, args)
        return code, out.getvalue(), err.getvalue(), fake

    def test_status_text_ok_and_offline(self) -> None:
        code, out, err, fake = self.run_cmd(["proxy", "status"])
        self.assertEqual(code, 0)
        self.assertEqual(err, "")
        self.assertEqual(fake.sample_calls, [(None, False)])  # 只读：不写数据库
        self.assertIn("代理状态：代理正常（ok）", out)
        self.assertIn("检测时间", out)
        self.assertIn("GUI 运行中；内核 运行中", out)
        self.assertIn("系统代理      : Ethernet → Clash 端口", out)
        self.assertIn("混合端口      : 7897（正在监听）", out)
        self.assertIn("经代理联网    : 成功（HTTP 204，120 ms）", out)
        self.assertIn("策略组/节点   : 宝妈云 / 日本03（候选节点 12 个）", out)
        self.assertIn("提示          : 系统代理已生效，经代理联网正常（120 ms）。", out)
        self.assertIn("最近操作      : ", out)
        self.assertIn("代理已开启：测试", out)

        fake.sample_result = ok_status(
            level="offline",
            summary="已开启但无法联网",
            online=False,
            http_code=502,
            latency_ms=-1,
            hint="系统代理已开启，但经代理访问测试地址失败（HTTP 502）。可尝试一键修复节点。",
            suppressed=True,
        )
        fake.status_result = fake.sample_result
        code, out, _, _ = self.run_cmd(["proxy", "status", "--no-online"], fake)
        self.assertEqual(code, 1)
        self.assertEqual(fake.sample_calls[-1], (False, False))
        self.assertIn("代理状态：已开启但无法联网（offline）", out)
        self.assertIn("经代理联网    : 失败（HTTP 502，-1 ms）", out)
        self.assertIn("手动关闭标记", out)

    def test_status_off_and_json(self) -> None:
        fake = FakeGuard()
        off = ok_status(
            level="off",
            summary="代理未开启",
            vpn_on=False,
            ok=False,
            online=False,
            port_listening=False,
            system_proxy_on=False,
            system_proxy_services=[],
            http_code=None,
            latency_ms=-1,
            hint="Clash Verge 未运行，系统代理也未指向 Clash 端口。",
        )
        fake.status_result = off
        code, out, _, _ = self.run_cmd(["proxy", "status", "--json"], fake)
        self.assertEqual(code, 1)
        payload = json.loads(out)
        self.assertEqual(payload["level"], "off")
        self.assertEqual(payload["summary"], "代理未开启")
        self.assertNotIn("经代理联网", out)
        self.assertNotIn("策略组/节点", out)

    def test_status_prints_error_line(self) -> None:
        fake = FakeGuard()
        fake.status_result = ok_status(level="off", summary="代理未开启", error="控制接口不可用")
        code, out, _, _ = self.run_cmd(["proxy", "status"], fake)
        self.assertEqual(code, 1)
        self.assertIn("说明          : 控制接口不可用", out)

    def test_ensure_and_fix(self) -> None:
        code, out, _, fake = self.run_cmd(["proxy", "ensure"])
        self.assertEqual(code, 0)
        self.assertEqual(fake.execute_calls, [("ensure", True)])
        self.assertIn("代理已开启：测试", out)

        fake = FakeGuard()
        fake.execute_result = GuardActionResult(False, "ensure_timeout", "已启动 Clash Verge，但 45 秒内代理仍未生效；请检查。")
        code, out, _, fake = self.run_cmd(["proxy", "fix"], fake)
        self.assertEqual(code, 1)
        self.assertEqual(fake.execute_calls, [("fix", True)])
        self.assertIn("45 秒内代理仍未生效", out)

    def test_stop_requires_yes(self) -> None:
        code, out, err, fake = self.run_cmd(["proxy", "stop"])
        self.assertEqual(code, 2)
        self.assertEqual(err, "")
        self.assertEqual(fake.execute_calls, [])
        self.assertIn("--yes", out)
        self.assertIn("管理员授权", out)

        code, out, _, fake = self.run_cmd(["proxy", "stop", "--yes"])
        self.assertEqual(code, 0)
        self.assertEqual(fake.execute_calls, [("stop", True)])
        self.assertIn("代理已开启：测试", out)

        fake = FakeGuard()
        fake.execute_result = GuardActionResult(False, "proxy_disable_failed", "已取消管理员授权，系统代理未更改（Clash Verge 保持运行）。")
        code, out, _, _ = self.run_cmd(["proxy", "stop", "--yes"], fake)
        self.assertEqual(code, 1)
        self.assertIn("已取消管理员授权", out)

    def test_nodes_text_and_json(self) -> None:
        code, out, _, fake = self.run_cmd(["proxy", "nodes"])
        self.assertEqual(code, 0)
        self.assertEqual(fake.describe_calls, [""])
        self.assertIn("策略组：宝妈云（当前节点：日本03）", out)
        self.assertIn("* 日本03  [日本 · 候选]", out)
        self.assertIn("  DIRECT  [未知地区 · 非候选]", out)

        code, out, _, fake = self.run_cmd(["proxy", "nodes", "--group", "GLOBAL", "--json"])
        self.assertEqual(code, 0)
        self.assertEqual(fake.describe_calls, ["GLOBAL"])
        payload = json.loads(out)
        self.assertEqual(payload["group"], "宝妈云")
        self.assertEqual(payload["current"], "日本03")
        self.assertEqual(len(payload["nodes"]), 2)
        self.assertEqual(payload["nodes"][0]["region"], "日本")

    def test_delay(self) -> None:
        code, out, _, fake = self.run_cmd(["proxy", "delay", "日本03"])
        self.assertEqual(code, 0)
        self.assertEqual(fake.delay_calls, ["日本03"])
        self.assertIn("节点「日本03」延迟 88 ms", out)

        fake = FakeGuard()
        fake.delay_result = -1
        code, out, _, _ = self.run_cmd(["proxy", "delay", "日本01"], fake)
        self.assertEqual(code, 1)
        self.assertIn("测速失败或超时", out)

    def test_switch(self) -> None:
        code, out, _, fake = self.run_cmd(["proxy", "switch", "日本02"])
        self.assertEqual(code, 0)
        self.assertEqual(fake.switch_calls, [("日本02", "")])
        self.assertIn("已将策略组「宝妈云」切换到「日本02」。", out)

        code, out, _, fake = self.run_cmd(["proxy", "switch", "DIRECT", "--group", "GLOBAL"])
        self.assertEqual(code, 0)
        self.assertEqual(fake.switch_calls, [("DIRECT", "GLOBAL")])

    def test_guard_errors(self) -> None:
        fake = FakeGuard()
        fake.raise_on["describe_group"] = GuardError("未找到策略组：X", code="group_not_found")
        code, out, err, _ = self.run_cmd(["proxy", "nodes", "--group", "X"], fake)
        self.assertEqual(code, 1)
        self.assertEqual(out, "")
        self.assertIn("错误：未找到策略组：X", err)

        code, out, err, _ = self.run_cmd(
            ["proxy", "ensure"], ctor_error=GuardError("代理守护仅支持 macOS", code="unsupported_platform")
        )
        self.assertEqual(code, 1)
        self.assertIn("代理守护仅支持 macOS", err)

    def test_no_action_prints_usage(self) -> None:
        args = build_parser().parse_args(["proxy"])
        self.assertIsNone(args.proxy_command)
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            code = cmd_proxy(self.settings, args)
        self.assertEqual(code, 2)
        self.assertIn("用法：", out.getvalue())

    def test_watch_invalid_interval(self) -> None:
        code, out, err, fake = self.run_cmd(["proxy", "watch", "--interval", "1"])
        self.assertEqual(code, 2)
        self.assertIn("--interval 必须在 5 到 600 秒之间", err)
        self.assertEqual(fake.sample_calls, [])

    def test_watch_prints_until_interrupted(self) -> None:
        fake = FakeGuard()
        args = build_parser().parse_args(["proxy", "watch", "--interval", "5"])
        out = io.StringIO()
        with (
            mock.patch.object(cli, "ProxyGuard", return_value=fake),
            mock.patch.object(cli.time, "sleep", side_effect=KeyboardInterrupt),
            contextlib.redirect_stdout(out),
        ):
            code = cmd_proxy(self.settings, args)
        self.assertEqual(code, 0)
        text = out.getvalue()
        self.assertIn("每 5 秒一次", text)
        self.assertIn("代理正常（ok） · 宝妈云/日本03", text)
        self.assertIn("已停止监测。", text)
        self.assertEqual(len(fake.sample_calls), 1)
        self.assertEqual(fake.sample_calls[0], (None, True))


class ProxyParserTests(unittest.TestCase):
    def test_parser_defaults(self) -> None:
        parser = build_parser()
        args = parser.parse_args(["proxy", "status"])
        self.assertEqual((args.command, args.proxy_command), ("proxy", "status"))
        self.assertFalse(args.json)
        self.assertFalse(args.no_online)
        self.assertIsNone(args.config)
        self.assertIsNone(args.db)

        args = parser.parse_args(["proxy", "status", "--json", "--no-online", "--db", "/tmp/x.db"])
        self.assertTrue(args.json)
        self.assertTrue(args.no_online)
        self.assertEqual(args.db, "/tmp/x.db")

        self.assertFalse(parser.parse_args(["proxy", "stop"]).yes)
        self.assertTrue(parser.parse_args(["proxy", "stop", "--yes"]).yes)

        args = parser.parse_args(["proxy", "nodes", "--group", "宝妈云", "--json"])
        self.assertEqual(args.group, "宝妈云")
        self.assertTrue(args.json)

        args = parser.parse_args(["proxy", "switch", "日本02", "--group", "宝妈云"])
        self.assertEqual((args.node, args.group), ("日本02", "宝妈云"))
        self.assertEqual(parser.parse_args(["proxy", "delay", "日本03"]).node, "日本03")
        self.assertEqual(parser.parse_args(["proxy", "watch", "--interval", "12"]).interval, 12.0)

    def test_parser_requires_node_argument(self) -> None:
        parser = build_parser()
        for argv in (["proxy", "delay"], ["proxy", "switch"], ["proxy", "switch", "--group", "G"]):
            with self.subTest(argv=argv), contextlib.redirect_stderr(io.StringIO()):
                with self.assertRaises(SystemExit):
                    parser.parse_args(argv)


class DoctorGuardSectionTests(unittest.TestCase):
    def test_create_guard_returns_none_when_unavailable(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            settings = MonitorSettings(data_dir=root, db_path=root / "t.db")
            storage = Storage(settings.db_path)
            try:
                with mock.patch.object(cli, "ProxyGuard", side_effect=GuardError("仅支持 macOS", code="unsupported_platform")):
                    self.assertIsNone(cli._create_guard(settings, storage))
            finally:
                storage.close()

    @unittest.skipUnless(sys.platform == "darwin", "macOS only")
    def test_print_proxy_guard_section(self) -> None:
        class Controller:
            app_path = "/Applications/Clash Verge.app"

        class Fake:
            controller = Controller()

            def sample(self, persist=True):  # noqa: ARG002
                return ok_status()

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            settings = MonitorSettings(data_dir=root, db_path=root / "t.db")
            out = io.StringIO()
            with mock.patch.object(cli, "ProxyGuard", return_value=Fake()), contextlib.redirect_stdout(out):
                cli._print_proxy_guard_section(settings)
        text = out.getvalue()
        self.assertIn("[6] 代理守护（手动监测与操作）", text)
        self.assertIn("守护设置        : 启用；检测间隔 30.0 秒；节点延迟阈值 3000 ms", text)
        self.assertIn("在线探测        : 开启（https://www.gstatic.com/generate_204）", text)
        self.assertIn("Clash 应用      : /Applications/Clash Verge.app", text)
        self.assertIn("Clash 进程      : GUI 运行中；内核 运行中", text)
        self.assertIn("混合端口        : 7897（正在监听）", text)
        self.assertIn("系统代理指向    : Ethernet → 7897", text)
        self.assertIn("经代理联网      : 成功（HTTP 204，120 ms）", text)
        self.assertIn("当前策略组/节点 : 宝妈云 / 日本03（候选节点 12 个）", text)
        self.assertIn("当前状态        : 代理正常（ok）", text)


if __name__ == "__main__":
    unittest.main()

from __future__ import annotations

import re
import shlex
import socket
import subprocess
import sys
import tempfile
import threading
import unittest
from pathlib import Path
from unittest import mock

from clash_traffic_monitor.system_control import MacSystemController


def completed(args: list[str], code: int = 0, out: str = "", err: str = "") -> subprocess.CompletedProcess[str]:
    return subprocess.CompletedProcess(args, code, out, err)


class FakeMacState:
    """模拟 macOS 命令层（pgrep / pkill / open / networksetup / osascript）。"""

    def __init__(self) -> None:
        self.procs: set[str] = set()
        self.services: list[str] = ["Wi-Fi", "Ethernet", "Thunderbolt Bridge"]
        self.proxies: dict[tuple[str, str], dict[str, object]] = {}
        self.need_admin = False
        self.auth_cancel = False
        self.auth_fail = False
        self.set_calls: list[tuple[str, str, str]] = []
        self.osascript_calls: list[str] = []
        self.opened: list[str] = []
        self.commands: list[list[str]] = []

    def set_proxy(
        self, service: str, kind: str, *, enabled: bool, server: str = "127.0.0.1", port: int = 7897
    ) -> None:
        self.proxies[(service, kind)] = {"enabled": enabled, "server": server, "port": port if enabled else 0}

    def _apply_off(self, kind: str, service: str) -> bool:
        for svc in self.services:
            if svc == service and (svc, kind) in self.proxies:
                self.proxies[(svc, kind)]["enabled"] = False
                return True
        return False

    def _handle_networksetup(self, args: list[str]) -> subprocess.CompletedProcess[str]:
        if args[1] == "-listallnetworkservices":
            lines = ["An asterisk (*) denotes that a network service is disabled.", "*Bluetooth PAN"]
            lines.extend(self.services)
            return completed(args, 0, "\n".join(lines) + "\n")
        if args[1] in ("-getwebproxy", "-getsocksfirewallproxy"):
            kind = "web" if args[1] == "-getwebproxy" else "socksfirewall"
            info = self.proxies.get((args[2], kind), {"enabled": False, "server": "", "port": 0})
            enabled = "Yes" if info["enabled"] else "No"
            server = str(info["server"]) if info["enabled"] else ""
            port = str(info["port"]) if info["enabled"] else "0"
            out = f"Enabled: {enabled}\nServer: {server}\nPort: {port}\nAuthenticated Proxy Enabled: 0\n"
            return completed(args, 0, out)
        if args[1] in ("-setwebproxystate", "-setsocksfirewallproxystate"):
            kind = "web" if args[1] == "-setwebproxystate" else "socksfirewall"
            service, state = args[2], args[3]
            self.set_calls.append((args[1], service, state))
            if self.need_admin:
                return completed(args, 1, err="** Error: Command requires admin privilege.")
            if service not in self.services:
                return completed(args, 4, err=f"** Error: The parameters provided were not valid. {service}")
            key = (service, kind)
            if key not in self.proxies:
                self.proxies[key] = {"enabled": False, "server": "", "port": 0}
            self.proxies[key]["enabled"] = state == "on"
            return completed(args, 0)
        raise AssertionError(f"unexpected networksetup args: {args}")

    def _handle_osascript(self, args: list[str]) -> subprocess.CompletedProcess[str]:
        script = args[2]
        self.osascript_calls.append(script)
        if self.auth_cancel:
            return completed(args, 1, err="execution error: User canceled. (-128)")
        if self.auth_fail:
            return completed(args, 1, err="execution error: something went wrong (-1700)")
        pattern = re.compile(r"-(setwebproxystate|setsocksfirewallproxystate)\s+('(?:[^']|'\\'')*'|\S+)\s+off")
        applied = 0
        for match in pattern.finditer(script):
            kind = "web" if match.group(1) == "setwebproxystate" else "socksfirewall"
            service = shlex.split(match.group(2))[0]
            if self._apply_off(kind, service):
                applied += 1
        if applied == 0:
            return completed(args, 1, err="no target applied")
        return completed(args, 0)

    def runner(self, command: list[str], timeout: float) -> subprocess.CompletedProcess[str]:
        del timeout
        args = list(command)
        self.commands.append(args)
        name = args[0]
        if name == "pgrep":
            return completed(args, 0 if args[2] in self.procs else 1)
        if name == "pkill":
            if args[2] in self.procs:
                self.procs.discard(args[2])
                return completed(args, 0)
            return completed(args, 1)
        if name == "open":
            self.opened.append(args[2])
            return completed(args, 0)
        if name == "networksetup":
            return self._handle_networksetup(args)
        if name == "osascript":
            return self._handle_osascript(args)
        raise AssertionError(f"unexpected command: {args}")


class SystemControlTestBase(unittest.TestCase):
    def setUp(self) -> None:
        self.fake = FakeMacState()
        self._tmp = tempfile.TemporaryDirectory()
        self.tmp = Path(self._tmp.name)
        self.app = self.tmp / "Clash Verge.app"
        self.app.mkdir()
        self.ctl = MacSystemController(
            runner=self.fake.runner,
            networksetup="networksetup",
            candidate_apps=(str(self.app),),
            search_bases=(),
        )

    def tearDown(self) -> None:
        self._tmp.cleanup()


class ProxyParsingTests(SystemControlTestBase):
    def test_list_network_services_skips_header_and_disabled(self) -> None:
        self.assertEqual(self.ctl.list_network_services(), ["Wi-Fi", "Ethernet", "Thunderbolt Bridge"])

    def test_proxy_info_parsing(self) -> None:
        self.fake.set_proxy("Wi-Fi", "web", enabled=True, server="127.0.0.1", port=7897)
        self.fake.set_proxy("Ethernet", "socksfirewall", enabled=False, server="10.0.0.1", port=1080)
        self.assertEqual(self.ctl.proxy_info("Wi-Fi", "web"), (True, "127.0.0.1", 7897))
        self.assertEqual(self.ctl.proxy_info("Ethernet", "socksfirewall"), (False, "", 0))
        self.assertEqual(self.ctl.proxy_info("No Such Service", "web"), (False, "", 0))

    def test_system_proxy_services_matches_loopback_and_port(self) -> None:
        self.fake.set_proxy("Wi-Fi", "web", enabled=True, server="127.0.0.1", port=7897)
        self.fake.set_proxy("Wi-Fi", "socksfirewall", enabled=True, server="localhost", port=7897)
        self.fake.set_proxy("Ethernet", "socksfirewall", enabled=True, server="localhost", port=7897)
        self.fake.set_proxy("Ethernet", "web", enabled=True, server="10.0.0.5", port=7897)
        self.fake.set_proxy("Thunderbolt Bridge", "web", enabled=True, server="127.0.0.1", port=1080)
        self.assertEqual(self.ctl.system_proxy_services(7897), ["Wi-Fi", "Ethernet"])
        self.assertEqual(self.ctl.system_proxy_services(1080), ["Thunderbolt Bridge"])
        self.assertEqual(self.ctl.system_proxy_services(9999), [])
        self.assertEqual(self.ctl.system_proxy_services(0), [])


class DisableSystemProxyTests(SystemControlTestBase):
    def test_noop_when_nothing_points_to_port(self) -> None:
        self.fake.set_proxy("Wi-Fi", "web", enabled=True, server="127.0.0.1", port=1080)
        ok, message = self.ctl.disable_system_proxy(7897)
        self.assertTrue(ok)
        self.assertEqual(message, "系统代理未指向 Clash 端口（无需改动）")
        self.assertEqual(self.fake.set_calls, [])
        self.assertEqual(self.fake.osascript_calls, [])
        self.assertTrue(self.fake.proxies[("Wi-Fi", "web")]["enabled"])

    def test_disables_without_admin_and_keeps_server_port(self) -> None:
        self.fake.set_proxy("Wi-Fi", "web", enabled=True, server="127.0.0.1", port=7897)
        self.fake.set_proxy("Wi-Fi", "socksfirewall", enabled=True, server="127.0.0.1", port=7897)
        self.fake.set_proxy("Ethernet", "socksfirewall", enabled=True, server="localhost", port=7897)
        ok, message = self.ctl.disable_system_proxy(7897)
        self.assertTrue(ok, message)
        self.assertIn("已关闭系统代理", message)
        self.assertIn("Wi-Fi/web", message)
        self.assertIn("Wi-Fi/socksfirewall", message)
        self.assertIn("Ethernet/socksfirewall", message)
        for service, kind in (("Wi-Fi", "web"), ("Wi-Fi", "socksfirewall"), ("Ethernet", "socksfirewall")):
            info = self.fake.proxies[(service, kind)]
            self.assertFalse(info["enabled"])
            self.assertEqual(info["server"], "127.0.0.1" if service == "Wi-Fi" else "localhost")
            self.assertEqual(info["port"], 7897)
        self.assertEqual(self.fake.osascript_calls, [])
        self.assertEqual(self.ctl.system_proxy_services(7897), [])
        # 幂等：再次关闭直接成功
        ok, message = self.ctl.disable_system_proxy(7897)
        self.assertTrue(ok)
        self.assertEqual(message, "系统代理未指向 Clash 端口（无需改动）")

    def test_uses_admin_authorization_when_direct_commands_fail(self) -> None:
        self.fake.need_admin = True
        self.fake.set_proxy("Wi-Fi", "web", enabled=True, server="127.0.0.1", port=7897)
        ok, message = self.ctl.disable_system_proxy(7897)
        self.assertTrue(ok, message)
        self.assertIn("已关闭系统代理", message)
        self.assertEqual(len(self.fake.osascript_calls), 1)
        script = self.fake.osascript_calls[0]
        self.assertIn("with administrator privileges", script)
        self.assertIn("-setwebproxystate Wi-Fi off", script)
        self.assertFalse(self.fake.proxies[("Wi-Fi", "web")]["enabled"])
        self.assertEqual(self.fake.proxies[("Wi-Fi", "web")]["port"], 7897)

    def test_admin_authorization_cancelled(self) -> None:
        self.fake.need_admin = True
        self.fake.auth_cancel = True
        self.fake.set_proxy("Wi-Fi", "web", enabled=True, server="127.0.0.1", port=7897)
        ok, message = self.ctl.disable_system_proxy(7897)
        self.assertFalse(ok)
        self.assertEqual(message, "已取消管理员授权，系统代理未更改（Clash Verge 保持运行）。")
        self.assertTrue(self.fake.proxies[("Wi-Fi", "web")]["enabled"])

    def test_admin_authorization_other_failure(self) -> None:
        self.fake.need_admin = True
        self.fake.auth_fail = True
        self.fake.set_proxy("Wi-Fi", "web", enabled=True, server="127.0.0.1", port=7897)
        ok, message = self.ctl.disable_system_proxy(7897)
        self.assertFalse(ok)
        self.assertIn("关闭系统代理失败：", message)
        self.assertIn("something went wrong", message)

    def test_authorize_false_skips_osascript(self) -> None:
        self.fake.need_admin = True
        self.fake.set_proxy("Wi-Fi", "web", enabled=True, server="127.0.0.1", port=7897)
        ok, message = self.ctl.disable_system_proxy(7897, authorize=False)
        self.assertFalse(ok)
        self.assertIn("关闭系统代理失败（需要管理员权限）", message)
        self.assertIn("Wi-Fi/web", message)
        self.assertEqual(self.fake.osascript_calls, [])
        self.assertTrue(self.fake.proxies[("Wi-Fi", "web")]["enabled"])


class ProcessAndAppTests(SystemControlTestBase):
    def test_process_detection(self) -> None:
        self.assertFalse(self.ctl.gui_running())
        self.assertFalse(self.ctl.core_running())
        self.fake.procs.update({"clash-verge", "verge-mihomo"})
        self.assertTrue(self.ctl.gui_running())
        self.assertTrue(self.ctl.core_running())

    def test_find_clash_app_and_start(self) -> None:
        self.assertEqual(self.ctl.app_path, str(self.app))
        self.assertTrue(self.ctl.start_app())
        self.assertEqual(self.fake.opened, [str(self.app)])

    def test_start_app_missing(self) -> None:
        ctl = MacSystemController(
            runner=self.fake.runner,
            networksetup="networksetup",
            candidate_apps=(str(self.tmp / "missing.app"),),
            search_bases=(),
        )
        self.assertEqual(ctl.app_path, "")
        self.assertFalse(ctl.start_app())

    def test_quit_gui_kills_when_not_running_or_after_grace(self) -> None:
        self.fake.procs.add("clash-verge")
        with mock.patch.object(self.ctl, "_terminate_with_nsapp", return_value=False):
            self.ctl.quit_gui(timeout=0.3)
        self.assertFalse(self.ctl.gui_running())
        self.assertIn(["pkill", "-x", "clash-verge"], self.fake.commands)
        # 未运行时不做任何事（仅查询 pgrep，不发送 pkill / open）
        before = len(self.fake.commands)
        self.ctl.quit_gui(timeout=0.3)
        new_commands = self.fake.commands[before:]
        self.assertTrue(all(cmd[0] == "pgrep" for cmd in new_commands), new_commands)

    def test_nsapp_terminate_attempted_first(self) -> None:
        self.fake.procs.add("clash-verge")

        def fake_terminate() -> bool:
            self.fake.procs.discard("clash-verge")
            return True

        calls: list[str] = []

        def fake_terminate_recorder() -> bool:
            calls.append("nsapp")
            return fake_terminate()

        with mock.patch.object(self.ctl, "_terminate_with_nsapp", side_effect=fake_terminate_recorder):
            self.ctl.quit_gui(timeout=1.0)
        self.assertEqual(calls, ["nsapp"])
        self.assertFalse(self.ctl.gui_running())
        self.assertNotIn(["pkill", "-x", "clash-verge"], self.fake.commands)


class PortAndProbeTests(SystemControlTestBase):
    def test_port_listening(self) -> None:
        server = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        server.bind(("127.0.0.1", 0))
        server.listen(1)
        port = server.getsockname()[1]
        try:
            self.assertTrue(self.ctl.port_listening(port))
        finally:
            server.close()
        self.assertFalse(self.ctl.port_listening(port))
        self.assertFalse(self.ctl.port_listening(0))

    def test_probe_online_failure_returns_none(self) -> None:
        probe = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        probe.bind(("127.0.0.1", 0))
        closed_port = probe.getsockname()[1]
        probe.close()
        self.assertEqual(self.ctl.probe_online("127.0.0.1", closed_port, "http://127.0.0.1:1/", 300), (None, -1))

    def test_probe_online_success(self) -> None:
        from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

        class Handler(BaseHTTPRequestHandler):
            def do_GET(self):  # noqa: N802
                self.send_response(204)
                self.end_headers()

            def log_message(self, fmt, *args):  # noqa: A002
                return

        server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        port = server.server_address[1]
        thread = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True)
        thread.start()
        try:
            code, latency = self.ctl.probe_online("127.0.0.1", port, f"http://127.0.0.1:{port}/generate_204", 2000)
        finally:
            server.shutdown()
            server.server_close()
            thread.join(timeout=3)
        self.assertEqual(code, 204)
        self.assertGreaterEqual(latency, 0)

    @unittest.skipUnless(sys.platform == "darwin", "macOS only")
    def test_is_supported(self) -> None:
        self.assertTrue(MacSystemController.is_supported())


if __name__ == "__main__":
    unittest.main()

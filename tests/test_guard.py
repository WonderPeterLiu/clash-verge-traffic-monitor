from __future__ import annotations

import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest import mock

from clash_traffic_monitor.clash_api import ClashAPIError, ClashEndpoint
from clash_traffic_monitor.config import MonitorSettings
from clash_traffic_monitor.config_gen import read_kernel_info
from clash_traffic_monitor.guard import (
    GuardError,
    ProxyGuard,
    default_proxy_status,
    is_candidate_node,
    node_region,
)
from clash_traffic_monitor.kernel import KernelError
from clash_traffic_monitor.storage import Storage
from clash_traffic_monitor.system_control import MacSystemController

DEFAULT_NODES = ["自动选择", "故障转移", "DIRECT", "日本03", "日本01", "日本02", "香港01", "美国01"]


class FakeClient:
    """模拟 Clash 控制接口中的 /configs、/proxies 与节点延迟。"""

    def __init__(
        self,
        *,
        api_down: bool = False,
        mixed_port: int = 7897,
        group: str = "宝妈云",
        current: str = "日本03",
        nodes: list[str] | None = None,
        delays: dict[str, int] | None = None,
        tun_enable: bool = False,
    ) -> None:
        self.api_down = api_down
        self.mixed_port = mixed_port
        self.tun_enable = tun_enable
        self.group = group
        self.nodes = list(DEFAULT_NODES if nodes is None else nodes)
        self.group_now = {"GLOBAL": "宝妈云", group: current}
        self.delays = dict(delays or {})
        self.selected: list[tuple[str, str]] = []
        self.delay_calls: list[str] = []
        self.select_raises = False
        self.select_ignores = False

    @property
    def current(self) -> str:
        return self.group_now[self.group]

    @current.setter
    def current(self, value: str) -> None:
        self.group_now[self.group] = value

    def _check(self) -> None:
        if self.api_down:
            raise ClashAPIError("无法连接 Clash 控制接口（测试模拟）")

    def get_configs(self) -> dict:
        self._check()
        return {
            "mixed-port": self.mixed_port,
            "find-process-mode": "always",
            "tun": {"enable": self.tun_enable},
        }

    def _proxies(self) -> dict:
        entries: dict[str, dict] = {
            "GLOBAL": {"type": "Selector", "all": ["DIRECT", self.group], "now": self.group_now["GLOBAL"]},
            self.group: {"type": "Selector", "all": list(self.nodes), "now": self.group_now[self.group]},
            "自动选择": {"type": "URLTest", "all": list(self.nodes), "now": self.current},
        }
        for name in self.nodes:
            entries.setdefault(name, {"type": "Shadowsocks", "name": name})
        return entries

    def get_proxies(self) -> dict:
        self._check()
        return self._proxies()

    def get_proxy(self, name: str) -> dict:
        self._check()
        return self._proxies().get(name, {})

    def get_delay(self, name: str, url: str, timeout_ms: int = 5000) -> int:  # noqa: ARG002
        self._check()
        self.delay_calls.append(name)
        value = self.delays.get(name)
        if value is None:
            raise ClashAPIError(f"节点 {name} 测速超时")
        return int(value)

    def select_proxy(self, group: str, name: str) -> None:
        self._check()
        self.selected.append((group, name))
        if self.select_raises:
            raise ClashAPIError("切换节点失败（测试模拟）")
        if not self.select_ignores:
            self.group_now[group] = name


class FakeController:
    """模拟 MacSystemController 的状态与动作。"""

    def __init__(
        self,
        app_path: str,
        *,
        gui: bool = True,
        listening: bool = True,
        services: list[str] | None = None,
        probe: tuple[int | None, int] = (204, 120),
    ) -> None:
        self.app_path = app_path
        self.gui = gui
        self.listening = listening
        self.services = ["Ethernet"] if services is None else list(services)
        self.probe_result = probe
        self.quit_calls = 0
        self.start_calls = 0
        self.disable_calls: list[int] = []
        self.launch_ports: list[int] = []
        self.disable_result: tuple[bool, str] = (
            True,
            "已关闭系统代理：Ethernet/web（保留服务器与端口设置，可逆）",
        )
        self.start_effect = True
        self.quit_effect = True
        self.disable_effect = True
        self.enable_calls: list[int] = []
        self.enable_result: tuple[bool, str] | None = None  # None → 自动成功消息
        self.enable_effect = True

    def gui_running(self) -> bool:
        return self.gui

    def core_running(self) -> bool:
        return self.listening

    def port_listening(self, port: int, host: str = "127.0.0.1", timeout: float = 0.8) -> bool:  # noqa: ARG002
        self.launch_ports.append(port)
        return self.listening

    def system_proxy_services(self, port: int) -> list[str]:  # noqa: ARG002
        return list(self.services)

    def probe_online(self, host: str, port: int, test_url: str, timeout_ms: int = 5000):  # noqa: ARG002
        return self.probe_result

    def quit_gui(self, timeout: float = 8.0) -> None:  # noqa: ARG002
        self.quit_calls += 1
        if self.quit_effect:
            self.gui = False
            self.listening = False

    def start_app(self) -> bool:
        self.start_calls += 1
        if self.start_effect:
            self.gui = True
            self.listening = True
            self.services = ["Ethernet"]
        return True

    def disable_system_proxy(
        self, port: int, *, authorize: bool = True, auth_timeout: float = 120.0
    ) -> tuple[bool, str]:  # noqa: ARG002
        self.disable_calls.append(port)
        ok, message = self.disable_result
        if ok and self.disable_effect:
            self.services = []
        return ok, message

    def enable_system_proxy(
        self, port: int, *, authorize: bool = True, auth_timeout: float = 120.0
    ) -> tuple[bool, str]:  # noqa: ARG002
        self.enable_calls.append(port)
        if self.enable_result is not None:
            ok, message = self.enable_result
        else:
            ok, message = True, f"已开启系统代理：127.0.0.1:{port}（1 个网络服务）"
        if ok and self.enable_effect:
            self.services = ["Ethernet"]
            self.listening = True  # 模拟托管内核已监听
        return ok, message


class FakeKernel:
    """模拟托管模式 KernelManager（guard 注入用）。"""

    def __init__(
        self,
        *,
        running: bool = False,
        port: int = 7899,
        controller_port: int = 23456,
        start_error: Exception | None = None,
        stop_result: bool = True,
        kernel_dir: Path | None = None,
    ) -> None:
        self._running = running
        self.port = port
        self.controller_port = controller_port
        self.start_error = start_error
        self.stop_result = stop_result
        self.start_calls = 0
        self.stop_calls = 0
        self.ensure_alive_calls = 0
        # prepare_managed_kernel 需要真实的目录布局：bin/ 内预置哑二进制（跳过下载），
        # config.yaml 默认缺失（首次 prepare 会真实生成一次）。
        self.kernel_dir = Path(kernel_dir or tempfile.mkdtemp(prefix="cvtm-fake-kernel-"))
        self.kernel_dir.mkdir(parents=True, exist_ok=True)
        (self.kernel_dir / "bin").mkdir(exist_ok=True)
        self._binary = self.kernel_dir / "bin" / "mihomo-arm64"
        self._binary.write_bytes(b"fake")
        self._binary_override = False
        self.fetch_requested = False

    @property
    def binary_path(self) -> Path:
        return self._binary

    @property
    def has_binary_override(self) -> bool:
        return self._binary_override

    @property
    def config_path(self) -> Path:
        return self.kernel_dir / "config.yaml"

    def is_running(self) -> bool:
        return self._running

    def start(self) -> None:
        self.start_calls += 1
        if self.start_error is not None:
            raise self.start_error
        self._running = True

    def stop(self, *, timeout: float | None = None) -> bool:  # noqa: ARG002
        self.stop_calls += 1
        self._running = False
        return self.stop_result

    def ensure_alive(self) -> bool:
        self.ensure_alive_calls += 1
        return self._running

    def managed_port(self) -> int | None:
        return self.port

    def control_endpoint(self) -> ClashEndpoint:
        return ClashEndpoint("http", f"http://127.0.0.1:{self.controller_port}", "fake-secret")


class GuardTestBase(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.tmp = Path(self._tmp.name)
        self.app_dir = self.tmp / "Clash Verge.app"
        self.app_dir.mkdir()
        self.db_path = self.tmp / "traffic.db"
        self.storage = Storage(self.db_path)
        self.mono = 1000.0
        self.wall = time.time()

    def tearDown(self) -> None:
        self.storage.close()
        self._tmp.cleanup()

    def make_guard(
        self,
        *,
        controller: FakeController | None = None,
        client: FakeClient | None = None,
        guard_cfg: dict | None = None,
        clash_dir: Path | None = None,
        proxy_cfg: dict | None = None,
        kernel: FakeKernel | None = None,
    ) -> tuple[ProxyGuard, FakeController, FakeClient]:
        if controller is None:
            controller = FakeController(str(self.app_dir))
        if client is None:
            client = FakeClient()
        settings = MonitorSettings(
            data_dir=self.tmp,
            db_path=self.db_path,
            clash_dir=clash_dir,
            proxy=dict(proxy_cfg or {}),
            guard=dict(guard_cfg or {}),
        )
        guard = ProxyGuard(
            settings,
            self.storage,
            controller=controller,
            client_factory=lambda: client,
            kernel=kernel,
        )
        guard._clock = lambda: self.wall
        guard._monotonic = lambda: self.mono
        guard._sleep_impl = lambda seconds: setattr(self, "mono", self.mono + float(seconds))
        guard.ensure_timeout_seconds = 3.0
        guard.stop_timeout_seconds = 3.0
        return guard, controller, client


class NodeNameTests(unittest.TestCase):
    def test_node_region(self) -> None:
        self.assertEqual(node_region("🇯🇵 日本03"), "日本")
        self.assertEqual(node_region("日本 东京 01"), "日本")
        self.assertEqual(node_region("【香港】IPLC 01"), "香港")
        self.assertEqual(node_region("狮城 01"), "新加坡")
        self.assertEqual(node_region("迪拜 02"), "阿联酋")
        self.assertEqual(node_region("澳大利亚 悉尼"), "澳大利亚")
        self.assertEqual(node_region("🇺🇸 美国 洛杉矶"), "美国")
        self.assertEqual(node_region("DIRECT"), "")
        self.assertEqual(node_region(""), "")
        self.assertEqual(node_region(None), "")  # type: ignore[arg-type]

    def test_is_candidate_node(self) -> None:
        self.assertTrue(is_candidate_node("日本03"))
        self.assertTrue(is_candidate_node("🇭🇰 香港 IPLC"))
        self.assertFalse(is_candidate_node("自动选择"))
        self.assertFalse(is_candidate_node("故障转移"))
        self.assertFalse(is_candidate_node("DIRECT"))
        self.assertFalse(is_candidate_node("direct"))
        self.assertFalse(is_candidate_node("GLOBAL"))
        self.assertFalse(is_candidate_node("剩余流量：10 GB"))
        self.assertFalse(is_candidate_node("距离下次重置剩余 3 天"))
        self.assertFalse(is_candidate_node("Traffic Reset"))
        self.assertFalse(is_candidate_node("官网：example.com"))
        self.assertFalse(is_candidate_node(""))
        self.assertFalse(is_candidate_node("   "))

    def test_default_proxy_status_shape(self) -> None:
        data = default_proxy_status(True, 7897)
        self.assertFalse(data["running"])
        self.assertEqual(data["level"], "unknown")
        self.assertEqual(data["mixed_port"], 7897)
        self.assertEqual(data["action"], None)
        self.assertEqual(data["last_action"], None)
        self.assertIn("hint", data)


class GuardConstructionTests(GuardTestBase):
    def test_guard_options_and_clamping(self) -> None:
        guard, controller, _ = self.make_guard(
            guard_cfg={
                "interval": 1,
                "latency_threshold_ms": 100000,
                "probe_timeout_ms": 50,
                "online_probe": False,
                "selector_group": "  自定义  ",
                "mixed_port": 7999,
                "test_url": " http://example.test/204 ",
            }
        )
        self.assertEqual(guard.interval, 30.0)
        self.assertEqual(guard.latency_threshold_ms, 3000)
        self.assertEqual(guard.probe_timeout_ms, 5000)
        self.assertFalse(guard.online_probe)
        self.assertEqual(guard.selector_group, "自定义")
        self.assertEqual(guard.override_port, 7999)
        self.assertEqual(guard.test_url, "http://example.test/204")
        self.assertIs(guard.controller, controller)

    def test_delay_sample_interval_option(self) -> None:
        guard, _, _ = self.make_guard()
        self.assertEqual(guard.delay_sample_interval, 300)
        guard, _, _ = self.make_guard(guard_cfg={"delay_sample_interval": 600})
        self.assertEqual(guard.delay_sample_interval, 600)
        # 超出 60..3600 回退为默认值 300
        guard, _, _ = self.make_guard(guard_cfg={"delay_sample_interval": 10})
        self.assertEqual(guard.delay_sample_interval, 300)

    def test_unsupported_platform(self) -> None:
        settings = MonitorSettings(data_dir=self.tmp, db_path=self.db_path)
        with mock.patch.object(MacSystemController, "is_supported", return_value=False):
            with self.assertRaises(GuardError) as ctx:
                ProxyGuard(settings, self.storage)
        self.assertEqual(ctx.exception.code, "unsupported_platform")


class SampleTests(GuardTestBase):
    def test_sample_ok(self) -> None:
        client = FakeClient(
            delays={"日本03": 80},
            nodes=["自动选择", "故障转移", "DIRECT", "日本03", "日本01", "剩余流量：10GB"],
        )
        guard, controller, _ = self.make_guard(client=client)
        snap = guard.sample()
        self.assertEqual(snap["level"], "ok")
        self.assertEqual(snap["summary"], "代理正常")
        self.assertTrue(snap["vpn_on"])
        self.assertTrue(snap["ok"])
        self.assertTrue(snap["gui_running"])
        self.assertTrue(snap["core_running"])
        self.assertTrue(snap["port_listening"])
        self.assertTrue(snap["system_proxy_on"])
        self.assertEqual(snap["system_proxy_services"], ["Ethernet"])
        self.assertTrue(snap["api_listening"])
        self.assertTrue(snap["online"])
        self.assertEqual(snap["http_code"], 204)
        self.assertEqual(snap["latency_ms"], 120)
        self.assertEqual(snap["mixed_port"], 7897)
        self.assertEqual(snap["selector_group"], "宝妈云")
        self.assertEqual(snap["current_node"], "日本03")
        self.assertEqual(snap["node_count"], 2)
        self.assertIsNone(snap["error"])
        self.assertIn("经代理联网正常", snap["hint"])
        stored = self.storage.get_meta("guard_status")
        self.assertEqual(stored["level"], "ok")
        self.assertEqual(stored["current_node"], "日本03")
        self.assertEqual(controller.launch_ports[-1], 7897)

    def test_sample_offline(self) -> None:
        controller = FakeController(str(self.app_dir), probe=(502, 60))
        guard, _, _ = self.make_guard(controller=controller)
        snap = guard.sample()
        self.assertEqual(snap["level"], "offline")
        self.assertEqual(snap["summary"], "已开启但无法联网")
        self.assertTrue(snap["vpn_on"])
        self.assertFalse(snap["online"])
        self.assertFalse(snap["ok"])
        self.assertIn("HTTP 502", snap["hint"])
        self.assertIn("一键修复节点", snap["hint"])

    def test_sample_offline_probe_failed(self) -> None:
        controller = FakeController(str(self.app_dir), probe=(None, -1))
        guard, _, _ = self.make_guard(controller=controller)
        snap = guard.sample()
        self.assertEqual(snap["level"], "offline")
        self.assertIn("连接失败或超时", snap["hint"])

    def test_sample_off_hints(self) -> None:
        cases = [
            (FakeController(str(self.app_dir), gui=False, listening=False, services=[]), "Clash Verge 未运行"),
            (FakeController(str(self.app_dir), listening=True, services=[]), "在监听，但系统代理未指向"),
            (FakeController(str(self.app_dir), listening=False, services=["Ethernet"]), "但内核端口未监听"),
            (FakeController(str(self.app_dir), gui=True, listening=False, services=[]), "代理尚未开启"),
        ]
        for controller, expected in cases:
            with self.subTest(expected=expected):
                guard, _, _ = self.make_guard(controller=controller)
                snap = guard.sample()
                self.assertEqual(snap["level"], "off")
                self.assertEqual(snap["summary"], "代理未开启")
                self.assertFalse(snap["vpn_on"])
                self.assertIn(expected, snap["hint"])
                # 端口未监听时不进行在线探测
                if not controller.listening:
                    self.assertFalse(snap["online"])
                    self.assertEqual(snap["latency_ms"], -1)

    def test_sample_clears_suppressed_when_ok(self) -> None:
        guard, _, _ = self.make_guard()
        guard._suppressed = True
        snap = guard.sample()
        self.assertFalse(snap["suppressed"])
        self.assertFalse(guard._suppressed)

    def test_port_resolution_precedence(self) -> None:
        guard, controller, client = self.make_guard()
        snap = guard.sample()
        self.assertEqual(snap["mixed_port"], 7897)
        client.mixed_port = 7891
        guard._client = None
        snap = guard.sample()
        self.assertEqual(snap["mixed_port"], 7891)
        self.assertEqual(controller.launch_ports[-1], 7891)

        # API 不可用时回落到配置文件端口
        clash = self.tmp / "clash"
        clash.mkdir()
        (clash / "clash-verge.yaml").write_text("mixed-port: 7895\n", encoding="utf-8")
        guard, _, _ = self.make_guard(
            client=FakeClient(api_down=True),
            clash_dir=clash,
        )
        snap = guard.sample()
        self.assertEqual(snap["mixed_port"], 7895)
        self.assertFalse(snap["api_listening"])
        self.assertIn("无法连接 Clash 控制接口", snap["error"])

        # 配置 override 最优先
        guard, _, _ = self.make_guard(client=FakeClient(mixed_port=7891), guard_cfg={"mixed_port": 7999})
        self.assertEqual(guard.sample()["mixed_port"], 7999)

    def test_selector_group_override_and_fallback(self) -> None:
        guard, _, client = self.make_guard(guard_cfg={"selector_group": "GLOBAL"})
        snap = guard.sample()
        self.assertEqual(snap["selector_group"], "GLOBAL")
        self.assertEqual(snap["current_selector"], "宝妈云")
        self.assertEqual(snap["current_node"], "日本03")  # 沿 GLOBAL → 宝妈云 解析到实际节点
        self.assertEqual(snap["node_count"], 5)

        guard, _, client = self.make_guard(guard_cfg={"selector_group": "不存在的组"})
        snap = guard.sample()
        self.assertEqual(snap["selector_group"], "")
        self.assertIn("未找到可用的 Selector 策略组", snap["error"])

        client = FakeClient()
        guard, _, _ = self.make_guard(client=client)
        guard.selector_group = ""
        self.assertEqual(guard.sample()["selector_group"], "宝妈云")


class DelaySamplingTests(GuardTestBase):
    def test_sample_delays_records_candidates_and_summary(self) -> None:
        client = FakeClient(
            delays={"日本03": 80, "日本01": 3200, "日本02": 120},
            nodes=["自动选择", "故障转移", "DIRECT", "日本03", "日本01", "日本02", "香港01", "美国01"],
        )
        guard, _, _ = self.make_guard(client=client)
        summary = guard.sample_delays()
        self.assertEqual(summary["group"], "宝妈云")
        self.assertEqual(summary["checked_at"], int(self.wall * 1000))
        by_name = {n["name"]: n for n in summary["nodes"]}
        self.assertEqual(set(by_name), {"日本03", "日本01", "日本02", "香港01", "美国01"})
        self.assertTrue(by_name["日本03"]["ok"])
        self.assertEqual(by_name["日本03"]["delay_ms"], 80)
        # 超过阈值仍记录真实延迟，仅 ok 标记为 False
        self.assertFalse(by_name["日本01"]["ok"])
        self.assertEqual(by_name["日本01"]["delay_ms"], 3200)
        self.assertTrue(by_name["日本02"]["ok"])
        self.assertEqual((by_name["香港01"]["delay_ms"], by_name["香港01"]["ok"]), (-1, False))
        self.assertFalse(by_name["美国01"]["ok"])
        rows = self.storage.node_delay_samples()
        self.assertEqual(len(rows), 5)
        self.assertEqual({r["node"] for r in rows}, set(by_name))
        self.assertTrue(all(r["group_name"] == "宝妈云" for r in rows))
        self.assertTrue(all(r["at_ms"] == int(self.wall * 1000) for r in rows))
        stored = {r["node"]: r["delay_ms"] for r in rows}
        self.assertEqual((stored["日本03"], stored["日本01"], stored["香港01"]), (80, 3200, -1))
        # 不修改节点选择
        self.assertEqual(client.selected, [])

    def test_sample_delays_normalizes_negative_delay(self) -> None:
        client = FakeClient(delays={"日本03": -5})
        guard, _, _ = self.make_guard(client=client)
        summary = guard.sample_delays()
        by_name = {n["name"]: n for n in summary["nodes"]}
        self.assertEqual(by_name["日本03"]["delay_ms"], -1)
        self.assertFalse(by_name["日本03"]["ok"])
        self.assertEqual(self.storage.node_delay_samples(node="日本03")[0]["delay_ms"], -1)

    def test_sample_delays_unavailable_returns_none(self) -> None:
        guard, _, _ = self.make_guard(client=FakeClient(api_down=True))
        self.assertIsNone(guard.sample_delays())
        self.assertEqual(self.storage.node_delay_samples(), [])

        guard, _, _ = self.make_guard(guard_cfg={"selector_group": "不存在的组"})
        self.assertIsNone(guard.sample_delays())
        self.assertEqual(self.storage.node_delay_samples(), [])

    def test_maybe_sample_delays_throttled_by_interval(self) -> None:
        client = FakeClient(delays={"日本03": 80, "日本02": 120})
        guard, _, _ = self.make_guard(client=client, guard_cfg={"delay_sample_interval": 60})
        guard._maybe_sample_delays()
        self.assertEqual(len(self.storage.node_delay_samples()), 5)
        # 未到间隔不重复采样
        guard._maybe_sample_delays()
        self.assertEqual(len(self.storage.node_delay_samples()), 5)
        # 到达间隔后再次采样
        self.mono += 60
        self.wall += 60
        guard._maybe_sample_delays()
        rows = self.storage.node_delay_samples()
        self.assertEqual(len(rows), 10)
        self.assertEqual(max(r["at_ms"] for r in rows), int(self.wall * 1000))
        # 间隔为 0 表示关闭自动采样
        guard.delay_sample_interval = 0
        self.mono += 600
        self.wall += 600
        guard._maybe_sample_delays()
        self.assertEqual(len(self.storage.node_delay_samples()), 10)


class EnsureActionTests(GuardTestBase):
    def test_ensure_already_on(self) -> None:
        guard, controller, _ = self.make_guard()
        result = guard.execute("ensure")
        self.assertTrue(result.ok)
        self.assertEqual(result.code, "already_on")
        self.assertEqual(controller.quit_calls, 0)
        self.assertEqual(controller.start_calls, 0)

    def test_ensure_turns_on_after_restart(self) -> None:
        controller = FakeController(str(self.app_dir), gui=False, listening=False, services=[])
        guard, _, _ = self.make_guard(controller=controller)
        guard._suppressed = True
        result = guard.execute("ensure")
        self.assertTrue(result.ok, result.message)
        self.assertEqual(result.code, "enabled")
        self.assertIn("代理已开启", result.message)
        self.assertEqual(result.detail["mixed_port"], 7897)
        self.assertTrue(result.detail["vpn_on"])
        self.assertEqual(controller.quit_calls, 1)
        self.assertEqual(controller.start_calls, 1)
        self.assertFalse(guard._suppressed)
        status = guard.status()
        self.assertEqual(status["level"], "ok")
        self.assertIsNone(status["action"])
        self.assertEqual(status["last_action"]["kind"], "ensure")
        self.assertEqual(status["last_action"]["code"], "enabled")
        self.assertEqual(status["events"][0]["kind"], "ensure")
        self.assertTrue(status["events"][0]["ok"])
        self.assertEqual(self.storage.get_meta("guard_status")["level"], "ok")

    def test_ensure_app_not_found(self) -> None:
        controller = FakeController(str(self.tmp / "missing.app"), gui=False, listening=False, services=[])
        guard, controller, _ = self.make_guard(controller=controller)
        result = guard.execute("ensure", source="cli")
        self.assertFalse(result.ok)
        self.assertEqual(result.code, "app_not_found")
        self.assertIn("未找到 Clash Verge 应用", result.message)
        self.assertEqual(controller.quit_calls, 0)
        self.assertEqual(guard.status()["last_action"]["source"], "cli")

    def test_ensure_refuses_when_verge_disables_system_proxy(self) -> None:
        clash = self.tmp / "clash-verge"
        clash.mkdir()
        (clash / "verge.yaml").write_text("enable_system_proxy: false\n", encoding="utf-8")
        controller = FakeController(str(self.app_dir), gui=False, listening=False, services=[])
        guard, controller, _ = self.make_guard(controller=controller, clash_dir=clash)
        result = guard.execute("ensure")
        self.assertFalse(result.ok)
        self.assertEqual(result.code, "system_proxy_disabled")
        self.assertIn("enable_system_proxy=false", result.message)
        self.assertIn("不会修改你的配置文件", result.message)
        self.assertEqual(controller.quit_calls, 0)

    def test_ensure_timeout(self) -> None:
        controller = FakeController(str(self.app_dir), gui=False, listening=False, services=[])
        controller.start_effect = False
        guard, controller, _ = self.make_guard(controller=controller)
        result = guard.execute("ensure")
        self.assertFalse(result.ok)
        self.assertEqual(result.code, "ensure_timeout")
        self.assertIn("3 秒内代理仍未生效", result.message)
        self.assertEqual(controller.start_calls, 1)
        self.assertGreaterEqual(self.mono, 1003.0)

    def test_ensure_cancelled_when_stopping(self) -> None:
        stop_event = threading.Event()
        stop_event.set()
        controller = FakeController(str(self.app_dir), gui=False, listening=False, services=[])
        controller.start_effect = False
        guard, controller, _ = self.make_guard(controller=controller)
        guard._stop_event = stop_event
        result = guard.execute("ensure")
        self.assertFalse(result.ok)
        self.assertEqual(result.code, "cancelled")


class StopActionTests(GuardTestBase):
    def test_stop_requires_confirm(self) -> None:
        guard, controller, _ = self.make_guard()
        result = guard.execute("stop", confirm=False)
        self.assertFalse(result.ok)
        self.assertEqual(result.code, "confirm_required")
        self.assertEqual(controller.disable_calls, [])
        self.assertEqual(controller.quit_calls, 0)

    def test_stop_already_off(self) -> None:
        controller = FakeController(str(self.app_dir), gui=True, listening=False, services=[])
        guard, controller, _ = self.make_guard(controller=controller)
        result = guard.execute("stop")
        self.assertTrue(result.ok)
        self.assertEqual(result.code, "already_off")
        self.assertEqual(controller.disable_calls, [])
        self.assertTrue(guard.status()["suppressed"])
        self.assertEqual(self.storage.get_meta("guard_status")["suppressed"], True)

    def test_stop_success(self) -> None:
        guard, controller, _ = self.make_guard()
        result = guard.execute("stop", confirm=True)
        self.assertTrue(result.ok, result.message)
        self.assertEqual(result.code, "stopped")
        self.assertIn("已关闭代理", result.message)
        self.assertIn("已退出 Clash Verge", result.message)
        self.assertIn("开启代理", result.message)
        self.assertEqual(controller.disable_calls, [7897])
        self.assertEqual(controller.quit_calls, 1)
        self.assertTrue(result.detail["mixed_port"] == 7897)
        self.assertEqual(result.detail["system_proxy_services"], ["Ethernet"])
        status = guard.status()
        self.assertEqual(status["level"], "off")
        self.assertTrue(status["suppressed"])
        self.assertEqual(status["last_action"]["kind"], "stop")
        self.assertEqual(status["last_action"]["code"], "stopped")
        self.assertFalse(controller.gui)

    def test_stop_proxy_disable_failed(self) -> None:
        guard, controller, _ = self.make_guard()
        controller.disable_result = (False, "已取消管理员授权，系统代理未更改（Clash Verge 保持运行）。")
        result = guard.execute("stop")
        self.assertFalse(result.ok)
        self.assertEqual(result.code, "proxy_disable_failed")
        self.assertIn("已取消管理员授权", result.message)
        self.assertEqual(controller.quit_calls, 0)
        self.assertFalse(guard.status()["suppressed"])
        # 代理仍在 → 状态仍为 ok
        self.assertEqual(guard.sample()["level"], "ok")

    def test_stop_timeout_when_still_pointing(self) -> None:
        guard, controller, _ = self.make_guard()
        controller.disable_effect = False  # 系统代理未真正关闭
        controller.quit_effect = False  # Clash Verge 也未退出，端口仍在监听
        result = guard.execute("stop")
        self.assertFalse(result.ok)
        self.assertEqual(result.code, "stop_timeout")
        self.assertIn("系统代理仍指向 Clash 端口", result.message)
        self.assertGreaterEqual(self.mono, 1003.0)

    def test_stop_cancelled_when_stopping(self) -> None:
        stop_event = threading.Event()
        guard, controller, _ = self.make_guard()
        guard._stop_event = stop_event

        def disable(port: int, **kwargs) -> tuple[bool, str]:  # noqa: ARG001
            controller.disable_calls.append(port)
            stop_event.set()
            return True, "已关闭系统代理：Ethernet/web（保留服务器与端口设置，可逆）"

        controller.disable_system_proxy = disable  # type: ignore[method-assign]
        controller.quit_effect = False
        result = guard.execute("stop")
        self.assertFalse(result.ok)
        self.assertEqual(result.code, "cancelled")


class FixActionTests(GuardTestBase):
    def test_fix_healthy_does_not_switch(self) -> None:
        client = FakeClient(delays={"日本03": 120})
        guard, _, client = self.make_guard(client=client)
        result = guard.execute("fix")
        self.assertTrue(result.ok)
        self.assertEqual(result.code, "healthy")
        self.assertIn("无需切换", result.message)
        self.assertEqual(result.detail["delay_ms"], 120)
        self.assertEqual(client.selected, [])

    def test_fix_switches_to_lowest_latency_same_region(self) -> None:
        client = FakeClient(delays={"日本01": 300, "日本02": 90, "香港01": 50, "美国01": 80})
        guard, _, client = self.make_guard(client=client)
        result = guard.execute("fix")
        self.assertTrue(result.ok, result.message)
        self.assertEqual(result.code, "switched")
        self.assertIn("已从「日本03」切换到「日本02」", result.message)
        self.assertIn("90 ms", result.message)
        self.assertIn("同地区", result.message)
        self.assertEqual(client.selected, [("宝妈云", "日本02")])
        self.assertEqual(sorted(client.delay_calls), ["日本01", "日本02", "日本03"])
        detail = result.detail
        self.assertEqual(detail["group"], "宝妈云")
        self.assertEqual(detail["from"], "日本03")
        self.assertEqual(detail["to"], "日本02")
        self.assertEqual(detail["delay_ms"], 90)
        self.assertTrue(detail["same_region"])
        self.assertEqual(detail["current_delay_ms"], -1)
        self.assertEqual(detail["tested"], 2)
        # 切换后重新采样，快照节点已更新
        status = guard.status()
        self.assertEqual(status["current_node"], "日本02")
        self.assertEqual(status["level"], "ok")
        history = self.storage.get_meta("guard_switch_history")
        self.assertEqual(len(history), 1)
        self.assertAlmostEqual(history[0], self.wall, places=3)
        events = self.storage.recent_guard_events(5)
        self.assertEqual(events[0]["kind"], "fix")
        self.assertEqual(events[0]["code"], "switched")
        self.assertTrue(events[0]["ok"])

    def test_fix_falls_back_to_other_region(self) -> None:
        client = FakeClient(delays={"香港01": 50, "美国01": 80})
        guard, _, client = self.make_guard(client=client)
        result = guard.execute("fix")
        self.assertTrue(result.ok, result.message)
        self.assertEqual(result.code, "switched")
        self.assertEqual(client.selected, [("宝妈云", "香港01")])
        self.assertFalse(result.detail["same_region"])
        self.assertNotIn("同地区", result.message)
        self.assertEqual(result.detail["tested"], 4)

    def test_fix_all_timeout(self) -> None:
        guard, _, client = self.make_guard(client=FakeClient(delays={}))
        result = guard.execute("fix")
        self.assertFalse(result.ok)
        self.assertEqual(result.code, "all_timeout")
        self.assertIn("均未通过延迟检测", result.message)
        self.assertEqual(result.detail["tested"], 4)
        self.assertEqual(client.selected, [])

    def test_fix_no_candidates(self) -> None:
        client = FakeClient(nodes=["自动选择", "DIRECT", "日本03"], current="日本03", delays={})
        guard, _, client = self.make_guard(client=client)
        result = guard.execute("fix")
        self.assertFalse(result.ok)
        self.assertEqual(result.code, "no_candidates")
        self.assertEqual(client.selected, [])

    def test_fix_cooldown(self) -> None:
        client = FakeClient(delays={})
        guard, _, client = self.make_guard(client=client)
        guard._switch_history = [self.wall - 10]
        result = guard.execute("fix")
        self.assertFalse(result.ok)
        self.assertEqual(result.code, "cooldown")
        self.assertIn("120 秒", result.message)
        self.assertIn("秒后再试", result.message)
        self.assertEqual(client.selected, [])
        self.assertEqual(client.delay_calls, ["日本03"])

    def test_fix_rate_limited(self) -> None:
        client = FakeClient(delays={})
        guard, _, client = self.make_guard(client=client)
        guard._switch_history = [self.wall - 3000, self.wall - 2000, self.wall - 1000]
        result = guard.execute("fix")
        self.assertFalse(result.ok)
        self.assertEqual(result.code, "rate_limited")
        self.assertIn("已切换 3 次", result.message)
        self.assertEqual(client.selected, [])

    def test_fix_vpn_off(self) -> None:
        controller = FakeController(str(self.app_dir), gui=True, listening=False, services=[])
        guard, _, _ = self.make_guard(controller=controller)
        result = guard.execute("fix")
        self.assertFalse(result.ok)
        self.assertEqual(result.code, "vpn_off")
        self.assertIn("请先开启代理", result.message)

    def test_fix_api_unavailable(self) -> None:
        guard, _, _ = self.make_guard(client=FakeClient(api_down=True))
        result = guard.execute("fix")
        self.assertFalse(result.ok)
        self.assertEqual(result.code, "api_unavailable")
        self.assertIn("Clash 控制接口不可用", result.message)

    def test_fix_current_not_proxy_node(self) -> None:
        for current in ("DIRECT", "自动选择"):
            with self.subTest(current=current):
                client = FakeClient(current=current, delays={})
                guard, _, client = self.make_guard(client=client)
                result = guard.execute("fix")
                self.assertFalse(result.ok)
                self.assertEqual(result.code, "not_proxy_node")
                self.assertIn(current, result.message)
                self.assertEqual(client.selected, [])

    def test_fix_switch_unverified(self) -> None:
        client = FakeClient(delays={"日本02": 90})
        client.select_ignores = True
        guard, _, client = self.make_guard(client=client)
        result = guard.execute("fix")
        self.assertFalse(result.ok)
        self.assertEqual(result.code, "switch_unverified")
        self.assertIn("日本02", result.message)
        self.assertIsNone(self.storage.get_meta("guard_switch_history"))
        self.assertEqual(guard._switch_history, [])

    def test_fix_switch_failed(self) -> None:
        client = FakeClient(delays={"日本02": 90})
        client.select_raises = True
        guard, _, _ = self.make_guard(client=client)
        result = guard.execute("fix")
        self.assertFalse(result.ok)
        self.assertEqual(result.code, "switch_failed")
        self.assertIn("切换节点失败", result.message)

    def test_switch_history_survives_restart(self) -> None:
        client = FakeClient(delays={"日本02": 90})
        guard, _, _ = self.make_guard(client=client)
        self.assertTrue(guard.execute("fix").ok)
        # 新建一个守护实例（模拟应用重启）仍能读到切换记录并触发冷却
        guard2, _, client2 = self.make_guard(client=FakeClient(delays={}))
        self.assertEqual(len(guard2._switch_history), 1)
        result = guard2.execute("fix")
        self.assertEqual(result.code, "cooldown")
        self.assertEqual(client2.selected, [])


class DispatchAndLoopTests(GuardTestBase):
    def test_execute_rejects_bad_action(self) -> None:
        guard, _, _ = self.make_guard()
        result = guard.execute("reboot")
        self.assertFalse(result.ok)
        self.assertEqual(result.code, "bad_action")

    def test_execute_busy(self) -> None:
        guard, _, _ = self.make_guard()
        self.assertTrue(guard._action_lock.acquire(blocking=False))
        try:
            result = guard.execute("ensure")
        finally:
            guard._action_lock.release()
        self.assertFalse(result.ok)
        self.assertEqual(result.code, "busy")

    def test_start_action_validation(self) -> None:
        guard, _, client = self.make_guard()
        with self.assertRaises(GuardError) as ctx:
            guard.start_action("reboot")
        self.assertEqual(ctx.exception.code, "bad_action")
        with self.assertRaises(GuardError) as ctx:
            guard.start_action("stop")
        self.assertEqual(ctx.exception.code, "confirm_required")
        self.assertTrue(guard.start_action("check"))
        self.assertTrue(guard._check_pending)
        self.assertTrue(guard._action_lock.acquire(blocking=False))
        try:
            with self.assertRaises(GuardError) as ctx:
                guard.start_action("ensure", source="web")
        finally:
            guard._action_lock.release()
        self.assertEqual(ctx.exception.code, "busy")
        self.assertIsNone(guard.status()["action"])

    def test_start_action_runs_in_background(self) -> None:
        controller = FakeController(str(self.app_dir), gui=False, listening=False, services=[])
        guard, controller, _ = self.make_guard(controller=controller)
        self.assertTrue(guard.start_action("ensure", source="web"))
        self.assertTrue(guard.wait_idle(5.0))
        status = guard.status()
        self.assertIsNone(status["action"])
        self.assertEqual(status["last_action"]["kind"], "ensure")
        self.assertEqual(status["last_action"]["code"], "enabled")
        self.assertEqual(status["last_action"]["source"], "web")
        self.assertTrue(status["last_action"]["ok"])
        self.assertEqual(status["level"], "ok")
        self.assertEqual(status["events"][0]["kind"], "ensure")
        self.assertEqual(controller.start_calls, 1)

    def test_disabled_guard(self) -> None:
        guard, controller, _ = self.make_guard(guard_cfg={"enabled": False})
        status = guard.status()
        self.assertFalse(status["enabled"])
        self.assertEqual(status["summary"], "代理守护已关闭")
        result = guard.execute("ensure")
        self.assertFalse(result.ok)
        self.assertEqual(result.code, "disabled")
        with self.assertRaises(GuardError) as ctx:
            guard.start_action("ensure")
        self.assertEqual(ctx.exception.code, "disabled")
        snap = guard.sample()
        self.assertEqual(snap["level"], "unknown")
        self.assertEqual(snap["summary"], "代理守护已关闭")
        controller.launch_ports.clear()
        stop_event = threading.Event()
        guard.run(stop_event)
        self.assertFalse(guard.status()["running"])
        self.assertEqual(controller.launch_ports, [])

    def test_run_loop_samples_and_stops(self) -> None:
        guard, controller, _ = self.make_guard()
        stop_event = threading.Event()
        thread = threading.Thread(target=guard.run, args=(stop_event,), name="test-guard", daemon=True)
        thread.start()
        try:
            deadline = time.monotonic() + 3.0
            while time.monotonic() < deadline and guard.status()["checked_at"] is None:
                time.sleep(0.02)
            self.assertIsNotNone(guard.status()["checked_at"])
            self.assertTrue(guard.status()["running"])
            self.assertEqual(guard.status()["level"], "ok")
            self.assertTrue(controller.launch_ports)
        finally:
            stop_event.set()
            guard.wake()
            thread.join(timeout=3.0)
        self.assertFalse(thread.is_alive())
        self.assertFalse(guard.status()["running"])

    def test_run_loop_request_check_wakes_immediately(self) -> None:
        guard, controller, _ = self.make_guard(guard_cfg={"interval": 30})
        stop_event = threading.Event()
        thread = threading.Thread(target=guard.run, args=(stop_event,), name="test-guard", daemon=True)
        thread.start()
        try:
            deadline = time.monotonic() + 3.0
            while time.monotonic() < deadline and guard.status()["checked_at"] is None:
                time.sleep(0.02)
            before = len(controller.launch_ports)
            guard.request_check()
            deadline = time.monotonic() + 3.0
            while time.monotonic() < deadline and len(controller.launch_ports) <= before:
                time.sleep(0.02)
            self.assertGreater(len(controller.launch_ports), before)
        finally:
            stop_event.set()
            guard.wake()
            thread.join(timeout=3.0)
        self.assertFalse(thread.is_alive())


class CliHelperTests(GuardTestBase):
    def test_describe_group(self) -> None:
        guard, _, _ = self.make_guard()
        group, current, nodes = guard.describe_group()
        self.assertEqual(group, "宝妈云")
        self.assertEqual(current, "日本03")
        by_name = {node["name"]: node for node in nodes}
        self.assertEqual(len(nodes), len(DEFAULT_NODES))
        self.assertEqual(
            by_name["日本03"], {"name": "日本03", "region": "日本", "candidate": True, "current": True}
        )
        self.assertEqual(by_name["香港01"], {"name": "香港01", "region": "香港", "candidate": True, "current": False})
        self.assertFalse(by_name["DIRECT"]["candidate"])
        self.assertFalse(by_name["自动选择"]["candidate"])
        self.assertIsNone(by_name["自动选择"]["region"])

        group, current, nodes = guard.describe_group("GLOBAL")
        self.assertEqual((group, current), ("GLOBAL", "宝妈云"))
        self.assertEqual([node["name"] for node in nodes], ["DIRECT", "宝妈云"])

        with self.assertRaises(GuardError) as ctx:
            guard.describe_group("不存在")
        self.assertEqual(ctx.exception.code, "group_not_found")
        with self.assertRaises(GuardError) as ctx:
            guard.describe_group("日本03")
        self.assertEqual(ctx.exception.code, "not_selector")

    def test_describe_group_requires_api(self) -> None:
        guard, _, _ = self.make_guard(client=FakeClient(api_down=True))
        with self.assertRaises(GuardError) as ctx:
            guard.describe_group()
        self.assertEqual(ctx.exception.code, "api_unavailable")

    def test_delay_node(self) -> None:
        guard, _, client = self.make_guard(client=FakeClient(delays={"日本03": 88}))
        self.assertEqual(guard.delay_node("日本03"), 88)
        self.assertEqual(guard.delay_node("日本01"), -1)

    def test_switch_node(self) -> None:
        client = FakeClient(delays={"日本02": 90})
        guard, _, client = self.make_guard(client=client)
        message = guard.switch_node("日本02")
        self.assertEqual(message, "已将策略组「宝妈云」切换到「日本02」。")
        self.assertEqual(client.selected, [("宝妈云", "日本02")])
        self.assertEqual(client.current, "日本02")
        # switch_node 末尾会重新采样，状态快照随之更新
        self.assertEqual(guard.status()["current_node"], "日本02")
        events = self.storage.recent_guard_events(5)
        self.assertEqual(events[0]["kind"], "switch")
        self.assertEqual(events[0]["code"], "switched")
        self.assertEqual(events[0]["detail"], {"group": "宝妈云", "to": "日本02"})

        # 指定策略组
        message = guard.switch_node("DIRECT", "GLOBAL")
        self.assertEqual(message, "已将策略组「GLOBAL」切换到「DIRECT」。")
        self.assertEqual(client.selected[-1], ("GLOBAL", "DIRECT"))

        with self.assertRaises(GuardError) as ctx:
            guard.switch_node("")
        self.assertEqual(ctx.exception.code, "bad_argument")
        with self.assertRaises(GuardError) as ctx:
            guard.switch_node("不存在的节点")
        self.assertEqual(ctx.exception.code, "node_not_found")
        with self.assertRaises(GuardError) as ctx:
            guard.switch_node("日本02", "不存在")
        self.assertEqual(ctx.exception.code, "group_not_found")
        with self.assertRaises(GuardError) as ctx:
            guard.switch_node("日本02", "日本03")
        self.assertEqual(ctx.exception.code, "not_selector")


class ManagedModeTests(GuardTestBase):
    """proxy.mode = managed：内核启动/停止分支与控制接口复用。"""

    def make_managed(
        self,
        *,
        kernel: FakeKernel | None = None,
        controller: FakeController | None = None,
        client: FakeClient | None = None,
        clash_dir: Path | None = None,
    ) -> tuple[ProxyGuard, FakeController, FakeClient, FakeKernel]:
        kernel = kernel or FakeKernel()
        guard, controller, client = self.make_guard(
            controller=controller,
            client=client,
            clash_dir=clash_dir,
            proxy_cfg={"mode": "managed", "kernel_path": ""},
            kernel=kernel,
        )
        return guard, controller, client, kernel

    def test_attached_is_default(self) -> None:
        guard, _, _ = self.make_guard()
        self.assertEqual(guard.proxy_mode, "attached")
        self.assertIsNone(guard.kernel)
        snap = guard.sample(persist=False)
        self.assertEqual(snap["proxy_mode"], "attached")

    def test_ensure_managed_starts_kernel_and_enables_proxy(self) -> None:
        guard, controller, _, kernel = self.make_managed(
            controller=FakeController(str(self.app_dir), gui=False, listening=False, services=[])
        )
        result = guard.execute("ensure")
        self.assertTrue(result.ok)
        self.assertEqual(result.code, "enabled")
        self.assertEqual(kernel.start_calls, 1)
        self.assertEqual(controller.enable_calls, [7899])
        self.assertEqual(controller.quit_calls, 0)  # managed 不动 Clash Verge GUI
        self.assertIn("托管内核", result.message)

    def test_ensure_managed_kernel_start_failure(self) -> None:
        kernel = FakeKernel(start_error=KernelError("内核不存在", code="kernel_missing"))
        guard, controller, _, _ = self.make_managed(
            kernel=kernel,
            controller=FakeController(str(self.app_dir), gui=False, listening=False, services=[]),
        )
        result = guard.execute("ensure")
        self.assertFalse(result.ok)
        self.assertEqual(result.code, "kernel_start_failed")
        self.assertEqual(result.detail.get("kernel_code"), "kernel_missing")
        self.assertEqual(controller.enable_calls, [])

    def test_prepare_generates_kernel_config(self) -> None:
        """二进制就绪且配置缺失时：prepare 只生成配置，不触发下载。"""
        guard, _, _, kernel = self.make_managed()
        error = guard.prepare_managed_kernel()
        self.assertIsNone(error)
        self.assertTrue(kernel.config_path.is_file())
        info = read_kernel_info(kernel.kernel_dir)
        self.assertIsNotNone(info)
        self.assertIn("proxies", kernel.config_path.read_text(encoding="utf-8"))

    def test_prepare_downloads_missing_binary(self) -> None:
        """二进制缺失且非手动指定时：prepare 触发按需下载。"""
        guard, _, _, kernel = self.make_managed()
        kernel._binary.unlink()
        with mock.patch(
            "clash_traffic_monitor.guard.fetch_kernel", return_value=kernel._binary
        ) as fake_fetch:
            error = guard.prepare_managed_kernel()
        self.assertIsNone(error)
        self.assertEqual(fake_fetch.call_count, 1)
        self.assertEqual(fake_fetch.call_args.args[0], kernel.kernel_dir / "bin")

    def test_prepare_skips_download_when_override_missing(self) -> None:
        """proxy.kernel_path 指定的二进制缺失时不自动下载，直接报错。"""
        guard, _, _, kernel = self.make_managed()
        kernel._binary_override = True
        kernel._binary.unlink()
        error = guard.prepare_managed_kernel()
        self.assertIsNotNone(error)
        self.assertIn("内核不存在", error)

    def test_prepare_builds_providers_from_subscriptions(self) -> None:
        """有 Clash Verge 订阅目录时：remote 订阅转为 provider（local 跳过）。"""
        clash_dir = self.tmp / "verge"
        profiles_dir = clash_dir / "profiles"
        profiles_dir.mkdir(parents=True)
        (profiles_dir / "sub-a.yaml").write_text(
            "proxies:\n  - name: 节点A\n    type: ss\n", encoding="utf-8"
        )
        (clash_dir / "profiles.yaml").write_text(
            "current: uid-a\n"
            "items:\n"
            "  - uid: uid-a\n"
            "    name: 机场A\n"
            "    type: remote\n"
            "    url: https://example.test/sub-a.yaml\n"
            "    file: sub-a.yaml\n"
            "  - uid: uid-b\n"
            "    name: 本地备份\n"
            "    type: local\n"
            "    file: local-b.yaml\n",
            encoding="utf-8",
        )
        guard, _, _, kernel = self.make_managed(clash_dir=clash_dir)
        error = guard.prepare_managed_kernel()
        self.assertIsNone(error)
        text = kernel.config_path.read_text(encoding="utf-8")
        self.assertIn("proxy-providers", text)  # 中文订阅名清洗后作 provider 键
        self.assertIn("https://example.test/sub-a.yaml", text)
        self.assertNotIn("本地备份", text)

    def test_ensure_managed_skips_start_when_running(self) -> None:
        kernel = FakeKernel(running=True)
        guard, controller, _, kernel = self.make_managed(
            kernel=kernel,
            controller=FakeController(str(self.app_dir), gui=False, listening=False, services=[]),
        )
        result = guard.execute("ensure")
        self.assertTrue(result.ok)
        self.assertEqual(kernel.start_calls, 0)
        self.assertEqual(controller.enable_calls, [7899])

    def test_ensure_managed_proxy_enable_failure(self) -> None:
        controller = FakeController(
            str(self.app_dir), gui=False, listening=False, services=[]
        )
        controller.enable_result = (False, "已取消管理员授权，系统代理未更改。")
        guard, _, _, kernel = self.make_managed(controller=controller)
        result = guard.execute("ensure")
        self.assertFalse(result.ok)
        self.assertEqual(result.code, "proxy_enable_failed")
        self.assertEqual(kernel.start_calls, 1)  # 内核已启动，仅系统代理失败

    def test_stop_managed_disables_proxy_then_stops_kernel(self) -> None:
        kernel = FakeKernel(running=True)
        guard, controller, _, _ = self.make_managed(kernel=kernel)
        result = guard.execute("stop")
        self.assertTrue(result.ok)
        self.assertEqual(result.code, "stopped")
        self.assertEqual(controller.disable_calls, [7899])
        self.assertEqual(kernel.stop_calls, 1)
        self.assertEqual(controller.quit_calls, 0)

    def test_stop_managed_keeps_kernel_when_proxy_disable_fails(self) -> None:
        kernel = FakeKernel(running=True)
        guard, controller, _, _ = self.make_managed(kernel=kernel)
        controller.disable_result = (False, "已取消管理员授权，系统代理未更改（Clash Verge 保持运行）。")
        result = guard.execute("stop")
        self.assertFalse(result.ok)
        self.assertEqual(result.code, "proxy_disable_failed")
        self.assertEqual(kernel.stop_calls, 0)  # 系统代理未清除前不停内核

    def test_managed_client_uses_kernel_endpoint(self) -> None:
        guard, _, _, kernel = self.make_managed()
        client = guard._discover_client()  # noqa: SLF001 — 不应抛出，指向内核端点
        self.assertIsNotNone(client)
        endpoint = kernel.control_endpoint()
        self.assertEqual(endpoint.address, "http://127.0.0.1:23456")
        self.assertEqual(endpoint.secret, "fake-secret")
        self.assertEqual(guard._resolve_port(None), 7899)  # noqa: SLF001
        self.assertEqual(guard._initial_port_hint(), 7899)  # noqa: SLF001

    def test_managed_loop_sample_keeps_kernel_alive(self) -> None:
        guard, _, _, kernel = self.make_managed()
        guard.enabled = True
        guard._loop_sample()  # noqa: SLF001
        self.assertGreaterEqual(kernel.ensure_alive_calls, 1)


if __name__ == "__main__":
    unittest.main()

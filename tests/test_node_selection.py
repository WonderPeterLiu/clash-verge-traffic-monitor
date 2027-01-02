"""节点实际选中解析、按地区筛选与优先地区自动选择测试。"""
from __future__ import annotations

import json
import unittest
from pathlib import Path
from typing import Any

from clash_traffic_monitor.config import resolve_settings, update_proxy_preference
from clash_traffic_monitor.guard import (
    GuardError,
    ProxyGuard,
    default_proxy_status,
    node_region,
    resolve_selection,
    selector_group_for_node,
)
try:
    from test_guard import FakeClient, FakeController, GuardTestBase
except ImportError:  # pragma: no cover - 直接以 tests.test_node_selection 运行时
    from tests.test_guard import FakeClient, FakeController, GuardTestBase


class RegionTests(unittest.TestCase):
    def test_chinese_and_english_regions(self) -> None:
        self.assertEqual(node_region("🇭🇰【亚洲】香港03丨直连"), "香港")
        self.assertEqual(node_region("日本03"), "日本")
        self.assertEqual(node_region("美国LA-优化-GPT"), "美国")
        self.assertEqual(node_region("OCI-US-Hy2"), "美国")
        self.assertEqual(node_region("JP-Tokyo-01"), "日本")
        self.assertEqual(node_region("SG-01"), "新加坡")
        self.assertEqual(node_region("台湾-优化"), "中国台湾")
        self.assertEqual(node_region("COMPATIBLE"), "")
        self.assertEqual(node_region("剩余流量：369.15 GB"), "")
        self.assertEqual(node_region("PLUS-NODE"), "")


class SelectionResolveTests(unittest.TestCase):
    def test_chain_to_actual_node(self) -> None:
        proxies = {
            "代理": {"type": "Selector", "all": ["自动选择", "手动选择", "DIRECT"], "now": "自动选择"},
            "自动选择": {"type": "URLTest", "all": ["日本03", "香港03"], "now": "香港03"},
            "手动选择": {"type": "Selector", "all": ["自动选择", "日本03", "DIRECT"], "now": "自动选择"},
            "日本03": {"type": "Shadowsocks"},
            "香港03": {"type": "Shadowsocks"},
        }
        info = resolve_selection(proxies, "代理")
        self.assertEqual(info.actual_node, "香港03")
        self.assertEqual(info.current, "自动选择")
        self.assertEqual(info.region, "香港")
        self.assertEqual(info.selection_mode, "auto")
        self.assertEqual(info.chain, ("代理", "自动选择", "香港03"))

    def test_manual_and_direct_modes(self) -> None:
        proxies = {
            "代理": {"type": "Selector", "all": ["自动选择", "手动选择", "DIRECT"], "now": "手动选择"},
            "手动选择": {"type": "Selector", "all": ["自动选择", "日本03", "DIRECT"], "now": "日本03"},
            "日本03": {"type": "Shadowsocks"},
        }
        info = resolve_selection(proxies, "代理")
        self.assertEqual(info.actual_node, "日本03")
        self.assertEqual(info.region, "日本")
        self.assertEqual(info.selection_mode, "manual")

        proxies["手动选择"]["now"] = "DIRECT"
        info = resolve_selection(proxies, "代理")
        self.assertEqual(info.actual_node, "DIRECT")
        self.assertEqual(info.selection_mode, "direct")

    def test_cycle_guarded(self) -> None:
        proxies = {
            "A": {"type": "Selector", "all": ["B"], "now": "B"},
            "B": {"type": "Selector", "all": ["A"], "now": "A"},
        }
        info = resolve_selection(proxies, "A")
        self.assertIn(info.actual_node, ("A", "B"))
        self.assertLessEqual(len(info.chain), 9)

    def test_selector_group_for_node(self) -> None:
        proxies = {
            "代理": {"type": "Selector", "all": ["自动选择", "手动选择", "DIRECT"], "now": "自动选择"},
            "手动选择": {"type": "Selector", "all": ["自动选择", "日本03", "DIRECT"], "now": "自动选择"},
            "日本03": {"type": "Shadowsocks"},
        }
        self.assertEqual(selector_group_for_node(proxies, "日本03"), ("手动选择", True))
        proxies["代理"]["now"] = "手动选择"
        self.assertEqual(selector_group_for_node(proxies, "日本03"), ("手动选择", False))
        proxies["代理"]["all"].append("日本03")
        self.assertEqual(selector_group_for_node(proxies, "日本03"), ("代理", False))
        self.assertEqual(selector_group_for_node(proxies, "不存在"), ("", False))


class ManagedProxiesClient(FakeClient):
    """带托管策略组结构的 FakeClient。"""

    def __init__(self, now: str = "自动选择", manual_now: str = "自动选择") -> None:
        super().__init__()
        self.group_now = {
            "代理": now,
            "手动选择": manual_now,
            "自动选择": "香港03",
        }
        self.nodes = ["日本03", "日本01", "美国01", "香港03"]
        self.delays = {"日本03": 220, "日本01": 380, "美国01": 460, "香港03": 240}

    def _proxies(self) -> dict[str, dict[str, Any]]:
        return {
            "代理": {
                "type": "Selector",
                "all": ["自动选择", "手动选择", "DIRECT"],
                "now": self.group_now.get("代理", "自动选择"),
            },
            "手动选择": {
                "type": "Selector",
                "all": ["自动选择", *self.nodes, "DIRECT"],
                "now": self.group_now.get("手动选择", "自动选择"),
            },
            "自动选择": {"type": "URLTest", "all": list(self.nodes), "now": self.group_now["自动选择"]},
            **{name: {"type": "Shadowsocks"} for name in self.nodes},
        }


class SelectionActionTests(GuardTestBase):
    def make_selection_guard(
        self, *, client: ManagedProxiesClient | None = None, preferred_region: str = ""
    ) -> tuple[ProxyGuard, ManagedProxiesClient, Path]:
        client = client or ManagedProxiesClient()
        config_path = self.tmp / "config.json"
        settings = resolve_settings(None)
        settings.data_dir = self.tmp
        settings.db_path = self.db_path
        settings.config_path = config_path
        settings.proxy = {"mode": "managed", "kernel_path": "", "preferred_region": preferred_region}
        guard = ProxyGuard(
            settings,
            self.storage,
            controller=FakeController(str(self.app_dir)),
            client_factory=lambda: client,
        )
        guard._clock = lambda: 1_800_000_000.0
        guard._monotonic = lambda: self.mono
        return guard, client, config_path

    def seed_delays(self) -> None:
        self.storage.add_node_delays(
            [
                ("日本03", "手动选择", 220),
                ("日本01", "手动选择", 380),
                ("美国01", "手动选择", 460),
                ("香港03", "手动选择", 240),
            ],
            at_ms=1_800_000_000_000,
        )

    def test_status_reports_actual_node_and_regions(self) -> None:
        guard, _client, _ = self.make_selection_guard()
        self.seed_delays()
        snap = guard.sample()
        self.assertEqual(snap["current_node"], "香港03")
        self.assertEqual(snap["current_region"], "香港")
        self.assertEqual(snap["selection_mode"], "auto")
        self.assertEqual(snap["current_status"], "online")
        self.assertEqual(snap["current_latency_ms"], 240)
        regions = {item["region"]: item for item in snap["regions"]}
        self.assertEqual(set(regions), {"日本", "美国", "香港"})
        self.assertEqual(regions["日本"]["count"], 2)
        self.assertEqual(regions["日本"]["best_ms"], 220)
        self.assertIn("preferred_region", default_proxy_status())

    def test_select_node_sets_parent_and_node(self) -> None:
        guard, client, _ = self.make_selection_guard()
        result = guard.select_node("日本01")
        self.assertEqual(result["group"], "手动选择")
        self.assertEqual(result["node"], "日本01")
        self.assertEqual(result["region"], "日本")
        self.assertEqual(
            client.selected,
            [("代理", "手动选择"), ("手动选择", "日本01")],
        )
        snap = guard.sample()
        self.assertEqual(snap["current_node"], "日本01")
        self.assertEqual(snap["selection_mode"], "manual")

    def test_select_region_picks_fastest_in_region(self) -> None:
        guard, client, _ = self.make_selection_guard()
        self.seed_delays()
        result = guard.select_region("日本")
        self.assertEqual(result["node"], "日本03")
        self.assertEqual(result["region"], "日本")
        self.assertEqual(client.selected[-1], ("手动选择", "日本03"))
        with self.assertRaises(GuardError):
            guard.select_region("火星")

    def test_preferred_region_applies_and_persists(self) -> None:
        guard, client, config_path = self.make_selection_guard()
        self.seed_delays()
        result = guard.set_preferred_region("日本")
        self.assertEqual(result["node"], "日本03")
        self.assertEqual(result["preferred_region"], "日本")
        self.assertEqual(client.selected[-1], ("手动选择", "日本03"))
        self.assertEqual(json.loads(config_path.read_text())["proxy"]["preferred_region"], "日本")
        snap = guard.sample()
        self.assertEqual(snap["current_node"], "日本03")
        self.assertEqual(snap["preferred_region"], "日本")
        self.assertEqual(snap["selection_mode"], "manual")

        # 已处于优先地区时不再重复切换
        client.selected.clear()
        self.assertIsNone(guard.apply_preferred_region())
        self.assertEqual(client.selected, [])

        # 清空优先地区后恢复内核自动选择
        guard.set_preferred_region("")
        self.assertEqual(client.selected[-1], ("代理", "自动选择"))
        self.assertEqual(json.loads(config_path.read_text())["proxy"]["preferred_region"], "")

    def test_preferred_region_fallback_when_no_healthy_node(self) -> None:
        guard, client, _ = self.make_selection_guard()
        self.storage.add_node_delays(
            [("日本03", "手动选择", -1), ("日本01", "手动选择", 5000)],
            at_ms=1_800_000_000_000,
        )
        guard.preferred_region = "日本"
        result = guard.apply_preferred_region(force=True)
        self.assertEqual(result["fallback"], True)
        self.assertEqual(result["reason"], "no_healthy_node")
        self.assertEqual(client.selected, [])

    def test_update_proxy_preference_preserves_other_keys(self) -> None:
        path = self.tmp / "config.json"
        path.write_text(json.dumps({"web_port": 9000, "proxy": {"mode": "managed", "kernel_path": "/x"}}))
        update_proxy_preference(path, "美国")
        data = json.loads(path.read_text())
        self.assertEqual(data["web_port"], 9000)
        self.assertEqual(data["proxy"], {"mode": "managed", "kernel_path": "/x", "preferred_region": "美国"})


if __name__ == "__main__":
    unittest.main()

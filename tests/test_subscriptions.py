from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from clash_traffic_monitor.config import ConfigError
from clash_traffic_monitor.subscriptions import (
    BLOCKED_SUBSCRIPTION,
    DIRECT_SUBSCRIPTION,
    UNKNOWN_SUBSCRIPTION,
    SubscriptionIndex,
    load_subscription_index,
)

PROFILES_YAML = """
current: uid-a
items:
  - uid: uid-a
    type: remote
    name: 订阅A
    file: a.yaml
    url: https://example.invalid/sub-a
  - uid: uid-b
    type: remote
    name: 订阅B
    file: b.yaml
  - uid: uid-merge
    type: merge
    name: 规则片段
    file: merge.yaml
  - uid: uid-escape
    type: remote
    name: 越界
    file: ../outside.yaml
  - uid: uid-missing
    type: remote
    name: 缺失
    file: not-there.yaml
  - uid: uid-local
    type: local
    name: 本地配置
    file: local.yaml
"""

A_YAML = """
proxies:
  - {name: 节点A1, type: ss, server: 127.0.0.1, port: 1, cipher: aes-128-gcm, password: x}
  - {name: 共享节点, type: ss, server: 127.0.0.1, port: 2, cipher: aes-128-gcm, password: x}
  - {name: "剩余流量：100 GB", type: ss, server: 127.0.0.1, port: 3, cipher: aes-128-gcm, password: x}
  - {name: "套餐到期：2027-01-01", type: ss, server: 127.0.0.1, port: 4, cipher: aes-128-gcm, password: x}
proxy-groups:
  - {name: A组, type: select, proxies: [节点A1, 共享节点]}
"""

B_YAML = """
proxies:
  - {name: 节点B1, type: trojan, server: 127.0.0.1, port: 5, password: x}
  - {name: 共享节点, type: trojan, server: 127.0.0.1, port: 6, password: x}
  - {name: Node-Case, type: trojan, server: 127.0.0.1, port: 7, password: x}
proxy-groups:
  - {name: B组, type: select, proxies: [节点B1, 共享节点]}
"""

LOCAL_YAML = """
proxies:
  - {name: 本地节点, type: direct}
proxy-groups:
  - {name: 本地组, type: select, proxies: [本地节点]}
"""


class SubscriptionIndexTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.dir = Path(self._tmp.name)
        profiles_dir = self.dir / "profiles"
        profiles_dir.mkdir()
        (self.dir / "profiles.yaml").write_text(PROFILES_YAML.strip(), encoding="utf-8")
        (profiles_dir / "a.yaml").write_text(A_YAML, encoding="utf-8")
        (profiles_dir / "b.yaml").write_text(B_YAML, encoding="utf-8")
        (profiles_dir / "local.yaml").write_text(LOCAL_YAML, encoding="utf-8")
        (profiles_dir / "merge.yaml").write_text("prepend-rules: []\n", encoding="utf-8")
        (self.dir / "outside.yaml").write_text("proxies: []\n", encoding="utf-8")

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_load_profiles_and_node_counts(self) -> None:
        idx = load_subscription_index(self.dir)
        names = [(p.name, p.is_current, len(p.nodes)) for p in idx.profiles]
        self.assertEqual(
            names,
            [
                ("订阅A", True, 2),
                ("订阅B", False, 3),
                ("本地配置", False, 1),
            ],
        )
        # merge 片段、越界路径、缺失文件、信息型占位节点都被排除
        self.assertNotIn("规则片段", names)
        self.assertNotIn("越界", names)
        self.assertNotIn("剩余流量：100 GB", {n for p in idx.profiles for n in p.nodes})

    def test_resolve_unique_nodes(self) -> None:
        idx = load_subscription_index(self.dir)
        self.assertEqual(idx.resolve("节点A1", ("节点A1", "A组")), ("节点A1", "A组", "订阅A"))
        self.assertEqual(idx.resolve("节点B1", ("节点B1", "B组")), ("节点B1", "B组", "订阅B"))
        self.assertEqual(idx.resolve("本地节点", ("本地节点",)), ("本地节点", "", "本地配置"))

    def test_resolve_duplicate_prefers_current_profile(self) -> None:
        idx = load_subscription_index(self.dir)
        self.assertEqual(idx.resolve("共享节点", ("共享节点",)), ("共享节点", "", "订阅A"))

    def test_resolve_duplicate_uses_chain_group_when_no_current(self) -> None:
        raw = PROFILES_YAML.replace("current: uid-a", "current: ''")
        (self.dir / "profiles.yaml").write_text(raw.strip(), encoding="utf-8")
        idx = load_subscription_index(self.dir)
        self.assertEqual(idx.resolve("共享节点", ("共享节点", "B组")), ("共享节点", "B组", "订阅B"))
        self.assertEqual(idx.resolve("共享节点", ("共享节点", "A组")), ("共享节点", "A组", "订阅A"))
        # 无法区分时按 profiles 顺序稳定落在订阅A
        self.assertEqual(idx.resolve("共享节点", ("共享节点",))[2], "订阅A")

    def test_resolve_case_insensitive_fallback(self) -> None:
        idx = load_subscription_index(self.dir)
        proxy_node, group, sub = idx.resolve("node-case", ("node-case", "B组"))
        self.assertEqual((proxy_node, group, sub), ("node-case", "B组", "订阅B"))

    def test_resolve_builtin_targets(self) -> None:
        idx = load_subscription_index(self.dir)
        self.assertEqual(idx.resolve("DIRECT", ("DIRECT",)), ("DIRECT", "", DIRECT_SUBSCRIPTION))
        self.assertEqual(idx.resolve("pass", ("pass",)), ("PASS", "", DIRECT_SUBSCRIPTION))
        self.assertEqual(idx.resolve("REJECT", ("REJECT",)), ("REJECT", "", BLOCKED_SUBSCRIPTION))
        self.assertEqual(idx.resolve("REJECT-DROP", ("REJECT-DROP",)), ("REJECT-DROP", "", BLOCKED_SUBSCRIPTION))

    def test_resolve_unknown_node_and_group_fallback(self) -> None:
        idx = load_subscription_index(self.dir)
        self.assertEqual(
            idx.resolve("新节点", ("新节点", "不存在的组")),
            ("新节点", "不存在的组", UNKNOWN_SUBSCRIPTION),
        )
        # 节点未收录，但策略链里出现订阅名：按订阅名兜底
        self.assertEqual(idx.resolve("新节点", ("新节点", "订阅B"))[2], "订阅B")
        # 节点未收录，但代理组属于某个订阅：按组兜底
        self.assertEqual(idx.resolve("新节点", ("新节点", "B组"))[2], "订阅B")
        # 空节点名回退为链头
        self.assertEqual(idx.resolve("", ("节点A1", "A组")), ("节点A1", "A组", "订阅A"))
        self.assertEqual(idx.resolve("", ()), ("未知节点", "", UNKNOWN_SUBSCRIPTION))

    def test_missing_profiles_file_returns_empty_index(self) -> None:
        other = self.dir / "empty-dir"
        other.mkdir()
        idx = load_subscription_index(other)
        self.assertIsInstance(idx, SubscriptionIndex)
        self.assertEqual(idx.profiles, ())
        self.assertEqual(idx.node_count, 0)

    def test_invalid_profiles_yaml_raises_config_error(self) -> None:
        (self.dir / "profiles.yaml").write_text("items: [unclosed", encoding="utf-8")
        with self.assertRaises(ConfigError):
            load_subscription_index(self.dir)

    def test_profiles_top_level_not_mapping(self) -> None:
        (self.dir / "profiles.yaml").write_text("- a\n- b\n", encoding="utf-8")
        with self.assertRaises(ConfigError):
            load_subscription_index(self.dir)

    def test_items_not_list(self) -> None:
        (self.dir / "profiles.yaml").write_text("current: x\nitems: nope\n", encoding="utf-8")
        with self.assertRaises(ConfigError):
            load_subscription_index(self.dir)

    def test_broken_profile_file_is_skipped(self) -> None:
        (self.dir / "profiles" / "b.yaml").write_text("proxies: [broken", encoding="utf-8")
        idx = load_subscription_index(self.dir)
        self.assertEqual([p.name for p in idx.profiles], ["订阅A", "本地配置"])


if __name__ == "__main__":
    unittest.main()

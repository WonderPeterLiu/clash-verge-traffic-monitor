"""config_gen（托管模式内核配置生成）测试。"""
from __future__ import annotations

import socket
import tempfile
import unittest
from pathlib import Path

import yaml

from clash_traffic_monitor.config import ConfigError
from clash_traffic_monitor.config_gen import (
    AUTO_GROUP,
    KERNEL_CONFIG_VERSION,
    MANUAL_GROUP,
    MIXED_PORT_START,
    PROXY_GROUP,
    SubscriptionProvider,
    build_kernel_config,
    find_controller_port,
    find_mixed_port,
    provider_name_for,
    read_kernel_info,
    validate_kernel_config,
    write_kernel_config,
)


def sub(name: str = "测试订阅", url: str = "https://example.test/sub.yaml") -> SubscriptionProvider:
    return SubscriptionProvider(name=name, url=url)


class PortTests(unittest.TestCase):
    def test_find_mixed_port_skips_occupied(self) -> None:
        # 动态取起始端口，避免与本机正在运行的托管内核争用固定端口
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as probe:
            probe.bind(("127.0.0.1", 0))
            start = min(probe.getsockname()[1], 65500)
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as blocker:
            blocker.bind(("127.0.0.1", start))
            blocker.listen(1)
            port = find_mixed_port(start, 2)
        self.assertEqual(port, start + 1)

    def test_find_mixed_port_invalid_start(self) -> None:
        with self.assertRaises(ConfigError):
            find_mixed_port(start=80)  # type: ignore[arg-type]

    def test_find_controller_port_in_range(self) -> None:
        port = find_controller_port()
        self.assertTrue(20000 <= port <= 45000)

    def test_provider_name_sanitized_and_deduped(self) -> None:
        # 非法字符全部替换为短横线，首尾剥掉
        self.assertEqual(provider_name_for("  我的订阅 01  ", 0), "01")
        self.assertEqual(provider_name_for("", 2), "sub-3")
        self.assertEqual(provider_name_for("abc/def ghi", 0), "abc-def-ghi")


class BuildConfigTests(unittest.TestCase):
    def test_shape_with_subscriptions(self) -> None:
        cfg = build_kernel_config(
            [sub("机场A"), sub("机场B")], mixed_port=7899, controller_port=23456, secret="s3cr3t"
        )
        self.assertEqual(cfg["mixed-port"], 7899)
        self.assertEqual(cfg["external-controller"], "127.0.0.1:23456")
        self.assertEqual(cfg["secret"], "s3cr3t")
        self.assertEqual(cfg["find-process-mode"], "always")
        self.assertEqual(cfg["profile"], {"store-selected": True})
        self.assertEqual(cfg["bind-address"], "127.0.0.1")
        self.assertFalse(cfg["allow-lan"])
        # 两个 provider（中文名清洗为 A/B）+ 三个策略组 + 兜底规则
        self.assertEqual(sorted(cfg["proxy-providers"]), ["A", "B"])
        names = [g["name"] for g in cfg["proxy-groups"]]
        self.assertEqual(names, [AUTO_GROUP, MANUAL_GROUP, PROXY_GROUP])
        self.assertEqual(cfg["proxy-groups"][2]["proxies"], [AUTO_GROUP, MANUAL_GROUP, "DIRECT"])
        self.assertTrue(any(str(r).startswith("MATCH,") for r in cfg["rules"]))
        self.assertEqual(validate_kernel_config(cfg), [])

    def test_no_subscriptions_falls_back_to_direct(self) -> None:
        cfg = build_kernel_config([], mixed_port=7899, controller_port=23456, secret="x")
        self.assertEqual(cfg["proxy-providers"], {})
        self.assertEqual(validate_kernel_config(cfg), [])

    def test_duplicate_names_deduped(self) -> None:
        cfg = build_kernel_config([sub("A"), sub("A")], mixed_port=7899, controller_port=23456, secret="x")
        self.assertEqual(sorted(cfg["proxy-providers"]), ["A", "A-2"])

    def test_invalid_ports_rejected(self) -> None:
        with self.assertRaises(ConfigError):
            build_kernel_config([], mixed_port=80, controller_port=23456, secret="x")
        with self.assertRaises(ConfigError):
            build_kernel_config([], mixed_port=7899, controller_port=23456, secret="")

    def test_validate_flags_problems(self) -> None:
        cfg = build_kernel_config([sub()], mixed_port=7899, controller_port=23456, secret="x")
        del cfg["secret"]
        cfg["find-process-mode"] = "off"
        errors = validate_kernel_config(cfg)
        self.assertEqual(len(errors), 2)
        self.assertTrue(any("secret" in e for e in errors))
        self.assertTrue(any("find-process-mode" in e for e in errors))


class WriteTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.kernel_dir = Path(self._tmp.name) / "kernel"

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_write_roundtrip_and_info(self) -> None:
        plan = write_kernel_config(
            self.kernel_dir, [sub("机场A")], mixed_port=7899, controller_port=23456, secret="s3cr3t"
        )
        self.assertEqual(plan.version, KERNEL_CONFIG_VERSION)
        self.assertEqual(plan.mixed_port, 7899)
        self.assertEqual(plan.provider_names, ["A"])
        cfg = yaml.safe_load(plan.path.read_text(encoding="utf-8"))
        self.assertEqual(cfg["mixed-port"], 7899)
        self.assertEqual(cfg["external-controller"], "127.0.0.1:23456")
        self.assertEqual(validate_kernel_config(cfg), [])
        # provider 路径必须位于工作目录内（mihomo v1.19.6+ 限制）
        for body in cfg["proxy-providers"].values():
            self.assertTrue(str(body["path"]).startswith("./providers/"))
        info = read_kernel_info(self.kernel_dir)
        assert info is not None
        self.assertEqual(info["version"], KERNEL_CONFIG_VERSION)
        self.assertEqual(info["mixed_port"], 7899)
        self.assertEqual(info["controller_port"], 23456)
        self.assertEqual(info["secret"], "s3cr3t")
        # 敏感文件权限 0600
        for path in (plan.path, plan.info_path):
            self.assertEqual(path.stat().st_mode & 0o777, 0o600)

    def test_write_generates_ports_and_secret(self) -> None:
        plan = write_kernel_config(self.kernel_dir, [])
        self.assertGreaterEqual(plan.mixed_port, MIXED_PORT_START)
        self.assertTrue(20000 <= plan.controller_port <= 45000)
        self.assertGreaterEqual(len(plan.secret), 20)
        self.assertIsNotNone(read_kernel_info(self.kernel_dir))

    def test_read_kernel_info_missing_or_broken(self) -> None:
        self.assertIsNone(read_kernel_info(self.kernel_dir))
        self.kernel_dir.mkdir(parents=True)
        (self.kernel_dir / "kernel-info.json").write_text("not-json", encoding="utf-8")
        self.assertIsNone(read_kernel_info(self.kernel_dir))


if __name__ == "__main__":
    unittest.main()

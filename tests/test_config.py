from __future__ import annotations

import json
import os
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

from clash_traffic_monitor import config
from clash_traffic_monitor.config import (
    ConfigError,
    candidate_clash_dirs,
    detect_clash_dir,
    discover_endpoints,
    load_app_config,
    normalize_controller,
    resolve_settings,
)


class ControllerNormalizationTests(unittest.TestCase):
    def test_variants(self) -> None:
        self.assertEqual(normalize_controller(":9097"), "http://127.0.0.1:9097")
        self.assertEqual(normalize_controller("0.0.0.0:9090"), "http://127.0.0.1:9090")
        self.assertEqual(normalize_controller("*:9090"), "http://127.0.0.1:9090")
        self.assertEqual(normalize_controller("[::1]:9097"), "http://[::1]:9097")
        self.assertEqual(normalize_controller("127.0.0.1:9097/"), "http://127.0.0.1:9097")
        self.assertEqual(normalize_controller("http://127.0.0.1:9097/"), "http://127.0.0.1:9097")
        self.assertEqual(normalize_controller("https://127.0.0.1:9443"), "https://127.0.0.1:9443")
        self.assertEqual(normalize_controller("unix:///tmp/mihomo.sock"), "unix:///tmp/mihomo.sock")
        # 空值/空白值无法形成可用地址
        self.assertIsNone(normalize_controller(None))
        self.assertIsNone(normalize_controller("   "))
        self.assertIsNone(normalize_controller(""))


class EndpointDiscoveryTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.dir = Path(self._tmp.name)
        self._patch = mock.patch.object(config, "_service_socket_candidates", return_value=[])
        self._patch.start()

    def tearDown(self) -> None:
        self._patch.stop()
        self._tmp.cleanup()

    def test_reads_tcp_controller_and_secret(self) -> None:
        (self.dir / "clash-verge.yaml").write_text(
            "external-controller: 127.0.0.1:9097\nsecret: top-secret-value\n", encoding="utf-8"
        )
        endpoints = discover_endpoints(self.dir)
        self.assertEqual(len(endpoints), 1)
        ep = endpoints[0]
        self.assertEqual((ep.kind, ep.address, ep.secret), ("http", "http://127.0.0.1:9097", "top-secret-value"))
        self.assertNotIn("top-secret-value", repr(ep))
        self.assertNotIn("top-secret-value", ep.display)

    def test_prefers_unix_socket_candidate(self) -> None:
        sock = self.dir / "verge.sock"
        sock.write_text("", encoding="utf-8")
        (self.dir / "config.yaml").write_text(
            f"external-controller-unix: {sock}\nexternal-controller: 127.0.0.1:9097\nsecret: s\n",
            encoding="utf-8",
        )
        endpoints = discover_endpoints(self.dir)
        self.assertEqual([e.kind for e in endpoints], ["unix", "http"])
        self.assertEqual(endpoints[0].address, str(sock))

    def test_explicit_controller_overrides(self) -> None:
        (self.dir / "clash-verge.yaml").write_text("external-controller: 127.0.0.1:9097\nsecret: file-secret\n", encoding="utf-8")
        endpoints = discover_endpoints(self.dir, explicit_controller=":9999", explicit_secret="cli-secret")
        self.assertEqual(len(endpoints), 1)
        self.assertEqual((endpoints[0].kind, endpoints[0].address, endpoints[0].secret), ("http", "http://127.0.0.1:9999", "cli-secret"))
        endpoints = discover_endpoints(self.dir, explicit_controller="unix:///tmp/x.sock")
        self.assertEqual((endpoints[0].kind, endpoints[0].address, endpoints[0].secret), ("unix", "/tmp/x.sock", "file-secret"))

    def test_corrupt_yaml_is_skipped(self) -> None:
        (self.dir / "clash-verge.yaml").write_text("external-controller: [broken", encoding="utf-8")
        (self.dir / "config.yaml").write_text("external-controller: :9090\n", encoding="utf-8")
        endpoints = discover_endpoints(self.dir)
        self.assertEqual([e.address for e in endpoints], ["http://127.0.0.1:9090"])

    def test_missing_controller_yields_no_endpoints(self) -> None:
        (self.dir / "clash-verge.yaml").write_text("mode: rule\n", encoding="utf-8")
        self.assertEqual(discover_endpoints(self.dir), [])


class ClashDirDetectionTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.dir = Path(self._tmp.name)

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_explicit_directory(self) -> None:
        (self.dir / "profiles.yaml").write_text("items: []\n", encoding="utf-8")
        self.assertEqual(detect_clash_dir(self.dir), self.dir.resolve())

    def test_explicit_missing_or_wrong_directory(self) -> None:
        with self.assertRaises(ConfigError):
            detect_clash_dir(self.dir / "nope")
        plain = self.dir / "plain"
        plain.mkdir()
        with self.assertRaises(ConfigError):
            detect_clash_dir(plain)

    def test_candidate_dirs_are_absolute_and_unique(self) -> None:
        dirs = candidate_clash_dirs()
        self.assertTrue(dirs)
        self.assertEqual(len(dirs), len(set(dirs)))
        self.assertTrue(all(d.is_absolute() for d in dirs))


class AppConfigTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.dir = Path(self._tmp.name)

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_missing_default_config_returns_empty(self) -> None:
        self.assertEqual(load_app_config(self.dir / "config.json"), {})
        with self.assertRaises(ConfigError):
            load_app_config(self.dir / "config.json", must_exist=True)

    def test_valid_config_resolves_relative_paths(self) -> None:
        path = self.dir / "config.json"
        path.write_text(
            json.dumps(
                {
                    "clash_dir": "./clash",
                    "controller": ":9097",
                    "poll_interval": 2,
                    "retention_days": 30,
                    "web_host": "127.0.0.1",
                    "web_port": 9000,
                    "process_matching": False,
                    "db_path": "./data/traffic.db",
                }
            ),
            encoding="utf-8",
        )
        cfg = load_app_config(path)
        self.assertEqual(cfg["clash_dir"], str((self.dir / "clash").resolve()))
        self.assertEqual(cfg["db_path"], str((self.dir / "data" / "traffic.db").resolve()))
        self.assertEqual(cfg["poll_interval"], 2.0)
        self.assertEqual(cfg["web_port"], 9000)
        self.assertFalse(cfg["process_matching"])
        self.assertEqual(cfg["controller"], ":9097")

    def test_empty_file_is_empty_mapping(self) -> None:
        path = self.dir / "config.json"
        path.write_text("  \n", encoding="utf-8")
        self.assertEqual(load_app_config(path), {})

    def test_invalid_json_and_shape(self) -> None:
        path = self.dir / "config.json"
        path.write_text("{bad", encoding="utf-8")
        with self.assertRaises(ConfigError):
            load_app_config(path)
        path.write_text("[1, 2]", encoding="utf-8")
        with self.assertRaises(ConfigError):
            load_app_config(path)

    def test_unknown_key_and_bad_types(self) -> None:
        path = self.dir / "config.json"
        for payload in (
            {"unknown_key": 1},
            {"web_port": "8787"},
            {"web_port": True},
            {"poll_interval": "fast"},
            {"retention_days": -1.5},
            {"process_matching": "yes"},
            {"db_path": ""},
            {"controller": 123},
        ):
            path.write_text(json.dumps(payload), encoding="utf-8")
            with self.assertRaises(ConfigError, msg=str(payload)):
                load_app_config(path)


class ResolveSettingsTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.dir = Path(self._tmp.name)
        self.clash = self.dir / "clash"
        self.clash.mkdir()
        (self.clash / "profiles.yaml").write_text("items: []\n", encoding="utf-8")
        self.env = mock.patch.dict(
            os.environ,
            {"CVTM_DATA_DIR": str(self.dir / "data"), "CVTM_CLASH_DIR": "", "CVTM_CONFIG": "", "CVTM_CONTROLLER": "", "CVTM_SECRET": ""},
            clear=False,
        )
        self.env.start()

    def tearDown(self) -> None:
        self.env.stop()
        self._tmp.cleanup()

    def test_defaults_and_cli_precedence(self) -> None:
        settings = resolve_settings(SimpleNamespace(clash_dir=str(self.clash), db=None))
        self.assertEqual(settings.data_dir, self.dir / "data")
        self.assertEqual(settings.db_path, self.dir / "data" / "traffic.db")
        self.assertEqual(settings.clash_dir, self.clash.resolve())
        self.assertEqual((settings.web_host, settings.web_port), ("127.0.0.1", 8787))
        self.assertEqual((settings.poll_interval, settings.retention_days), (1.0, 90))
        self.assertTrue(settings.process_matching)

        settings = resolve_settings(
            SimpleNamespace(
                clash_dir=str(self.clash),
                db=str(self.dir / "x.db"),
                interval=3.5,
                retention_days=0,
                host="127.0.0.1",
                port=9999,
                process_matching=False,
                controller=":9097",
            )
        )
        self.assertEqual(settings.db_path, self.dir / "x.db")
        self.assertEqual((settings.poll_interval, settings.retention_days, settings.web_port), (3.5, 0, 9999))
        self.assertFalse(settings.process_matching)
        self.assertEqual(settings.explicit_controller, ":9097")

    def test_app_config_file_used_when_default_exists(self) -> None:
        data_dir = self.dir / "data"
        data_dir.mkdir()
        (data_dir / "config.json").write_text(
            json.dumps({"poll_interval": 0.5, "web_port": 8888, "clash_dir": str(self.clash), "controller": ":9091"}),
            encoding="utf-8",
        )
        settings = resolve_settings(SimpleNamespace())
        self.assertEqual((settings.poll_interval, settings.web_port, settings.explicit_controller), (0.5, 8888, ":9091"))
        self.assertEqual(settings.clash_dir, self.clash.resolve())
        self.assertEqual(settings.config_path, data_dir / "config.json")

    def test_validation_errors(self) -> None:
        for kwargs in (
            {"clash_dir": str(self.clash), "interval": 0.1},
            {"clash_dir": str(self.clash), "interval": 61},
            {"clash_dir": str(self.clash), "retention_days": -1},
            {"clash_dir": str(self.clash), "port": 0},
            {"clash_dir": str(self.clash), "port": 70000},
            {"clash_dir": str(self.clash), "host": "  "},
            {"clash_dir": str(self.clash), "process_matching": "yes"},
            {"clash_dir": str(self.dir / "missing")},
        ):
            with self.assertRaises(ConfigError, msg=str(kwargs)):
                resolve_settings(SimpleNamespace(**kwargs))

    def test_explicit_secret_from_environment(self) -> None:
        with mock.patch.dict(os.environ, {"CVTM_SECRET": "env-secret"}):
            settings = resolve_settings(SimpleNamespace(clash_dir=str(self.clash)))
        self.assertEqual(settings.explicit_secret, "env-secret")


class GuardConfigTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.dir = Path(self._tmp.name)
        self.clash = self.dir / "clash"
        self.clash.mkdir()
        self.path = self.dir / "config.json"

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_valid_guard_block_is_normalized(self) -> None:
        self.path.write_text(
            json.dumps(
                {
                    "clash_dir": str(self.clash),
                    "guard": {
                        "enabled": False,
                        "interval": 5,
                        "online_probe": True,
                        "latency_threshold_ms": 100,
                        "probe_timeout_ms": 500,
                        "mixed_port": 65535,
                        "test_url": " http://cp.cloudflare.com/generate_204 ",
                        "selector_group": " 宝妈云 ",
                        "app_path": " /Applications/Clash Verge.app ",
                    },
                }
            ),
            encoding="utf-8",
        )
        cfg = load_app_config(self.path)
        self.assertEqual(
            cfg["guard"],
            {
                "enabled": False,
                "interval": 5.0,
                "online_probe": True,
                "latency_threshold_ms": 100,
                "probe_timeout_ms": 500,
                "mixed_port": 65535,
                "test_url": "http://cp.cloudflare.com/generate_204",
                "selector_group": "宝妈云",
                "app_path": "/Applications/Clash Verge.app",
            },
        )
        self.assertIsInstance(cfg["guard"]["interval"], float)

    def test_empty_guard_block_and_boundaries(self) -> None:
        self.path.write_text(json.dumps({"clash_dir": str(self.clash), "guard": {}}), encoding="utf-8")
        self.assertEqual(load_app_config(self.path)["guard"], {})
        for guard, expected in (
            ({"interval": 600}, {"interval": 600.0}),
            ({"latency_threshold_ms": 60000}, {"latency_threshold_ms": 60000}),
            ({"probe_timeout_ms": 30000}, {"probe_timeout_ms": 30000}),
            ({"mixed_port": 0}, {"mixed_port": 0}),
        ):
            self.path.write_text(json.dumps({"clash_dir": str(self.clash), "guard": guard}), encoding="utf-8")
            self.assertEqual(load_app_config(self.path)["guard"], expected)

    def test_guard_block_validation_errors(self) -> None:
        for guard_value in (
            "not-an-object",
            [],
            123,
            {"unknown": 1},
            {"enabled": "yes"},
            {"online_probe": 1},
            {"interval": "30"},
            {"interval": True},
            {"interval": 4.9},
            {"interval": 601},
            {"latency_threshold_ms": 99},
            {"latency_threshold_ms": 60001},
            {"latency_threshold_ms": 3000.5},
            {"latency_threshold_ms": "3000"},
            {"probe_timeout_ms": 499},
            {"probe_timeout_ms": 30001},
            {"probe_timeout_ms": True},
            {"mixed_port": -1},
            {"mixed_port": 65536},
            {"mixed_port": True},
            {"mixed_port": "7897"},
            {"test_url": ""},
            {"test_url": "ftp://example.com/204"},
            {"test_url": "www.gstatic.com/generate_204"},
            {"test_url": 123},
            {"selector_group": 1},
            {"selector_group": ["宝妈云"]},
            {"app_path": 1},
        ):
            self.path.write_text(
                json.dumps({"clash_dir": str(self.clash), "guard": guard_value}), encoding="utf-8"
            )
            with self.assertRaises(ConfigError, msg=str(guard_value)):
                load_app_config(self.path)

    def test_policy_block_validation_errors(self) -> None:
        for policy in (
            "not-an-object",
            [],
            {"unknown": 1},
            {"auto_ensure": "yes"},
            {"auto_fix": 1},
            {"respect_manual_stop": 0},
            {"fix_trigger": "fast"},
            {"fix_trigger": 1},
            {"bad_stable_seconds": -1},
            {"bad_stable_seconds": 3601},
            {"bad_stable_seconds": "90"},
            {"fix_cooldown_seconds": 29},
            {"fix_cooldown_seconds": 3601},
            {"fix_cooldown_seconds": True},
            {"max_fixes_per_hour": 0},
            {"max_fixes_per_hour": 21},
            {"max_fixes_per_hour": 2.5},
        ):
            self.path.write_text(
                json.dumps({"clash_dir": str(self.clash), "guard": {"policy": policy}}),
                encoding="utf-8",
            )
            with self.assertRaises(ConfigError, msg=str(policy)):
                load_app_config(self.path)

    def test_valid_policy_block_is_normalized(self) -> None:
        self.path.write_text(
            json.dumps(
                {
                    "clash_dir": str(self.clash),
                    "guard": {
                        "policy": {
                            "auto_ensure": False,
                            "auto_fix": False,
                            "fix_trigger": "never",
                            "bad_stable_seconds": 0,
                            "fix_cooldown_seconds": 30,
                            "max_fixes_per_hour": 20,
                            "respect_manual_stop": False,
                        }
                    },
                    "autostart": {"enabled": False},
                }
            ),
            encoding="utf-8",
        )
        cfg = load_app_config(self.path)
        self.assertEqual(
            cfg["guard"]["policy"],
            {
                "auto_ensure": False,
                "auto_fix": False,
                "fix_trigger": "never",
                "bad_stable_seconds": 0,
                "fix_cooldown_seconds": 30,
                "max_fixes_per_hour": 20,
                "respect_manual_stop": False,
            },
        )
        self.assertIsInstance(cfg["guard"]["policy"]["bad_stable_seconds"], float)
        self.assertIsInstance(cfg["guard"]["policy"]["max_fixes_per_hour"], int)
        self.assertEqual(cfg["autostart"], {"enabled": False})

    def test_autostart_block_validation_errors(self) -> None:
        for autostart in ("yes", [], {"unknown": 1}, {"enabled": "on"}):
            self.path.write_text(
                json.dumps({"clash_dir": str(self.clash), "autostart": autostart}),
                encoding="utf-8",
            )
            with self.assertRaises(ConfigError, msg=str(autostart)):
                load_app_config(self.path)



    def test_update_check_block_validation(self) -> None:
        self.path.write_text(
            json.dumps(
                {
                    "clash_dir": str(self.clash),
                    "update_check": {"enabled": False, "check_interval_hours": 12},
                }
            ),
            encoding="utf-8",
        )
        self.assertEqual(
            load_app_config(self.path)["update_check"],
            {"enabled": False, "check_interval_hours": 12},
        )
        for bad in (
            "off",
            [],
            {"enabled": 1},
            {"check_interval_hours": 0},
            {"check_interval_hours": 169},
            {"check_interval_hours": 2.5},
            {"unknown": 1},
        ):
            self.path.write_text(
                json.dumps({"clash_dir": str(self.clash), "update_check": bad}), encoding="utf-8"
            )
            with self.assertRaises(ConfigError, msg=str(bad)):
                load_app_config(self.path)


class GuardSettingsTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.dir = Path(self._tmp.name)
        self.clash = self.dir / "clash"
        self.clash.mkdir()
        (self.clash / "profiles.yaml").write_text("items: []\n", encoding="utf-8")
        self.env = mock.patch.dict(
            os.environ,
            {"CVTM_DATA_DIR": str(self.dir / "data"), "CVTM_CLASH_DIR": "", "CVTM_CONFIG": "", "CVTM_CONTROLLER": "", "CVTM_SECRET": ""},
            clear=False,
        )
        self.env.start()

    def tearDown(self) -> None:
        self.env.stop()
        self._tmp.cleanup()

    def test_guard_defaults(self) -> None:
        settings = resolve_settings(SimpleNamespace(clash_dir=str(self.clash), db=None))
        expected_guard = dict(config.GUARD_DEFAULTS)
        expected_guard["policy"] = dict(config.GUARD_POLICY_DEFAULTS)
        self.assertEqual(settings.guard, expected_guard)
        self.assertEqual(
            settings.guard,
            {
                "enabled": True,
                "interval": 30.0,
                "online_probe": True,
                "test_url": "https://www.gstatic.com/generate_204",
                "latency_threshold_ms": 3000,
                "probe_timeout_ms": 5000,
                "selector_group": "",
                "app_path": "",
                "mixed_port": 0,
                "delay_sample_interval": 300,
                "policy": {
                    "auto_ensure": True,
                    "auto_fix": True,
                    "fix_trigger": "slow",
                    "bad_stable_seconds": 90,
                    "fix_cooldown_seconds": 300,
                    "max_fixes_per_hour": 3,
                    "respect_manual_stop": True,
                },
            },
        )
        # 默认值为独立副本，修改不会污染全局默认
        settings.guard["interval"] = 99
        self.assertEqual(config.GUARD_DEFAULTS["interval"], 30.0)
        settings.guard["policy"]["auto_fix"] = False
        self.assertTrue(config.GUARD_POLICY_DEFAULTS["auto_fix"])

    def test_update_check_defaults_and_merge(self) -> None:
        settings = resolve_settings(SimpleNamespace(clash_dir=str(self.clash), db=None))
        self.assertEqual(settings.update_check, {"enabled": True, "check_interval_hours": 24})
        data_dir = self.dir / "data"
        data_dir.mkdir()
        (data_dir / "config.json").write_text(
            json.dumps({"clash_dir": str(self.clash), "update_check": {"enabled": False}}),
            encoding="utf-8",
        )
        settings = resolve_settings(SimpleNamespace(clash_dir=None, db=None))
        self.assertEqual(settings.update_check, {"enabled": False, "check_interval_hours": 24})
        # 默认值为独立副本
        settings.update_check["enabled"] = True
        self.assertTrue(config.UPDATE_CHECK_DEFAULTS["enabled"])

    def test_guard_file_block_merged_over_defaults(self) -> None:
        data_dir = self.dir / "data"
        data_dir.mkdir()
        (data_dir / "config.json").write_text(
            json.dumps(
                {
                    "clash_dir": str(self.clash),
                    "guard": {
                        "enabled": False,
                        "interval": 60,
                        "online_probe": False,
                        "latency_threshold_ms": 1500,
                        "probe_timeout_ms": 8000,
                        "selector_group": " 宝妈云 ",
                        "app_path": " /Applications/Clash Verge.app ",
                        "mixed_port": 7890,
                        "delay_sample_interval": 600,
                        "test_url": "http://cp.cloudflare.com/generate_204",
                    },
                }
            ),
            encoding="utf-8",
        )
        settings = resolve_settings(SimpleNamespace())
        guard = settings.guard
        self.assertFalse(guard["enabled"])
        self.assertEqual(guard["interval"], 60.0)
        self.assertFalse(guard["online_probe"])
        self.assertEqual(guard["latency_threshold_ms"], 1500)
        self.assertEqual(guard["probe_timeout_ms"], 8000)
        self.assertEqual(guard["selector_group"], "宝妈云")
        self.assertEqual(guard["app_path"], "/Applications/Clash Verge.app")
        self.assertEqual(guard["mixed_port"], 7890)
        self.assertEqual(guard["delay_sample_interval"], 600)
        self.assertEqual(guard["test_url"], "http://cp.cloudflare.com/generate_204")

    def test_partial_guard_block_keeps_other_defaults(self) -> None:
        data_dir = self.dir / "data"
        data_dir.mkdir()
        (data_dir / "config.json").write_text(
            json.dumps({"clash_dir": str(self.clash), "guard": {"interval": 45}}), encoding="utf-8"
        )
        guard = resolve_settings(SimpleNamespace()).guard
        self.assertEqual(guard["interval"], 45.0)
        self.assertTrue(guard["enabled"])
        self.assertTrue(guard["online_probe"])
        self.assertEqual(guard["latency_threshold_ms"], 3000)
        self.assertEqual(guard["mixed_port"], 0)
        self.assertEqual(guard["delay_sample_interval"], 300)

    def test_partial_policy_keeps_defaults_and_autostart(self) -> None:
        data_dir = self.dir / "data"
        data_dir.mkdir()
        (data_dir / "config.json").write_text(
            json.dumps(
                {
                    "clash_dir": str(self.clash),
                    "guard": {"policy": {"bad_stable_seconds": 120, "fix_trigger": "offline"}},
                    "autostart": {"enabled": True},
                }
            ),
            encoding="utf-8",
        )
        settings = resolve_settings(SimpleNamespace())
        policy = settings.guard["policy"]
        self.assertEqual(policy["bad_stable_seconds"], 120)
        self.assertEqual(policy["fix_trigger"], "offline")
        self.assertTrue(policy["auto_ensure"])
        self.assertTrue(policy["auto_fix"])
        self.assertEqual(policy["fix_cooldown_seconds"], 300)
        self.assertEqual(policy["max_fixes_per_hour"], 3)
        self.assertTrue(policy["respect_manual_stop"])
        self.assertEqual(settings.autostart, {"enabled": True})

class ProxyConfigTests(unittest.TestCase):
    """proxy 块：attached/managed 模式与 kernel_path 校验。"""

    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.dir = Path(self._tmp.name)
        self.path = self.dir / "config.json"

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def write(self, payload: dict) -> None:
        self.path.write_text(json.dumps(payload), encoding="utf-8")

    def test_defaults(self) -> None:
        self.write({"clash_dir": str(self.dir)})
        cfg = load_app_config(self.path)
        self.assertNotIn("proxy", cfg)  # 未配置时不出现，resolve_settings 落默认值

    def test_valid_managed_block_normalized(self) -> None:
        self.write({"proxy": {"mode": " managed ", "kernel_path": " /opt/mihomo "}})
        cfg = load_app_config(self.path)
        self.assertEqual(
            cfg["proxy"], {"mode": "managed", "kernel_path": "/opt/mihomo", "preferred_region": ""}
        )

    def test_attached_mode_accepted(self) -> None:
        self.write({"proxy": {"mode": "attached"}})
        cfg = load_app_config(self.path)
        self.assertEqual(cfg["proxy"], {"mode": "attached", "kernel_path": "", "preferred_region": ""})

    def test_invalid_mode_rejected(self) -> None:
        self.write({"proxy": {"mode": "fork"}})
        with self.assertRaises(ConfigError):
            load_app_config(self.path)

    def test_unknown_key_rejected(self) -> None:
        self.write({"proxy": {"tun": True}})
        with self.assertRaises(ConfigError):
            load_app_config(self.path)

    def test_kernel_path_type_rejected(self) -> None:
        self.write({"proxy": {"kernel_path": 123}})
        with self.assertRaises(ConfigError):
            load_app_config(self.path)

    def test_resolve_settings_merges_proxy(self) -> None:
        self.write({"proxy": {"mode": "managed"}})
        with mock.patch.dict(
            os.environ, {"CVTM_CONFIG": str(self.path), "CVTM_DATA_DIR": str(self.dir / "data")}, clear=False
        ):
            settings = resolve_settings(None)
        self.assertEqual(
            settings.proxy, {"mode": "managed", "kernel_path": "", "preferred_region": ""}
        )


if __name__ == "__main__":
    unittest.main()

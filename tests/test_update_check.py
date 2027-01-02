"""应用内更新检查（update_check）单元测试：版本比较、缓存、静默失败与开关。"""
from __future__ import annotations

import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from clash_traffic_monitor.config import MonitorSettings, __version__
from clash_traffic_monitor.storage import Storage
from clash_traffic_monitor.update_check import (
    UpdateChecker,
    fetch_latest_release,
    is_newer,
    parse_version,
)


class VersionCompareTests(unittest.TestCase):
    def test_parse_version(self) -> None:
        self.assertEqual(parse_version("v1.2.3"), (1, 2, 3))
        self.assertEqual(parse_version("1.0.0"), (1, 0, 0))
        self.assertEqual(parse_version("V2.0"), (2, 0))
        self.assertEqual(parse_version("1.2.3-beta.1"), (1, 2, 3))
        self.assertEqual(parse_version(""), ())
        self.assertEqual(parse_version(None), ())  # type: ignore[arg-type]
        self.assertEqual(parse_version("abc"), ())

    def test_is_newer(self) -> None:
        self.assertTrue(is_newer("1.0.1", "1.0.0"))
        self.assertTrue(is_newer("1.1", "1.0.9"))
        self.assertTrue(is_newer("v2.0.0", "1.9.9"))
        self.assertFalse(is_newer("1.0.0", "1.0.0"))
        self.assertFalse(is_newer("1.0", "1.0.0"))
        self.assertFalse(is_newer("0.9.9", "1.0.0"))
        self.assertFalse(is_newer("abc", "1.0.0"))
        self.assertFalse(is_newer("", "1.0.0"))


class UpdateCheckerTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.root = Path(self._tmp.name)
        self.storage = Storage(self.root / "traffic.db")
        self.addCleanup(self.storage.close)
        self.now = 1_800_000_000.0
        self.calls = 0
        self.release: dict | Exception = {
            "tag_name": "v9.9.9",
            "html_url": "https://github.com/WonderPeterLiu/clash-verge-traffic-monitor/releases/tag/v9.9.9",
            "published_at": "2027-01-02T00:00:00Z",
        }

    def make_checker(self, **cfg: object) -> UpdateChecker:
        settings = MonitorSettings(
            data_dir=self.root, db_path=self.root / "traffic.db", update_check=dict(cfg)
        )

        def fetcher() -> dict:
            self.calls += 1
            if isinstance(self.release, Exception):
                raise self.release
            return dict(self.release)  # type: ignore[arg-type]

        return UpdateChecker(settings, self.storage, fetcher=fetcher, clock=lambda: self.now)

    def test_detects_newer_release_and_caches(self) -> None:
        checker = self.make_checker()
        first = checker.check()
        self.assertTrue(first["ok"])
        self.assertTrue(first["has_update"])
        self.assertEqual(first["latest"], "9.9.9")
        self.assertEqual(first["current"], __version__)
        self.assertIn("/releases/tag/v9.9.9", first["url"])
        self.assertEqual(self.calls, 1)
        # 24 小时内再次检查走缓存
        second = checker.check()
        self.assertTrue(second["has_update"])
        self.assertEqual(self.calls, 1)
        # 新实例也能读到持久化缓存
        again = self.make_checker().check()
        self.assertTrue(again["has_update"])
        self.assertEqual(self.calls, 1)
        # 缓存过期后重新请求
        self.now += 24 * 3600 + 1
        checker.check()
        self.assertEqual(self.calls, 2)
        # force 绕过缓存
        checker.check(force=True)
        self.assertEqual(self.calls, 3)

    def test_same_or_older_release_has_no_update(self) -> None:
        self.release = {"tag_name": f"v{__version__}", "html_url": ""}
        result = self.make_checker().check()
        self.assertTrue(result["ok"])
        self.assertFalse(result["has_update"])
        self.assertEqual(result["latest"], __version__)

        self.release = {"tag_name": "v0.1.0", "html_url": ""}
        result = self.make_checker().check(force=True)
        self.assertTrue(result["ok"])
        self.assertFalse(result["has_update"])

    def test_fetch_failure_is_silent_and_cached(self) -> None:
        self.release = RuntimeError("网络不可用")
        checker = self.make_checker()
        result = checker.check()
        self.assertFalse(result["ok"])
        self.assertFalse(result["has_update"])
        self.assertIsNone(result["latest"])
        self.assertIn("网络不可用", result["error"])
        self.assertEqual(self.calls, 1)
        # 失败结果同样进入缓存，避免每次刷新都请求
        checker.check()
        self.assertEqual(self.calls, 1)

    def test_disabled_makes_no_request(self) -> None:
        checker = self.make_checker(enabled=False)
        result = checker.check()
        self.assertTrue(result["disabled"])
        self.assertFalse(result["has_update"])
        self.assertEqual(self.calls, 0)
        self.assertEqual(checker.cached()["enabled"], False)

    def test_unparseable_tag_is_error(self) -> None:
        self.release = {"tag_name": "latest", "html_url": ""}
        result = self.make_checker().check()
        self.assertFalse(result["ok"])
        self.assertIn("版本号", result["error"])

    def test_fetch_latest_release_parses_api_payload(self) -> None:
        payload = {
            "tag_name": "v1.2.0",
            "html_url": "https://example.test/release",
            "published_at": "2027-01-01T00:00:00Z",
            "name": "v1.2.0",
            "assets": [{"name": "a.zip"}],
        }

        class FakeResponse:
            def __enter__(self):
                return self

            def __exit__(self, *args):
                return False

            def read(self):
                import json

                return json.dumps(payload).encode("utf-8")

        captured = {}

        def fake_urlopen(request, timeout=None):
            captured["url"] = request.full_url
            captured["ua"] = request.get_header("User-agent")
            captured["timeout"] = timeout
            return FakeResponse()

        import clash_traffic_monitor.update_check as module

        original = module.urllib.request.urlopen
        module.urllib.request.urlopen = fake_urlopen  # type: ignore[assignment]
        try:
            data = fetch_latest_release(timeout=2.0)
        finally:
            module.urllib.request.urlopen = original  # type: ignore[assignment]
        self.assertEqual(data["tag_name"], "v1.2.0")
        self.assertEqual(data["html_url"], "https://example.test/release")
        self.assertIn("/releases/latest", captured["url"])
        self.assertIn("ClashTrafficMonitor/", captured["ua"])
        self.assertEqual(captured["timeout"], 2.0)


if __name__ == "__main__":
    unittest.main()

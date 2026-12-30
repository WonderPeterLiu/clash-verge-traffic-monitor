from __future__ import annotations

import unittest

from clash_traffic_monitor.normalize import (
    UNKNOWN_APP,
    UNKNOWN_SITE,
    normalize_app,
    normalize_site,
)


class NormalizeAppTests(unittest.TestCase):
    def test_macos_bundle_helper_folds_into_main_app(self) -> None:
        path = (
            "/Applications/Google Chrome.app/Contents/Frameworks/"
            "Google Chrome Framework.framework/Helpers/Google Chrome Helper.app/Contents/MacOS/Google Chrome Helper"
        )
        self.assertEqual(normalize_app(path, "Google Chrome Helper"), "Google Chrome")

    def test_macos_bundle_name_alias(self) -> None:
        self.assertEqual(
            normalize_app("/Applications/WeChat.app/Contents/MacOS/WeChat", "WeChat"),
            "WeChat",
        )
        self.assertEqual(
            normalize_app("/Applications/Visual Studio Code.app/Contents/MacOS/Electron", ""),
            "Visual Studio Code",
        )

    def test_windows_exe_strips_extension_and_uses_alias(self) -> None:
        self.assertEqual(normalize_app(r"C:\Program Files\Google\Chrome\Application\chrome.exe"), "Google Chrome")
        self.assertEqual(normalize_app(r"C:\Tools\MyTool.exe"), "MyTool")

    def test_process_name_only(self) -> None:
        self.assertEqual(normalize_app("", "node"), "Node.js")
        self.assertEqual(normalize_app(None, "DingTalk"), "DingTalk")

    def test_linux_path_and_appimage(self) -> None:
        self.assertEqual(normalize_app("/usr/local/bin/node"), "Node.js")
        self.assertEqual(normalize_app("/opt/Tools/MyApp.AppImage"), "MyApp")

    def test_unknown_and_dirty_input(self) -> None:
        self.assertEqual(normalize_app(None, None), UNKNOWN_APP)
        self.assertEqual(normalize_app("", ""), UNKNOWN_APP)
        self.assertEqual(normalize_app("/", ""), UNKNOWN_APP)
        self.assertEqual(normalize_app("/tmp/../", ""), UNKNOWN_APP)

    def test_no_user_path_leaks_and_length_capped(self) -> None:
        name = "A" * 120
        cleaned = normalize_app(f"/Users/alice/Applications/{name}.app/Contents/MacOS/{name}", "")
        self.assertEqual(cleaned, "A" * 64)
        self.assertNotIn("alice", cleaned)

    def test_control_characters_stripped(self) -> None:
        self.assertEqual(normalize_app("/tmp/My\x00App\x1f", ""), "My App")


class NormalizeSiteTests(unittest.TestCase):
    def test_url_strips_scheme_userinfo_path_query_and_port(self) -> None:
        self.assertEqual(
            normalize_site("https://User:pw@Example.COM:443/secret/path?token=abc#frag"),
            "example.com",
        )

    def test_host_with_port(self) -> None:
        self.assertEqual(normalize_site("example.com:443"), "example.com")
        self.assertEqual(normalize_site("example.com:abc"), UNKNOWN_SITE)

    def test_userinfo_without_scheme_stripped(self) -> None:
        self.assertEqual(normalize_site("user:pw@cdn.example.net"), "cdn.example.net")

    def test_ipv4_with_port_and_fallback(self) -> None:
        self.assertEqual(normalize_site("1.2.3.4:8080"), "1.2.3.4")
        self.assertEqual(normalize_site("", "104.18.1.1"), "104.18.1.1")
        self.assertEqual(normalize_site(None, "104.18.1.1"), "104.18.1.1")

    def test_ipv6_brackets(self) -> None:
        self.assertEqual(normalize_site("[2001:db8::1]:443"), "2001:db8::1")
        self.assertEqual(normalize_site("", "2001:DB8::1"), "2001:db8::1")

    def test_domain_preferred_over_sniff_and_ip(self) -> None:
        self.assertEqual(normalize_site("example.com", "104.18.1.1", "sniff.example.com"), "example.com")
        self.assertEqual(normalize_site("", "104.18.1.1", "sniff.example.com"), "sniff.example.com")
        self.assertEqual(normalize_site("1.2.3.4", "104.18.1.1", "sniff.example.com"), "sniff.example.com")

    def test_invalid_hosts_rejected(self) -> None:
        self.assertEqual(normalize_site("bad host.com"), UNKNOWN_SITE)
        self.assertEqual(normalize_site(".."), UNKNOWN_SITE)
        self.assertEqual(normalize_site(".leading.dot"), UNKNOWN_SITE)
        self.assertEqual(normalize_site("a" * 300 + ".com"), UNKNOWN_SITE)
        self.assertEqual(normalize_site(123), UNKNOWN_SITE)
        self.assertEqual(normalize_site("", "", ""), UNKNOWN_SITE)

    def test_trailing_dot_and_case_folded(self) -> None:
        self.assertEqual(normalize_site("CDN.Example.COM."), "cdn.example.com")


if __name__ == "__main__":
    unittest.main()

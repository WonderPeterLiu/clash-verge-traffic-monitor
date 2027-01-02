"""kernel_fetch（托管内核按需下载）测试：注入假 url_opener 与测试校验表。"""
from __future__ import annotations

import gzip
import hashlib
import os
import tempfile
import unittest
from pathlib import Path

from clash_traffic_monitor.kernel_fetch import (
    KernelFetchError,
    fetch_kernel,
    kernel_asset_url,
    kernel_arch,
    sha256_bytes,
)


def fake_hashes(gz_bytes: bytes, bin_bytes: bytes) -> dict[str, dict[str, str]]:
    return {
        "arm64": {
            "gz": sha256_bytes(gz_bytes),
            "bin": sha256_bytes(bin_bytes),
        }
    }


class FetchKernelTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.bin_dir = Path(self._tmp.name) / "bin"
        self.bin_bytes = b"#!/bin/mihomo-fake\n" + b"x" * 2048
        self.gz_bytes = gzip.compress(self.bin_bytes)
        self.hashes = fake_hashes(self.gz_bytes, self.bin_bytes)
        self.opener_calls: list[str] = []

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def opener(self, url: str) -> bytes:
        self.opener_calls.append(url)
        return self.gz_bytes

    def test_arch_mapping(self) -> None:
        self.assertEqual(kernel_arch("arm64"), "arm64")
        self.assertEqual(kernel_arch("x86_64"), "amd64")
        with self.assertRaises(KernelFetchError) as ctx:
            kernel_arch("sparc")
        self.assertEqual(ctx.exception.code, "unsupported_arch")

    def test_asset_url_shape(self) -> None:
        url = kernel_asset_url("arm64")
        self.assertIn("mihomo-darwin-arm64-v", url)
        self.assertTrue(url.endswith(".gz"))

    def test_fetch_downloads_verifies_and_chmods(self) -> None:
        dest = fetch_kernel(
            self.bin_dir, arch="arm64", url_opener=self.opener, hashes=self.hashes, retries=0
        )
        self.assertEqual(dest, self.bin_dir / "mihomo-arm64")
        self.assertTrue(dest.is_file())
        self.assertEqual(dest.read_bytes(), self.bin_bytes)
        self.assertEqual(dest.stat().st_mode & 0o777, 0o755)
        self.assertEqual(len(self.opener_calls), 1)

    def test_fetch_skips_existing_valid_binary(self) -> None:
        self.bin_dir.mkdir(parents=True)
        dest = self.bin_dir / "mihomo-arm64"
        dest.write_bytes(self.bin_bytes)
        os.chmod(dest, 0o755)
        result = fetch_kernel(
            self.bin_dir, arch="arm64", url_opener=self.opener, hashes=self.hashes
        )
        self.assertEqual(result, dest)
        self.assertEqual(self.opener_calls, [])  # 未发起下载

    def test_fetch_redownloads_when_existing_invalid(self) -> None:
        self.bin_dir.mkdir(parents=True)
        dest = self.bin_dir / "mihomo-arm64"
        dest.write_bytes(b"corrupted")
        result = fetch_kernel(
            self.bin_dir, arch="arm64", url_opener=self.opener, hashes=self.hashes
        )
        self.assertEqual(result.read_bytes(), self.bin_bytes)
        self.assertEqual(len(self.opener_calls), 1)

    def test_fetch_gz_sha_mismatch_no_retry(self) -> None:
        calls = {"n": 0}

        def bad_opener(_url: str) -> bytes:
            calls["n"] += 1
            return gzip.compress(b"tampered")

        with self.assertRaises(KernelFetchError) as ctx:
            fetch_kernel(
                self.bin_dir,
                arch="arm64",
                url_opener=bad_opener,
                hashes=self.hashes,
                retries=3,
                sleep_impl=lambda _s: None,
            )
        self.assertEqual(ctx.exception.code, "sha_mismatch")
        self.assertEqual(calls["n"], 1)  # 确定性失败不重试
        self.assertFalse((self.bin_dir / "mihomo-arm64").exists())
        # 无临时文件残留
        self.assertEqual(list(self.bin_dir.glob(".*.tmp")) if self.bin_dir.exists() else [], [])

    def test_fetch_retries_on_network_error_then_succeeds(self) -> None:
        attempts = {"n": 0}

        def flaky_opener(url: str) -> bytes:
            attempts["n"] += 1
            if attempts["n"] <= 2:
                raise OSError("network down")
            return self.gz_bytes

        dest = fetch_kernel(
            self.bin_dir,
            arch="arm64",
            url_opener=flaky_opener,
            hashes=self.hashes,
            retries=3,
            sleep_impl=lambda _s: None,
        )
        self.assertTrue(dest.is_file())
        self.assertEqual(attempts["n"], 3)

    def test_fetch_final_failure_alerts_and_raises(self) -> None:
        class StubAlerts:
            def __init__(self) -> None:
                self.calls: list[dict] = []

            def record(self, kind, level, title, message, **kwargs):
                self.calls.append(
                    {"kind": kind, "level": level, "title": title, "message": message, **kwargs}
                )
                return {"id": 1}

        alerts = StubAlerts()

        def broken_opener(_url: str) -> bytes:
            raise OSError("offline")

        with self.assertRaises(KernelFetchError) as ctx:
            fetch_kernel(
                self.bin_dir,
                arch="arm64",
                url_opener=broken_opener,
                hashes=self.hashes,
                retries=1,
                sleep_impl=lambda _s: None,
                alerts=alerts,
            )
        self.assertEqual(ctx.exception.code, "download_failed")
        errs = [c for c in alerts.calls if c["level"] == "err"]
        self.assertEqual(len(errs), 1)
        self.assertIn("kernel_path", errs[0]["message"])


if __name__ == "__main__":
    unittest.main()

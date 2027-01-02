"""托管代理模式（proxy.mode = "managed"）：mihomo 内核按需下载。

首次启用托管模式时从 mihomo GitHub Releases 下载内核（gz 包），
sha256 校验通过后解压到 `<数据目录>/kernel/bin/mihomo-<arch>`；
安装包本身不包含内核二进制（见 THIRD_PARTY_NOTICES.md 的合规说明）。
"""
from __future__ import annotations

import gzip
import hashlib
import logging
import os
import platform
import tempfile
import time
import urllib.request
from pathlib import Path
from typing import Any, Callable

from .config import KERNEL_SOURCE_URL, KERNEL_VERSION

logger = logging.getLogger(__name__)

KERNEL_DOWNLOAD_BASE = "https://github.com/MetaCubeX/mihomo/releases/download"

# platform.machine() → Release 资产架构名
_ARCH_MAP = {"x86_64": "amd64", "amd64": "amd64", "arm64": "arm64"}

# v1.19.17 各架构校验值（gz 包与解压后二进制），来源为官方 Release 附件实测
KERNEL_SHA256: dict[str, dict[str, str]] = {
    "arm64": {
        "gz": "c5f87073ad6b5c904d3e70365a8ea6f6f6621b7145cffad9001162cafe1842ef",
        "bin": "ddc3fae7940188c617850be2a875cb8b3d4c900aaa519e696a301d8029c51157",
    },
    "amd64": {
        "gz": "ed057bc272417ed604e95df66c41c07d8830ab15ca7b9908ae0fc2135d74df49",
        "bin": "7d1231c210980a9995e86b68b0891b31c7e558bf5402d571f7b80e8e5adbaee1",
    },
}


class KernelFetchError(RuntimeError):
    def __init__(self, message: str, *, code: str = "download_failed"):
        super().__init__(message)
        self.code = code


def kernel_arch(machine: str | None = None) -> str:
    """把 platform.machine() 映射到 Release 资产架构；不支持时报错。"""
    machine = (machine or platform.machine() or "").lower()
    arch = _ARCH_MAP.get(machine)
    if not arch:
        raise KernelFetchError(
            f"暂不支持该架构的内核下载：{machine}（可通过 proxy.kernel_path 手动指定内核）",
            code="unsupported_arch",
        )
    return arch


def kernel_asset_url(arch: str) -> str:
    return f"{KERNEL_DOWNLOAD_BASE}/{KERNEL_VERSION}/mihomo-darwin-{arch}-{KERNEL_VERSION}.gz"


def sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with open(path, "rb") as handle:
        for chunk in iter(lambda: handle.read(1 << 20), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _default_url_opener(url: str) -> bytes:
    request = urllib.request.Request(url, headers={"User-Agent": "clash-verge-traffic-monitor"})
    with urllib.request.urlopen(request, timeout=120) as response:  # noqa: S310 — 固定 GitHub 来源
        return response.read()


def _alert(alerts: Any, level: str, title: str, message: str, dedupe_key: str) -> None:
    if alerts is None:
        return
    try:
        alerts.record(
            "guard", level, title, message, dedupe_key=dedupe_key, cooldown_seconds=600.0
        )
    except Exception:  # noqa: BLE001
        logger.debug("写入内核下载提醒失败", exc_info=True)


def fetch_kernel(
    kernel_bin_dir: Path,
    *,
    arch: str | None = None,
    url_opener: Callable[[str], bytes] | None = None,
    hashes: dict[str, dict[str, str]] | None = None,
    retries: int = 2,
    retry_delay_seconds: float = 2.0,
    alerts: Any | None = None,
    sleep_impl: Callable[[float], None] = time.sleep,
) -> Path:
    """确保内核二进制就绪并返回路径；已存在且校验通过时跳过下载。

    url_opener 返回 URL 的字节内容（默认 urllib，测试注入假实现）；
    hashes 可注入测试校验表；sha256 不匹配不重试（确定性失败），网络错误按 retries 重试。
    """
    kernel_bin_dir = Path(kernel_bin_dir).expanduser()
    opener = url_opener or _default_url_opener
    arch = arch or kernel_arch()
    table = hashes or KERNEL_SHA256
    expected = table.get(arch)
    if not expected:
        raise KernelFetchError(f"没有 {arch} 架构的内核校验值（版本 {KERNEL_VERSION}）", code="unsupported_arch")

    dest = kernel_bin_dir / f"mihomo-{arch}"
    if dest.is_file() and sha256_file(dest) == expected["bin"]:
        logger.info("托管内核已存在且校验通过：%s", dest)
        return dest

    url = kernel_asset_url(arch)
    last_error: Exception | None = None
    for attempt in range(max(1, retries + 1)):
        if attempt and retry_delay_seconds > 0:
            sleep_impl(retry_delay_seconds)
        try:
            gz_bytes = opener(url)
            actual_gz = sha256_bytes(gz_bytes)
            if actual_gz != expected["gz"]:
                raise KernelFetchError(
                    f"内核下载包 sha256 不匹配（期望 {expected['gz'][:16]}…，实际 {actual_gz[:16]}…）",
                    code="sha_mismatch",
                )
            try:
                bin_bytes = gzip.decompress(gz_bytes)
            except OSError as exc:
                raise KernelFetchError(f"内核下载包解压失败：{exc}", code="bad_package") from exc
            actual_bin = sha256_bytes(bin_bytes)
            if actual_bin != expected["bin"]:
                raise KernelFetchError(
                    f"解压后内核 sha256 不匹配（期望 {expected['bin'][:16]}…，实际 {actual_bin[:16]}…）",
                    code="sha_mismatch",
                )

            kernel_bin_dir.mkdir(parents=True, exist_ok=True)
            fd, tmp_name = tempfile.mkstemp(dir=str(kernel_bin_dir), prefix=f".{dest.name}.", suffix=".tmp")
            try:
                with os.fdopen(fd, "wb") as handle:
                    handle.write(bin_bytes)
                os.chmod(tmp_name, 0o755)
                os.replace(tmp_name, dest)
            except BaseException:
                try:
                    os.unlink(tmp_name)
                except OSError:
                    pass
                raise
            logger.info("托管内核下载完成（%s，%s 字节）", dest, len(bin_bytes))
            return dest
        except KernelFetchError:
            raise  # 校验/解包类确定性失败不重试
        except Exception as exc:  # noqa: BLE001 — 网络类失败重试
            last_error = exc
            logger.warning("内核下载失败（第 %d 次）：%s", attempt + 1, exc)

    _alert(
        alerts,
        "err",
        "托管内核下载失败",
        f"mihomo {KERNEL_VERSION}（{arch}）下载失败：{last_error}。请检查网络后重试，"
        f"或手动下载后通过 proxy.kernel_path 指定。来源：{KERNEL_SOURCE_URL}",
        "kernel_fetch_failed",
    )
    raise KernelFetchError(f"内核下载失败：{last_error}", code="download_failed")

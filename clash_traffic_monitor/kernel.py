"""托管代理模式（proxy.mode = "managed"）：mihomo 内核子进程生命周期管理。

内核以独立子进程运行（独立可执行文件 + 独立进程组），本模块只负责：
启动 / 停止 / 崩溃重启与提醒；配置生成见 `config_gen.py`，下载见 `kernel_fetch.py`。
与内核的通信全部走 localhost 控制接口 REST API（与依附模式访问 Clash Verge 同构）。
"""
from __future__ import annotations

import logging
import os
import signal
import subprocess
import threading
import time
from pathlib import Path
from typing import Any, Callable

from .clash_api import ClashClient, ClashEndpoint
from .config import MonitorSettings
from .config_gen import KERNEL_CONFIG_VERSION, read_kernel_info
from .instance import SingleInstanceLock

logger = logging.getLogger(__name__)

KERNEL_LOCK_NAME = "kernel.lock"
KERNEL_LOG_NAME = "kernel.log"
KERNEL_LOG_MAX_BYTES = 1_000_000
KERNEL_LOG_BACKUPS = 2

# 崩溃重启退避参数（秒）
RESTART_BACKOFF_INITIAL = 1.0
RESTART_BACKOFF_MAX = 30.0
# 连续失败达到该次数时发一次「需人工介入」提醒
MAX_CONSECUTIVE_FAILURES = 3


class KernelError(RuntimeError):
    def __init__(self, message: str, *, code: str = "error"):
        super().__init__(message)
        self.code = code


class KernelManager:
    """mihomo 内核子进程的启动、健康检查、崩溃重启与停止（线程安全）。"""

    def __init__(
        self,
        settings: MonitorSettings,
        *,
        alerts: Any | None = None,
        binary_path: str | Path | None = None,
        client_factory: Callable[[ClashEndpoint], Any] | None = None,
        popen_factory: Callable[..., Any] | None = None,
        sigterm_impl: Callable[[int], None] | None = None,
        sigkill_impl: Callable[[int], None] | None = None,
        clock: Callable[[], float] = time.time,
        monotonic: Callable[[], float] = time.monotonic,
        sleep_impl: Callable[[float], None] = time.sleep,
    ):
        self.settings = settings
        self.alerts = alerts
        self.kernel_dir = Path(settings.data_dir).expanduser() / "kernel"
        self.config_path = self.kernel_dir / "config.yaml"
        self._binary_override = Path(binary_path).expanduser() if binary_path else None
        self._client_factory = client_factory or self._default_client
        self._popen = popen_factory or subprocess.Popen
        self._sigterm = sigterm_impl or self._default_sigterm
        self._sigkill = sigkill_impl or self._default_sigkill
        self._clock = clock
        self._monotonic = monotonic
        self._sleep_impl = sleep_impl

        # 行为参数（测试可覆盖）；默认 30 秒是为首次启动留出 mihomo 下载 geoip.metadb 的时间
        self.start_timeout_seconds = 30.0
        self.stop_timeout_seconds = 10.0
        self.health_poll_seconds = 0.25

        self._lock = threading.RLock()
        self._lock_obj: SingleInstanceLock | None = None
        self._process: Any | None = None
        self._auto_restart = False
        self._consecutive_failures = 0
        self._backoff = RESTART_BACKOFF_INITIAL
        self._next_retry_at = 0.0
        self._restarts = 0
        self._last_error: str | None = None
        self._info: dict[str, Any] = {}
        self._log_handle: Any | None = None

    # ------------------------------------------------------------------
    # 基础信息
    # ------------------------------------------------------------------

    @property
    def has_binary_override(self) -> bool:
        """binary_path 是否来自 proxy.kernel_path 手动指定（缺文件时不自动下载）。"""
        return self._binary_override is not None

    @property
    def binary_path(self) -> Path:
        if self._binary_override is not None:
            return self._binary_override
        import platform

        suffix = ".exe" if os.name == "nt" else ""
        return self.kernel_dir / "bin" / f"mihomo-{platform.machine()}{suffix}"

    def _load_info(self) -> dict[str, Any]:
        info = read_kernel_info(self.kernel_dir)
        if not info:
            raise KernelError("尚未生成内核配置，请先添加订阅或执行托管模式初始化", code="no_config")
        return info

    @staticmethod
    def _default_client(endpoint: ClashEndpoint) -> ClashClient:
        return ClashClient(endpoint)

    @staticmethod
    def _default_sigterm(pid: int) -> None:
        if os.name == "posix":
            try:
                os.killpg(os.getpgid(pid), signal.SIGTERM)
                return
            except (ProcessLookupError, PermissionError, OSError):
                pass
        os.kill(pid, signal.SIGTERM)

    @staticmethod
    def _default_sigkill(pid: int) -> None:
        if os.name == "posix":
            try:
                os.killpg(os.getpgid(pid), signal.SIGKILL)
                return
            except (ProcessLookupError, PermissionError, OSError):
                pass
        os.kill(pid, signal.SIGKILL)

    def _endpoint(self) -> ClashEndpoint:
        controller_port = int(self._info.get("controller_port") or 0)
        secret = str(self._info.get("secret") or "")
        return ClashEndpoint(
            kind="http", address=f"http://127.0.0.1:{controller_port}", secret=secret
        )

    def control_endpoint(self) -> ClashEndpoint:
        """托管内核的控制接口端点（读取 kernel-info.json，供 guard / 看板复用）。"""
        if not self._info:
            self._info = self._load_info()
        return self._endpoint()

    def managed_port(self) -> int | None:
        """托管内核的 mixed-port；尚未生成配置时返回 None。"""
        try:
            if not self._info:
                self._info = self._load_info()
        except KernelError:
            return None
        try:
            return int(self._info.get("mixed_port") or 0) or None
        except (TypeError, ValueError):
            return None

    def _rotate_kernel_log(self) -> Any:
        """启动前按 app.log 策略轮转 kernel.log，并返回追加句柄。"""
        log_path = self.kernel_dir / KERNEL_LOG_NAME
        self.kernel_dir.mkdir(parents=True, exist_ok=True)
        try:
            if log_path.is_file() and log_path.stat().st_size > KERNEL_LOG_MAX_BYTES:
                # 轮转：.2 -> 删除，.1 -> .2，当前 -> .1（同 app.log 策略）
                backup2 = self.kernel_dir / (KERNEL_LOG_NAME + ".2")
                backup1 = self.kernel_dir / (KERNEL_LOG_NAME + ".1")
                if backup2.exists():
                    backup2.unlink()
                if backup1.exists():
                    backup1.replace(backup2)
                log_path.replace(backup1)
            return open(log_path, "ab")
        except OSError:
            return None

    # ------------------------------------------------------------------
    # 启动 / 停止
    # ------------------------------------------------------------------

    def _check_lock(self) -> SingleInstanceLock:
        lock = SingleInstanceLock(self.settings.data_dir, name=KERNEL_LOCK_NAME)
        if not lock.acquire():
            holder = lock.holder_pid()
            raise KernelError(
                f"托管内核已在运行（pid {holder or '未知'}）", code="already_running"
            )
        return lock

    def start(self) -> dict[str, Any]:
        """启动内核子进程并等待 /version 就绪；返回状态摘要。"""
        with self._lock:
            lock = self._check_lock()
            self._lock_obj = lock
            try:
                return self._spawn_and_wait()
            except BaseException:
                self._release_locked()
                raise

    def _spawn_and_wait(self) -> dict[str, Any]:
        self._info = self._load_info()
        binary = self.binary_path
        if not binary.is_file():
            raise KernelError(
                f"内核不存在：{binary}。请先下载内核或通过 proxy.kernel_path 指定路径",
                code="kernel_missing",
            )
        if not os.access(binary, os.X_OK):
            raise KernelError(f"内核不可执行：{binary}", code="kernel_not_executable")

        self._log_handle = self._rotate_kernel_log()
        cmd = [str(binary), "-d", str(self.kernel_dir), "-f", str(self.config_path)]
        try:
            proc = self._popen(
                cmd,
                stdout=self._log_handle,
                stderr=subprocess.STDOUT,
                start_new_session=True,
            )
        except OSError as exc:
            raise KernelError(f"内核启动失败：{exc}", code="start_failed") from exc

        self._process = proc
        pid = getattr(proc, "pid", None)
        logger.info("托管内核已启动（pid %s，mixed-port %s）", pid, self._info.get("mixed_port"))
        deadline = self._monotonic() + self.start_timeout_seconds
        while self._monotonic() < deadline:
            if proc.poll() is not None:
                self._last_error = f"内核启动后立即退出（code {proc.returncode}）"
                self._process = None
                raise KernelError(self._last_error or "内核启动失败", code="start_failed")
            if self._healthy():
                self._auto_restart = True
                self._consecutive_failures = 0
                self._backoff = RESTART_BACKOFF_INITIAL
                return self.status()
            self._sleep_impl(self.health_poll_seconds)
        self._last_error = f"内核健康检查超时（{self.start_timeout_seconds:g} 秒）"
        self._stop_process()
        raise KernelError(self._last_error or "内核启动失败", code="start_timeout")

    def _healthy(self) -> bool:
        try:
            client = self._client_factory(self._endpoint())
            version = client.get_version()
            return bool(version)
        except Exception:  # noqa: BLE001 — 控制接口未就绪时持续轮询
            return False

    def stop(self, *, timeout: float | None = None) -> bool:
        """停止内核子进程并释放锁；返回是否成功终止。"""
        with self._lock:
            self._auto_restart = False
            stopped = self._stop_process(timeout=timeout)
            self._release_locked()
            if stopped:
                logger.info("托管内核已停止")
            return stopped

    def _stop_process(self, timeout: float | None = None) -> bool:
        proc = self._process
        self._process = None
        if proc is None:
            return True
        pid = getattr(proc, "pid", None)
        try:
            if proc.poll() is None and pid:
                self._sigterm(pid)
                deadline = self._monotonic() + (timeout or self.stop_timeout_seconds)
                while self._monotonic() < deadline:
                    if proc.poll() is not None:
                        break
                    self._sleep_impl(0.1)
                else:
                    if proc.poll() is None and pid:
                        self._sigkill(pid)
                proc.wait(timeout=2.0)
        except Exception:  # noqa: BLE001 — 进程可能已被外部终止
            logger.debug("停止内核时出现异常", exc_info=True)
        finally:
            self._close_log()
        return True

    def _close_log(self) -> None:
        if self._log_handle is not None:
            try:
                self._log_handle.close()
            except OSError:
                pass
            self._log_handle = None

    def _release_locked(self) -> None:
        lock = self._lock_obj
        if lock is not None:
            try:
                lock.release()
            except Exception:  # noqa: BLE001
                logger.debug("释放 kernel.lock 失败", exc_info=True)
            self._lock_obj = None

    # ------------------------------------------------------------------
    # 崩溃守护（供守护循环/独立线程周期调用）
    # ------------------------------------------------------------------

    def ensure_alive(self) -> bool:
        """内核崩溃后按指数退避自动重启；连续失败达到上限时发提醒。"""
        with self._lock:
            if not self._auto_restart:
                return self.is_running()
            if self.is_running() and self._healthy():
                if self._consecutive_failures:
                    self._consecutive_failures = 0
                    self._backoff = RESTART_BACKOFF_INITIAL
                return True
            if self._monotonic() < self._next_retry_at:
                return False
            try:
                self._close_log()
                prev_failures = self._consecutive_failures
                self._spawn_and_wait()
                self._restarts += 1
                if prev_failures:
                    self._alert(
                        "info", "托管内核已恢复", "mihomo 内核在多次失败后重新启动成功。", "kernel_recovered"
                    )
                self._consecutive_failures = 0
                self._backoff = RESTART_BACKOFF_INITIAL
                return True
            except KernelError as exc:
                self._consecutive_failures += 1
                self._last_error = str(exc)
                self._backoff = min(self._backoff * 2, RESTART_BACKOFF_MAX)
                self._next_retry_at = self._monotonic() + self._backoff
                if self._consecutive_failures >= MAX_CONSECUTIVE_FAILURES:
                    self._alert(
                        "err",
                        "托管内核启动失败",
                        f"mihomo 内核连续 {self._consecutive_failures} 次启动失败：{exc}。"
                        "代理不可用，请检查订阅与内核日志（kernel.log）后重试。",
                        "kernel_down",
                    )
                return False

    def _alert(self, level: str, title: str, message: str, dedupe_key: str) -> None:
        if self.alerts is None:
            return
        try:
            self.alerts.record(
                "guard", level, title, message, dedupe_key=dedupe_key, cooldown_seconds=600.0
            )
        except Exception:  # noqa: BLE001
            logger.debug("写入内核提醒失败", exc_info=True)

    # ------------------------------------------------------------------
    # 状态
    # ------------------------------------------------------------------

    def is_running(self) -> bool:
        proc = self._process
        return proc is not None and proc.poll() is None

    def status(self) -> dict[str, Any]:
        with self._lock:
            proc = self._process
            running = proc is not None and proc.poll() is None
            return {
                "running": running,
                "pid": proc.pid if running and proc is not None else None,
                "version": KERNEL_CONFIG_VERSION if running else None,
                "mixed_port": self._info.get("mixed_port"),
                "controller_port": self._info.get("controller_port"),
                "binary": str(self.binary_path),
                "restarts": self._restarts,
                "consecutive_failures": self._consecutive_failures,
                "last_error": self._last_error,
            }

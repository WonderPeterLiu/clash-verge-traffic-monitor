"""macOS 系统控制层：Clash Verge 应用/进程、系统代理、端口与联网探测。

设计要点：
- 仅使用标准库；PyObjC 在可用时用于优雅退出 Clash Verge（避免 Apple Events 授权弹窗）。
- 所有外部命令通过可注入的 runner 执行，便于单元测试。
- 关闭系统代理只处理指向 Clash 混合端口的 web / socks 项，保留服务器与端口字符串，幂等、可逆。
- 不修改 Clash Verge 的任何配置文件。
"""
from __future__ import annotations

import os
import re
import shlex
import shutil
import socket
import subprocess
import sys
import time
import urllib.request
from typing import Callable, Sequence

APP_NAME = "Clash Verge"
APP_CANDIDATES: tuple[str, ...] = (
    "/Applications/Clash Verge.app",
    "~/Applications/Clash Verge.app",
    "/Applications/Mihomo Party.app",
    "/Applications/ClashX Meta.app",
)
GUI_PROC_CANDIDATES: tuple[str, ...] = ("clash-verge", "mihomo-party", "ClashX Meta")
CORE_PROC_CANDIDATES: tuple[str, ...] = ("verge-mihomo", "mihomo", "clash")
CLASH_BUNDLE_IDS: tuple[str, ...] = (
    "io.github.clash-verge-rev.clash-verge-rev",
    "io.github.clash-verge-rev.clash-verge",
)
LOOPBACK_SERVERS = frozenset({"127.0.0.1", "localhost", "::1"})

Runner = Callable[[Sequence[str], float], "subprocess.CompletedProcess[str]"]


def _default_runner(command: Sequence[str], timeout: float) -> "subprocess.CompletedProcess[str]":
    args = list(command)
    try:
        return subprocess.run(
            args,
            capture_output=True,
            text=True,
            timeout=timeout,
            encoding="utf-8",
            errors="ignore",
        )
    except FileNotFoundError as exc:
        return subprocess.CompletedProcess(args, 127, "", str(exc))
    except subprocess.TimeoutExpired as exc:
        return subprocess.CompletedProcess(args, 124, "", str(exc))
    except OSError as exc:
        return subprocess.CompletedProcess(args, 126, "", str(exc))


class MacSystemController:
    """macOS 上的系统状态读取与受限操作集合。"""

    def __init__(
        self,
        *,
        app_path: str = "",
        gui_procs: Sequence[str] = GUI_PROC_CANDIDATES,
        core_procs: Sequence[str] = CORE_PROC_CANDIDATES,
        runner: Runner | None = None,
        networksetup: str | None = None,
        candidate_apps: Sequence[str] | None = None,
        search_bases: Sequence[str] | None = None,
    ):
        self._app_path = (app_path or "").strip()
        self._gui_procs = tuple(dict.fromkeys(gui_procs))
        self._core_procs = tuple(dict.fromkeys(core_procs))
        self._runner: Runner = runner or _default_runner
        self._networksetup = networksetup or shutil.which("networksetup") or "/usr/sbin/networksetup"
        self._candidate_apps = tuple(candidate_apps) if candidate_apps is not None else APP_CANDIDATES
        self._search_bases = tuple(search_bases) if search_bases is not None else ("/Applications", "~/Applications")

    # ------------------------------------------------------------------
    # 外部命令
    # ------------------------------------------------------------------

    def _exec(self, command: Sequence[str], timeout: float = 10.0) -> "subprocess.CompletedProcess[str]":
        return self._runner(list(command), float(timeout))

    def _stdout(self, command: Sequence[str], timeout: float = 10.0) -> str:
        result = self._exec(command, timeout)
        return result.stdout if result.returncode == 0 else ""

    # ------------------------------------------------------------------
    # Clash 客户端与进程
    # ------------------------------------------------------------------

    def find_clash_app(self) -> str:
        for candidate in self._candidate_apps:
            path = os.path.expanduser(candidate)
            if os.path.isdir(path):
                return path
        for base in self._search_bases:
            expanded = os.path.expanduser(base)
            if not os.path.isdir(expanded):
                continue
            try:
                names = sorted(os.listdir(expanded))
            except OSError:
                continue
            for name in names:
                if name.endswith(".app") and re.search(r"clash|mihomo", name, re.IGNORECASE):
                    return os.path.join(expanded, name)
        return ""

    @property
    def app_path(self) -> str:
        if self._app_path and os.path.isdir(self._app_path):
            return self._app_path
        self._app_path = self.find_clash_app()
        return self._app_path

    def process_running(self, names: Sequence[str]) -> bool:
        for name in names:
            if not name:
                continue
            result = self._exec(["pgrep", "-x", name], timeout=5.0)
            if result.returncode == 0:
                return True
        return False

    def gui_running(self) -> bool:
        return self.process_running(self._gui_procs)

    def core_running(self) -> bool:
        return self.process_running(self._core_procs)

    def _terminate_with_nsapp(self) -> bool:
        """在菜单栏应用进程内用 NSRunningApplication 温和退出 Clash Verge（无需 Apple Events 授权）。"""
        try:
            from AppKit import NSRunningApplication  # type: ignore
        except Exception:
            return False
        attempted = False
        try:
            for bundle_id in CLASH_BUNDLE_IDS:
                apps = NSRunningApplication.runningApplicationsWithBundleIdentifier_(bundle_id)
                for running in apps or []:
                    running.terminate()
                    attempted = True
        except Exception:
            return attempted
        return attempted

    def quit_gui(self, timeout: float = 8.0) -> None:
        """退出 Clash Verge GUI；不触碰 root 特权内核服务。"""
        if not self.gui_running():
            return
        used_nsapp = self._terminate_with_nsapp()
        grace = timeout / 2 if used_nsapp else 0.2
        deadline = time.monotonic() + max(0.2, grace)
        while time.monotonic() < deadline:
            if not self.gui_running():
                return
            time.sleep(0.2)
        for name in self._gui_procs:
            self._exec(["pkill", "-x", name], timeout=5.0)
        deadline = time.monotonic() + max(0.5, timeout / 2)
        while time.monotonic() < deadline:
            if not self.gui_running():
                return
            time.sleep(0.2)

    def start_app(self) -> bool:
        app = self.app_path
        if not app or not os.path.isdir(app):
            return False
        result = self._exec(["open", "-a", app], timeout=15.0)
        return result.returncode == 0

    # ------------------------------------------------------------------
    # 端口与联网探测
    # ------------------------------------------------------------------

    def port_listening(self, port: int, host: str = "127.0.0.1", timeout: float = 0.8) -> bool:
        if not isinstance(port, int) or port <= 0:
            return False
        sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        sock.settimeout(timeout)
        try:
            return sock.connect_ex((host, port)) == 0
        except OSError:
            return False
        finally:
            sock.close()

    def probe_online(
        self, host: str, port: int, test_url: str, timeout_ms: int = 5000
    ) -> tuple[int | None, int]:
        """经本地 HTTP 代理访问测试地址，返回 (HTTP 状态码, 耗时毫秒)；失败返回 (None, -1)。"""
        if ":" in host and not host.startswith("["):
            host = f"[{host}]"
        proxy_url = f"http://{host}:{int(port)}"
        start = time.monotonic()
        try:
            opener = urllib.request.build_opener(
                urllib.request.ProxyHandler({"http": proxy_url, "https": proxy_url})
            )
            request = urllib.request.Request(
                test_url, headers={"User-Agent": "clash-verge-traffic-monitor/proxy-guard"}
            )
            timeout = max(1.0, float(timeout_ms) / 1000.0)
            with opener.open(request, timeout=timeout) as response:
                code = int(response.status)
            return code, int((time.monotonic() - start) * 1000)
        except Exception:
            return None, -1

    # ------------------------------------------------------------------
    # 系统代理（networksetup）
    # ------------------------------------------------------------------

    def list_network_services(self) -> list[str]:
        out = self._stdout([self._networksetup, "-listallnetworkservices"], timeout=10.0)
        services: list[str] = []
        for line in out.splitlines():
            text = line.strip()
            if not text or text.startswith("*") or "denotes" in text.lower():
                continue
            services.append(text)
        return services

    def proxy_info(self, service: str, kind: str) -> tuple[bool, str, int]:
        """返回某网络服务的代理状态 (enabled, server, port)。kind 为 web / socksfirewall。"""
        out = self._stdout([self._networksetup, f"-get{kind}proxy", service], timeout=10.0)
        # 仅匹配行内空白：地域设置输出中空值行（如 "Server:"）后面紧跟下一行，不能用 \s 跨行
        enabled_match = re.search(r"^Enabled:[ \t]*(\S+)", out, re.M)
        server_match = re.search(r"^Server:[ \t]*(\S*)", out, re.M)
        port_match = re.search(r"^Port:[ \t]*(\S+)", out, re.M)
        enabled = bool(enabled_match and enabled_match.group(1) == "Yes")
        server = server_match.group(1) if server_match else ""
        port_text = port_match.group(1) if port_match else ""
        port = int(port_text) if port_text.isdigit() else 0
        return enabled, server, port

    def system_proxy_services(self, port: int) -> list[str]:
        """返回系统代理指向该 Clash 端口的已启用网络服务（去重，保持系统顺序）。"""
        if not isinstance(port, int) or port <= 0:
            return []
        matched: list[str] = []
        for service in self.list_network_services():
            for kind in ("web", "socksfirewall"):
                enabled, server, proxy_port = self.proxy_info(service, kind)
                if enabled and server in LOOPBACK_SERVERS and proxy_port == port:
                    if service not in matched:
                        matched.append(service)
                    break
        return matched

    def _proxy_targets(self, port: int) -> list[tuple[str, str]]:
        targets: list[tuple[str, str]] = []
        for service in self.list_network_services():
            for kind in ("web", "socksfirewall"):
                enabled, server, proxy_port = self.proxy_info(service, kind)
                if enabled and server in LOOPBACK_SERVERS and proxy_port == port:
                    targets.append((service, kind))
        return targets

    def disable_system_proxy(
        self, port: int, *, authorize: bool = True, auth_timeout: float = 120.0
    ) -> tuple[bool, str]:
        """关闭指向 Clash 端口的系统代理开关（保留 Server/Port 字符串，可逆）。

        先直接调用 networksetup；若权限不足且 authorize=True，再通过一次系统管理员授权执行。
        返回 (是否成功, 中文说明)。幂等：没有匹配项时直接成功。
        """
        targets = self._proxy_targets(port)
        if not targets:
            return True, "系统代理未指向 Clash 端口（无需改动）"
        commands = [
            [self._networksetup, "-setwebproxystate" if kind == "web" else "-setsocksfirewallproxystate", service, "off"]
            for service, kind in targets
        ]
        failed: list[tuple[str, str]] = []
        for (service, kind), command in zip(targets, commands):
            result = self._exec(command, timeout=15.0)
            if result.returncode != 0:
                failed.append((service, kind))
        remaining = self._proxy_targets(port)
        if not remaining:
            return True, self._closed_message(port, targets)
        if not authorize:
            return False, f"关闭系统代理失败（需要管理员权限）：{self._describe_targets(remaining)}"
        shell_cmd = " ; ".join(
            f"{shlex.quote(self._networksetup)} "
            f"{'-setwebproxystate' if kind == 'web' else '-setsocksfirewallproxystate'} "
            f"{shlex.quote(service)} off"
            for service, kind in targets
        )
        apple_payload = shell_cmd.replace("\\", "\\\\").replace('"', '\\"')
        script = f'do shell script "{apple_payload}" with administrator privileges'
        result = self._exec(["osascript", "-e", script], timeout=auth_timeout)
        if result.returncode != 0:
            stderr = (result.stderr or "").strip()
            if "cancel" in stderr.lower() or "-128" in stderr:
                return False, "已取消管理员授权，系统代理未更改（Clash Verge 保持运行）。"
            detail = stderr.splitlines()[-1][:160] if stderr else f"exit {result.returncode}"
            return False, f"关闭系统代理失败：{detail}"
        still = self.system_proxy_services(port)
        if still:
            return False, f"系统代理已执行关闭命令，但仍检测到指向 Clash 端口的服务：{'、'.join(still)}"
        return True, self._closed_message(port, targets)

    def enable_system_proxy(self, port: int, *, authorize: bool = True, auth_timeout: float = 120.0) -> tuple[bool, str]:
        """为所有网络服务开启指向 127.0.0.1:<port> 的系统代理（managed 模式专用）。

        写入 web / secure web / socksfirewall 三类代理（重复设置幂等）。
        权限不足时按 disable_system_proxy 的同一模式走系统管理员授权。
        返回 (是否成功, 中文说明)。
        """
        services = self.list_network_services()
        if not services:
            return False, "未找到任何网络服务，无法开启系统代理"
        commands: list[list[str]] = []
        for service in services:
            commands.append([self._networksetup, "-setwebproxy", service, "127.0.0.1", str(port)])
            commands.append([self._networksetup, "-setsecurewebproxy", service, "127.0.0.1", str(port)])
            commands.append([self._networksetup, "-setsocksfirewallproxy", service, "127.0.0.1", str(port)])
        failed: list[str] = []
        for command in commands:
            result = self._exec(command, timeout=15.0)
            if result.returncode != 0:
                failed.append(command[2])
        if not failed:
            return True, f"已开启系统代理：127.0.0.1:{port}（{len(services)} 个网络服务）"
        if not authorize:
            return False, f"开启系统代理失败（需要管理员权限）：{'、'.join(sorted(set(failed)))}"
        # 仅对失败的服务通过一次管理员授权重试全部三类命令
        retry_services = sorted(set(failed))
        parts: list[str] = []
        for service in retry_services:
            for flag in ("-setwebproxy", "-setsecurewebproxy", "-setsocksfirewallproxy"):
                parts.append(
                    f"{shlex.quote(self._networksetup)} {flag} {shlex.quote(service)} 127.0.0.1 {port}"
                )
        shell_cmd = " ; ".join(parts)
        apple_payload = shell_cmd.replace("\\", "\\\\").replace('"', '\\"')
        script = f'do shell script "{apple_payload}" with administrator privileges'
        result = self._exec(["osascript", "-e", script], timeout=auth_timeout)
        if result.returncode != 0:
            stderr = (result.stderr or "").strip()
            if "cancel" in stderr.lower() or "-128" in stderr:
                return False, "已取消管理员授权，系统代理未更改。"
            detail = stderr.splitlines()[-1][:160] if stderr else f"exit {result.returncode}"
            return False, f"开启系统代理失败：{detail}"
        return True, f"已开启系统代理：127.0.0.1:{port}（经管理员授权）"

    @staticmethod
    def _describe_targets(targets: Sequence[tuple[str, str]]) -> str:
        return "、".join(f"{service}/{kind}" for service, kind in targets)

    def _closed_message(self, port: int, targets: Sequence[tuple[str, str]]) -> str:
        closed = self._describe_targets(targets)
        return f"已关闭系统代理：{closed}（保留服务器与端口设置，可逆）"

    # ------------------------------------------------------------------
    # 环境要求
    # ------------------------------------------------------------------

    @staticmethod
    def is_supported() -> bool:
        return sys.platform == "darwin"

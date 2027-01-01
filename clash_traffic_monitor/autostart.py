"""开机自启：管理 macOS LaunchAgent（RunAtLoad，异常退出自动重启）。

仅管理本应用自己的 plist（``~/Library/LaunchAgents/<label>.plist``），
不触碰其他 LaunchAgent / LaunchDaemon，也不修改系统级配置。
"""
from __future__ import annotations

import logging
import plistlib
import subprocess
import sys
from pathlib import Path
from typing import Any, Callable

logger = logging.getLogger(__name__)

LABEL = "com.wonderpeterliu.clash-traffic-monitor"
PLIST_FILENAME = f"{LABEL}.plist"


class AutostartError(Exception):
    """开机自启管理错误，code 用于 CLI / 接口归因。"""

    def __init__(self, message: str, code: str = "error") -> None:
        super().__init__(message)
        self.code = code


def default_launchagents_dir(home: Path | None = None) -> Path:
    home = Path(home) if home is not None else Path.home()
    return home / "Library" / "LaunchAgents"


def plist_path(home: Path | None = None) -> Path:
    return default_launchagents_dir(home) / PLIST_FILENAME


def default_program_arguments() -> list[str]:
    """根据当前进程推断自启动命令（打包 app 指向自身二进制，源码运行指向 python -m）。"""
    if getattr(sys, "frozen", False):
        return [str(Path(sys.executable).resolve()), "app"]
    return [sys.executable, "-m", "clash_traffic_monitor", "app"]


def _run(
    cmd: list[str],
    *,
    runner: Callable[[list[str]], subprocess.CompletedProcess[str]] | None = None,
) -> tuple[bool, str]:
    if runner is not None:
        proc = runner(cmd)
    else:
        proc = subprocess.run(cmd, capture_output=True, text=True, timeout=10)
    output = ((proc.stdout or "") + (proc.stderr or "")).strip()
    return proc.returncode == 0, output


def _uid() -> int:
    import os

    return os.getuid()


def build_plist(program_arguments: list[str]) -> dict[str, Any]:
    """构造 LaunchAgent plist 内容（RunAtLoad + 异常退出重启）。"""
    return {
        "Label": LABEL,
        "ProgramArguments": [str(item) for item in program_arguments],
        "RunAtLoad": True,
        "KeepAlive": {"SuccessfulExit": False},
        "ProcessType": "Background",
        "LimitLoadToSessionType": "Aqua",
    }


def read_plist(home: Path | None = None) -> dict[str, Any] | None:
    path = plist_path(home)
    if not path.is_file():
        return None
    try:
        data = plistlib.loads(path.read_bytes())
    except Exception:  # noqa: BLE001
        return None
    return data if isinstance(data, dict) else None


def installed(home: Path | None = None) -> bool:
    return plist_path(home).is_file()


def loaded(
    home: Path | None = None,
    *,
    runner: Callable[[list[str]], subprocess.CompletedProcess[str]] | None = None,
) -> bool:
    ok, _ = _run(["/bin/launchctl", "print", f"gui/{_uid()}/{LABEL}"], runner=runner)
    return ok


def status(
    home: Path | None = None,
    *,
    runner: Callable[[list[str]], subprocess.CompletedProcess[str]] | None = None,
) -> dict[str, Any]:
    """返回 {installed, loaded, plist_path, label, program, valid}。"""
    path = plist_path(home)
    data = read_plist(home)
    program: list[str] = []
    if data is not None:
        raw = data.get("ProgramArguments")
        if isinstance(raw, list):
            program = [str(item) for item in raw]
    valid = bool(data) and bool(data.get("Label") == LABEL) and bool(program)
    is_installed = path.is_file()
    is_loaded = loaded(home, runner=runner) if is_installed else False
    return {
        "installed": is_installed,
        "loaded": is_loaded,
        "plist_path": str(path),
        "label": LABEL,
        "program": program,
        "valid": valid,
    }


def install(
    program_arguments: list[str] | None = None,
    *,
    home: Path | None = None,
    runner: Callable[[list[str]], subprocess.CompletedProcess[str]] | None = None,
) -> dict[str, Any]:
    """写入 plist 并 bootstrap 加载（已存在则覆盖重写）。"""
    args = list(program_arguments) if program_arguments else default_program_arguments()
    if not args or not all(str(item).strip() for item in args):
        raise AutostartError("启动命令不能为空", "bad_program")
    path = plist_path(home)
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(plistlib.dumps(build_plist(args), sort_keys=True))
    except OSError as exc:
        raise AutostartError(f"写入 LaunchAgent 失败：{exc}", "write_failed") from exc
    # 先卸载旧实例再加载，保证覆盖后配置生效
    _run(["/bin/launchctl", "bootout", f"gui/{_uid()}/{LABEL}"], runner=runner)
    ok, output = _run(["/bin/launchctl", "bootstrap", f"gui/{_uid()}", str(path)], runner=runner)
    if not ok:
        logger.warning("launchctl bootstrap 失败：%s", output)
    return {"installed": True, "loaded": loaded(home, runner=runner), "plist_path": str(path)}


def uninstall(
    *,
    home: Path | None = None,
    runner: Callable[[list[str]], subprocess.CompletedProcess[str]] | None = None,
) -> dict[str, Any]:
    """卸载并删除 plist；不存在时视为成功（幂等）。"""
    path = plist_path(home)
    if not path.is_file():
        return {"installed": False, "loaded": False, "plist_path": str(path)}
    _run(["/bin/launchctl", "bootout", f"gui/{_uid()}/{LABEL}"], runner=runner)
    try:
        path.unlink()
    except OSError as exc:
        raise AutostartError(f"删除 LaunchAgent 失败：{exc}", "delete_failed") from exc
    return {"installed": False, "loaded": False, "plist_path": str(path)}

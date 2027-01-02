"""命令行入口：run / collect / serve / app / doctor / export。"""
from __future__ import annotations

import argparse
import json
import logging
import os
import signal
import sys
import threading
import time
import webbrowser
from dataclasses import replace
from logging.handlers import RotatingFileHandler
from pathlib import Path
from typing import Any, Sequence

from .analytics import Analytics, AnalyticsError, render_report_csv, render_report_markdown, resolve_filters
from . import autostart as autostart_mod
from .clash_api import ClashAPIError, ClashClient
from .collector import Collector
from .config import (
    ConfigError,
    GUARD_DEFAULTS,
    MonitorSettings,
    __version__,
    discover_endpoints,
    resolve_settings,
)
from .config_gen import read_kernel_info
from .guard import GuardError, ProxyGuard
from .kernel import KernelError, KernelManager
from .instance import (
    APP_LOCK_NAME,
    COLLECTOR_LOCK_NAME,
    SingleInstanceLock,
    notify_show_request,
)
from .notifications import AlertCenter
from .profiles import ProfilesService
from .storage import Storage, StorageError, StorageStats
from .subscriptions import load_subscription_index
from .system_control import MacSystemController
from .update_check import UpdateChecker
from .web import WebServerError, create_server, dashboard_url, format_dashboard_url

logger = logging.getLogger(__name__)


# ---------------------------------------------------------------------------
# 参数解析
# ---------------------------------------------------------------------------


def _add_common_args(parser: argparse.ArgumentParser, *, clash: bool = True, db: bool = True) -> None:
    parser.add_argument("--config", metavar="FILE", help="JSON 应用配置文件（默认 <数据目录>/config.json）")
    if clash:
        parser.add_argument("--clash-dir", metavar="DIR", help="Clash Verge 配置目录（默认自动探测）")
    if db:
        parser.add_argument("--db", metavar="FILE", help="SQLite 数据库文件路径（默认 <数据目录>/traffic.db）")
    parser.add_argument("--retention-days", type=int, metavar="N", help="已结束记录的保留天数，0 表示不清理")


def _add_web_args(parser: argparse.ArgumentParser, *, open_browser: bool = True) -> None:
    parser.add_argument("--host", metavar="HOST", help="看板监听地址（默认 127.0.0.1）")
    parser.add_argument("--port", type=int, metavar="PORT", help="看板监听端口（默认 8787）")
    if open_browser:
        parser.add_argument("--open", action="store_true", default=False, help="启动后自动在浏览器打开看板")


def _add_collector_args(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("--interval", type=float, metavar="SEC", help="Clash 连接快照轮询间隔秒数（默认 1.0）")
    parser.add_argument("--controller", metavar="URL", help="显式指定控制接口，如 http://127.0.0.1:9097 或 unix:///path.sock")
    parser.add_argument(
        "--process-matching",
        action=argparse.BooleanOptionalAction,
        default=None,
        help="是否自动开启 find-process-mode=always 以识别本地应用（默认开启）",
    )


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="clash-traffic-monitor",
        description="基于 Clash Verge 的订阅 VPN 流量监控：仅记录连接与流量元数据，数据只存本机。",
    )
    parser.add_argument("--version", action="version", version=f"%(prog)s {__version__}")
    sub = parser.add_subparsers(dest="command", metavar="COMMAND")

    p_run = sub.add_parser("run", help="同时启动采集器与本地看板（推荐）")
    _add_common_args(p_run)
    _add_collector_args(p_run)
    _add_web_args(p_run)

    p_collect = sub.add_parser("collect", help="仅运行采集器（适合作为后台服务）")
    _add_common_args(p_collect)
    _add_collector_args(p_collect)

    p_serve = sub.add_parser("serve", help="仅启动本地看板，展示数据库中的历史数据")
    _add_common_args(p_serve, clash=False)
    _add_web_args(p_serve)

    p_app = sub.add_parser("app", help="以 macOS 菜单栏应用运行（采集 + 看板 + 菜单栏实时速率）")
    _add_common_args(p_app)
    _add_collector_args(p_app)
    app_start = p_app.add_mutually_exclusive_group()
    app_start.add_argument("--hidden", action="store_true", default=False, help="启动时只显示菜单栏图标，不自动弹出看板")
    app_start.add_argument("--window", action="store_true", default=False, help="启动时直接打开完整看板窗口（默认弹出菜单栏浮层）")

    p_proxy = sub.add_parser("proxy", help="代理守护：查看状态，手动开启/修复/关闭代理，查看节点与切换")
    proxy_sub = p_proxy.add_subparsers(dest="proxy_command", metavar="ACTION")

    p = proxy_sub.add_parser("status", help="检测一次并显示代理状态（只读，不写入数据库）")
    _add_common_args(p)
    p.add_argument("--json", action="store_true", default=False, help="以 JSON 输出完整状态")
    p.add_argument("--no-online", action="store_true", default=False, help="跳过经代理的联网探测")

    p = proxy_sub.add_parser("ensure", help="开启代理：必要时重启 Clash Verge 并等待系统代理指向 Clash 端口")
    _add_common_args(p)

    p = proxy_sub.add_parser("fix", help="修复节点：当前节点不可用时切换到同地区低延迟节点")
    _add_common_args(p)

    p = proxy_sub.add_parser("stop", help="关闭代理：关闭指向 Clash 端口的系统代理并退出 Clash Verge")
    _add_common_args(p)
    p.add_argument("--yes", action="store_true", default=False, help="确认关闭代理（不加此参数只提示，不做任何改动）")

    p = proxy_sub.add_parser("watch", help="持续检测代理状态并输出变化（Ctrl+C 停止；不自动执行任何操作）")
    _add_common_args(p)
    p.add_argument("--interval", type=float, metavar="SEC", help="检测间隔秒数（5-600，默认取 guard.interval）")

    p = proxy_sub.add_parser("nodes", help="列出当前策略组与节点（只读）")
    _add_common_args(p)
    p.add_argument("--group", metavar="GROUP", help="指定策略组（默认自动选择）")
    p.add_argument("--json", action="store_true", default=False, help="以 JSON 输出")

    p = proxy_sub.add_parser("delay", help="测量指定节点的延迟（只读）")
    _add_common_args(p)
    p.add_argument("node", metavar="NODE", help="节点名称")

    p = proxy_sub.add_parser("switch", help="手动切换策略组的当前节点")
    _add_common_args(p)
    p.add_argument("node", metavar="NODE", help="节点名称")
    p.add_argument("--group", metavar="GROUP", help="指定策略组（默认自动选择）")

    p_doctor = sub.add_parser("doctor", help="诊断配置、控制接口、订阅映射、代理守护与数据库")
    _add_common_args(p_doctor)
    p_doctor.add_argument("--controller", metavar="URL", help="显式指定控制接口进行检测")

    p_export = sub.add_parser("export", help="按条件导出连接明细 CSV")
    _add_common_args(p_export)
    p_export.add_argument("--range", dest="range_key", metavar="RANGE", help="1h / 6h / 24h / 7d / 30d / 90d / all")
    p_export.add_argument("--since", metavar="TIME", help="开始时间（ISO-8601 或 epoch 秒/毫秒）")
    p_export.add_argument("--until", metavar="TIME", help="结束时间（ISO-8601 或 epoch 秒/毫秒）")
    p_export.add_argument("--subscription", metavar="NAME", help="按订阅过滤")
    p_export.add_argument("--node", metavar="NAME", help="按代理节点过滤")
    p_export.add_argument("--site", metavar="DOMAIN", help="按网站/域名过滤")
    p_export.add_argument("--app", metavar="NAME", help="按应用/工具过滤")
    p_export.add_argument("--search", metavar="TEXT", help="在应用、网站、节点、订阅中搜索")
    p_export.add_argument("--sort", default="time", help="排序字段：time / upload / download / total（默认 time）")
    p_export.add_argument("--order", default="desc", help="排序方向：asc / desc（默认 desc）")
    p_export.add_argument("-o", "--output", metavar="FILE", default="-", help="输出 CSV 文件；默认输出到标准输出")

    p_report = sub.add_parser("report", help="生成日报 / 周报（自然日或自然周汇总，可输出 Markdown / CSV / JSON）")
    _add_common_args(p_report)
    p_report.add_argument("--period", choices=("day", "week"), default="day", help="day 日报（默认）/ week 周报（周一起始）")
    p_report.add_argument("--date", metavar="YYYY-MM-DD", help="基准日期（默认今天，按本地时区）")
    p_report.add_argument("--top", type=int, default=5, metavar="N", help="应用 / 网站 / 节点 TopN 条数（1-20，默认 5）")
    p_report.add_argument("--format", choices=("md", "csv", "json"), default="md", help="输出格式（默认 md）")
    p_report.add_argument("-o", "--output", metavar="FILE", default="-", help="输出文件；默认输出到标准输出")

    p_check_update = sub.add_parser("check-update", help="检查 GitHub 最新 Release 是否有新版本（只提示，不自动替换）")
    _add_common_args(p_check_update, clash=False)

    p_launchd = sub.add_parser("launchd", help="开机自启：安装 / 卸载 / 查看状态（macOS LaunchAgent）")
    launchd_sub = p_launchd.add_subparsers(dest="launchd_action")
    launchd_sub.add_parser("install", help="安装 LaunchAgent 并加载（登录时自启）")
    launchd_sub.add_parser("uninstall", help="卸载并删除 LaunchAgent")
    launchd_sub.add_parser("status", help="查看 LaunchAgent 安装与加载状态")
    return parser


# ---------------------------------------------------------------------------
# 命令实现
# ---------------------------------------------------------------------------


def _format_bytes(value: int | float) -> str:
    number = float(value or 0)
    units = ["B", "KB", "MB", "GB", "TB"]
    idx = 0
    while number >= 1024 and idx < len(units) - 1:
        number /= 1024
        idx += 1
    if idx == 0:
        return f"{int(number)} B"
    return f"{number:.1f} {units[idx]}"


def _install_signal_handlers() -> None:
    def handle(signum: int, frame: Any) -> None:  # noqa: ARG001
        raise KeyboardInterrupt

    for sig in (signal.SIGINT, signal.SIGTERM):
        try:
            signal.signal(sig, handle)
        except (ValueError, OSError):
            pass


def _collector_thread(collector: Collector, stop_event: threading.Event) -> None:
    try:
        collector.run(stop_event)
    except Exception:  # noqa: BLE001
        logger.exception("采集线程异常退出")


def _guard_thread(guard: ProxyGuard, stop_event: threading.Event) -> None:
    try:
        guard.run(stop_event)
    except Exception:  # noqa: BLE001
        logger.exception("代理守护线程异常退出")


def _create_guard(settings: MonitorSettings, storage: Storage, alerts: Any | None = None) -> ProxyGuard | None:
    """创建代理守护；平台不支持或初始化失败时返回 None（流量统计照常运行）。"""
    try:
        return ProxyGuard(settings, storage, alerts=alerts)
    except GuardError as exc:
        logger.warning("代理守护不可用，仅运行流量统计：%s", exc)
        return None


def _managed_kernel_startup(guard: ProxyGuard | None) -> None:
    """managed 模式：随 run/app 启动托管内核（失败仅提示，不阻断看板启动）。"""
    if guard is None or guard.kernel is None or guard.kernel.is_running():
        return
    prep_error = guard.prepare_managed_kernel()
    if prep_error:
        print(f"托管内核启动失败：{prep_error}", flush=True)
        return
    try:
        guard.kernel.start()
        print(f"托管内核已启动（mixed-port {guard.kernel.managed_port()}）。", flush=True)
    except KernelError as exc:
        print(f"托管内核启动失败：{exc}", flush=True)
    except Exception as exc:  # noqa: BLE001
        logger.warning("托管内核启动异常：%s", exc)


def _managed_kernel_shutdown(guard: ProxyGuard | None) -> None:
    """managed 模式退出联动：先停内核，再清除指向其端口的系统代理（幂等）。"""
    if guard is None or guard.kernel is None:
        return
    port = guard.kernel.managed_port()
    try:
        guard.kernel.stop()
    except Exception:  # noqa: BLE001
        logger.debug("停止托管内核失败", exc_info=True)
    if port:
        try:
            ok, message = MacSystemController().disable_system_proxy(port)
            if ok:
                print(f"已清除指向托管端口的系统代理（{port}）。", flush=True)
            else:
                logger.warning("清除系统代理失败：%s", message)
        except Exception:  # noqa: BLE001
            logger.debug("清除系统代理失败", exc_info=True)


def _create_profiles(
    settings: MonitorSettings, storage: Storage | None = None, alerts: Any | None = None
) -> ProfilesService | None:
    """创建订阅管理服务；Clash Verge 配置目录缺失时服务仍会返回 unavailable 状态。"""
    try:
        return ProfilesService(settings, storage=storage, alerts=alerts)
    except Exception as exc:  # noqa: BLE001
        logger.warning("订阅管理不可用：%s", exc)
        return None


def _create_alerts(settings: MonitorSettings, storage: Storage) -> AlertCenter:
    try:
        return AlertCenter(settings, storage)
    except Exception as exc:  # noqa: BLE001
        logger.warning("提醒模块初始化失败，使用默认设置：%s", exc)
        return AlertCenter(MonitorSettings(data_dir=settings.data_dir, db_path=settings.db_path), storage)


def _warn_if_public(settings: MonitorSettings) -> None:
    if settings.web_host not in ("127.0.0.1", "localhost", "::1"):
        logger.warning(
            "看板监听在非回环地址 %s，局域网内其他设备可能访问流量元数据，请确认网络安全",
            settings.web_host,
        )


def _acquire_collector_lock(settings: MonitorSettings) -> tuple[SingleInstanceLock | None, str]:
    """同一数据目录只允许一个采集实例（app / run / collect 共用 collector.lock）。"""
    lock = SingleInstanceLock(settings.data_dir, name=COLLECTOR_LOCK_NAME)
    if lock.acquire():
        return lock, ""
    holder = lock.holder_pid()
    pid_text = f"（pid {holder}）" if holder else ""
    return (
        None,
        f"采集器已在运行{pid_text}，未启动新的采集器；同一数据目录只允许一个采集实例。"
        "可继续使用已有实例，或先停止后再启动。",
    )


def cmd_collect(settings: MonitorSettings) -> int:
    if settings.clash_dir is None:
        raise ConfigError(
            "未找到 Clash Verge 配置目录。请确认已安装并运行 Clash Verge，"
            "或使用 --clash-dir / CVTM_CLASH_DIR 指定。"
        )
    lock, message = _acquire_collector_lock(settings)
    if lock is None:
        print(message, flush=True)
        return 1
    storage: Storage | None = None
    stop_event = threading.Event()
    try:
        storage = Storage(settings.db_path)
        try:
            Collector(settings, storage).run(stop_event)
        except KeyboardInterrupt:
            stop_event.set()
        finally:
            storage.close()
        return 0
    finally:
        lock.release()


def cmd_run(settings: MonitorSettings, *, open_browser: bool) -> int:
    lock, message = _acquire_collector_lock(settings)
    if lock is None:
        print(message, flush=True)
        return 1
    storage: Storage | None = None
    guard: ProxyGuard | None = None
    profiles: ProfilesService | None = None
    try:
        try:
            storage = Storage(settings.db_path)
            alerts = _create_alerts(settings, storage)
            guard = _create_guard(settings, storage, alerts)
            profiles = _create_profiles(settings, storage=storage, alerts=alerts)
            server = create_server(settings, storage, guard=guard, profiles=profiles, alerts=alerts)
        except Exception:
            if storage is not None:
                storage.close()
            raise
        collector = Collector(settings, storage)
        stop_event = threading.Event()
        thread = threading.Thread(target=_collector_thread, args=(collector, stop_event), name="collector", daemon=True)
        thread.start()
        guard_thread: threading.Thread | None = None
        if guard is not None:
            guard_thread = threading.Thread(
                target=_guard_thread, args=(guard, stop_event), name="guard", daemon=True
            )
            guard_thread.start()
        _managed_kernel_startup(guard)
        if profiles is not None:
            profiles.start_scheduler(stop_event)
        url = dashboard_url(settings)
        _warn_if_public(settings)
        print(f"流量看板已启动：{url}", flush=True)
        if guard is not None:
            state_desc = "监测已关闭（guard.enabled=false）" if not guard.enabled else f"每 {guard.interval:g} 秒检测一次，仅手动操作"
            print(f"代理守护：{state_desc}。", flush=True)
        if profiles is not None:
            auto_desc = "已开启（Clash Verge 未运行时生效）" if profiles.auto_update_enabled else "已关闭"
            print(f"订阅后台任务：自动更新{auto_desc}，每 {profiles.auto_update_check_interval:g} 秒检查一次。", flush=True)
        if settings.clash_dir is None:
            print("提示：尚未找到 Clash Verge 配置目录，看板先展示历史数据；采集线程会自动重试。", flush=True)
        print("按 Ctrl+C 停止采集与看板。", flush=True)
        if open_browser:
            threading.Timer(0.5, lambda: webbrowser.open(url)).start()
        try:
            server.serve_forever(poll_interval=0.4)
        except KeyboardInterrupt:
            pass
        finally:
            stop_event.set()
            if profiles is not None:
                profiles.stop_scheduler(timeout=2.0)
            if guard is not None:
                guard.wake()
            thread.join(timeout=6.0)
            if guard_thread is not None:
                guard_thread.join(timeout=3.0)
            if guard is not None:
                guard.wait_idle(timeout=4.0)
            _managed_kernel_shutdown(guard)
            server.server_close()
            storage.close()
            print("已停止。", flush=True)
        return 0
    finally:
        lock.release()


def cmd_serve(settings: MonitorSettings, *, open_browser: bool) -> int:
    storage = Storage(settings.db_path)
    profiles: ProfilesService | None = None
    stop_event = threading.Event()
    try:
        alerts = _create_alerts(settings, storage)
        profiles = _create_profiles(settings, storage=storage, alerts=alerts)
        server = create_server(settings, storage, profiles=profiles, alerts=alerts)
    except Exception:
        storage.close()
        raise
    if profiles is not None:
        profiles.start_scheduler(stop_event)
    url = dashboard_url(settings)
    _warn_if_public(settings)
    print(f"流量看板已启动（仅展示已有数据）：{url}", flush=True)
    if not storage.get_meta("collector_started_at"):
        print("提示：数据库中还没有采集记录，请另开终端运行 `clash-traffic-monitor run`。", flush=True)
    print("按 Ctrl+C 停止看板。", flush=True)
    if open_browser:
        threading.Timer(0.5, lambda: webbrowser.open(url)).start()
    try:
        server.serve_forever(poll_interval=0.4)
    except KeyboardInterrupt:
        pass
    finally:
        stop_event.set()
        if profiles is not None:
            profiles.stop_scheduler(timeout=2.0)
        server.server_close()
        storage.close()
        print("看板已停止。", flush=True)
    return 0


def _configure_app_logging(data_dir: Path) -> None:
    """打包后的 .app 没有终端输出，把日志同时写入数据目录的 app.log。"""
    try:
        data_dir.mkdir(parents=True, exist_ok=True)
        handler = RotatingFileHandler(
            data_dir / "app.log", maxBytes=1_000_000, backupCount=2, encoding="utf-8"
        )
    except OSError as exc:
        logger.warning("无法写入应用日志文件：%s", exc)
        return
    handler.setFormatter(
        logging.Formatter("%(asctime)s %(levelname)s %(name)s: %(message)s", datefmt="%Y-%m-%d %H:%M:%S")
    )
    logging.getLogger().addHandler(handler)


def cmd_app(settings: MonitorSettings, *, hidden: bool = False, start_window: bool = False) -> int:
    """macOS 菜单栏应用：进程内运行采集器、本地看板与菜单栏壳。"""
    if sys.platform != "darwin":
        raise ConfigError("app 子命令仅支持 macOS；其他平台请使用 run 子命令，在浏览器查看看板。")
    if getattr(sys, "frozen", False):
        _configure_app_logging(settings.data_dir)
    lock = SingleInstanceLock(settings.data_dir, name=APP_LOCK_NAME)
    if not lock.acquire():
        holder = lock.holder_pid()
        notified = notify_show_request(holder) if holder and holder != os.getpid() else False
        if notified:
            print("应用已在运行，已请求显示看板。", flush=True)
        else:
            print("应用已在运行，请在菜单栏中打开看板。", flush=True)
        return 0
    collector_lock, message = _acquire_collector_lock(settings)
    if collector_lock is None:
        lock.release()
        print(message, flush=True)
        return 1

    storage: Storage | None = None
    server: Any = None
    collector_thread: threading.Thread | None = None
    guard: ProxyGuard | None = None
    guard_thread: threading.Thread | None = None
    profiles: ProfilesService | None = None
    alerts: AlertCenter | None = None
    web_thread: threading.Thread | None = None
    stop_event = threading.Event()
    show_event = threading.Event()
    cleaned = False

    def cleanup() -> None:
        nonlocal cleaned
        if cleaned:
            return
        cleaned = True
        stop_event.set()
        if profiles is not None:
            profiles.stop_scheduler(timeout=2.0)
        if guard is not None:
            guard.wake()
        if collector_thread is not None:
            collector_thread.join(timeout=8.0)
        if guard_thread is not None:
            guard_thread.join(timeout=3.0)
        if guard is not None:
            guard.wait_idle(timeout=4.0)
        _managed_kernel_shutdown(guard)
        if server is not None:
            try:
                server.shutdown()
            except Exception:  # noqa: BLE001
                pass
            try:
                server.server_close()
            except Exception:  # noqa: BLE001
                pass
        if web_thread is not None:
            web_thread.join(timeout=3.0)
        if storage is not None:
            try:
                storage.close()
            except Exception:  # noqa: BLE001
                pass
        collector_lock.release()
        lock.release()

    try:
        from . import menubar

        run_settings = replace(settings, web_host="127.0.0.1", web_port=0)
        storage = Storage(run_settings.db_path)
        alerts = _create_alerts(run_settings, storage)
        guard = _create_guard(run_settings, storage, alerts)
        profiles = _create_profiles(run_settings, storage=storage, alerts=alerts)
        server = create_server(run_settings, storage, guard=guard, profiles=profiles, alerts=alerts)
        port = int(server.server_address[1])
        url = format_dashboard_url("127.0.0.1", port)
        collector = Collector(run_settings, storage)
        collector_thread = threading.Thread(
            target=_collector_thread, args=(collector, stop_event), name="collector", daemon=True
        )
        collector_thread.start()
        if guard is not None:
            guard_thread = threading.Thread(
                target=_guard_thread, args=(guard, stop_event), name="guard", daemon=True
            )
            guard_thread.start()
        _managed_kernel_startup(guard)
        if profiles is not None:
            profiles.start_scheduler(stop_event)
        web_thread = threading.Thread(
            target=server.serve_forever, kwargs={"poll_interval": 0.3}, name="web", daemon=True
        )
        web_thread.start()

        def guard_status_provider() -> dict[str, Any]:
            if guard is None:
                return {}
            return guard.status(include_events=False)

        def guard_action(kind: str) -> tuple[bool, str]:
            if guard is None:
                return False, "当前环境不支持代理守护（仅 macOS 可用）"
            if kind == "check":
                guard.request_check()
                return True, "已请求重新检测代理状态"
            labels = {"ensure": "开启代理", "fix": "修复节点", "stop": "关闭代理"}
            try:
                guard.start_action(kind, confirm=(kind == "stop"), source="menubar")
            except GuardError as exc:
                return False, str(exc)
            return True, f"已开始{labels.get(kind, kind)}…"

        previous_handlers: dict[int, Any] = {}

        def _handle_stop(signum: int, frame: Any) -> None:  # noqa: ARG001
            stop_event.set()

        def _handle_show(signum: int, frame: Any) -> None:  # noqa: ARG001
            show_event.set()

        for sig, handler in ((signal.SIGINT, _handle_stop), (signal.SIGTERM, _handle_stop)):
            try:
                previous_handlers[sig] = signal.signal(sig, handler)
            except (ValueError, OSError):
                pass
        if hasattr(signal, "SIGUSR1"):
            try:
                previous_handlers[signal.SIGUSR1] = signal.signal(signal.SIGUSR1, _handle_show)
            except (ValueError, OSError):
                pass

        def consume_show() -> bool:
            if show_event.is_set():
                show_event.clear()
                return True
            return False

        print(f"菜单栏应用已启动（本地看板：{url}）；再次运行本命令会唤起看板。", flush=True)
        if settings.clash_dir is None:
            print("提示：尚未找到 Clash Verge 配置目录，看板先展示历史数据；采集线程会自动重试。", flush=True)
        try:
            menubar.run_app(
                url=url,
                status_provider=collector.snapshot_state,
                quit_callback=cleanup,
                stop_requested=stop_event.is_set,
                consume_show_request=consume_show,
                wake_callback=collector.request_rediscover,
                guard_status_provider=guard_status_provider,
                guard_action=guard_action,
                alert_provider=alerts.menubar_summary if alerts is not None else None,
                autostart_provider=autostart_mod.status,
                autostart_toggle=lambda: _toggle_autostart(),
                show_on_start=not hidden and not start_window,
                show_window_on_start=start_window,
            )
        except menubar.MenubarError as exc:
            print(f"错误：{exc}", file=sys.stderr)
            return 1
        finally:
            cleanup()
            for sig, handler in previous_handlers.items():
                try:
                    signal.signal(sig, handler)
                except (ValueError, OSError):
                    pass
        return 0
    finally:
        cleanup()


def cmd_doctor(settings: MonitorSettings) -> int:
    print("Clash Verge 流量监控 · 环境诊断")
    print(f"  应用版本        : {__version__}")
    print(f"  Python          : {sys.version.split()[0]}")
    print(f"  数据目录        : {settings.data_dir}")
    print(f"  SQLite 数据库   : {settings.db_path}")
    config_desc = f"{settings.config_path}" if settings.config_path and settings.config_path.exists() else "未使用（可选）"
    print(f"  应用配置        : {config_desc}")
    print(f"  保留策略        : {settings.retention_days} 天" if settings.retention_days else "  保留策略        : 不自动清理")

    ok = True
    print("\n[1] Clash Verge 配置")
    if settings.clash_dir is None:
        print("  ✗ 未找到 Clash Verge 配置目录；可用 --clash-dir 或 CVTM_CLASH_DIR 指定")
        print("  ✗ 无法继续检测控制接口与订阅映射")
        _print_storage_stats(settings)
        return 1
    print(f"  配置目录        : {settings.clash_dir}")
    found = [name for name in ("clash-verge.yaml", "config.yaml", "profiles.yaml") if (settings.clash_dir / name).is_file()]
    print(f"  配置文件        : {', '.join(found) if found else '（未找到已知配置文件）'}")

    print("\n[2] 订阅与节点映射")
    try:
        index = load_subscription_index(settings.clash_dir)
        if index.profiles:
            print(f"  已加载订阅      : {len(index.profiles)} 个，识别代理节点 {index.node_count} 个")
            for profile in index.profiles:
                marker = "当前" if profile.is_current else "历史"
                print(f"    - {profile.name}（{marker}，{len(profile.nodes)} 个节点）")
        else:
            print("  ! 未读取到 remote/local 订阅；代理节点将归入“未识别订阅”")
    except ConfigError as exc:
        print(f"  ✗ 读取订阅映射失败：{exc}")

    print("\n[3] Clash 控制接口")
    working: tuple[ClashClient, str, dict[str, Any]] | None = None
    try:
        endpoints = discover_endpoints(settings.clash_dir, settings.explicit_controller, settings.explicit_secret)
    except ConfigError as exc:
        endpoints = []
        print(f"  ✗ 生成控制接口候选失败：{exc}")
    if not endpoints:
        print("  ✗ 没有候选控制接口。请确认 Clash Verge 正在运行，或使用 --controller 指定。")
        ok = False
    else:
        secret_state = "已读取（不显示）" if any(ep.secret for ep in endpoints) else "未设置"
        print(f"  候选接口        : {len(endpoints)} 个；secret: {secret_state}")
        for endpoint in endpoints:
            client = ClashClient(endpoint, timeout=2.5)
            kind = "Unix 套接字" if endpoint.kind == "unix" else "HTTP"
            try:
                info = client.get_version()
            except ClashAPIError as exc:
                print(f"  ✗ [{kind}] {endpoint.display} — {exc}")
                continue
            version = str(info.get("version") or "unknown")
            mode_desc = "未知"
            try:
                mode_desc = str(client.get_configs().get("find-process-mode") or "unknown")
            except ClashAPIError as exc:
                mode_desc = f"读取失败（{exc}）"
            print(f"  ✓ [{kind}] {endpoint.display} — 可用（内核 {version}，find-process-mode={mode_desc}）")
            if working is None:
                working = (client, version, {"mode": mode_desc})
        if working is None:
            print("  ✗ 所有候选接口均不可用。请确认 Clash Verge 正在运行。")
            ok = False

    print("\n[4] 应用识别（记录本地应用/工具）")
    if working is not None:
        mode_desc = str(working[2].get("mode"))
        if not settings.process_matching:
            print("  ! 配置已关闭应用识别（process_matching=false），新连接将记为“未知应用”")
        elif mode_desc == "always":
            print("  ✓ find-process-mode=always，可识别发起连接的本地应用")
        else:
            print(
                f"  ! 当前 find-process-mode={mode_desc}；最近观察到进程时为 strict。"
                "采集器启动时会自动尝试改为 always（Clash 运行时设置）。"
            )
    else:
        print("  - 控制接口不可用，无法检测")

    print("\n[5] 数据存储")
    _print_storage_stats(settings)

    _print_proxy_guard_section(settings)

    print("\n诊断结果：" + ("配置与控制接口可用。" if ok else "存在未通过项，请根据上方提示处理。"))
    return 0 if ok else 1


def _print_managed_kernel_section(settings: MonitorSettings) -> None:
    """doctor [6a]：managed 模式内核自检（二进制 / 配置 / 端口）。"""
    print("\n[6a] 托管模式自检（mihomo 内核）")
    manager = KernelManager(settings)
    binary = manager.binary_path
    ok_kernel = binary.is_file() and os.access(binary, os.X_OK)
    if ok_kernel:
        print(f"  内核二进制      : {binary}")
    else:
        print(
            f"  ✗ 内核二进制    : {binary} 不存在或不可执行；"
            "请先启用一次托管模式触发下载，或在 proxy.kernel_path 指定路径"
        )
    info = read_kernel_info(manager.kernel_dir)
    if not info:
        print("  ✗ 内核配置      : 尚未生成（kernel/config.yaml 与 kernel-info.json 缺失）")
        return
    port = info.get("mixed_port")
    controller_port = info.get("controller_port")
    print(f"  内核配置        : kernel/config.yaml（mixed-port {port}，控制接口 127.0.0.1:{controller_port}）")
    listening = False
    try:
        listening = MacSystemController().port_listening(int(port or 0))
    except Exception:  # noqa: BLE001
        pass
    print(f"  代理端口        : {port}（{'正在监听' if listening else '未监听（内核未运行时属正常）'}）")


def _print_proxy_guard_section(settings: MonitorSettings) -> None:
    guard_cfg = dict(GUARD_DEFAULTS)
    guard_cfg.update(settings.guard or {})
    enabled = bool(guard_cfg.get("enabled", True))
    interval = guard_cfg.get("interval", 30.0)
    threshold = guard_cfg.get("latency_threshold_ms", 3000)
    online_probe = bool(guard_cfg.get("online_probe", True))
    test_url = str(guard_cfg.get("test_url") or "")
    print("\n[6] 代理守护（手动监测与操作）")
    print(
        f"  守护设置        : {'启用' if enabled else '已关闭（guard.enabled=false）'}；"
        f"检测间隔 {interval} 秒；节点延迟阈值 {threshold} ms"
    )
    print(f"  在线探测        : {'开启' if online_probe else '关闭'}（{test_url}）")
    proxy_mode = str((getattr(settings, "proxy", None) or {}).get("mode") or "attached")
    print(f"  代理模式        : {'托管内核（managed）' if proxy_mode == 'managed' else '依附 Clash Verge（attached）'}")
    if not MacSystemController.is_supported():
        print("  - 非 macOS 平台，代理守护不可用")
        return
    if proxy_mode == "managed":
        _print_managed_kernel_section(settings)
    storage: Storage | None = None
    try:
        storage = Storage(settings.db_path)
        guard = ProxyGuard(settings, storage)
        snap = guard.sample(persist=False)
    except (GuardError, StorageError) as exc:
        print(f"  ✗ 代理守护检测失败：{exc}")
        return
    finally:
        if storage is not None:
            storage.close()
    try:
        app_path = guard.controller.app_path
    except Exception:  # noqa: BLE001
        app_path = ""
    print(f"  Clash 应用      : {app_path or '未找到（可在配置 guard.app_path 指定）'}")
    print(
        f"  Clash 进程      : GUI {'运行中' if snap.get('gui_running') else '未运行'}；"
        f"内核 {'运行中' if snap.get('core_running') else '未运行'}"
    )
    port = snap.get("mixed_port")
    print(f"  混合端口        : {port}（{'正在监听' if snap.get('port_listening') else '未监听'}）")
    services = snap.get("system_proxy_services") or []
    print(f"  系统代理指向    : {('、'.join(services) + f' → {port}') if services else '未指向 Clash 端口'}")
    if not online_probe:
        print("  经代理联网      : 已关闭在线探测")
    elif snap.get("port_listening"):
        print(
            f"  经代理联网      : {'成功' if snap.get('online') else '失败'}"
            f"（HTTP {snap.get('http_code')}，{snap.get('latency_ms')} ms）"
        )
    else:
        print("  经代理联网      : 端口未监听，未探测")
    if snap.get("selector_group"):
        print(
            f"  当前策略组/节点 : {snap.get('selector_group')} / {snap.get('current_node') or '未知'}"
            f"（候选节点 {snap.get('node_count') or 0} 个）"
        )
    if snap.get("error"):
        print(f"  说明            : {snap.get('error')}")
    print(f"  当前状态        : {snap.get('summary')}（{snap.get('level')}）")
    print(f"  提示            : {snap.get('hint')}")
    policy = snap.get("policy") or {}
    if policy:
        trigger_text = {"offline": "仅节点不可用", "slow": "不可用或延迟超标", "never": "从不"}.get(
            str(policy.get("fix_trigger")), str(policy.get("fix_trigger"))
        )
        print(
            "  自动守护策略    : "
            f"自动开启 {'✓' if policy.get('auto_ensure') else '✗'} · "
            f"自动修复 {'✓' if policy.get('auto_fix') else '✗'}（触发：{trigger_text}；"
            f"稳定 {policy.get('bad_stable_seconds')} 秒；冷却 {policy.get('fix_cooldown_seconds')} 秒；"
            f"每小时至多 {policy.get('max_fixes_per_hour')} 次）"
        )

    print("\n[6b] 开机自启（LaunchAgent）")
    try:
        state = autostart_mod.status()
    except Exception as exc:  # noqa: BLE001
        print(f"  ✗ 读取 LaunchAgent 状态失败：{exc}")
        state = None
    if state is not None:
        if not state["installed"]:
            print("  状态            : 未安装（可用 launchd install 启用登录自启）")
        else:
            program = " ".join(state["program"]) if state["program"] else "（未知）"
            print(f"  状态            : {'已加载' if state['loaded'] else '已安装未加载'} · {state['plist_path']}")
            print(f"  启动命令        : {program}")
            if not state["valid"]:
                print("  ✗ plist 内容异常，建议执行 launchd install 覆盖重建")


def _format_checked_at(at_ms: Any) -> str:
    try:
        return time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(int(at_ms) / 1000))
    except (TypeError, ValueError, OSError):
        return "-"


def _print_proxy_status(snap: dict[str, Any]) -> None:
    level = str(snap.get("level") or "unknown")
    print(f"代理状态：{snap.get('summary') or level}（{level}）")
    print(f"  检测时间      : {_format_checked_at(snap.get('checked_at'))}")
    proxy_mode = str(snap.get("proxy_mode") or "attached")
    print(f"  代理模式      : {'托管内核（managed）' if proxy_mode == 'managed' else '依附 Clash Verge（attached）'}")
    print(
        f"  Clash Verge   : GUI {'运行中' if snap.get('gui_running') else '未运行'}；"
        f"内核 {'运行中' if snap.get('core_running') else '未运行'}"
    )
    services = snap.get("system_proxy_services") or []
    print(f"  系统代理      : {('、'.join(services) + ' → Clash 端口') if services else '未指向 Clash 端口'}")
    port = snap.get("mixed_port")
    print(f"  混合端口      : {port}（{'正在监听' if snap.get('port_listening') else '未监听'}）")
    if snap.get("port_listening"):
        print(
            f"  经代理联网    : {'成功' if snap.get('online') else '失败'}"
            f"（HTTP {snap.get('http_code')}，{snap.get('latency_ms')} ms）"
        )
    if snap.get("selector_group"):
        print(
            f"  策略组/节点   : {snap.get('selector_group')} / {snap.get('current_node') or '未知'}"
            f"（候选节点 {snap.get('node_count') or 0} 个）"
        )
    if snap.get("suppressed"):
        print("  手动关闭标记  : 是（可执行 proxy ensure 或点击「开启代理」恢复）")
    if snap.get("error"):
        print(f"  说明          : {snap.get('error')}")
    if snap.get("hint"):
        print(f"  提示          : {snap.get('hint')}")
    last = snap.get("last_action")
    if isinstance(last, dict) and last.get("message"):
        print(f"  最近操作      : [{_format_checked_at(last.get('at_ms'))}] {last.get('message')}")


def _watch_proxy(guard: ProxyGuard, args: argparse.Namespace) -> int:
    raw_interval = getattr(args, "interval", None)
    interval = float(raw_interval) if raw_interval is not None else float(guard.interval)
    if not 5.0 <= interval <= 600.0:
        print("错误：--interval 必须在 5 到 600 秒之间", file=sys.stderr)
        return 2
    print(f"持续监测代理状态（每 {interval:g} 秒一次，仅监测不执行任何操作；Ctrl+C 停止）。", flush=True)
    try:
        while True:
            snap = guard.sample()
            group = snap.get("selector_group") or ""
            node = snap.get("current_node") or ""
            extra = f" · {group}/{node}" if group else ""
            stamp = time.strftime("%H:%M:%S", time.localtime((snap.get("checked_at") or 0) / 1000))
            print(f"[{stamp}] {snap.get('summary')}（{snap.get('level')}）{extra} · {snap.get('hint')}", flush=True)
            time.sleep(interval)
    except KeyboardInterrupt:
        pass
    print("已停止监测。", flush=True)
    return 0


def cmd_proxy(settings: MonitorSettings, args: argparse.Namespace) -> int:
    action = getattr(args, "proxy_command", None)
    if not action:
        print("用法：clash-traffic-monitor proxy {status,ensure,fix,stop,watch,nodes,delay,switch} [参数]")
        print("示例：clash-traffic-monitor proxy status --json")
        return 2
    storage = Storage(settings.db_path)
    try:
        try:
            guard = ProxyGuard(settings, storage)
        except GuardError as exc:
            print(f"错误：{exc}", file=sys.stderr)
            return 1
        try:
            if action == "status":
                probe = False if args.no_online else None
                guard.sample(probe_online=probe, persist=False)
                status = guard.status(include_events=True)
                if args.json:
                    print(json.dumps(status, ensure_ascii=False, indent=2))
                else:
                    _print_proxy_status(status)
                return 0 if status.get("level") == "ok" else 1
            if action in ("ensure", "fix", "stop"):
                if action == "stop" and not bool(getattr(args, "yes", False)):
                    print("关闭代理会关闭指向 Clash 端口的系统代理并退出 Clash Verge（可能需要管理员授权）。")
                    print("确认执行请追加 --yes：clash-traffic-monitor proxy stop --yes")
                    return 2
                result = guard.execute(action, confirm=True)
                print(result.message)
                return 0 if result.ok else 1
            if action == "watch":
                return _watch_proxy(guard, args)
            if action == "nodes":
                group, current, nodes = guard.describe_group(args.group or "")
                if args.json:
                    print(
                        json.dumps(
                            {"group": group, "current": current, "nodes": nodes},
                            ensure_ascii=False,
                            indent=2,
                        )
                    )
                else:
                    print(f"策略组：{group}（当前节点：{current or '未知'}）")
                    for node in nodes:
                        marker = "*" if node.get("current") else " "
                        kind = "候选" if node.get("candidate") else "非候选"
                        print(f"  {marker} {node.get('name')}  [{node.get('region') or '未知地区'} · {kind}]")
                return 0
            if action == "delay":
                delay = guard.delay_node(args.node)
                if delay < 0:
                    print(f"节点「{args.node}」测速失败或超时（阈值 {guard.latency_threshold_ms} ms）")
                    return 1
                print(f"节点「{args.node}」延迟 {delay} ms")
                return 0
            if action == "switch":
                print(guard.switch_node(args.node, args.group or ""))
                return 0
        except GuardError as exc:
            print(f"错误：{exc}", file=sys.stderr)
            return 1
        print(f"未知的 proxy 子命令：{action}", file=sys.stderr)
        return 2
    finally:
        storage.close()


def _print_storage_stats(settings: MonitorSettings) -> None:
    try:
        storage = Storage(settings.db_path)
        try:
            stats: StorageStats = storage.stats()
        finally:
            storage.close()
        print(f"  连接记录        : {stats.total_connections} 条（活跃 {stats.active_connections} 条）")
        print(f"  数据库大小      : {_format_bytes(stats.file_size)}")
        if stats.earliest_started_at and stats.latest_started_at:
            earliest = time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(stats.earliest_started_at / 1000))
            latest = time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(stats.latest_started_at / 1000))
            print(f"  记录时间跨度    : {earliest} ~ {latest}")
    except StorageError as exc:
        print(f"  ✗ {exc}")


def _toggle_autostart() -> dict[str, Any]:
    """菜单栏「开机自启」勾选切换；返回 {ok, installed, message}。"""
    try:
        if autostart_mod.installed():
            autostart_mod.uninstall()
            return {"ok": True, "installed": False}
        autostart_mod.install()
        return {"ok": True, "installed": True}
    except autostart_mod.AutostartError as exc:
        return {"ok": False, "installed": autostart_mod.installed(), "message": str(exc)}
    except Exception as exc:  # noqa: BLE001
        logger.exception("切换开机自启失败")
        return {"ok": False, "installed": autostart_mod.installed(), "message": str(exc)}


def cmd_launchd(settings: MonitorSettings, args: argparse.Namespace) -> int:
    action = getattr(args, "launchd_action", None) or "status"
    if not sys.platform.startswith("darwin"):
        print("错误：开机自启仅支持 macOS（LaunchAgent）。", file=sys.stderr)
        return 1
    if action == "install":
        try:
            result = autostart_mod.install()
        except autostart_mod.AutostartError as exc:
            print(f"错误：{exc}", file=sys.stderr)
            return 1
        print(f"已安装开机自启：{result['plist_path']}")
        print(f"launchctl 加载：{'成功' if result['loaded'] else '失败（重新登录后生效，或手动执行 launchctl bootstrap）'}")
        print("启动命令：" + " ".join(autostart_mod.default_program_arguments()))
        return 0
    if action == "uninstall":
        try:
            result = autostart_mod.uninstall()
        except autostart_mod.AutostartError as exc:
            print(f"错误：{exc}", file=sys.stderr)
            return 1
        print("已卸载开机自启。" if not result["installed"] else "已卸载。")
        return 0
    state = autostart_mod.status()
    if not state["installed"]:
        print("开机自启：未安装（launchd install 启用）")
        return 0
    print(f"开机自启：{'已加载' if state['loaded'] else '已安装未加载'}")
    print(f"  plist : {state['plist_path']}")
    print(f"  命令  : {' '.join(state['program']) or '（未知）'}")
    if not state["valid"]:
        print("  ✗ plist 内容异常，建议 launchd install 覆盖重建")
        return 1
    return 0


def cmd_export(settings: MonitorSettings, args: argparse.Namespace) -> int:
    storage = Storage(settings.db_path)
    try:
        analytics = Analytics(storage)
        params: dict[str, str] = {}
        for key in ("range_key", "since", "until", "subscription", "node", "site", "app", "search"):
            value = getattr(args, key, None)
            if value not in (None, ""):
                params["range" if key == "range_key" else key] = str(value)
        filters = resolve_filters(params, int(time.time() * 1000), analytics.tz)
        text = analytics.export_csv(filters, args.sort, args.order)
    finally:
        storage.close()

    output = args.output or "-"
    if output == "-":
        sys.stdout.write(text)
        sys.stdout.flush()
    else:
        target = Path(output).expanduser()
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text("\ufeff" + text, encoding="utf-8")
        row_count = max(0, len(text.splitlines()) - 1)
        print(f"已导出 {row_count} 条连接明细到 {target}", file=sys.stderr)
    return 0


def cmd_report(settings: MonitorSettings, args: argparse.Namespace) -> int:
    storage = Storage(settings.db_path)
    try:
        analytics = Analytics(storage)
        report = analytics.report(args.period, args.date, args.top)
    finally:
        storage.close()
    prefix = ""
    if args.format == "json":
        text = json.dumps(report, ensure_ascii=False, indent=2) + "\n"
    elif args.format == "md":
        text = render_report_markdown(report)
    else:
        text = render_report_csv(report)
        prefix = "\ufeff"
    output = args.output or "-"
    if output == "-":
        sys.stdout.write(prefix + text)
        sys.stdout.flush()
    else:
        target = Path(output).expanduser()
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(prefix + text, encoding="utf-8")
        label = "流量周报" if args.period == "week" else "流量日报"
        print(f"已生成{label}（{report['label']}）：{target}", file=sys.stderr)
    return 0


def cmd_check_update(settings: MonitorSettings) -> int:
    storage = Storage(settings.db_path)
    try:
        checker = UpdateChecker(settings, storage)
        result = checker.check(force=True)
    finally:
        storage.close()
    if result.get("disabled"):
        print("更新检查已关闭（update_check.enabled=false）。")
        return 0
    if not result.get("ok"):
        print(f"检查更新失败：{result.get('error') or '网络不可用'}")
        return 1
    current = result.get("current")
    latest = result.get("latest")
    if result.get("has_update"):
        print(f"发现新版本：v{latest}（当前 v{current}）")
        if result.get("published_at"):
            print(f"  发布时间：{result['published_at']}")
        if result.get("url"):
            print(f"  下载地址：{result['url']}")
    else:
        print(f"当前已是最新版本：v{current}（最新 v{latest}）。")
    return 0


# ---------------------------------------------------------------------------
# 入口
# ---------------------------------------------------------------------------


def main(argv: Sequence[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    if not args.command:
        parser.print_help()
        return 0

    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(levelname)s %(message)s",
        datefmt="%H:%M:%S",
    )
    _install_signal_handlers()
    try:
        settings = resolve_settings(args)
        if args.command == "run":
            return cmd_run(settings, open_browser=bool(getattr(args, "open", False)))
        if args.command == "collect":
            return cmd_collect(settings)
        if args.command == "serve":
            return cmd_serve(settings, open_browser=bool(getattr(args, "open", False)))
        if args.command == "app":
            return cmd_app(
                settings,
                hidden=bool(getattr(args, "hidden", False)),
                start_window=bool(getattr(args, "window", False)),
            )
        if args.command == "proxy":
            return cmd_proxy(settings, args)
        if args.command == "launchd":
            return cmd_launchd(settings, args)
        if args.command == "doctor":
            return cmd_doctor(settings)
        if args.command == "export":
            return cmd_export(settings, args)
        if args.command == "report":
            return cmd_report(settings, args)
        if args.command == "check-update":
            return cmd_check_update(settings)
        parser.print_help()
        return 2
    except (ConfigError, StorageError, WebServerError, AnalyticsError) as exc:
        print(f"错误：{exc}", file=sys.stderr)
        return 1
    except KeyboardInterrupt:
        return 130
    except BrokenPipeError:
        return 0

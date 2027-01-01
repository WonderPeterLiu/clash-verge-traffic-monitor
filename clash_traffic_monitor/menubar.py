"""macOS 菜单栏壳：NSStatusItem 显示实时速率，点击弹出看板浮层。

依赖 PyObjC（可选依赖组 ``app``），仅在 macOS 上由 ``clash-traffic-monitor app`` 调用；
本模块顶层的格式化函数不依赖 PyObjC，便于单元测试。
"""
from __future__ import annotations

import logging
from pathlib import Path
from typing import Any, Callable

logger = logging.getLogger(__name__)

POPOVER_SIZE = (440, 720)
WINDOW_SIZE = (1280, 860)
TICK_SECONDS = 0.5
MENUBAR_SYMBOL = "arrow.up.arrow.down"
STATIC_DIR = Path(__file__).resolve().parent / "static"


def template_icon_path() -> Path:
    """菜单栏模板图路径（由 packaging/build_icons.py 生成并随包安装）。"""
    return STATIC_DIR / "menubar.png"


class MenubarError(RuntimeError):
    """菜单栏壳无法启动（平台不支持或缺少 PyObjC）。"""


def format_rate_compact(bps: float | int) -> str:
    """把字节/秒格式化为菜单栏用的紧凑文本，如 0B、512B、1.5K、12M。"""
    try:
        value = float(bps or 0)
    except (TypeError, ValueError):
        value = 0.0
    if value < 0 or not value:
        return "0B"
    if value < 1024:
        return f"{int(round(value))}B"
    unit = "K"
    for candidate in ("K", "M", "G", "T"):
        unit = candidate
        value /= 1024.0
        if value < 1024 or candidate == "T":
            break
    if value >= 100:
        text = f"{value:.0f}"
    else:
        text = f"{value:.1f}".rstrip("0").rstrip(".")
    return f"{text}{unit}"


def format_rate_full(bps: float | int) -> str:
    """把字节/秒格式化为带单位与 /s 的文本，如 12.3 KB/s。"""
    try:
        value = float(bps or 0)
    except (TypeError, ValueError):
        value = 0.0
    if value < 0 or not value:
        return "0 B/s"
    if value < 1024:
        return f"{int(round(value))} B/s"
    units = ["KB/s", "MB/s", "GB/s", "TB/s"]
    idx = 0
    value /= 1024.0
    while value >= 1024 and idx < len(units) - 1:
        value /= 1024.0
        idx += 1
    if value >= 100:
        return f"{value:.0f} {units[idx]}"
    return f"{value:.1f} {units[idx]}"


def format_status(state: dict[str, Any] | None, alert: dict[str, Any] | None = None) -> tuple[str, str]:
    """根据采集器状态返回菜单栏标题与提示文本；有近期警示提醒时追加状态标记。"""
    data = state if isinstance(state, dict) else {}
    if not data.get("connected"):
        title, tooltip = "Clash 未连接", "Clash 控制接口未连接，正在自动重试；点击查看历史数据"
    else:
        up = data.get("upload_bps") or 0
        down = data.get("download_bps") or 0
        title = f"↑{format_rate_compact(up)} ↓{format_rate_compact(down)}"
        tooltip = f"上传 {format_rate_full(up)} · 下载 {format_rate_full(down)}"
    alert_data = alert if isinstance(alert, dict) else {}
    try:
        count = int(alert_data.get("count") or 0)
    except (TypeError, ValueError):
        count = 0
    if count > 0:
        title = f"{title} ⚠"
        latest = str(alert_data.get("title") or "").strip()
        tooltip += f" · {count} 条提醒" + (f"：{latest}" if latest else "")
    return title, tooltip


GUARD_ACTION_TEXT = {"check": "检测", "ensure": "开启代理", "fix": "修复节点", "stop": "关闭代理"}


def format_guard_menu(state: dict[str, Any] | None) -> dict[str, Any]:
    """把代理守护状态映射为右键菜单的状态行文本与各动作是否可用。"""
    data = state if isinstance(state, dict) else {}
    running = bool(data.get("running"))
    action = data.get("action") if isinstance(data.get("action"), dict) else None
    busy = bool(action and action.get("running"))
    level = str(data.get("level") or "unknown")
    node = str(data.get("current_node") or "").strip()
    if data.get("enabled") is False:
        title = "代理守护已关闭"
    elif not running:
        title = "代理守护未运行"
    elif busy:
        kind = str(action.get("kind") or "")
        title = f"代理状态：正在{GUARD_ACTION_TEXT.get(kind, '处理')}…"
    elif level == "ok":
        title = f"代理状态：正常（{node}）" if node else "代理状态：正常"
    elif level == "offline":
        title = "代理状态：已开启但无法联网"
    elif level == "off":
        title = "代理状态：未开启"
    else:
        title = "代理状态：未知"
    enabled = running and not busy
    vpn_on = bool(data.get("vpn_on"))
    system_proxy_on = bool(data.get("system_proxy_on"))
    online = bool(data.get("online"))
    return {
        "title": title,
        "check": enabled,
        "ensure": enabled and not vpn_on,
        "fix": enabled and vpn_on and (not online or level == "offline"),
        "stop": enabled and (vpn_on or system_proxy_on),
    }


def run_app(
    *,
    url: str,
    status_provider: Callable[[], dict[str, Any]],
    quit_callback: Callable[[], None],
    stop_requested: Callable[[], bool] | None = None,
    consume_show_request: Callable[[], bool] | None = None,
    wake_callback: Callable[[], None] | None = None,
    guard_status_provider: Callable[[], dict[str, Any]] | None = None,
    guard_action: Callable[[str], tuple[bool, str]] | None = None,
    alert_provider: Callable[[], dict[str, Any]] | None = None,
    autostart_provider: Callable[[], dict[str, Any]] | None = None,
    autostart_toggle: Callable[[], dict[str, Any]] | None = None,
    show_on_start: bool = True,
    show_window_on_start: bool = False,
) -> None:
    """运行菜单栏应用主循环，直到用户退出或收到停止请求。"""
    try:
        import AppKit
        import WebKit
        import objc  # noqa: F401  # 确认 PyObjC 运行时完整
        from Foundation import NSMakeRect, NSMakeSize, NSObject, NSURL, NSURLRequest, NSTimer
    except Exception as exc:  # pragma: no cover - 取决于运行环境
        raise MenubarError(
            "菜单栏应用需要 PyObjC（仅支持 macOS）。请安装可选依赖："
            "pip install 'clash-verge-traffic-monitor[app]'"
        ) from exc

    app = AppKit.NSApplication.sharedApplication()
    app.setActivationPolicy_(AppKit.NSApplicationActivationPolicyAccessory)
    state: dict[str, Any] = {
        "last_title": None,
        "menu_open": False,
    }

    def make_webview(width: int, height: int) -> Any:
        config = WebKit.WKWebViewConfiguration.alloc().init()
        webview = WebKit.WKWebView.alloc().initWithFrame_configuration_(
            NSMakeRect(0, 0, width, height), config
        )
        webview.setAutoresizingMask_(AppKit.NSViewWidthSizable | AppKit.NSViewHeightSizable)
        webview.setNavigationDelegate_(state.get("delegate"))
        webview.loadRequest_(NSURLRequest.requestWithURL_(NSURL.URLWithString_(url)))
        return webview

    def show_popover() -> None:
        popover = state.get("popover")
        button = state.get("button")
        webview = state.get("popover_web")
        if popover is None or button is None:
            return
        if popover.isShown():
            popover.performClose_(None)
            return
        if webview is not None:
            webview.reload()
        app.activateIgnoringOtherApps_(True)
        popover.showRelativeToRect_ofView_preferredEdge_(button.bounds(), button, AppKit.NSMinYEdge)

    def show_main_window() -> None:
        window = state.get("window")
        if window is None:
            return
        if window.isMiniaturized():
            window.deminiaturize_(None)
        window.makeKeyAndOrderFront_(None)
        app.activateIgnoringOtherApps_(True)

    def refresh_views() -> None:
        popover = state.get("popover")
        popover_web = state.get("popover_web")
        if popover_web is not None and popover is not None and popover.isShown():
            popover_web.reload()
        window = state.get("window")
        main_web = state.get("main_web")
        if main_web is not None and window is not None and window.isVisible():
            main_web.reload()

    def request_quit() -> None:
        app.terminate_(None)

    def safe_call(callback: Callable[[], None] | None) -> None:
        if callback is None:
            return
        try:
            callback()
        except Exception:  # noqa: BLE001
            logger.exception("菜单栏回调执行失败")

    def refresh_guard_menu(guard_state: dict[str, Any] | None = None) -> None:
        data = guard_state if guard_state is not None else state.get("guard_state")
        model = format_guard_menu(data if isinstance(data, dict) else None)
        items = state.get("guard_items")
        if not items:
            return
        status_item = items.get("status")
        if status_item is not None:
            status_item.setTitle_(model["title"])
        for key in ("check", "ensure", "fix", "stop"):
            item = items.get(key)
            if item is not None:
                item.setEnabled_(bool(model.get(key)))
        autostart_item = state.get("autostart_item")
        if autostart_item is not None:
            installed = False
            if autostart_provider is not None:
                try:
                    installed = bool((autostart_provider() or {}).get("installed"))
                except Exception:  # noqa: BLE001
                    logger.exception("读取开机自启状态失败")
            autostart_item.setState_(AppKit.NSControlStateValueOn if installed else AppKit.NSControlStateValueOff)

    def show_guard_alert(title: str, message: str) -> None:
        try:
            app.activateIgnoringOtherApps_(True)
            alert = AppKit.NSAlert.alloc().init()
            alert.setMessageText_(title)
            alert.setInformativeText_(message)
            alert.addButtonWithTitle_("好")
            alert.runModal()
        except Exception:  # noqa: BLE001
            logger.exception("显示提示框失败：%s %s", title, message)

    def confirm_stop_guard() -> bool:
        try:
            app.activateIgnoringOtherApps_(True)
            alert = AppKit.NSAlert.alloc().init()
            alert.setMessageText_("关闭代理？")
            alert.setInformativeText_(
                "将退出 Clash Verge 并关闭指向 Clash 端口的系统代理（可能需要管理员授权）。"
                "之后可随时用「开启代理」恢复。"
            )
            alert.addButtonWithTitle_("关闭代理")
            alert.addButtonWithTitle_("取消")
            return alert.runModal() == AppKit.NSAlertFirstButtonReturn
        except Exception:  # noqa: BLE001
            logger.exception("显示关闭代理确认框失败")
            return False

    def perform_guard_action(kind: str) -> None:
        callback = state.get("guard_action")
        if callback is None:
            return
        if kind == "stop" and not confirm_stop_guard():
            return
        try:
            ok, message = callback(kind)
        except Exception as exc:  # noqa: BLE001
            logger.exception("菜单栏代理操作异常：%s", kind)
            ok, message = False, f"操作失败：{exc}"
        logger.info("菜单栏代理操作 %s：%s", kind, message)
        if not ok:
            show_guard_alert("代理操作未执行", str(message))
            return
        if kind == "check":
            # 请求已发出；0.5 秒内的下一次 tick 会展示最新状态
            return
        try:
            state["guard_state"] = guard_status_provider() if guard_status_provider is not None else {}
        except Exception:  # noqa: BLE001
            logger.exception("读取代理守护状态失败")
        refresh_guard_menu()

    def toggle_popover() -> None:
        event = app.currentEvent()
        etype = event.type() if event is not None else None
        if etype in (AppKit.NSEventTypeRightMouseUp, AppKit.NSEventTypeRightMouseDown):
            menu = state.get("menu")
            status_item = state.get("status_item")
            button = state.get("button")
            if menu is None or status_item is None or button is None or state.get("menu_open"):
                return
            state["menu_open"] = True
            try:
                refresh_guard_menu()
                status_item.setMenu_(menu)
                button.performClick_(None)
            finally:
                status_item.setMenu_(None)
                state["menu_open"] = False
            return
        show_popover()

    def tick() -> None:
        if stop_requested is not None and stop_requested():
            request_quit()
            return
        try:
            status = status_provider() or {}
        except Exception:  # noqa: BLE001
            logger.exception("读取采集状态失败")
            status = {}
        alert_info: dict[str, Any] | None = None
        if alert_provider is not None:
            try:
                alert_info = alert_provider() or {}
            except Exception:  # noqa: BLE001
                logger.exception("读取提醒摘要失败")
        title, tooltip = format_status(status, alert_info)
        if title != state.get("last_title") or tooltip != state.get("last_tooltip"):
            button = state.get("button")
            if button is not None:
                button.setTitle_(" " + title)
                button.setToolTip_(tooltip)
            state["last_title"] = title
            state["last_tooltip"] = tooltip
        consume = state.get("consume_show_request")
        if consume is not None:
            try:
                if consume():
                    popover = state.get("popover")
                    if popover is not None and popover.isShown():
                        app.activateIgnoringOtherApps_(True)
                    else:
                        show_popover()
            except Exception:  # noqa: BLE001
                logger.exception("处理唤起请求失败")
        if guard_status_provider is not None:
            try:
                guard_state = guard_status_provider() or {}
            except Exception:  # noqa: BLE001
                logger.exception("读取代理守护状态失败")
                guard_state = {}
            state["guard_state"] = guard_state
            refresh_guard_menu(guard_state)

    class AppDelegate(NSObject):
        def applicationDidFinishLaunching_(self, notification):  # noqa: N802
            build_ui()

        def applicationWillTerminate_(self, notification):  # noqa: N802
            if not state.get("quit_called"):
                state["quit_called"] = True
                safe_call(quit_callback)

        def applicationShouldTerminateAfterLastWindowClosed_(self, sender):  # noqa: N802
            return False

        def applicationShouldHandleReopen_hasVisibleWindows_(self, sender, flag):  # noqa: N802
            show_main_window()
            return True

        def windowShouldClose_(self, sender):  # noqa: N802
            sender.orderOut_(None)
            return False

        def tick_(self, timer):  # noqa: N802
            tick()

        def togglePopover_(self, sender):  # noqa: N802
            toggle_popover()

        def showPopover_(self, sender):  # noqa: N802
            show_popover()

        def showFullWindow_(self, sender):  # noqa: N802
            show_main_window()

        def refreshWebViews_(self, sender):  # noqa: N802
            refresh_views()

        def quitApp_(self, sender):  # noqa: N802
            request_quit()

        def guardCheck_(self, sender):  # noqa: N802
            perform_guard_action("check")

        def guardEnsure_(self, sender):  # noqa: N802
            perform_guard_action("ensure")

        def guardFix_(self, sender):  # noqa: N802
            perform_guard_action("fix")

        def guardStop_(self, sender):  # noqa: N802
            perform_guard_action("stop")

        def toggleAutostart_(self, sender):  # noqa: N802
            if autostart_toggle is None:
                return
            result = safe_call(autostart_toggle)
            if result is not None:
                ok = bool(result.get("ok"))
                installed_now = bool(result.get("installed"))
                if not ok:
                    show_guard_alert("开机自启设置失败", str(result.get("message") or "未知错误"))
                else:
                    show_guard_alert(
                        "开机自启已启用" if installed_now else "开机自启已关闭",
                        "登录后自动启动菜单栏应用。"
                        if installed_now
                        else "已移除 LaunchAgent，重启后不再自动启动。",
                    )
            refresh_guard_menu()

        def workspaceDidWake_(self, notification):  # noqa: N802
            safe_call(wake_callback)

        def webView_didFinishNavigation_(self, webview, navigation):  # noqa: N802
            logger.info("看板页面加载完成")

        def webView_didFailNavigation_withError_(self, webview, navigation, error):  # noqa: N802
            logger.warning("看板页面加载失败：%s", error)

        def webView_didFailProvisionalNavigation_withError_(self, webview, navigation, error):  # noqa: N802
            logger.warning("看板页面加载失败（未建立连接）：%s", error)

        def webViewWebContentProcessDidTerminate_(self, webview):  # noqa: N802
            logger.warning("WebKit 内容进程已终止，重新加载看板")
            try:
                webview.loadRequest_(NSURLRequest.requestWithURL_(NSURL.URLWithString_(url)))
            except Exception:  # noqa: BLE001
                logger.exception("重新加载看板失败")

    def build_menus(delegate: Any) -> Any:
        menu = AppKit.NSMenu.alloc().init()
        menu.setAutoenablesItems_(False)
        entries = [
            ("打开完整看板", "showFullWindow:", "o"),
            ("刷新看板", "refreshWebViews:", "r"),
        ]
        for title, action, key in entries:
            item = AppKit.NSMenuItem.alloc().initWithTitle_action_keyEquivalent_(title, action, key)
            item.setTarget_(delegate)
            menu.addItem_(item)
        menu.addItem_(AppKit.NSMenuItem.separatorItem())

        guard_specs = [
            ("status", "代理状态：未知", None),
            ("check", "重新检测代理", "guardCheck:"),
            ("ensure", "开启代理", "guardEnsure:"),
            ("fix", "一键修复", "guardFix:"),
            ("stop", "关闭代理…", "guardStop:"),
        ]
        guard_items: dict[str, Any] = {}
        for key, title, action in guard_specs:
            if action is None:
                item = AppKit.NSMenuItem.alloc().initWithTitle_action_keyEquivalent_(title, None, "")
                item.setEnabled_(False)
            else:
                item = AppKit.NSMenuItem.alloc().initWithTitle_action_keyEquivalent_(title, action, "")
                item.setTarget_(delegate)
            menu.addItem_(item)
            guard_items[key] = item
        state["guard_items"] = guard_items
        menu.addItem_(AppKit.NSMenuItem.separatorItem())

        autostart_item = AppKit.NSMenuItem.alloc().initWithTitle_action_keyEquivalent_(
            "开机自启", "toggleAutostart:", ""
        )
        autostart_item.setTarget_(delegate)
        menu.addItem_(autostart_item)
        state["autostart_item"] = autostart_item

        quit_item = AppKit.NSMenuItem.alloc().initWithTitle_action_keyEquivalent_("退出", "quitApp:", "q")
        quit_item.setTarget_(delegate)
        menu.addItem_(quit_item)
        refresh_guard_menu()
        return menu

    def build_ui() -> None:
        delegate = state["delegate"]

        # 主菜单：让辅助型应用在激活时也能用 ⌘Q / ⌘O / ⌘R
        main_menu = AppKit.NSMenu.alloc().init()
        app_item = AppKit.NSMenuItem.alloc().init()
        app_item.setSubmenu_(build_menus(delegate))
        main_menu.addItem_(app_item)
        app.setMainMenu_(main_menu)

        # 菜单栏图标
        status_item = AppKit.NSStatusBar.systemStatusBar().statusItemWithLength_(
            AppKit.NSVariableStatusItemLength
        )
        status_item.retain()
        button = status_item.button()
        icon_image = None
        icon_path = template_icon_path()
        if icon_path.is_file():
            icon_image = AppKit.NSImage.alloc().initWithContentsOfFile_(str(icon_path))
        if icon_image is None:
            icon_image = AppKit.NSImage.imageWithSystemSymbolName_accessibilityDescription_(
                MENUBAR_SYMBOL, "Clash 流量监控"
            )
        if icon_image is not None:
            icon_image.setTemplate_(True)
            icon_image.setSize_(NSMakeSize(18, 18))
            button.setImage_(icon_image)
            button.setImagePosition_(AppKit.NSImageLeft)
        button.setFont_(AppKit.NSFont.monospacedDigitSystemFontOfSize_weight_(12.0, 0.0))
        button.setTitle_(" 启动中…")
        button.setToolTip_("Clash 流量监控")
        button.setTarget_(delegate)
        button.setAction_("togglePopover:")
        button.sendActionOn_(
            AppKit.NSEventMaskLeftMouseUp | AppKit.NSEventMaskRightMouseUp
        )
        state.update({"status_item": status_item, "button": button, "menu": build_menus(delegate)})

        # 菜单栏点击弹出的看板浮层（复用移动端卡片布局）
        popover = AppKit.NSPopover.alloc().init()
        popover.setBehavior_(AppKit.NSPopoverBehaviorTransient)
        popover.setAnimates_(True)
        popover.setContentSize_(NSMakeSize(*POPOVER_SIZE))
        popover_web = make_webview(*POPOVER_SIZE)
        view_controller = AppKit.NSViewController.alloc().init()
        view_controller.setView_(popover_web)
        popover.setContentViewController_(view_controller)
        state.update({"popover": popover, "popover_web": popover_web, "view_controller": view_controller})

        # 完整看板窗口：关闭仅隐藏，采集继续
        style = (
            AppKit.NSWindowStyleMaskTitled
            | AppKit.NSWindowStyleMaskClosable
            | AppKit.NSWindowStyleMaskMiniaturizable
            | AppKit.NSWindowStyleMaskResizable
        )
        window = AppKit.NSWindow.alloc().initWithContentRect_styleMask_backing_defer_(
            NSMakeRect(0, 0, *WINDOW_SIZE),
            style,
            AppKit.NSBackingStoreBuffered,
            False,
        )
        window.setTitle_("Clash 流量监控")
        window.setReleasedWhenClosed_(False)
        window.setMinSize_(NSMakeSize(720, 560))
        main_web = make_webview(*WINDOW_SIZE)
        window.setContentView_(main_web)
        window.setDelegate_(delegate)
        window.center()
        state.update({"window": window, "main_web": main_web})

        # 休眠唤醒后请求采集器重新探测控制接口
        AppKit.NSWorkspace.sharedWorkspace().notificationCenter().addObserver_selector_name_object_(
            delegate, "workspaceDidWake:", AppKit.NSWorkspaceDidWakeNotification, None
        )

        timer = NSTimer.scheduledTimerWithTimeInterval_target_selector_userInfo_repeats_(
            TICK_SECONDS, delegate, "tick:", None, True
        )
        state["timer"] = timer
        if show_on_start:
            state["autoshow_timer"] = NSTimer.scheduledTimerWithTimeInterval_target_selector_userInfo_repeats_(
                0.35, delegate, "showPopover:", None, False
            )
        elif show_window_on_start:
            state["autoshow_timer"] = NSTimer.scheduledTimerWithTimeInterval_target_selector_userInfo_repeats_(
                0.35, delegate, "showFullWindow:", None, False
            )

    state["consume_show_request"] = consume_show_request
    delegate = AppDelegate.alloc().init()
    state["delegate"] = delegate
    app.setDelegate_(delegate)
    app.run()

"""Clash / Mihomo 外部控制接口客户端（仅使用 Python 标准库）。"""
from __future__ import annotations

import http.client
import json
import socket
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any
from urllib.parse import quote, urlsplit

from .config import ClashEndpoint, ConfigError, __version__, discover_endpoints


class ClashAPIError(RuntimeError):
    """Clash 控制接口调用失败。"""

    def __init__(self, message: str, *, status: int | None = None):
        super().__init__(message)
        self.status = status


class ClashAuthError(ClashAPIError):
    """控制接口认证失败（401/403）。"""


class ClashUnavailableError(ClashAPIError):
    """控制接口无法连接或超时。"""


class ClashControllerError(RuntimeError):
    """所有候选控制接口均不可用。"""


class _UnixHTTPConnection(http.client.HTTPConnection):
    def __init__(self, socket_path: str, timeout: float):
        super().__init__("localhost", timeout=timeout)
        self._socket_path = socket_path

    def connect(self) -> None:  # type: ignore[override]
        sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        sock.settimeout(self.timeout)
        try:
            sock.connect(self._socket_path)
        except Exception:
            sock.close()
            raise
        self.sock = sock


def _os_error_text(exc: BaseException) -> str:
    if isinstance(exc, FileNotFoundError):
        return "套接字或接口不存在"
    if isinstance(exc, ConnectionRefusedError):
        return "连接被拒绝"
    if isinstance(exc, PermissionError):
        return "没有访问权限"
    text = getattr(exc, "strerror", None) or str(exc) or type(exc).__name__
    return str(text)[:160]


class ClashClient:
    """面向单个控制接口的轻量同步客户端。"""

    def __init__(self, endpoint: ClashEndpoint, timeout: float = 4.0):
        self.endpoint = endpoint
        self.timeout = float(timeout)

    def _open(self, timeout: float | None = None) -> tuple[http.client.HTTPConnection, str]:
        effective = self.timeout if timeout is None else float(timeout)
        if self.endpoint.kind == "unix":
            return _UnixHTTPConnection(self.endpoint.address, timeout=effective), ""
        parsed = urlsplit(self.endpoint.address)
        try:
            host = parsed.hostname
            port = parsed.port
        except ValueError as exc:
            raise ClashAPIError("Clash 控制接口地址格式不合法") from exc
        if parsed.scheme not in ("http", "https") or not host:
            raise ClashAPIError("Clash 控制接口地址格式不合法")
        if parsed.scheme == "https":
            conn: http.client.HTTPConnection = http.client.HTTPSConnection(host, port or 443, timeout=effective)
        else:
            conn = http.client.HTTPConnection(host, port or 80, timeout=effective)
        return conn, parsed.path.rstrip("/")

    def _request(
        self, method: str, path: str, payload: Any | None = None, timeout: float | None = None
    ) -> tuple[int, bytes]:
        headers = {
            "Accept": "application/json",
            "User-Agent": f"clash-traffic-monitor/{__version__}",
        }
        if self.endpoint.secret:
            headers["Authorization"] = f"Bearer {self.endpoint.secret}"
        body: bytes | None = None
        if payload is not None:
            body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
            headers["Content-Type"] = "application/json"

        conn: http.client.HTTPConnection | None = None
        try:
            conn, base_path = self._open(timeout)
            conn.request(method, base_path + path, body=body, headers=headers)
            response = conn.getresponse()
            raw = response.read()
            status = response.status
        except ClashAPIError:
            raise
        except (socket.timeout, TimeoutError) as exc:
            raise ClashUnavailableError("Clash 控制接口请求超时") from exc
        except (OSError, http.client.HTTPException) as exc:
            raise ClashUnavailableError(f"无法连接 Clash 控制接口：{_os_error_text(exc)}") from exc
        finally:
            if conn is not None:
                try:
                    conn.close()
                except Exception:
                    pass

        if status in (401, 403):
            raise ClashAuthError(
                f"控制接口认证失败（HTTP {status}），请检查 Clash Verge 的 secret（或设置 CVTM_SECRET）",
                status=status,
            )
        if status >= 400:
            raise ClashAPIError(f"控制接口返回 HTTP {status}", status=status)
        return status, raw

    def _get_json(self, path: str, timeout: float | None = None) -> Any:
        _, raw = self._request("GET", path, timeout=timeout)
        try:
            return json.loads(raw.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise ClashAPIError("控制接口返回了无法解析的数据") from exc

    def get_version(self) -> dict[str, Any]:
        data = self._get_json("/version")
        if not isinstance(data, dict):
            raise ClashAPIError("控制接口 /version 响应格式异常")
        return data

    def get_configs(self) -> dict[str, Any]:
        data = self._get_json("/configs")
        if not isinstance(data, dict):
            raise ClashAPIError("控制接口 /configs 响应格式异常")
        return data

    def patch_configs(self, payload: dict[str, Any]) -> None:
        self._request("PATCH", "/configs", payload=payload)

    def get_connections(self) -> dict[str, Any]:
        data = self._get_json("/connections")
        if not isinstance(data, dict):
            raise ClashAPIError("控制接口 /connections 响应格式异常")
        connections = data.get("connections")
        if connections is None:
            data["connections"] = []
        elif not isinstance(connections, list):
            raise ClashAPIError("控制接口 /connections 的 connections 字段格式异常")
        return data

    def get_proxies(self) -> dict[str, dict[str, Any]]:
        """读取全部代理与策略组（GET /proxies）。"""
        data = self._get_json("/proxies")
        proxies = data.get("proxies") if isinstance(data, dict) else None
        if not isinstance(proxies, dict):
            raise ClashAPIError("控制接口 /proxies 响应格式异常")
        return proxies

    def get_proxy(self, name: str) -> dict[str, Any]:
        """读取单个代理 / 策略组（GET /proxies/{name}），名称自动 URL 编码。"""
        data = self._get_json("/proxies/" + quote(str(name), safe=""))
        if not isinstance(data, dict):
            raise ClashAPIError("控制接口 /proxies/{name} 响应格式异常")
        return data

    def select_proxy(self, group: str, name: str) -> None:
        """切换 selector 策略组的当前节点（PUT /proxies/{group}）。"""
        self._request("PUT", "/proxies/" + quote(str(group), safe=""), payload={"name": str(name)})

    def get_delay(self, name: str, url: str, timeout_ms: int = 5000) -> int:
        """经指定节点访问测试地址并返回延迟（毫秒）。"""
        ms = max(1, int(timeout_ms))
        path = (
            "/proxies/"
            + quote(str(name), safe="")
            + "/delay?url="
            + quote(str(url), safe="")
            + f"&timeout={ms}"
        )
        data = self._get_json(path, timeout=max(2.0, ms / 1000.0 + 2.0))
        delay = data.get("delay") if isinstance(data, dict) else None
        if isinstance(delay, bool) or not isinstance(delay, (int, float)):
            raise ClashAPIError("控制接口未返回有效的节点延迟")
        return int(delay)


@dataclass(frozen=True)
class DiscoveredController:
    client: ClashClient = field(repr=False)
    version: str
    endpoint: ClashEndpoint = field(repr=False)
    attempts: tuple[str, ...] = ()


def discover_controller(
    clash_dir: Path,
    explicit_controller: str | None = None,
    explicit_secret: str | None = None,
    timeout: float = 3.0,
) -> DiscoveredController:
    """探测候选控制接口，返回第一个可用的客户端。"""
    try:
        endpoints = discover_endpoints(clash_dir, explicit_controller, explicit_secret)
    except ConfigError as exc:
        raise ClashControllerError(str(exc)) from exc
    if not endpoints:
        raise ClashControllerError(
            "未找到可用的 Clash 控制接口。请确认 Clash Verge 正在运行，"
            "或在配置中设置 controller（如 http://127.0.0.1:9097）。"
        )
    attempts: list[str] = []
    for endpoint in endpoints:
        client = ClashClient(endpoint, timeout=timeout)
        try:
            info = client.get_version()
        except ClashAPIError as exc:
            attempts.append(f"{endpoint.display} → {exc}")
            continue
        version = str(info.get("version") or "unknown")
        return DiscoveredController(client=client, version=version, endpoint=endpoint, attempts=tuple(attempts))
    raise ClashControllerError("无法连接 Clash 控制接口：" + "；".join(attempts))

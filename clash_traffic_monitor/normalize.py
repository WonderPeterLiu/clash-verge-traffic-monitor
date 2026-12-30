"""把 Clash 原始连接元数据规范化为最小必要字段。

隐私边界：
- 应用只保留可读名称（如 "Google Chrome"），不落盘完整可执行路径、用户名或 PID。
- 网站只保留目标域名或 IP，不保留 URL 路径、查询串、协议或端口。
"""
from __future__ import annotations

import ipaddress
import re
from urllib.parse import urlsplit

UNKNOWN_APP = "未知应用"
UNKNOWN_SITE = "未知目标"

_APP_ALIASES = {
    "chrome": "Google Chrome",
    "google chrome": "Google Chrome",
    "msedge": "Microsoft Edge",
    "microsoft edge": "Microsoft Edge",
    "code": "Visual Studio Code",
    "wechat": "WeChat",
    "weixin": "WeChat",
    "dingtalk": "DingTalk",
    "qq": "QQ",
    "telegram": "Telegram",
    "firefox": "Firefox",
    "node": "Node.js",
    "clash-verge": "Clash Verge",
    "verge-mihomo": "Mihomo",
    "mihomo": "Mihomo",
    "workbuddy": "WorkBuddy",
    "workbuddy helper": "WorkBuddy",
}

_APP_BUNDLE_RE = re.compile(r"(?:^|/)([^/]+)\.app(?:/|$)", re.IGNORECASE)
_HOST_RE = re.compile(r"^[0-9a-z\u0080-\U0010ffff._:\-]+$")


def _clean_text(value: object) -> str:
    text = str(value or "").strip().strip('"').strip("'")
    text = re.sub(r"[\x00-\x1f\x7f]+", " ", text)
    return re.sub(r"\s+", " ", text).strip()


def normalize_app(process_path: object, process_name: object = "") -> str:
    """从可执行文件路径/进程名提取稳定的应用名。

    优先使用路径中最外层的 macOS .app 包名，这样嵌套 Helper 会归并到主应用；
    其他平台回退到可执行文件 basename。无法识别时返回 ``未知应用``。
    """
    path = _clean_text(process_path).replace("\\", "/") if isinstance(process_path, str) else ""
    name = _clean_text(process_name)
    base = ""
    if path:
        bundle = _APP_BUNDLE_RE.search(path)
        if bundle:
            base = bundle.group(1)
        else:
            base = path.rstrip("/").rsplit("/", 1)[-1]
    elif name:
        base = name.replace("\\", "/").rstrip("/").rsplit("/", 1)[-1]
    base = base.strip()
    if base.lower().endswith(".exe"):
        base = base[:-4]
    elif base.lower().endswith(".appimage"):
        base = base[: -len(".appimage")]
    base = _clean_text(base)
    if not base or base in (".", ".."):
        return UNKNOWN_APP
    alias = _APP_ALIASES.get(base.casefold())
    if alias:
        return alias
    return base[:64]


def _strip_ip(value: str) -> str:
    text = value.strip().strip("[]")
    if "%" in text:
        text = text.split("%", 1)[0]
    try:
        return str(ipaddress.ip_address(text))
    except ValueError:
        return ""


def _clean_domain(value: object) -> str:
    """只接受主机名，不接受路径、端口、scheme 或 userinfo。"""
    if not isinstance(value, str):
        return ""
    raw = value.strip().strip('"').strip("'")
    if not raw:
        return ""
    candidate = raw
    if "://" in candidate:
        try:
            candidate = urlsplit(candidate).hostname or ""
        except ValueError:
            return ""
    else:
        candidate = re.split(r"[/?#]", candidate, maxsplit=1)[0]
        if "@" in candidate:
            candidate = candidate.rsplit("@", 1)[1]
        if candidate.startswith("["):
            end = candidate.find("]")
            if end == -1:
                return ""
            candidate = candidate[1:end]
        elif candidate.count(":") == 1:
            host, port = candidate.rsplit(":", 1)
            if port and not port.isdigit():
                return ""
            candidate = host
    candidate = candidate.strip().rstrip(".").lower()
    if not candidate or len(candidate) > 253:
        return ""
    if any(ord(ch) < 32 or ch.isspace() for ch in candidate):
        return ""
    if candidate.startswith(".") or ".." in candidate or not _HOST_RE.match(candidate):
        return ""
    return candidate


def normalize_site(host: object = "", destination_ip: object = "", sniff_host: object = "") -> str:
    """规范化目标站点：优先域名，其次嗅探域名，最后 IP 字面量。"""
    domain_candidates: list[str] = []
    for value in (host, sniff_host):
        cleaned = _clean_domain(value)
        if cleaned and not _strip_ip(cleaned):
            domain_candidates.append(cleaned)
    if domain_candidates:
        return domain_candidates[0]

    ip_candidates: list[object] = []
    # 带端口/方括号的 IP 字面量先按主机名规则清洗，再按 IP 校验
    for value in (host, sniff_host):
        cleaned = _clean_domain(value)
        if cleaned:
            ip_candidates.append(cleaned)
    ip_candidates.extend([host, sniff_host, destination_ip])
    for value in ip_candidates:
        if not isinstance(value, str):
            continue
        candidate = value.strip().strip('"').strip("'")
        if candidate.startswith("[") and "]" in candidate:
            candidate = candidate[1 : candidate.find("]")]
        ip = _strip_ip(candidate)
        if ip:
            return ip
    return UNKNOWN_SITE

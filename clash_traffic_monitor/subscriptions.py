"""订阅（Clash Verge Profile）与代理节点映射。

Clash 连接的 ``chains`` 形如 ["日本02", "宝妈云"]：第一个元素是实际出口节点，
后续元素是代理组/策略链。Clash API 不直接给出“订阅”，这里读取 Clash Verge 的
profiles.yaml 与 profiles/*.yaml，用节点名反查所属订阅。
"""
from __future__ import annotations

import logging
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Sequence

from .config import ConfigError, load_yaml_file

logger = logging.getLogger(__name__)

DIRECT_SUBSCRIPTION = "直连"
BLOCKED_SUBSCRIPTION = "拦截"
UNKNOWN_SUBSCRIPTION = "未识别订阅"
UNKNOWN_NODE = "未知节点"

BUILTIN_SUBSCRIPTIONS: dict[str, str] = {
    "DIRECT": DIRECT_SUBSCRIPTION,
    "PASS": DIRECT_SUBSCRIPTION,
    "COMPATIBLE": DIRECT_SUBSCRIPTION,
    "REJECT": BLOCKED_SUBSCRIPTION,
    "REJECT-DROP": BLOCKED_SUBSCRIPTION,
    "REJECT-TINYGIF": BLOCKED_SUBSCRIPTION,
}
BUILTIN_NODES: tuple[str, ...] = tuple(BUILTIN_SUBSCRIPTIONS)

# 订阅文件中可能出现的信息型“节点”（流量余量、到期提示等），不应当作真实代理节点。
_PLACEHOLDER_NODE_RE = re.compile(
    r"^(剩余流量|套餐到期|距离下次|到期时间|官网|流量重置|expire|remaining|traffic)", re.IGNORECASE
)


def is_proxied_node(node: str) -> bool:
    """该出口节点是否属于真正的代理节点（排除直连、拦截等内置目标）。"""
    upper = (node or "").strip().upper()
    return upper not in BUILTIN_SUBSCRIPTIONS


def _display_name(raw_name: object, fallback: str) -> str:
    name = str(raw_name).strip() if raw_name is not None else ""
    name = re.sub(r"\.ya?ml$", "", name, flags=re.IGNORECASE).strip()
    return name or fallback


@dataclass(frozen=True)
class SubscriptionProfile:
    uid: str
    name: str
    file: str
    is_current: bool
    order: int
    nodes: frozenset[str] = field(default_factory=frozenset)
    groups: frozenset[str] = field(default_factory=frozenset)
    url: str = ""  # remote 订阅原始 URL；local 订阅为空（托管内核 provider 用）


@dataclass
class SubscriptionIndex:
    profiles: tuple[SubscriptionProfile, ...] = ()
    node_candidates: dict[str, tuple[SubscriptionProfile, ...]] = field(default_factory=dict)
    group_candidates: dict[str, tuple[SubscriptionProfile, ...]] = field(default_factory=dict)
    profiles_by_name: dict[str, tuple[SubscriptionProfile, ...]] = field(default_factory=dict)
    _node_ci: dict[str, tuple[SubscriptionProfile, ...]] = field(default_factory=dict)

    @property
    def node_count(self) -> int:
        return len(self.node_candidates)

    def _pick(self, candidates: Sequence[SubscriptionProfile], chains: Sequence[str]) -> SubscriptionProfile:
        if len(candidates) == 1:
            return candidates[0]
        current = [p for p in candidates if p.is_current]
        if len(current) == 1:
            return current[0]
        chain_groups = set(chains[1:])
        overlapping = [p for p in candidates if p.groups.intersection(chain_groups)]
        if len(overlapping) == 1:
            return overlapping[0]
        # 仍无法区分时：优先当前订阅，其次按 profiles.yaml 顺序，保证结果稳定。
        return sorted(candidates, key=lambda p: (not p.is_current, p.order))[0]

    def resolve(self, node: str, chains: Sequence[str] = ()) -> tuple[str, str, str]:
        """返回 (proxy_node, proxy_group, subscription)。"""
        chain_tuple = tuple(str(c).strip() for c in chains if isinstance(c, str) and str(c).strip())
        raw_node = str(node or "").strip() or (chain_tuple[0] if chain_tuple else UNKNOWN_NODE)
        proxy_group = chain_tuple[1] if len(chain_tuple) > 1 else ""
        upper = raw_node.upper()
        if upper in BUILTIN_SUBSCRIPTIONS:
            return upper, proxy_group, BUILTIN_SUBSCRIPTIONS[upper]

        candidates = self.node_candidates.get(raw_node) or self._node_ci.get(raw_node.casefold())
        if candidates:
            return raw_node, proxy_group, self._pick(candidates, chain_tuple).name

        # 节点名未收录（例如订阅在两次刷新之间更新）：用策略链里的订阅名兜底。
        for element in chain_tuple[1:]:
            named = self.profiles_by_name.get(element)
            if named:
                return raw_node, proxy_group, self._pick(named, chain_tuple).name
        if proxy_group:
            grouped = self.group_candidates.get(proxy_group)
            if grouped:
                return raw_node, proxy_group, self._pick(grouped, chain_tuple).name
        return raw_node, proxy_group, UNKNOWN_SUBSCRIPTION


def _safe_profile_path(profiles_dir: Path, filename: object) -> Path | None:
    if not isinstance(filename, str) or not filename.strip():
        return None
    candidate = (profiles_dir / filename).resolve()
    try:
        candidate.relative_to(profiles_dir)
    except ValueError:
        logger.warning("订阅文件路径越出 profiles 目录，已跳过：%s", filename)
        return None
    return candidate if candidate.is_file() else None


def load_subscription_index(clash_dir: Path) -> SubscriptionIndex:
    """读取 profiles.yaml 并构建节点 → 订阅索引。缺失 profiles.yaml 时返回空索引。"""
    profiles_yaml = Path(clash_dir) / "profiles.yaml"
    if not profiles_yaml.is_file():
        return SubscriptionIndex()
    raw = load_yaml_file(profiles_yaml)
    if raw is None:
        return SubscriptionIndex()
    if not isinstance(raw, dict):
        raise ConfigError(f"profiles.yaml 顶层不是映射：{profiles_yaml}")

    current_uid = str(raw.get("current") or "")
    items = raw.get("items") or []
    if not isinstance(items, list):
        raise ConfigError(f"profiles.yaml 的 items 不是列表：{profiles_yaml}")
    profiles_dir = (Path(clash_dir) / "profiles").resolve()

    profiles: list[SubscriptionProfile] = []
    for order, item in enumerate(items):
        if not isinstance(item, dict):
            continue
        item_type = str(item.get("type") or "").strip().lower()
        if item_type not in ("remote", "local"):
            # merge / script / rules / proxies / groups 是片段，不是独立订阅。
            continue
        path = _safe_profile_path(profiles_dir, item.get("file"))
        if path is None:
            continue
        uid = str(item.get("uid") or item.get("file") or f"profile-{order}")
        name = _display_name(item.get("name"), path.stem)
        try:
            data = load_yaml_file(path)
        except ConfigError as exc:
            logger.warning("解析订阅文件失败，已跳过（%s）：%s", name, exc)
            continue
        if not isinstance(data, dict):
            continue
        nodes: set[str] = set()
        for proxy in data.get("proxies") or []:
            if isinstance(proxy, dict):
                node_name = proxy.get("name")
                if isinstance(node_name, str) and node_name.strip():
                    clean = node_name.strip()
                    if not _PLACEHOLDER_NODE_RE.match(clean):
                        nodes.add(clean)
        groups: set[str] = set()
        for group in data.get("proxy-groups") or []:
            if isinstance(group, dict):
                group_name = group.get("name")
                if isinstance(group_name, str) and group_name.strip():
                    groups.add(group_name.strip())
        profiles.append(
            SubscriptionProfile(
                uid=uid,
                name=name,
                file=str(item.get("file")),
                is_current=(uid == current_uid and bool(current_uid)),
                order=order,
                nodes=frozenset(nodes),
                groups=frozenset(groups),
                url=str(item.get("url") or "") if item_type == "remote" else "",
            )
        )

    node_map: dict[str, list[SubscriptionProfile]] = {}
    group_map: dict[str, list[SubscriptionProfile]] = {}
    name_map: dict[str, list[SubscriptionProfile]] = {}
    node_ci_map: dict[str, list[SubscriptionProfile]] = {}
    for profile in profiles:
        for node in profile.nodes:
            node_map.setdefault(node, []).append(profile)
            node_ci_map.setdefault(node.casefold(), []).append(profile)
        for group in profile.groups:
            group_map.setdefault(group, []).append(profile)
        name_map.setdefault(profile.name, []).append(profile)

    return SubscriptionIndex(
        profiles=tuple(profiles),
        node_candidates={k: tuple(v) for k, v in node_map.items()},
        group_candidates={k: tuple(v) for k, v in group_map.items()},
        profiles_by_name={k: tuple(v) for k, v in name_map.items()},
        _node_ci={k: tuple(v) for k, v in node_ci_map.items()},
    )

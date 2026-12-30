"""跨模块共享的轻量数据结构。"""
from __future__ import annotations

from dataclasses import dataclass


@dataclass(frozen=True)
class ObservedConnection:
    """一次轮询观察到的、已经规范化与去隐私化的连接记录。"""

    id: str
    started_at: int  # epoch ms，连接建立时间（用于统计归属）
    last_seen_at: int  # epoch ms，最近一次在快照中观察到
    app: str
    site: str
    proxy_node: str
    proxy_group: str
    subscription: str
    network: str
    connection_type: str
    rule: str
    upload_bytes: int
    download_bytes: int
    chains: tuple[str, ...] = ()

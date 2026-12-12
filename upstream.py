"""上游地址白名单（server.py 与 mimoctl.py 共用）。

历史问题：Web 界面允许把 base_url 改成任意地址，然后一次「测试连接」就会
把 `Authorization: Bearer <MIMO_API_KEY>` 发到对方服务器——等于把上游密钥
白送出去。现在配置只剩 CLI 一个入口，但仍然要用白名单兜底：
默认只允许官方域名，其它主机必须显式写进 MIMO_ALLOWED_UPSTREAM_HOSTS。
"""

from __future__ import annotations

import os
from urllib.parse import urlsplit

DEFAULT_UPSTREAM_HOSTS = frozenset({"api.xiaomimimo.com"})


def allowed_hosts() -> set[str]:
    extra = os.environ.get("MIMO_ALLOWED_UPSTREAM_HOSTS", "")
    return set(DEFAULT_UPSTREAM_HOSTS) | {h.strip().lower() for h in extra.split(",") if h.strip()}


def validate_url(url: str, extra_hosts: set[str] | None = None) -> str:
    """校验并规范化上游地址；不合法抛 ValueError（带可操作的提示）。"""
    url = (url or "").strip().rstrip("/")
    parts = urlsplit(url)
    if parts.scheme not in ("http", "https") or not parts.hostname:
        raise ValueError(f"上游地址必须是 http:// 或 https:// 开头的完整 URL，收到: {url or '(空)'}")
    hosts = allowed_hosts() | {h.lower() for h in (extra_hosts or set())}
    host = parts.hostname.lower()
    if host not in hosts:
        raise ValueError(
            f"上游主机 {host} 不在白名单内（当前允许: {', '.join(sorted(hosts))}）。\n"
            f"确需更换：python mimoctl.py upstream set {url} --allow-host {host}"
        )
    return url

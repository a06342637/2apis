"""出口代理不可用的统一判定（任务模块共享，COD-308）。"""

from __future__ import annotations

import httpx

_KINDS = (httpx.ProxyError, httpx.ConnectError, httpx.ConnectTimeout)


def is_egress_error(error: BaseException) -> bool:
    """出口代理不可用（本地链路问题）的异常 → True。"""
    if isinstance(error, _KINDS):
        return True
    return isinstance(error.__cause__, _KINDS)

"""DEAD 现场探额遇 ReadTimeout 时自动重试 1 次，降低探额抖动误判硬禁用。"""

from __future__ import annotations

from types import SimpleNamespace

import httpx

from src.engine.executor import Executor, ExecutorDeps
from src.engine.scheduler import Scheduler
from src.provider.base import Quota


async def test_dead_quota_probe_retries_once_on_timeout(memory_repo):
    credentials, _db = memory_repo
    cid = credentials.add(provider="miora", credential_data={"uid": "u1"})
    calls = 0

    async def probe_then_ok(_data):
        nonlocal calls
        calls += 1
        if calls == 1:
            raise httpx.ReadTimeout("transient")
        return Quota(remaining=0, total=100, probed_at=1000)

    executor = Executor(ExecutorDeps(
        credentials=credentials,
        providers={"miora": SimpleNamespace(probe_quota=probe_then_ok)},
        scheduler=Scheduler(),
    ))
    assert await executor._probe_quota_uncached(cid, "miora") is True
    assert calls == 2

    # 连续两次超时仍返回 False（保持 DEAD，不掩盖真失效）。
    calls_fail = 0

    async def probe_always_timeout(_data):
        nonlocal calls_fail
        calls_fail += 1
        raise httpx.ReadTimeout("still down")

    cid2 = credentials.add(provider="miora", credential_data={"uid": "u2"})
    executor2 = Executor(ExecutorDeps(
        credentials=credentials,
        providers={"miora": SimpleNamespace(probe_quota=probe_always_timeout)},
        scheduler=Scheduler(),
    ))
    assert await executor2._probe_quota_uncached(cid2, "miora") is False
    assert calls_fail == 2

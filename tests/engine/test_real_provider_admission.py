"""Real Raccoon adapter + executor admission, with an offline HTTP transport."""
from __future__ import annotations

import asyncio
import json
from collections import Counter

import httpx
import pytest

from src.compat.openai.request import parse_chat_request
from src.engine.executor import Executor, ExecutorDeps
from src.engine.inflight import InflightGuard
from src.engine.scheduler import Scheduler
from src.provider.raccoon.client import RaccoonClient, RaccoonProvider
from src.tasks.pacer import Pacer


class OfflineUpstream:
    def __init__(self):
        self.active = Counter()
        self.peak = Counter()
        self.started = asyncio.Event()
        self.release = asyncio.Event()
        self.efforts = []

    async def handle(self, request):
        uid = request.headers["authorization"].removeprefix("Bearer token-")
        body = json.loads(request.content)
        self.efforts.append(body.get("reasoning_effort"))
        upstream = self

        class Stream(httpx.AsyncByteStream):
            async def __aiter__(self):
                upstream.active[uid] += 1
                upstream.peak[uid] = max(upstream.peak[uid], upstream.active[uid])
                upstream.started.set()
                try:
                    await upstream.release.wait()
                    frame = {"model": body["model"], "choices": [{"index": 0,
                             "delta": {"content": "ok"}, "finish_reason": "stop"}]}
                    yield ("data: " + json.dumps(frame) + "\n\ndata: [DONE]\n\n").encode()
                finally:
                    upstream.active[uid] -= 1
                    upstream.started.set()

        return httpx.Response(200, headers={"content-type": "text/event-stream"}, stream=Stream())

    async def wait_active(self, count):
        async with asyncio.timeout(3):
            while sum(self.active.values()) < count:
                self.started.clear()
                await self.started.wait()


def engine(memory_repo, upstream, identities):
    credentials, _db = memory_repo
    for uid in identities:
        credentials.add(provider="raccoon", credential_data={
            "uid": uid, "access_token": f"token-{uid}"})
    http = httpx.AsyncClient(transport=httpx.MockTransport(upstream.handle))
    provider = RaccoonProvider(client=RaccoonClient(stream_client=http),
                               pacer=Pacer(0, 0, allow_concurrent=True, max_concurrency=2))
    guard = InflightGuard(lambda: 0)
    executor = Executor(ExecutorDeps(
        providers={"raccoon": provider}, credentials=credentials, scheduler=Scheduler(),
        default_model="m", inflight=guard, account_admission_timeout_seconds=2,
    ))
    return executor, provider, guard, http


async def complete(executor, session):
    return await executor.complete(parse_chat_request({
        "model": "m", "stream": False, "conversation_id": session,
        "reasoning_effort": "max", "messages": [{"role": "user", "content": "test"}],
    }), username="u", provider_binding="raccoon")


@pytest.mark.parametrize("pool_size", [8, 12])
async def test_three_sessions_use_distinct_ready_real_provider_identities(memory_repo, pool_size):
    upstream = OfflineUpstream()
    executor, provider, guard, http = engine(
        memory_repo, upstream, [f"u{i}" for i in range(pool_size)])
    jobs = [asyncio.create_task(complete(executor, f"s{i}")) for i in range(3)]
    try:
        await upstream.wait_active(3)
        assert sum(value > 0 for value in upstream.active.values()) == 3
        assert guard.total() == 3
        upstream.release.set()
        results = await asyncio.gather(*jobs)
        assert all(result["choices"][0]["message"]["content"] == "ok" for result in results)
        assert upstream.efforts == ["max"] * 3
        assert guard.total() == 0
        assert all(provider.pacer.running(f"u{i}") == 0 for i in range(pool_size))
        assert executor._account_queue.queued == 0
    finally:
        upstream.release.set()
        for job in jobs:
            if not job.done():
                job.cancel()
        await asyncio.gather(*jobs, return_exceptions=True)
        await http.aclose()


async def test_alias_credentials_share_two_slots_and_cancelled_waiter_owns_none(memory_repo):
    upstream = OfflineUpstream()
    executor, provider, guard, http = engine(memory_repo, upstream, ["one"] * 4)
    jobs = [asyncio.create_task(complete(executor, f"s{i}")) for i in range(4)]
    try:
        await upstream.wait_active(2)
        async with asyncio.timeout(3):
            while executor._account_queue.queued < 2:
                await asyncio.sleep(0)
        assert guard.total() == 2
        assert upstream.peak["one"] == 2
        waiting = next(job for job in jobs if not job.done() and
                       job is not jobs[0] and job is not jobs[1])
        waiting.cancel()
        with pytest.raises(asyncio.CancelledError):
            await waiting
        assert guard.total() == 2
        assert provider.pacer.running("one") == 2
        upstream.release.set()
        results = await asyncio.gather(*jobs, return_exceptions=True)
        assert sum(isinstance(result, dict) for result in results) == 3
        assert upstream.peak["one"] == 2
        assert guard.total() == 0 and provider.pacer.running("one") == 0
        assert executor._account_queue.queued == 0
    finally:
        upstream.release.set()
        for job in jobs:
            if not job.done():
                job.cancel()
        await asyncio.gather(*jobs, return_exceptions=True)
        await http.aclose()


async def test_raccoon_queue_budget_capped_at_thirty_seconds(memory_repo, monkeypatch):
    from src.provider.raccoon.client import CHAT_QUEUE_TIMEOUT_SECONDS

    upstream = OfflineUpstream()
    # Unrelated accounts in the same pool must not lift the bound route's cap.
    memory_repo[0].add(provider="miora", credential_data={"uid": "other"})
    executor, _, _, http = engine(memory_repo, upstream, ["single"])
    monkeypatch.setattr(executor._deps, "account_admission_timeout_seconds", 60)
    acquire = executor._account_queue.acquire
    budgets = []

    async def inspect_budget(*args, **kwargs):
        budgets.append(kwargs["deadline"] - executor._clock())
        return await acquire(*args, **kwargs)

    monkeypatch.setattr(executor._account_queue, "acquire", inspect_budget)
    upstream.release.set()
    try:
        await complete(executor, "only")
        assert CHAT_QUEUE_TIMEOUT_SECONDS == 30
        assert budgets == [pytest.approx(30, abs=.5)]
    finally:
        await http.aclose()

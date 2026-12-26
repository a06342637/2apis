"""Offline, stream-independent tests for runtime control-plane coordination."""

from __future__ import annotations

import asyncio

import httpx
import pytest

from src.provider.miora import client as mod
from src.provider.miora.client import MioraClient, MioraHTTPError, MioraLifecycleBusy
from src.provider.miora.credential import MioraCredential


class PrepareProbe:
    def __init__(self, monkeypatch):
        self.client = MioraClient()
        self.credential = MioraCredential(uid="prepare-user", access_token="test-token")
        self.account = self.client._account(self.credential)
        self.writes = []
        self.active = []
        self.resets = []
        self.runtime_calls = 0
        self.runtime_creations = 0
        self.sessions = 0
        self.on_write = None
        self.on_session = None
        monkeypatch.setattr(self.client, "_runtime", self.runtime)
        monkeypatch.setattr(self.client, "_session", self.session)
        monkeypatch.setattr(self.client, "_request", self.request)
        reset_runtime = mod._reset_runtime

        def reset(account):
            # Any sibling write still running when reset happens is a regression.
            assert not self.active
            self.resets.append((
                account.runtime_id, account.catalog_session_id,
                account.applied_tier, account.applied_effort,
            ))
            reset_runtime(account)
            assert account.runtime_id == account.catalog_session_id == ""
            assert account.applied_tier == account.applied_effort == ("", "")

        monkeypatch.setattr(mod, "_reset_runtime", reset)

    async def runtime(self, credential, account):
        assert credential is self.credential and account is self.account
        self.runtime_calls += 1
        if not account.runtime_id:
            self.runtime_creations += 1
            account.runtime_id = f"rt-{self.runtime_creations}"
        return f"endpoint-{account.runtime_id}", f"token-{account.runtime_id}"

    async def session(self, credential, account):
        assert credential is self.credential and account is self.account
        self.sessions += 1
        if self.on_session is not None:
            await self.on_session()
        if not account.catalog_session_id:
            account.catalog_session_id = f"session-{account.runtime_id}"
        return account.catalog_session_id

    async def request(self, credential, method, path, *, body):
        assert credential is self.credential and method == "POST"
        prefix, stage = path.rsplit("/", 1)
        assert prefix == f"{mod.API}/cloud-agent/runtimes/{self.account.runtime_id}"
        stage = {"update-subagent-models": "tier", "update-effort": "effort"}[stage]
        runtime_id = self.account.runtime_id
        self.writes.append((stage, runtime_id, body))
        self.active.append((stage, runtime_id))
        try:
            if self.on_write is not None:
                await self.on_write(stage, runtime_id, body)
            return {}
        finally:
            self.active.remove((stage, runtime_id))

    async def prepare(self, *, tier="pro", payload=None):
        return await self.client._prepare_turn(
            self.credential, self.account, payload or {"messages": []}, tier,
        )


@pytest.fixture()
def probe(monkeypatch):
    return PrepareProbe(monkeypatch)


async def test_double_write_confirms_tier_before_starting_effort(probe):
    tier_started = asyncio.Event()
    release_tier = asyncio.Event()
    effort_started = asyncio.Event()

    async def write(stage, _runtime_id, _body):
        if stage == "tier":
            assert probe.account.applied_tier == ("", "")
            tier_started.set()
            await release_tier.wait()
        else:
            assert probe.account.applied_tier == ("rt-1", "pro")
            assert probe.account.applied_effort == ("", "")
            effort_started.set()
        assert len(probe.active) == 1

    probe.on_write = write
    task = asyncio.create_task(probe.prepare())
    try:
        await asyncio.wait_for(tier_started.wait(), 1)
        # Yield once so a wrongly spawned sibling has a chance to start.
        await asyncio.sleep(0)
        assert not effort_started.is_set()
        release_tier.set()
        assert await task == ("endpoint-rt-1", "token-rt-1", "session-rt-1")
    finally:
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)
    assert probe.writes == [
        ("tier", "rt-1", {"tierKey": "pro"}),
        ("effort", "rt-1", {"effort": "medium"}),
    ]
    assert probe.account.applied_tier == ("rt-1", "pro")
    assert probe.account.applied_effort == ("rt-1", "medium")
    assert not probe.active and not probe.resets


@pytest.mark.parametrize(("tier", "applied_tier", "applied_effort", "stages"), [
    ("pro", ("rt-1", "pro"), ("", ""), ["effort"]),
    ("pro", ("", ""), ("rt-1", "medium"), ["tier", "effort"]),
    ("pro", ("rt-1", "pro"), ("rt-1", "medium"), []),
    ("", ("rt-1", "existing"), ("", ""), ["effort"]),
    ("", ("rt-1", "existing"), ("rt-1", "medium"), []),
    ("pro", ("old-runtime", "pro"), ("old-runtime", "medium"), ["tier", "effort"]),
])
async def test_single_write_and_applied_state_skips(
    probe, tier, applied_tier, applied_effort, stages,
):
    probe.account.applied_tier = applied_tier
    probe.account.applied_effort = applied_effort
    await probe.prepare(tier=tier)
    assert [write[0] for write in probe.writes] == stages
    assert probe.account.applied_tier == (("rt-1", tier) if tier else applied_tier)
    assert probe.account.applied_effort == ("rt-1", "medium")


@pytest.mark.parametrize("effort", ["low", "medium", "high", "xhigh", "max"])
async def test_prepare_preserves_requested_effort_without_downgrade(probe, effort):
    payload = {"messages": [], "reasoning_effort": effort}
    await probe.prepare(payload=payload)
    await probe.prepare(payload=payload)
    assert probe.writes == [
        ("tier", "rt-1", {"tierKey": "pro"}),
        ("effort", "rt-1", {"effort": effort}),
    ]
    assert probe.account.applied_effort == ("rt-1", effort)
    assert payload["reasoning_effort"] == effort


@pytest.mark.parametrize("stage", ["session", "tier", "effort"])
@pytest.mark.parametrize("failure", ["ordinary-400", "ordinary-503", "timeout", "busy"])
async def test_failed_stage_never_commits_unconfirmed_state(probe, stage, failure):
    error = {
        "ordinary-400": MioraHTTPError(400, b"invalid control-plane request"),
        "ordinary-503": MioraHTTPError(503, b"control-plane unavailable"),
        "timeout": httpx.ReadTimeout("control-plane timeout"),
        "busy": MioraLifecycleBusy(502, b"lifecycle update is in progress"),
    }[failure]
    probe.account.applied_tier = ("old-runtime", "old-tier")
    probe.account.applied_effort = ("old-runtime", "high")

    async def fail_session():
        raise error

    async def fail_write(current, _runtime_id, _body):
        if current == stage:
            raise error

    if stage == "session":
        probe.on_session = fail_session
    else:
        probe.on_write = fail_write
    with pytest.raises(type(error)) as caught:
        await probe.prepare()
    assert caught.value is error
    assert probe.runtime_calls == 1
    assert [write[0] for write in probe.writes] == {
        "session": ["tier", "effort"], "tier": ["tier"], "effort": ["tier", "effort"],
    }[stage]
    confirmed_tier = ("", "") if stage == "tier" else ("rt-1", "pro")
    confirmed_effort = ("rt-1", "medium") if stage == "session" else ("", "")
    assert probe.sessions == (1 if stage == "session" else 0)
    if failure in {"ordinary-503", "timeout"}:
        assert len(probe.resets) == 1
        assert probe.account.runtime_id == probe.account.catalog_session_id == ""
        assert probe.account.applied_tier == probe.account.applied_effort == ("", "")
        assert probe.resets[0][2:] == (confirmed_tier, confirmed_effort)
    else:
        assert not probe.resets
        assert probe.account.runtime_id == "rt-1"
        assert probe.account.applied_tier == confirmed_tier
        assert probe.account.applied_effort == confirmed_effort
    assert not probe.active


@pytest.mark.parametrize("stage", ["session", "tier", "effort"])
@pytest.mark.parametrize(("status", "body"), [
    (400, b"set effort failed"),
    (500, b"Sandbox updated but runtime env sync failed"),
])
@pytest.mark.parametrize("persistent", [False, True])
async def test_transient_prepare_retries_only_once_with_revalidation(
    probe, stage, status, body, persistent,
):
    error = MioraHTTPError(status, body)

    async def fail_session():
        if persistent or probe.account.runtime_id == "rt-1":
            raise error

    async def fail_write(current, runtime_id, _body):
        # Exercise a scheduling boundary: a gather sibling could still be writing
        # to rt-1 when the reset callback above runs.
        await asyncio.sleep(0)
        assert len(probe.active) == 1
        if current == stage and (persistent or runtime_id == "rt-1"):
            raise error

    if stage == "session":
        probe.on_session = fail_session
    else:
        probe.on_write = fail_write
    if persistent:
        with pytest.raises(MioraHTTPError) as caught:
            await probe.prepare(payload={"messages": [], "reasoning_effort": "high"})
        assert caught.value.status == (502 if status == 400 else status)
        assert caught.value.body == body
        assert caught.value.prepare_stage == {
            "tier": "update-subagent-models", "effort": "update-effort", "session": "session",
        }[stage]
        assert len(probe.resets) == 2
        assert probe.account.runtime_id == probe.account.catalog_session_id == ""
        assert probe.account.applied_tier == probe.account.applied_effort == ("", "")
    else:
        assert await probe.prepare(payload={"messages": [], "reasoning_effort": "high"}) == (
            "endpoint-rt-2", "token-rt-2", "session-rt-2",
        )
        assert len(probe.resets) == 1
        assert probe.account.applied_tier == ("rt-2", "pro")
        assert probe.account.applied_effort == ("rt-2", "high")
    assert probe.runtime_calls == probe.runtime_creations == 2
    assert not probe.active
    first_writes = [write[0] for write in probe.writes if write[1] == "rt-1"]
    assert first_writes == {
        "session": ["tier", "effort"], "tier": ["tier"], "effort": ["tier", "effort"],
    }[stage]
    assert probe.resets[0][2] == (("rt-1", "pro") if stage != "tier" else ("", ""))
    assert probe.resets[0][3] == (("rt-1", "high") if stage == "session" else ("", ""))
    assert all(write[2] == {"effort": "high"} for write in probe.writes if write[0] == "effort")
    # No old-runtime write can wake up after reset or after prepare has returned.
    writes = list(probe.writes)
    await asyncio.sleep(0)
    assert probe.writes == writes


@pytest.mark.parametrize("stage", ["session", "tier", "effort"])
async def test_cancelled_prepare_leaves_no_background_write_or_retry(probe, stage):
    started = asyncio.Event()
    release = asyncio.Event()

    async def blocked_session():
        started.set()
        await release.wait()

    async def blocked_write(current, _runtime_id, _body):
        if current == stage:
            started.set()
            await release.wait()

    if stage == "session":
        probe.on_session = blocked_session
    else:
        probe.on_write = blocked_write
    task = asyncio.create_task(probe.prepare())
    try:
        await asyncio.wait_for(started.wait(), 1)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
    finally:
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)
    assert not probe.active
    assert probe.runtime_calls == 1 and not probe.resets
    assert probe.account.applied_tier == (("rt-1", "pro") if stage != "tier" else ("", ""))
    assert probe.account.applied_effort == (("rt-1", "medium") if stage == "session" else ("", ""))
    assert probe.sessions == (1 if stage == "session" else 0)
    writes = list(probe.writes)
    release.set()
    await asyncio.sleep(0)
    assert probe.writes == writes
    assert [write[0] for write in writes] == {
        "session": ["tier", "effort"], "tier": ["tier"], "effort": ["tier", "effort"],
    }[stage]


@pytest.mark.parametrize("failure", ["http", "timeout", "cancel"])
async def test_runtime_failure_creates_no_session_or_writes(probe, failure, monkeypatch):
    async def failed_runtime(_credential, _account):
        assert not probe.active
        probe.runtime_calls += 1
        if failure == "http":
            raise MioraHTTPError(500, b"runtime unavailable")
        if failure == "timeout":
            raise httpx.ReadTimeout("runtime lookup timeout")
        raise asyncio.CancelledError()

    monkeypatch.setattr(probe.client, "_runtime", failed_runtime)
    exception = {"http": MioraHTTPError, "timeout": httpx.ReadTimeout,
                 "cancel": asyncio.CancelledError}[failure]
    with pytest.raises(exception):
        await probe.prepare()
    assert probe.runtime_calls == 1
    assert probe.sessions == 0 and not probe.writes and not probe.active and not probe.resets

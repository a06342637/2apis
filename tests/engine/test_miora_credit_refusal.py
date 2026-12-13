"""Miora 零进展拒单现场复探额度：确认零积分后自动暂停并在同组无感换号。"""

from __future__ import annotations

import pytest

from src.compat.openai.request import parse_chat_request
from src.db.conn import Database
from src.db.crypto import CredentialCipher
from src.db.migrate import apply_schema
from src.db.repo import CredentialRepository
from src.engine.affinity import ConversationAffinity
from src.engine.executor import (
    Executor,
    ExecutorDeps,
    NoHealthyCredential,
    _CreditExhaustedTurn,
    _ZeroProgressTurnFailure,
)
from src.engine.inflight import InflightGuard
from src.engine.scheduler import ErrorOutcome, Scheduler
from src.provider.base import (
    ErrKind,
    Event,
    EventKind,
    Model,
    Quota,
    UpstreamIncompleteResponse,
    Usage,
)
from src.provider.miora.client import MioraEmptyResponse
from src.stats.collector import StatsCollector
from tests.helpers.constants import SECRET


class _RefusalMioraProvider:
    def __init__(self) -> None:
        self.calls: list[str] = []
        self.probes: list[str] = []
        self.balances: dict[str, float] = {}
        self.failures: dict[str, Exception] = {}
        self.before_fail = None
        self.emit_partial: set[str] = set()
        self.omit_second_usage = False

    async def probe_quota(self, data: dict) -> Quota:
        uid = data["uid"]
        self.probes.append(uid)
        return Quota(
            remaining=self.balances.get(uid, 250.0),
            total=250.0,
            probed_at=2_000,
        )

    async def stream_chat(self, data: dict, _payload: dict, _model: str):
        uid = data["uid"]
        self.calls.append(uid)
        if uid in self.emit_partial:
            yield Event(kind=EventKind.CONTENT, content="partial draft")
        if uid in self.failures:
            if self.before_fail is not None:
                self.before_fail(uid)
            yield Event(kind=EventKind.USAGE, usage=Usage(0, 0, cached_tokens=0))
            raise self.failures[uid]
        yield Event(kind=EventKind.CONTENT, content=f"reply from {uid}")
        if not self.omit_second_usage:
            yield Event(kind=EventKind.USAGE, usage=Usage(120, 15, cached_tokens=64))
        yield Event(kind=EventKind.FINISH, finish_reason="stop")


@pytest.fixture()
def isolated_repo(tmp_path):
    sub = tmp_path / "db"
    sub.mkdir()
    db = Database(sub / "t.sqlite3")
    apply_schema(db.connect())
    yield CredentialRepository(db, CredentialCipher(SECRET)), db
    db.close()


def _setup_engine(isolated_repo, *, count: int = 2):
    credentials, db = isolated_repo
    provider = _RefusalMioraProvider()
    stats = StatsCollector(db)
    ids = sorted(
        credentials.add(provider="miora", credential_data={"uid": str(i)}, nickname=f"acc-{i}")
        for i in range(count)
    )
    uids = [credentials.credential_data(cid)["uid"] for cid in ids]
    for cid, uid in zip(ids, uids, strict=True):
        credentials.save_quota(cid, Quota(remaining=16.44, total=250.0, probed_at=1_000))
        provider.balances[uid] = 250.0
    executor = Executor(ExecutorDeps(
        credentials=credentials,
        providers={"miora": provider},
        scheduler=Scheduler(),
        default_model="kimi-k3.1-pro",
        inflight=InflightGuard(lambda: 0),
        affinity=ConversationAffinity(ttl_seconds=3600),
        stats=stats,
    ))
    tables = {
        cid: {"kimi-k3.1-pro": Model(id="kimi-k3.1-pro", credit_rate=0.97)}
        for cid in ids
    }
    return executor, credentials, db, provider, ids, uids, tables


def _chat_request(session: str = "conv-1"):
    return parse_chat_request({
        "model": "kimi-k3.1-pro@miora",
        "conversation_id": session,
        "messages": [
            {"role": "user", "content": "step 1"},
            {"role": "assistant", "content": "done 1"},
            {"role": "user", "content": "step 2"},
        ],
    })


async def _execute(executor: Executor, stream: bool, req, **scope):
    if stream:
        return b"".join([chunk async for chunk in executor.stream(req, **scope)])
    return await executor.complete(req, **scope)


def test_credit_exhausted_turn_wrapper_properties():
    miora_err = _CreditExhaustedTurn("miora")
    other_err = _CreditExhaustedTurn("custom")
    assert miora_err.kind() is ErrKind.CREDIT
    assert miora_err.summary == "Miora account credits exhausted"
    assert other_err.summary == "custom account credits exhausted"

    soft_miora = _ZeroProgressTurnFailure("miora")
    soft_other = _ZeroProgressTurnFailure("custom")
    assert soft_miora.kind() is ErrKind.SOFT
    assert soft_miora.summary == "Miora turn refused before any output"
    assert soft_other.summary == "custom turn refused before any output"


@pytest.mark.parametrize("stream", [False, True])
@pytest.mark.parametrize("omit_usage", [False, True])
async def test_miora_zero_credit_refusal_probes_pauses_rotates_and_moves_affinity(
    isolated_repo, stream, omit_usage,
):
    executor, credentials, db, provider, ids, uids, tables = _setup_engine(isolated_repo)
    provider.omit_second_usage = omit_usage
    req = _chat_request("sticky-session")
    # 模拟该会话此前粘定在账号 0 上，随后账号 0 在上游把剩余积分耗尽。
    executor._deps.affinity.remember(req.raw, "alice", ids[0])
    provider.balances[uids[0]] = 0.0
    provider.failures[uids[0]] = UpstreamIncompleteResponse(
        "Miora ACP 对话未成功结束", may_be_credit_exhausted=True,
    )

    scope = {"username": "alice", "credential_ids": tuple(ids), "credential_models": tables}
    result = await _execute(executor, stream, req, **scope)
    if stream:
        assert f"reply from {uids[1]}".encode() in result
        assert b"upstream_incomplete_response" not in result
    else:
        assert result["choices"][0]["message"]["content"] == f"reply from {uids[1]}"

    # 同一次请求内现场复探并切到健康账号 1，账号 0 立即落库自动暂停。
    assert provider.probes == [uids[0]]
    assert provider.calls == [uids[0], uids[1]]
    rows = {row["id"]: row for row in credentials.list_all()}
    assert rows[ids[0]]["enabled"] == 0
    assert rows[ids[0]]["miora_exhausted_at"] == 2_000
    assert rows[ids[0]]["cooling_kind"] == "credit"
    # 若上游没在第二号报 usage，绝不把第一号的 0/0 脏快照当成第二号用量落库。
    recorded = db.connect().execute(
        "SELECT ok, credential_id, input_tokens, output_tokens FROM usage_events",
    ).fetchall()
    assert len(recorded) == 1
    assert recorded[0]["ok"] == 1
    assert recorded[0]["credential_id"] == ids[1]
    assert recorded[0]["input_tokens"] == (None if omit_usage else 120)

    # 下一轮同会话直接命中已迁移粘性的账号 1，不再触碰账号 0。
    await _execute(executor, stream, req, **scope)
    assert provider.calls == [uids[0], uids[1], uids[1]]

    # 积分恢复时同时清掉自动暂停标记与 credit 冷却；非 credit 冷却保持不动。
    credentials.save_quota(ids[0], Quota(remaining=50.0, total=250.0, probed_at=3_000))
    recovered = {row["id"]: row for row in credentials.list_all()}[ids[0]]
    assert recovered["enabled"] == 1
    assert recovered["miora_exhausted_at"] is None
    assert recovered["cooling_until"] is None
    assert recovered["cooling_kind"] is None

    credentials.save_quota(ids[0], Quota(remaining=0.0, total=250.0, probed_at=3_100))
    credentials.save_error(ids[0], ErrorOutcome(cooling_until=9_999, cooling_kind="soft"))
    credentials.save_quota(ids[0], Quota(remaining=20.0, total=250.0, probed_at=3_200))
    soft_kept = {row["id"]: row for row in credentials.list_all()}[ids[0]]
    assert soft_kept["enabled"] == 1
    assert soft_kept["cooling_until"] == 9_999
    assert soft_kept["cooling_kind"] == "soft"


@pytest.mark.parametrize("stream", [False, True])
async def test_miora_known_exhausted_short_circuits_reprobe_and_all_exhausted_reports_credit(
    isolated_repo, stream,
):
    executor, credentials, db, provider, ids, uids, tables = _setup_engine(isolated_repo)
    for uid in uids:
        provider.balances[uid] = 0.0
        provider.failures[uid] = UpstreamIncompleteResponse(
            "Miora ACP 对话未成功结束", may_be_credit_exhausted=True,
        )
    # 模拟快照取完后另一并发请求已把账号 0 探明写回 0：命中本地短路，不再重复出网复探账号 0。
    provider.before_fail = lambda uid: (
        credentials.save_quota(ids[0], Quota(remaining=0.0, total=250.0, probed_at=1_500))
        if uid == uids[0]
        else None
    )
    req = _chat_request("all-empty")
    scope = {"username": "alice", "credential_ids": tuple(ids), "credential_models": tables}
    if stream:
        body = await _execute(executor, True, req, **scope)
        assert b"no_healthy_credential" in body
        assert b"Miora account credits exhausted" in body
    else:
        with pytest.raises(NoHealthyCredential, match="Miora account credits exhausted"):
            await _execute(executor, False, req, **scope)
    assert provider.calls == [uids[0], uids[1]]
    assert provider.probes == [uids[1]]
    row = db.connect().execute("SELECT ok, error_type FROM usage_events").fetchone()
    assert row["ok"] == 0 and row["error_type"] == "rate_limit"


@pytest.mark.parametrize("stream", [False, True])
async def test_miora_funded_zero_progress_refusal_soft_cools_and_rotates_to_healthy_account(
    isolated_repo, stream,
):
    executor, credentials, db, provider, ids, uids, tables = _setup_engine(isolated_repo)
    req = _chat_request("funded-refusal")
    executor._deps.affinity.remember(req.raw, "alice", ids[0])
    provider.balances[uids[0]] = 180.0
    provider.failures[uids[0]] = UpstreamIncompleteResponse(
        "Miora ACP 对话未成功结束", may_be_credit_exhausted=True,
    )

    scope = {"username": "alice", "credential_ids": tuple(ids), "credential_models": tables}
    result = await _execute(executor, stream, req, **scope)
    if stream:
        assert f"reply from {uids[1]}".encode() in result
    else:
        assert result["choices"][0]["message"]["content"] == f"reply from {uids[1]}"

    # 有余额但容器零进展拒单：保持启用、施加 SOFT 短冷却并立即换到健康账号 1，迁移会话粘性。
    assert provider.probes == [uids[0]]
    assert provider.calls == [uids[0], uids[1]]
    row0 = {row["id"]: row for row in credentials.list_all()}[ids[0]]
    assert row0["enabled"] == 1
    assert row0["cooling_kind"] == "soft"
    assert row0["cooling_until"] is not None
    recorded = db.connect().execute("SELECT ok, credential_id FROM usage_events").fetchall()
    assert len(recorded) == 1
    assert recorded[0]["ok"] == 1 and recorded[0]["credential_id"] == ids[1]


@pytest.mark.parametrize("stream", [False, True])
@pytest.mark.parametrize("case,expected_code", [
    ("partial_output", "upstream_incomplete_response"),
    ("non_candidate", "upstream_empty_response"),
])
async def test_miora_non_credit_or_progressed_turn_failure_never_replays(
    memory_repo, stream, case, expected_code,
):
    executor, credentials, db, provider, ids, uids, tables = _setup_engine(memory_repo)
    req = _chat_request(f"no-replay-{case}")
    executor._deps.affinity.remember(req.raw, "alice", ids[0])
    if case == "partial_output":
        provider.balances[uids[0]] = 0.0
        provider.emit_partial.add(uids[0])
        provider.failures[uids[0]] = UpstreamIncompleteResponse(
            "Miora ACP 对话未成功结束", may_be_credit_exhausted=True,
        )
    else:
        provider.balances[uids[0]] = 0.0
        provider.failures[uids[0]] = MioraEmptyResponse("Miora returned no answer content")

    scope = {"username": "alice", "credential_ids": tuple(ids), "credential_models": tables}
    if stream:
        payload = await _execute(executor, True, req, **scope)
        assert expected_code.encode() in payload
    else:
        with pytest.raises((UpstreamIncompleteResponse, MioraEmptyResponse)) as caught:
            await _execute(executor, False, req, **scope)
        assert caught.value.error_code == expected_code

    # 已出正文或非零进展拒单绝不重放到账号 1，也不得误停或冷却账号 0。
    assert provider.calls == [uids[0]]
    assert provider.probes == []
    row0 = {row["id"]: row for row in credentials.list_all()}[ids[0]]
    assert row0["enabled"] == 1
    assert row0["cooling_until"] is None
    logged = db.connect().execute("SELECT ok, error_type FROM usage_events").fetchone()
    assert logged["ok"] == 0
    assert logged["error_type"] == expected_code


@pytest.mark.parametrize("stream", [False, True])
@pytest.mark.parametrize("zero_balance", [True, False])
async def test_miora_489_rate_limit_probes_quota_to_pause_empty_or_soft_cool_funded(
    isolated_repo, stream, zero_balance,
):
    from src.provider.miora.client import MioraHTTPError

    executor, credentials, _db, provider, ids, uids, tables = _setup_engine(isolated_repo)
    provider.balances[uids[0]] = 0.0 if zero_balance else 120.0
    rate_err = MioraHTTPError(429, b"rate limit exceeded")
    rate_err.may_be_credit_exhausted = True
    provider.failures[uids[0]] = rate_err

    req = _chat_request(f"miora-489-{zero_balance}")
    executor._deps.affinity.remember(req.raw, "alice", ids[0])
    scope = {"username": "alice", "credential_ids": tuple(ids), "credential_models": tables}
    result = await _execute(executor, stream, req, **scope)
    if stream:
        assert f"reply from {uids[1]}".encode() in result
    else:
        assert result["choices"][0]["message"]["content"] == f"reply from {uids[1]}"

    assert provider.calls == [uids[0], uids[1]]
    assert provider.probes == [uids[0]]
    row0 = {row["id"]: row for row in credentials.list_all()}[ids[0]]
    if zero_balance:
        assert row0["enabled"] == 0
        assert row0["cooling_kind"] == "credit"
    else:
        assert row0["enabled"] == 1
        assert row0["cooling_kind"] == "soft"


@pytest.mark.parametrize("stream", [False, True])
async def test_all_funded_zero_progress_refusals_record_incomplete_not_rate_limit(
    memory_repo, stream,
):
    executor, _credentials, db, provider, ids, uids, tables = _setup_engine(memory_repo)
    for uid in uids:
        provider.balances[uid] = 180.0
        provider.failures[uid] = UpstreamIncompleteResponse(
            "Miora ACP 对话未成功结束", may_be_credit_exhausted=True,
        )
    req = _chat_request("all-funded-refusal")
    scope = {"username": "alice", "credential_ids": tuple(ids), "credential_models": tables}
    if stream:
        body = await _execute(executor, True, req, **scope)
        assert b"Miora turn refused before any output" in body
    else:
        with pytest.raises(NoHealthyCredential, match="Miora turn refused before any output"):
            await _execute(executor, False, req, **scope)
    row = db.connect().execute("SELECT ok, error_type FROM usage_events").fetchone()
    assert row["ok"] == 0 and row["error_type"] == "upstream_incomplete_response"


def test_failure_type_distinguishes_soft_timeout_refusal_and_5xx_from_rate_limit():
    from src.engine.executor import _failure_type, _StreamTimeout
    from src.provider.miora.acp import AcpHTTPError
    from src.provider.miora.client import MioraHTTPError

    assert _failure_type(ErrKind.SOFT, _ZeroProgressTurnFailure("miora")) == (
        "upstream_incomplete_response"
    )
    assert _failure_type(ErrKind.SOFT, _StreamTimeout(120, "first_event")) == (
        "upstream_first_event_timeout"
    )
    assert _failure_type(ErrKind.SOFT, AcpHTTPError(502, b"bad gateway")) == "upstream_error"
    assert _failure_type(ErrKind.SOFT, MioraHTTPError(429, b"rate limit")) == "rate_limit"


@pytest.mark.parametrize("stream", [False, True])
async def test_retryable_before_output_rotates_without_quota_probe_and_plain_incomplete_does_not(
    memory_repo, stream,
):
    executor, credentials, _db, provider, ids, uids, tables = _setup_engine(memory_repo)
    provider.failures[uids[0]] = UpstreamIncompleteResponse(
        "Miora 对话未成功结束",
        may_be_credit_exhausted=False,
        retryable_before_output=True,
    )
    req = _chat_request(f"retryable-before-output-{stream}")
    scope = {"username": "alice", "credential_ids": tuple(ids), "credential_models": tables}
    result = await _execute(executor, stream, req, **scope)
    if stream:
        assert f"reply from {uids[1]}".encode() in result
    else:
        assert result["choices"][0]["message"]["content"] == f"reply from {uids[1]}"
    assert provider.calls == [uids[0], uids[1]]
    assert provider.probes == []

    # 既非可疑零余额也非未出帧可换号：绝不换号。
    provider.calls.clear()
    provider.failures.clear()
    provider.failures[uids[1]] = UpstreamIncompleteResponse(
        "Miora 对话未成功结束",
        may_be_credit_exhausted=False,
        retryable_before_output=False,
    )
    req2 = _chat_request(f"non-retryable-incomplete-{stream}")
    executor._deps.affinity.remember(req2.raw, "alice", ids[1])
    if stream:
        payload = await _execute(executor, True, req2, **scope)
        assert b"upstream_incomplete_response" in payload
    else:
        with pytest.raises(UpstreamIncompleteResponse):
            await _execute(executor, False, req2, **scope)
    assert provider.calls == [uids[1]]
    assert provider.probes == []


@pytest.mark.parametrize("stream", [False, True])
async def test_first_event_reset_extends_initial_wait_but_never_bypasses_idle_timeout(
    memory_repo, stream,
):
    import asyncio

    from src.request_context import reset_first_event_deadline

    credentials, db = memory_repo
    cid = credentials.add(provider="miora", credential_data={"uid": "u1"}, nickname="acc-0")

    class _ResetProvider:
        def __init__(self, mode: str) -> None:
            self.mode = mode

        async def stream_chat(self, _data: dict, _payload: dict, _model: str):
            if self.mode == "reset_before_first":
                await asyncio.sleep(0.03)
                reset_first_event_deadline()
                await asyncio.sleep(0.03)
                yield Event(kind=EventKind.CONTENT, content="recovered after reset")
                yield Event(kind=EventKind.FINISH, finish_reason="stop")
                return
            if self.mode == "reset_after_emit":
                yield Event(kind=EventKind.CONTENT, content="first chunk")
                await asyncio.sleep(0.02)
                reset_first_event_deadline()
                await asyncio.sleep(0.08)
                yield Event(kind=EventKind.FINISH, finish_reason="stop")
                return
            # timeout 关闭时调用 reset 为安全空操作
            reset_first_event_deadline()
            yield Event(kind=EventKind.CONTENT, content="no timeout")
            yield Event(kind=EventKind.FINISH, finish_reason="stop")

    tables = {cid: {"kimi-k3.1-pro": Model(id="kimi-k3.1-pro", credit_rate=0.0)}}
    req = _chat_request(f"reset-timeout-{stream}")
    scope = {"username": "alice", "credential_ids": (cid,), "credential_models": tables}

    # 1. 首事件前重置：总耗时 0.06s > first_event=0.045s，但单轮仅 0.03s → 正常成功
    exec_reset = Executor(ExecutorDeps(
        credentials=credentials,
        providers={"miora": _ResetProvider("reset_before_first")},
        scheduler=Scheduler(),
        default_model="kimi-k3.1-pro",
        inflight=InflightGuard(lambda: 0),
        stats=StatsCollector(db),
        first_event_timeout_seconds=0.045,
        stream_idle_timeout_seconds=0.2,
    ))
    result = await _execute(exec_reset, stream, req, **scope)
    if stream:
        assert b"recovered after reset" in result
    else:
        assert result["choices"][0]["message"]["content"] == "recovered after reset"

    # 2. 已出帧后调用 reset：不得绕过 idle 超时
    exec_idle = Executor(ExecutorDeps(
        credentials=credentials,
        providers={"miora": _ResetProvider("reset_after_emit")},
        scheduler=Scheduler(),
        default_model="kimi-k3.1-pro",
        inflight=InflightGuard(lambda: 0),
        stats=StatsCollector(db),
        first_event_timeout_seconds=0.2,
        stream_idle_timeout_seconds=0.04,
    ))
    if stream:
        body = await _execute(exec_idle, True, req, **scope)
        assert b"upstream_idle_timeout" in body
    else:
        with pytest.raises(NoHealthyCredential, match="upstream idle timeout"):
            await _execute(exec_idle, False, req, **scope)

    # 3. 关闭首事件超时时调用 reset 不报错
    credentials.revive(cid, force=True)
    exec_off = Executor(ExecutorDeps(
        credentials=credentials,
        providers={"miora": _ResetProvider("off")},
        scheduler=Scheduler(),
        default_model="kimi-k3.1-pro",
        inflight=InflightGuard(lambda: 0),
        stats=StatsCollector(db),
        first_event_timeout_seconds=0,
    ))
    off_result = await _execute(exec_off, stream, req, **scope)
    if stream:
        assert b"no timeout" in off_result
    else:
        assert off_result["choices"][0]["message"]["content"] == "no timeout"


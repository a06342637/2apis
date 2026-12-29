"""Terminal diagnostics retain only safe enums and reset on every ACP RPC."""
from __future__ import annotations

import logging

import httpx
import pytest

from src.provider.base import UpstreamIncompleteResponse
from src.provider.miora.acp import AcpConnection


@pytest.mark.parametrize("source", ["result", "error", "get"])
@pytest.mark.parametrize("reason", [None, "end_turn", "refusal", "SECRET reason", ["SECRET"]])
async def test_terminal_diagnostics_are_finite_and_reset(monkeypatch, source, reason):
    async with httpx.AsyncClient() as http:
        connection = AcpConnection(http, "https://example.test/acp", "SECRET token")
        assert connection.prompt_callback_count == 0
        assert connection.prompt_terminal_source == "unknown"
        assert connection.prompt_stop_reason == "missing"

        async def post(request):
            if source == "get":
                await connection._queue.put({"method": "session/endTurn", "params": {
                    "sessionId": "SECRET session", "stopReason": reason}})
            frame = {"id": request["id"], "result": {"stopReason": reason}}
            if source == "error":
                frame["error"] = {"code": 1, "message": "SECRET error", "data": "SECRET data"}
            await connection._queue.put(frame)
            if source == "result" and reason == "end_turn":
                await connection._queue.put({"method": "session/endTurn", "params": {
                    "sessionId": "SECRET session", "stopReason": "end_turn"}})

        monkeypatch.setattr(connection, "_post", post)
        # Non-prompt RPC needs no endTurn fence, exercising every result/error reason shape.
        method = "session/prompt" if source == "get" else "initialize"
        if source == "get" and reason not in (None, "end_turn"):
            with pytest.raises(UpstreamIncompleteResponse):
                _ = [f async for f in connection.rpc_frames(
                    method, {"sessionId": "SECRET session"})]
        else:
            _ = [f async for f in connection.rpc_frames(method, {"sessionId": "SECRET session"})]
        assert connection.prompt_stop_reason == (
            "missing" if source == "error" else reason if reason in ("end_turn", "refusal")
            else "missing" if reason is None else "unknown")
        assert connection.prompt_terminal_source in ("rpc_result", "rpc_error", "unknown_end_turn")
        # An unrelated following control RPC must not inherit previous terminal/callback state.
        async def empty_post(request):
            await connection._queue.put({"id": request["id"], "result": {}})

        # In the successful result fixture the unused endTurn is old-turn data; discard it.
        while not connection._queue.empty():
            connection._queue.get_nowait()
        monkeypatch.setattr(connection, "_post", empty_post)
        connection.prompt_callback_seen = True
        connection.prompt_callback_count = 9
        _ = [f async for f in connection.rpc_frames("initialize", {})]
        assert connection.prompt_terminal_source == "rpc_result"
        assert connection.prompt_stop_reason == "missing"
        assert connection.prompt_callback_count == 0 and not connection.prompt_callback_seen


async def test_mixed_prompt_rpc_error_diagnostics_never_claim_conflicting_refusal(
    monkeypatch, caplog,
):
    async with httpx.AsyncClient() as http:
        connection = AcpConnection(http, "https://example.test/acp", "SECRET token")

        async def post(request):
            await connection._queue.put({"id": request["id"],
                "error": {"code": 9, "message": "SECRET error", "data": "SECRET data"},
                "result": {"stopReason": "refusal"}})

        monkeypatch.setattr(connection, "_post", post)
        seen = [f async for f in connection.rpc_frames(
            "session/prompt", {"sessionId": "SECRET id"})]
        assert "error" in seen[0]
        assert connection.prompt_terminal_source == "rpc_error"
        assert connection.prompt_stop_reason == "missing"
        assert "SECRET" not in caplog.text and "refusal" not in caplog.text


def test_acp_meta_keys_are_safe_sorted_and_bounded():
    from src.provider.miora.diagnostics import _acp_meta_keys
    assert _acp_meta_keys({"reason": 1, "category": 2, "SECRET-key": 3}) == "category,reason,other"
    assert _acp_meta_keys({}) == "absent"
    legal = {key: i for i, key in enumerate(("reason", "category", "stopReason", "stopDetail",
        "refusalReason", "errorType", "errorCode", "code", "type", "status", "source",
        "usage", "quota", "model"))}
    assert _acp_meta_keys(legal).endswith(",other")
    assert _acp_meta_keys({"SECRET-key": 1}) == "other"


def test_acp_observe_meta_reason_candidates_are_redacted(monkeypatch, caplog):
    from src.provider.miora import diagnostics
    with caplog.at_level(logging.INFO, logger=diagnostics.__name__):
        monkeypatch.setattr(diagnostics, "enabled", lambda: True)
        diagnostics.acp_observe(
            "rpc_reply", {"result": {"_meta": {"stopDetail": "refusal", "secret value": "x"}}})
        diagnostics.acp_observe("rpc_reply", {"_meta": {"reason": "refusal"}})
        diagnostics.acp_observe("rpc_reply", {"error": {"_meta": {"category": "refusal"}}})
        diagnostics.acp_observe("rpc_reply", {"error": {"data": {
            "_meta": {"errorType": "refusal"}}}})
        diagnostics.acp_observe("rpc_reply", {"result": {"_meta": {}}})
    assert "metaReason=refusal" in caplog.text
    assert "metaKeys=stopDetail,other" in caplog.text
    assert "metaKeys=reason" in caplog.text
    assert "metaKeys=category" in caplog.text
    assert "metaKeys=errorType" in caplog.text
    assert "metaKeys=absent" in caplog.text
    assert "SECRET-key" not in caplog.text and "secret value" not in caplog.text

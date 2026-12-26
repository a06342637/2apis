"""Raccoon reasoning effort is validated before any local queue or upstream I/O."""

import httpx
import pytest

from src.compat.openai.request import InvalidRequest
from src.provider.raccoon.client import (
    RaccoonClient,
    RaccoonProvider,
    prepare_body,
    validate_admission_payload,
)
from src.tasks.pacer import Pacer


@pytest.mark.parametrize("effort", [None, "low", "medium", "high", "max"])
def test_reasoning_allowed_values_are_exact_without_mutating_the_request(effort):
    payload = {"messages": [], "reasoning_effort": effort}
    validate_admission_payload(payload)
    RaccoonProvider().validate_admission_payload(payload)
    body = prepare_body(payload, "model")
    if effort is None:
        assert "reasoning_effort" not in body
    else:
        assert body["reasoning_effort"] == effort
    assert payload == {"messages": [], "reasoning_effort": effort}


def test_missing_reasoning_effort_never_injects_a_default():
    assert "reasoning_effort" not in prepare_body({"messages": []}, "model")


@pytest.mark.parametrize("effort", ["minimal", "xhigh", "unknown", "LOW", "", 1, True, [], {}])
async def test_invalid_reasoning_effort_fails_before_busy_queue_or_upstream(effort):
    pacer = Pacer(0, 0, allow_concurrent=True, max_concurrency=1)
    held = pacer.try_acquire("u")

    def unexpected(request):
        pytest.fail("invalid reasoning must not reach network")

    async with httpx.AsyncClient(transport=httpx.MockTransport(unexpected)) as http:
        provider = RaccoonProvider(client=RaccoonClient(stream_client=http), pacer=pacer)
        payload = {"messages": [], "reasoning_effort": effort}
        with pytest.raises(InvalidRequest, match="only supports"):
            provider.validate_admission_payload(payload)
        with pytest.raises(InvalidRequest, match="only supports"):
            prepare_body(payload, "model")
        with pytest.raises(InvalidRequest, match="only supports"):
            await anext(provider.stream_chat({"access_token": "t", "uid": "u"}, payload, "model"))
    assert pacer.running("u") == 1
    held.release()

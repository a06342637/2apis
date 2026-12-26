"""Admission changes retain pre-existing model sampling and session permissions."""

import httpx
import pytest

from src.provider.raccoon.client import (
    RaccoonClient,
    RaccoonProvider,
    UpstreamHTTPError,
    prepare_body,
)
from src.provider.raccoon.credential import RaccoonCredential


@pytest.mark.parametrize("values", [
    {"top_p": .5, "presence_penalty": 1, "frequency_penalty": .5},
    {"top_p": .95, "presence_penalty": 0, "frequency_penalty": 0},
    {"top_p": True, "presence_penalty": "invalid", "frequency_penalty": None},
    {},
])
def test_kimi_sampling_constraints_do_not_touch_unsupported_values_or_other_models(values):
    payload = {"messages": [], **values}
    body = prepare_body(payload, "sn-kimi-k3-1-pro")
    for key, expected in {"top_p": .95, "presence_penalty": 0, "frequency_penalty": 0}.items():
        if key not in values:
            assert key not in body
        elif isinstance(values[key], bool) or not isinstance(values[key], (int, float)):
            assert body[key] == values[key]
        else:
            assert body[key] == expected
    other = prepare_body(payload, "kimi-k30")
    for key, value in values.items():
        assert other[key] == value
    assert payload == {"messages": [], **values}


async def test_waf_403_is_reported_without_attempting_to_bypass_it():
    seen = []

    def blocked(request):
        seen.append(request)
        return httpx.Response(403, content=b"", headers={"X-TT-System-Error": "3"})

    async with httpx.AsyncClient(transport=httpx.MockTransport(blocked)) as http:
        client = RaccoonClient(short_client=http)
        with pytest.raises(UpstreamHTTPError) as caught:
            await client.fetch_models("token")
    assert caught.value.status == 403 and b"x-tt-system-error=3" in caught.value.body
    assert len(seen) == 1


async def test_session_binding_recheck_must_not_overwrite_newly_trusted_session():
    trusted = {"trusted_device": {"device_bind_state": "bound", "trusted": True}}
    unbound = {"trusted_device": {"device_bind_state": "unbound", "needs_bind": True,
                                  "needs_relogin": False, "reason": "session_without_bound_device"}}

    class Client:
        async def visit(self, token):
            return trusted

        async def bind_device(self, *args):
            pytest.fail("the fresh trusted session must not be rebound")

    provider = RaccoonProvider(client=Client())
    assert await provider._bind_unbound_session(RaccoonCredential("t", uid="u"), unbound) is trusted

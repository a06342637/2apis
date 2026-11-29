"""Compatible request parsing keeps supported JSON encodings and bounds decoder depth."""

from __future__ import annotations

import json

import pytest
from starlette.requests import Request

from src.api.deps import read_json_body
from src.compat.openai.request import InvalidRequest


def _request(raw: bytes) -> Request:
    async def receive():
        return {"type": "http.request", "body": raw, "more_body": False}

    return Request({"type": "http"}, receive)


@pytest.mark.parametrize("encoding", ["utf-8-sig", "utf-16", "utf-16-be", "utf-32", "utf-32-be"])
async def test_json_body_preserves_byte_encoding_and_quoted_structural_tokens(encoding):
    value = {"text": ('[{"\\' * 70) + "中文", "args": [{"active": True}]}
    raw = json.dumps(value, ensure_ascii=False).encode(encoding)
    assert await read_json_body(_request(raw)) == value


async def test_json_body_accepts_exact_depth_limit_and_rejects_next_container():
    value = True
    for _ in range(64):
        value = [value]
    assert await read_json_body(_request(json.dumps(value).encode())) == value
    with pytest.raises(InvalidRequest, match="JSON nesting is too deep"):
        await read_json_body(_request(json.dumps([value]).encode()))


@pytest.mark.parametrize("raw", [b"]", b"{\\", b"{]", b'"\xff"'])
async def test_json_body_rejects_invalid_syntax_and_encoding(raw):
    with pytest.raises(InvalidRequest, match="request body is not valid JSON"):
        await read_json_body(_request(raw))

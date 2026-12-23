"""Phase 3 P1 全渠道上游 Bug 修复回归单测（零 Schema 变更）。"""

from __future__ import annotations

import asyncio
import json
from types import SimpleNamespace

import httpx
import pytest

from src.api.admin_auth import resolve_public_callback_url
from src.api.credential_login import (
    schedule_login_validation,
    validate_login_credential,
)
from src.compat.openai.request import InvalidRequest, parse_chat_request
from src.config import Settings
from src.db.conn import Database
from src.db.crypto import CredentialCipher
from src.db.migrate import apply_schema
from src.db.repo import CredentialRepository
from src.engine.executor import (
    Executor,
    ExecutorDeps,
    _content_rejection_reason,
    _event_content_rejection,
)
from src.engine.scheduler import (
    LINGXI_PERMISSION_DENIED_COOLDOWN_SECONDS,
    RACCOON_CLIENT_BLOCKED_COOLDOWN_SECONDS,
    Candidate,
    Scheduler,
    restricted_backoff,
)
from src.engine.sse import SSEFrame
from src.provider.base import ErrKind, Event, EventKind, Model, UpstreamHTTPError
from src.provider.codearts import client as codearts_client
from src.provider.codearts import events as codearts_events
from src.provider.codebuddy import after_tools
from src.provider.codebuddy import client as cb_client
from src.provider.codebuddy import events as cb_events
from src.provider.codebuddy import tools as cb_tools
from src.provider.lingxi import events as lingxi_events
from src.provider.officeace import OfficeAceProvider
from src.provider.officeace import events as officeace_events
from src.provider.probe_failure import relogin_reason
from src.provider.qoder import auth as qoder_auth
from src.provider.qoder import client as qoder_client
from src.provider.qoder import events as qoder_events
from src.provider.qoder.credential import QoderCredential
from src.provider.raccoon import activity as raccoon_activity
from src.provider.raccoon import client as raccoon_client
from src.provider.raccoon import events as raccoon_events
from src.provider.trae import callback as trae_callback
from src.provider.trae import client as trae_client
from src.provider.trae import credential as trae_cred
from src.provider.trae import events as trae_events
from src.provider.zen.client import ZenClient
from tests.helpers.constants import SECRET


def test_raccoon_events_client_sampling_and_bind_contract():
    """小浣熊 200108/200109/200009/1000007、中文失效收窄、Kimi-K3 精确匹配与 bind_device。"""
    # 200108/200109 抢在 429 之前归 RESTRICTED；200108 补 12h retry_at
    b200108 = b'{"error":{"code":200108,"type":"rate_limit_error","message":"blocked"}}'
    b200109 = b'{"error":{"code":200109,"type":"rate_limit_error"}}'
    assert raccoon_events.classify_status(429, b200108) is ErrKind.RESTRICTED
    assert raccoon_events.classify_status(429, b200109) is ErrKind.RESTRICTED
    assert raccoon_events.classify_status(403, "检测到异常调用".encode()) is ErrKind.RESTRICTED
    assert raccoon_events.classify_status(502, "非官方客户端".encode()) is ErrKind.OTHER
    assert raccoon_events.risk_control_retry_at(b200108, 1000) == 1000 + 12 * 3600
    assert raccoon_events.risk_control_retry_at(b200109, 1000) is None
    err = raccoon_client.UpstreamHTTPError(429, b200108)
    assert err.retry_at is not None and err.retry_after_seconds == pytest.approx(12 * 3600)
    assert raccoon_client.UpstreamHTTPError(429, b200108, retry_at=9999).retry_at == 9999
    assert raccoon_client.UpstreamHTTPError(429, b200109).retry_at is None

    # 200009 / 1000007 与 COD-312 收窄中文判据
    assert raccoon_events.classify_status(200, b'{"code": 200009}') is ErrKind.DEAD
    assert raccoon_events.classify_status(200, b'{"code": 1000007}') is ErrKind.CREDIT
    assert raccoon_events.classify_status(403, "请重新登录".encode()) is ErrKind.DEAD
    assert raccoon_events.classify_error("请重新登录") is ErrKind.OTHER
    assert (
        raccoon_events.classify_error(raccoon_events.error_body("200109", "x"))
        is ErrKind.RESTRICTED
    )
    assert (
        raccoon_events.classify_error(raccoon_events.error_body("200009", "x")) is ErrKind.DEAD
    )
    assert (
        raccoon_events.classify_error(raccoon_events.error_body("1000007", "x"))
        is ErrKind.CREDIT
    )

    # unbound 不判 relogin；suspicious / trusted=False 判 relogin
    assert raccoon_activity.session_needs_relogin(None) == ""
    assert (
        raccoon_activity.session_needs_relogin(
            {"trusted_device": {"device_bind_state": "suspicious"}}
        )
        != ""
    )
    assert raccoon_activity.session_needs_relogin({"trusted_device": {"trusted": False}}) != ""

    # Kimi-K3 精确匹配（COD-313）与设备指纹头 / bind_device_body
    body_k3 = raccoon_client.prepare_body(
        {
            "messages": [{"role": "user", "content": "hi"}],
            "top_p": 0.5,
            "presence_penalty": 1,
            "frequency_penalty": True,
        },
        "sn-kimi-k3-1-pro",
    )
    assert body_k3["top_p"] == 0.95 and body_k3["presence_penalty"] == 0
    assert body_k3["frequency_penalty"] is True
    body_k3_same = raccoon_client.prepare_body({"messages": [], "top_p": 0.95}, "kimi_k3")
    assert body_k3_same["top_p"] == 0.95
    body_other = raccoon_client.prepare_body({"messages": [], "top_p": 0.5}, "kimi-k30")
    assert body_other["top_p"] == 0.5
    assert raccoon_client.bind_device_body("dev1")["client_device_id_source"] == "web"
    assert raccoon_client.bind_device_body("dev1")["push_permission"] == "denied"
    hdrs = raccoon_client.request_headers("tok", device_id="dev1")
    assert hdrs["x-client-device-id"] == "dev1"

    # scheduler restricted_backoff
    assert restricted_backoff("raccoon")[0] == RACCOON_CLIENT_BLOCKED_COOLDOWN_SECONDS
    assert restricted_backoff("lingxi")[0] == LINGXI_PERMISSION_DENIED_COOLDOWN_SECONDS
    sched = Scheduler()
    out = sched.note_error(
        Candidate(credential_id="r1", provider="raccoon"), ErrKind.RESTRICTED, now=100
    )
    assert out.cooling_until == 100 + RACCOON_CLIENT_BLOCKED_COOLDOWN_SECONDS


async def test_raccoon_bind_lock_skips_second_bind_after_revisit():
    """b737fb9f: 绑定锁内重读已是 bound 后不再重复 bind_device。"""
    bound_calls = 0

    class _FakeClient:
        async def visit(self, _tok):
            return {"trusted_device": {"device_bind_state": "bound", "trusted": True}}

        async def bind_device(self, _tok, _dev):
            nonlocal bound_calls
            bound_calls += 1
            return {}

    prov = raccoon_client.RaccoonProvider(client=_FakeClient())
    cred = raccoon_client.RaccoonCredential(access_token="t", uid="u_lock_1")
    unbound = {
        "trusted_device": {
            "device_bind_state": "unbound",
            "reason": "session_without_bound_device",
            "needs_bind": True,
            "needs_relogin": False,
        }
    }
    res = await prov._bind_unbound_session(cred, unbound)
    assert res["trusted_device"]["device_bind_state"] == "bound"
    assert bound_calls == 0


async def test_codearts_waf_81011_forbidden_top_p_image_guard_and_display_alias():
    """CodeArts TM.000010051 / CloudWAF / 81011 / top_p / 9.5MiB / 展示名收敛。"""
    assert (
        codearts_events.classify_error_code("TM.000010051 您当前无权调用该模型")
        is ErrKind.BLOCKED
    )
    assert (
        codearts_events.classify_status(400, "TM.000010051 无权调用该模型".encode())
        is ErrKind.BLOCKED
    )
    waf = "InferHub.MaaS.003002002.502 请求被 CloudWAF 访问被拦截"
    assert codearts_events.classify_error_code(waf) is ErrKind.UPSTREAM_SERVER
    assert codearts_events.classify_status(403, waf.encode()) is ErrKind.UPSTREAM_SERVER
    assert (
        codearts_events.classify_error_code("InferHub.ModelArts.81011.403 block")
        is ErrKind.INVALID
    )
    assert (
        codearts_events.classify_status(403, b"InferHub.ModelArts.81011.403") is ErrKind.INVALID
    )
    assert (
        codearts_events.classify_status(400, b"InferHub.001001028 top_p cannot be zero")
        is ErrKind.INVALID
    )

    # Executor 识别 81011 内容拒绝（HTTP 403 与流内 error_message）并透传 InvalidRequest
    ev81011 = Event(
        kind=EventKind.ERROR,
        error_code="ModelArts.81011",
        error_message="InferHub.ModelArts.81011.403",
    )
    assert _event_content_rejection(ev81011) is True
    assert (
        _content_rejection_reason(UpstreamHTTPError(403, b"ModelArts.81011.403"))
        == "code=81011"
    )
    assert _content_rejection_reason(SimpleNamespace(body="81011", status=403)) == "code=81011"

    # top_p 校验 + 图片 9.5MiB 校验
    with pytest.raises(InvalidRequest, match="top_p"):
        codearts_client.prepare_body({"messages": [], "top_p": 0}, "m", chat_id="c")
    with pytest.raises(InvalidRequest, match="top_p"):
        codearts_client.prepare_body({"messages": [], "top_p": True}, "m", chat_id="c")
    assert (
        codearts_client.prepare_body({"messages": [], "top_p": 0.9}, "m", chat_id="c")["top_p"]
        == 0.9
    )

    assert codearts_client.image_base64_bytes({"messages": "bad"}) == 0
    assert (
        codearts_client.image_base64_bytes(
            {
                "messages": [
                    "bad",
                    {"content": "str"},
                    {
                        "content": [
                            "bad",
                            {"type": "text"},
                            {"type": "image_url", "image_url": "bad"},
                            {"type": "image_url", "image_url": {"url": "https://x/a.png"}},
                            {
                                "type": "image_url",
                                "image_url": {"url": "data:image/png,no-b64"},
                            },
                            {"type": "input_image", "image_url": "data:image/png;base64,ABCD"},
                        ]
                    },
                ]
            }
        )
        == 4
    )
    big = "A" * (codearts_client.MAX_IMAGE_BASE64_BYTES + 1)
    with pytest.raises(InvalidRequest, match="image payload too large"):
        codearts_client.prepare_body(
            {
                "messages": [
                    {
                        "role": "user",
                        "content": [
                            {
                                "type": "image_url",
                                "image_url": {"url": f"data:image/png;base64,{big}"},
                            },
                        ],
                    }
                ]
            },
            "m",
            chat_id="c",
        )

    # Executor 透传 prepare_body 抛出的 InvalidRequest（流式与非流式）
    db = Database(":memory:")
    apply_schema(db.connect())
    try:
        creds = CredentialRepository(db, CredentialCipher(SECRET))
        creds.add(provider="codearts", credential_data={"ak": "1"})

        class _BadPrep:
            async def stream_chat(self, *_args):
                raise InvalidRequest("top_p bad")
                yield  # pragma: no cover

        ex = Executor(
            ExecutorDeps(
                providers={"codearts": _BadPrep()},
                credentials=creds,
                scheduler=Scheduler(),
                default_model="glm-5.3",
            )
        )
        req = parse_chat_request(
            {
                "model": "glm-5.3@codearts",
                "stream": True,
                "messages": [{"role": "user", "content": "hi"}],
            }
        )
        frames = [f async for f in ex.stream(req, username="u")]
        assert b"top_p bad" in b"".join(frames)
        with pytest.raises(InvalidRequest, match="top_p bad"):
            await ex.complete(
                parse_chat_request(
                    {
                        "model": "glm-5.3@codearts",
                        "messages": [{"role": "user", "content": "hi"}],
                    }
                ),
                username="u",
            )
        # 首轮 DEAD（attributed=True）后次轮遇 InvalidRequest：不重复落账
        creds.add(provider="codearts", credential_data={"ak": "2"})

        class _DeadErr(UpstreamHTTPError):
            def kind(self):
                return ErrKind.DEAD

        calls = {"n": 0}

        class _DeadThenInvalid:
            async def stream_chat(self, *_args):
                calls["n"] += 1
                if calls["n"] == 1:
                    raise _DeadErr(401, b"dead")
                raise InvalidRequest("top_p bad 2")
                yield  # pragma: no cover

        ex_di = Executor(
            ExecutorDeps(
                providers={"codearts": _DeadThenInvalid()},
                credentials=creds,
                scheduler=Scheduler(),
                default_model="glm-5.3",
            )
        )
        frames_di = [f async for f in ex_di.stream(req, username="u")]
        assert b"top_p bad 2" in b"".join(frames_di)
    finally:
        db.close()

    # _DISPLAY_NAME_ALIASES 收敛展示名、保留 raw id
    models = codearts_client._models_from_items([{"id": "deepseek-v4.1-flash-1017"}])
    assert models[0].id == "deepseek-v4.1-flash-1017"
    assert models[0].name == "DeepSeek V4.1 Flash"


async def test_codebuddy_events_dsh_snapshot_and_after_tools_rescue():
    """CodeBuddy 11133/11101/14401/5xx/DSH 11128/旧快照回落与 11153 单次 paced 抢救。"""
    assert cb_events.classify_status(400, b'{"code":11133}') is ErrKind.IMAGE_FORMAT
    assert (
        cb_events.classify_status(400, b'{"code":11101,"msg":"unsupported content type"}')
        is ErrKind.INVALID
    )
    assert (
        cb_events.classify_status(400, b'{"code":11153,"msg":"must end with a user message"}')
        is ErrKind.INVALID
    )
    assert cb_events.classify_status(400, b'{"code":14401}') is ErrKind.BLOCKED
    assert cb_events.classify_status(502, b"Bad Gateway") is ErrKind.UPSTREAM_SERVER
    assert cb_tools._classify_code(11133) == 400
    assert cb_events.classify_error_code(None) is ErrKind.OTHER
    assert cb_events.classify_error_code(11101, "unsupported content type") is ErrKind.INVALID
    assert (
        cb_events.classify_error_code(11153, "must end with a user message") is ErrKind.INVALID
    )
    assert cb_events.classify_error_code(14401) is ErrKind.BLOCKED
    assert cb_events.classify_error_code(11101, "bad") is ErrKind.REQUEST
    assert cb_events.classify_error_code(11133) is ErrKind.IMAGE_FORMAT
    assert cb_events.classify_error_code(11115) is ErrKind.CONTEXT
    assert cb_events.classify_error_code(99999) is ErrKind.OTHER
    ev = cb_events.parse_frame(
        SSEFrame(event=None, data='{"error":{"code":11133,"msg":"img"}}')
    )
    assert ev is not None and ev.error_kind is ErrKind.IMAGE_FORMAT

    # DSH 11128 中和
    dsh = (
        "You are DeepSeek Harness.\n\n"
        "Use the Read tool, not shell commands like cat.\n\n"
        "Read an existing file before overwriting it with Write."
    )
    cleaned, hits = cb_client._neutralize_text(dsh)
    assert hits >= 3 and "DeepSeek Harness" not in cleaned and "cat" not in cleaned
    # 全段都是指导段 → 不清空整条
    only_dsh = "Use the Read tool, not shell commands like cat."
    assert cb_client._strip_dsh_tool_guidance(only_dsh) == (only_dsh, 0)

    # after_tools 纯函数与 LRU 边界
    after_tools._reset_after_tools_memory()
    assert after_tools.is_after_tools_refusal(Event(kind=EventKind.ERROR, error_code=11153))
    assert after_tools.is_after_tools_refusal(
        Event(kind=EventKind.ERROR, error_message="must end with a user message")
    )
    assert after_tools.is_after_tools_refusal("must end with a user message")
    assert after_tools.is_after_tools_refusal(UpstreamHTTPError(400, b'{"code":11153}'))
    assert not after_tools.is_after_tools_refusal(RuntimeError("other"))
    assert after_tools.repair_after_tools("bad") is None
    assert after_tools.repair_after_tools({"messages": []}) is None
    assert (
        after_tools.repair_after_tools({"messages": [{"role": "user", "content": "hi"}]})
        is None
    )
    assert (
        after_tools.repair_after_tools({"messages": ["bad", {"role": "user", "content": "hi"}]})
        is None
    )
    assert (
        after_tools.repair_after_tools({"messages": [{"role": "assistant", "content": "hi"}]})
        is None
    )
    payload = {
        "messages": [
            {"role": "tool", "content": "ok"},
            {"role": "user", "content": "next"},
        ]
    }
    fixed = after_tools.repair_after_tools(payload)
    assert fixed is not None and fixed["messages"][1] == {"role": "assistant", "content": ""}
    after_tools.remember_after_tools(123)
    after_tools.remember_after_tools("   ")
    for idx in range(after_tools.AFTER_TOOLS_MODEL_LIMIT + 2):
        after_tools.remember_after_tools(f"m{idx}", "k1")
    assert after_tools.apply_remembered_after_tools(123, payload, "k1") is payload
    assert after_tools.apply_remembered_after_tools("m0", payload, "k1") is payload  # evicted
    assert after_tools.apply_remembered_after_tools("m10", payload, "k1") is not payload

    # Provider 动态模型失败沿用旧快照 + 11153 流内/HTTP 重试复用单次 paced 且不重复产出
    class _FakePacer:
        def __init__(self) -> None:
            self.enters = 0

        async def wait_turn(self, _k: str) -> None:
            self.enters += 1

        def release(self, _k: str) -> None:
            return None

    class _FakeCBClient:
        def __init__(self) -> None:
            self.fail_models = False
            self.outcomes: list = []

        async def fetch_models(self, _cred):
            if self.fail_models:
                raise RuntimeError("boom")
            return [Model(id="m-live")]

        async def stream_chat(self, _cred, _payload, _model):
            item = self.outcomes.pop(0)
            if isinstance(item, Exception):
                raise item
            for e in item:
                yield e

    fc = _FakeCBClient()
    pacer = _FakePacer()
    prov = cb_client.CodeBuddyProvider(client=fc, pacer=pacer)
    cred_data = {"bearer_token": "bt", "user_id": "u1"}
    assert [m.id for m in await prov.list_models(cred_data)] == ["m-live"]
    fc.fail_models = True
    assert [m.id for m in await prov.list_models(cred_data)] == ["m-live"]

    # 流内 11153 重试（1 次 paced）
    after_tools._reset_after_tools_memory()
    fc.outcomes = [
        [
            Event(
                kind=EventKind.ERROR,
                error_code=11153,
                error_message="must end with a user message",
            )
        ],
        [Event(kind=EventKind.CONTENT, content="rescued")],
    ]
    got = [e async for e in prov.stream_chat(cred_data, payload, "m-stream")]
    assert [e.content for e in got] == ["rescued"] and pacer.enters == 1

    # HTTP 11153 重试
    after_tools._reset_after_tools_memory()
    fc.outcomes = [
        cb_client.UpstreamHTTPError(400, b'{"code":11153}'),
        [Event(kind=EventKind.CONTENT, content="rescued-http")],
    ]
    got2 = [e async for e in prov.stream_chat(cred_data, payload, "m-http")]
    assert [e.content for e in got2] == ["rescued-http"] and pacer.enters == 2

    # 已出可见帧后遇 11153 不再重复产出
    after_tools._reset_after_tools_memory()
    fc.outcomes = [
        [
            Event(kind=EventKind.CONTENT, content="first"),
            Event(
                kind=EventKind.ERROR,
                error_code=11153,
                error_message="must end with a user message",
            ),
        ]
    ]
    got3 = [e async for e in prov.stream_chat(cred_data, payload, "m-vis")]
    assert len(got3) == 2 and got3[1].kind is EventKind.ERROR

    # 无法修复的形态（HTTP 与流内）直接透传错误
    fc.outcomes = [
        [
            Event(
                kind=EventKind.ERROR,
                error_code=11153,
                error_message="must end with a user message",
            )
        ]
    ]
    got4 = [
        e
        async for e in prov.stream_chat(
            cred_data, {"messages": [{"role": "user", "content": "x"}]}, "m-no-stream"
        )
    ]
    assert len(got4) == 1 and got4[0].error_code == 11153
    fc.outcomes = [cb_client.UpstreamHTTPError(400, b'{"code":11153}')]
    with pytest.raises(cb_client.UpstreamHTTPError):
        [
            e
            async for e in prov.stream_chat(
                cred_data, {"messages": [{"role": "user", "content": "x"}]}, "m-no"
            )
        ]


@pytest.mark.real_upstream("zen")
async def test_trae_qoder_officeace_lingxi_zen_and_set_enabled():
    """TRAE / Qoder / OfficeAce / 灵犀 / Zen 与 set_enabled 修复回归。"""
    # TRAE
    mid, did = trae_callback.new_machine_identity()
    assert len(mid) == 32 and did.isascii() and did.isdigit()
    assert 0 < int(trae_cred.new_checkin_device_id()) <= trae_cred.TRAE_DEVICE_ID_MAX
    assert trae_client._is_legal_device_id("1" * 5000) is False
    assert trae_client._is_legal_device_id("١٢٣") is False
    assert (
        trae_client._normalized_device_id(
            trae_cred.TraeCredential(access_token="", device_id="")
        )
        == ""
    )
    assert (
        "X-Device-Id"
        not in trae_client.solo_headers(trae_cred.TraeCredential(access_token="", device_id=""))
    )
    c_hex = trae_cred.TraeCredential(access_token="tok", uid="u1", device_id="abcdef" * 5)
    norm = trae_client._normalized_device_id(c_hex)
    assert trae_client._is_legal_device_id(norm)
    assert trae_client.solo_headers(c_hex)["X-Device-Id"] == norm
    assert trae_client._is_legal_device_id(
        trae_client.ug_headers(c_hex, device_id="bad")["X-Device-Id"]
    )
    assert trae_events.classify_error_code(4011) is ErrKind.ENDPOINT
    assert trae_events.classify_status(200, b'{"code":4011}') is ErrKind.ENDPOINT

    # OAUTH_CALLBACK_BASE
    s_cb = Settings(
        _env_file=None, APP_SECRET=SECRET, OAUTH_CALLBACK_BASE="http://127.0.0.1:8000/"
    )
    assert resolve_public_callback_url(s_cb) == "http://127.0.0.1:8000/authorize"
    with pytest.raises(ValueError, match="OAUTH_CALLBACK_BASE"):
        Settings(_env_file=None, APP_SECRET=SECRET, OAUTH_CALLBACK_BASE="not-a-url")

    # Qoder realm openapi_host + insufficient_quota
    assert qoder_auth.resolve_realm("") is None
    assert qoder_auth.resolve_realm("intl") == "intl"
    assert qoder_auth.resolve_realm("qoder.sh") == "intl"
    c_intl = QoderCredential(access_token="t", domain="qoder.sh", realm="")
    assert "qoder.sh" in qoder_client.openapi_host(c_intl, "https://openapi.qoder.cn")
    assert (
        qoder_client.openapi_host(
            QoderCredential(access_token="t", realm="", domain=""), "https://fb"
        )
        == "https://fb"
    )
    assert (
        qoder_client.openapi_host(
            SimpleNamespace(
                realm="bad",
                domain="",
                realm_config=lambda: (_ for _ in ()).throw(RuntimeError("x")),
            ),
            "https://fb",
        )
        == "https://fb"
    )
    assert (
        qoder_client.openapi_host(
            SimpleNamespace(
                realm="bad", domain="", realm_config=lambda: SimpleNamespace(openapi="")
            ),
            "https://fb",
        )
        == "https://fb"
    )
    assert qoder_events.is_disabled_quota(b'{"error":{"code":"insufficient_quota"}}') is True
    assert (
        qoder_events.is_disabled_quota("Qoder credits are used up and model is disabled")
        is True
    )
    assert qoder_events.is_disabled_quota('{"error":"plain"}') is False
    assert qoder_events.is_disabled_quota("normal rate limit") is False
    hints = qoder_client._disabled_quota_retry_hints(
        429, b'{"error":{"code":"insufficient_quota"}}', {}, 1000
    )
    assert hints["retry_at"] == 1000 + qoder_events.DISABLED_QUOTA_COOLDOWN_SECONDS
    assert qoder_client._disabled_quota_retry_hints(429, b"normal", {}, 1000) == {}

    oauth = qoder_auth.QoderOAuth(realm="cn")
    sess_intl = await oauth.start("alice", realm="intl")
    assert "qoder.com" in sess_intl.auth_url or "qoder.sh" in sess_intl.auth_url

    # OfficeAce disabled_reason + relogin_reason + validate_login_credential
    assert "APIG.1009" in officeace_events.disabled_reason(b"APIG.1009 invalid")
    assert officeace_events.disabled_reason(b"APIG.0303") == ""
    oa_prov = OfficeAceProvider()

    class _DeadErr(UpstreamHTTPError):
        def kind(self):
            return ErrKind.DEAD

    assert "APIG.1009" in relogin_reason("officeace", _DeadErr(401, b"APIG.1009"), oa_prov)
    assert relogin_reason("officeace", _DeadErr(401, b"APIG.0303"), oa_prov) != ""
    assert relogin_reason("officeace", _DeadErr(401, b"APIG.1009"), object()) != ""

    pending: list = []
    assert schedule_login_validation(SimpleNamespace(), "c1", "codearts", pending) is False
    assert await validate_login_credential(SimpleNamespace(), "c1", "codearts") == ""
    assert (
        await validate_login_credential(SimpleNamespace(registry={}), "c1", "officeace") == ""
    )

    def _boom_data(_cid):
        raise RuntimeError("decrypt")

    assert (
        await validate_login_credential(
            SimpleNamespace(
                registry={"officeace": SimpleNamespace(list_models=lambda _d: None)},
                credentials=SimpleNamespace(credential_data=_boom_data),
            ),
            "c1",
            "officeace",
        )
        == ""
    )
    assert (
        await validate_login_credential(
            SimpleNamespace(
                registry={"officeace": SimpleNamespace(list_models=lambda _d: None)},
                credentials=SimpleNamespace(credential_data=lambda _cid: None),
            ),
            "c1",
            "officeace",
        )
        == ""
    )

    async def _slow(_d):
        await asyncio.sleep(5)

    marked: list = []
    monkey = pytest.MonkeyPatch()
    monkey.setattr("src.api.credential_login.LOGIN_VALIDATION_TIMEOUT_SECONDS", 0.01)
    assert (
        await validate_login_credential(
            SimpleNamespace(
                registry={"officeace": SimpleNamespace(list_models=_slow)},
                credentials=SimpleNamespace(credential_data=lambda _cid: {"k": 1}),
            ),
            "c1",
            "officeace",
        )
        == ""
    )
    monkey.undo()

    async def _dead_list(_d):
        raise _DeadErr(401, b"APIG.1009")

    svc_dead = SimpleNamespace(
        registry={
            "officeace": SimpleNamespace(
                list_models=_dead_list, disabled_reason=oa_prov.disabled_reason
            )
        },
        credentials=SimpleNamespace(
            credential_data=lambda _cid: {"k": 1},
            mark_relogin_required=lambda cid, r: marked.append((cid, r)),
        ),
    )
    assert "APIG.1009" in await validate_login_credential(svc_dead, "c1", "officeace")
    assert marked and marked[0][0] == "c1"
    assert schedule_login_validation(svc_dead, "c1", "officeace", pending) is True
    await asyncio.gather(*list(pending))
    assert pending == []

    async def _ok_list(_d):
        return []

    svc_ok = SimpleNamespace(
        registry={"officeace": SimpleNamespace(list_models=_ok_list)},
        credentials=SimpleNamespace(credential_data=lambda _cid: {"k": 1}),
    )
    assert await validate_login_credential(svc_ok, "c1", "officeace") == ""

    async def _non_dead(_d):
        raise RuntimeError("transient")

    svc_transient = SimpleNamespace(
        registry={"officeace": SimpleNamespace(list_models=_non_dead)},
        credentials=SimpleNamespace(credential_data=lambda _cid: {"k": 1}),
    )
    assert await validate_login_credential(svc_transient, "c1", "officeace") == ""

    # admin_auth 路由覆盖：qoder start 传 realm=intl，officeace poll 返回 validation="pending"
    from fastapi import FastAPI

    from src.api.admin_auth import create_router as create_auth_router
    from src.auth.session import SESSION_COOKIE, create_session_token
    from src.provider.base import AuthResult

    db_auth = Database(":memory:")
    apply_schema(db_auth.connect())
    try:
        creds_auth = CredentialRepository(db_auth, CredentialCipher(SECRET))
        seen_realms: list[str | None] = []

        class _FakeQoderOAuth:
            async def start(self, _user: str, *, realm: str | None = None):
                seen_realms.append(realm)
                return SimpleNamespace(
                    flow="poll", state="st1", auth_url="https://qoder.sh", interval=5,
                    callback_url=None,
                )

        class _FakeOAOAuth:
            async def poll(self, _state: str, _user: str):
                return AuthResult(credential_data={"model_app_key": "k"}, nickname="oa1")

        from src.auth.users import DbUserStore, create_password_hash
        from src.db.repo import AuditRepository, UserRepository

        u_repo = UserRepository(db_auth)
        u_repo.create("root", create_password_hash("pw12345678"), role="admin")
        svc_auth = SimpleNamespace(
            settings=Settings(_env_file=None, APP_SECRET=SECRET),
            users=DbUserStore(u_repo),
            user_repo=u_repo,
            credentials=creds_auth,
            audit=AuditRepository(db_auth),
            registry={"officeace": SimpleNamespace(list_models=_ok_list)},
            upstream_auth={"qoder": _FakeQoderOAuth(), "officeace": _FakeOAOAuth()},
            schedule_probe=lambda _cid: None,
        )
        app_auth = FastAPI()
        app_auth.state.services = svc_auth
        app_auth.state.pending_probes = []
        app_auth.include_router(create_auth_router(svc_auth))
        hdr = {
            "Cookie": f"{SESSION_COOKIE}={create_session_token('root', SECRET)}",
            "X-Requested-With": "XMLHttpRequest",
        }
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app_auth), base_url="http://testserver"
        ) as c_auth:
            r_start = await c_auth.post(
                "/api/auth/upstream/start",
                headers=hdr,
                json={"provider": "qoder", "realm": "intl"},
            )
            assert r_start.status_code == 200 and seen_realms == ["intl"]
            r_poll = await c_auth.post(
                "/api/auth/upstream/poll",
                headers=hdr,
                json={"provider": "officeace", "state": "s1"},
            )
            assert r_poll.status_code == 200 and r_poll.json().get("validation") == "pending"
            await asyncio.gather(*list(app_auth.state.pending_probes))
    finally:
        db_auth.close()

    # set_enabled(True) 同步解除硬禁用（不动冷却）
    db = Database(":memory:")
    apply_schema(db.connect())
    try:
        creds = CredentialRepository(db, CredentialCipher(SECRET))
        assert creds.set_enabled("missing", True) is False
        cid = creds.add(provider="officeace", credential_data={"k": "v"})
        creds.mark_relogin_required(cid, "dead")
        assert creds.set_enabled(cid, True) is True
        row = (
            db.connect()
            .execute(
                "SELECT enabled, disabled, disabled_reason, err_count "
                "FROM credentials WHERE id = ?",
                (cid,),
            )
            .fetchone()
        )
        assert (row["enabled"], row["disabled"], row["disabled_reason"], row["err_count"]) == (
            1,
            0,
            None,
            0,
        )
        assert creds.set_enabled(cid, False) is True
    finally:
        db.close()

    # Lingxi 403 PermissionDenied -> RESTRICTED; 401/UserUnauthorized -> DEAD
    assert lingxi_events.classify_status(403, b"PermissionDenied") is ErrKind.RESTRICTED
    assert lingxi_events.classify_status(403, b"other") is ErrKind.SOFT
    assert lingxi_events.classify_code("UserUnauthorized", "用户无权限") is ErrKind.DEAD
    assert lingxi_events.classify_code("403000001", "PermissionDenied") is ErrKind.RESTRICTED

    # Zen probe_enabled=False skips live probe
    calls = 0

    def _zen_handler(req: httpx.Request) -> httpx.Response:
        nonlocal calls
        calls += 1
        return httpx.Response(200, json={"data": [{"id": "demo-free"}]})

    z = ZenClient(
        probe_enabled=False,
        short_client=httpx.AsyncClient(transport=httpx.MockTransport(_zen_handler)),
    )
    models = await z.fetch_models()
    assert [m.id for m in models] == ["demo-free"] and calls == 1
    await z.aclose()
    assert json.loads('{"ok":true}')["ok"] is True

"""API Key 多选渠道白名单与 Key 级模型别名（纯逻辑 + HTTP 集成回归）。"""

from __future__ import annotations

from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient

from src.api.admin_keys import _parse_model_aliases
from src.api.chat_media_gate import ensure_chat_endpoint
from src.api.deps import ApiKeyPrincipal
from src.api.endpoints import apply_key_aliases
from src.api.miora_preflight import miora_account_scope, preflight_miora, reject_retired_miora
from src.compat.openai.request import InvalidRequest, parse_chat_request
from src.db.conn import Database
from src.db.crypto import CredentialCipher
from src.db.groups import CredentialGroupRepository
from src.db.migrate import apply_schema
from src.db.repo import CredentialRepository
from src.engine.executor import Executor, ExecutorDeps
from src.engine.model_resolver import ModelTarget
from src.engine.scheduler import Candidate, Scheduler
from src.main import build_app
from src.provider.base import Model, Quota
from tests.helpers.auth import isolated_settings as _settings
from tests.helpers.auth import set_session_cookie
from tests.helpers.constants import SECRET
from tests.helpers.events import GOOD
from tests.helpers.startup import wait_for_startup


class _StubProvider:
    def __init__(self, pid: str, models: list[Model]) -> None:
        self.id = pid
        self._models = models
        self.calls: list[str] = []

    async def list_models(self, _data):
        return list(self._models)

    async def stream_chat(self, _cred, _payload, model):
        self.calls.append(model)
        for event in GOOD:
            yield event

    def import_credential(self, raw):  # pragma: no cover - 本用例不调用
        return raw


def test_parse_model_aliases_validation():
    assert _parse_model_aliases("") == ""
    assert _parse_model_aliases("; ;") == ""
    assert _parse_model_aliases("fast=glm-5.3@codearts;smart=kimi-k3.1-pro") == (
        "fast=glm-5.3@codearts;smart=kimi-k3.1-pro"
    )
    assert _parse_model_aliases("fast=glm-5.3", known={"glm-5.3"}) == "fast=glm-5.3"
    with pytest.raises(InvalidRequest, match="缺少 `=`"):
        _parse_model_aliases("just-a-name")
    with pytest.raises(InvalidRequest, match="对外名不能包含 `@`"):
        _parse_model_aliases("foo@bar=glm-5.3")
    with pytest.raises(InvalidRequest, match="目标模型为空"):
        _parse_model_aliases("fast=   ")
    with pytest.raises(InvalidRequest, match="渠道无效"):
        _parse_model_aliases("fast=glm-5.3@unknown_provider")
    with pytest.raises(InvalidRequest, match="渠道无效"):
        _parse_model_aliases("fast=@codearts")
    with pytest.raises(InvalidRequest, match="目标模型不存在"):
        _parse_model_aliases("fast=no-such-model", known={"glm-5.3"})


def test_apply_key_aliases_rewrites_model_and_preserves_explicit_provider():
    req = parse_chat_request({
        "model": "fast",
        "messages": [{"role": "user", "content": "hi"}],
    })
    principal = ApiKeyPrincipal(
        username="alice",
        model_aliases={"fast": "glm-5.3@codearts"},
    )
    rewritten = apply_key_aliases(req, principal)
    assert rewritten.model == "glm-5.3@codearts"
    assert rewritten.raw["model"] == "glm-5.3@codearts"
    # 未命中原样返回同一对象
    other = parse_chat_request({
        "model": "kimi-k3.1-pro",
        "messages": [{"role": "user", "content": "hi"}],
    })
    assert apply_key_aliases(other, principal) is other


def test_group_repository_resolve_accepts_multiselect_binding(tmp_path):
    db = Database(tmp_path / "groups.sqlite3", strict_permissions=False)
    apply_schema(db.connect())
    try:
        creds = CredentialRepository(db, CredentialCipher(SECRET))
        groups = CredentialGroupRepository(db)
        c_miora = creds.add(provider="miora", credential_data={"access_token": "m"})
        c_ca = creds.add(provider="codearts", credential_data={"ak": "1"})
        g_miora = groups.create("miora", "M组", [c_miora])["id"]
        g_ca = groups.create("codearts", "C组", [c_ca])["id"]

        resolved = groups.resolve([g_miora, g_ca], "miora,codearts")
        assert resolved == (c_miora, c_ca)
        with pytest.raises(ValueError, match="does not belong to provider"):
            groups.resolve([g_miora], "codearts,raccoon")
    finally:
        db.close()


def test_multiselect_binding_and_key_aliases_end_to_end(tmp_path):
    ca = _StubProvider("codearts", [Model(id="glm-5.3", name="GLM-5.3")])
    rc = _StubProvider("raccoon", [Model(id="sn-glm-5-4", name="sn-glm-5-4")])
    tr = _StubProvider("trae", [Model(id="trae-only", name="TRAE-Only")])
    app = build_app(_settings(tmp_path), providers={"codearts": ca, "raccoon": rc, "trae": tr})
    c_ca = app.state.credentials.add(provider="codearts", credential_data={"ak": "1"})
    c_rc = app.state.credentials.add(provider="raccoon", credential_data={"access_token": "r"})
    app.state.credentials.add(provider="trae", credential_data={"accessToken": "t"})
    app.state.credentials.save_quota(c_ca, Quota(remaining=100, total=200))
    app.state.credentials.save_quota(c_rc, Quota(remaining=50, total=100))

    g_ca = app.state.services.credential_groups.create("codearts", "CA组", [c_ca])["id"]

    with TestClient(app) as client:
        set_session_cookie(client, "root")
        wait_for_startup(app, client)

        # 触发目录加载
        root_key = app.state.api_keys.create("root")["api_key"]
        r_models = client.get("/v1/models", headers={"Authorization": f"Bearer {root_key}"})
        assert r_models.status_code == 200

        # 管理员创建带多选渠道白名单 + Key 级模型别名的 Key（含分组兼容性校验与 @ 对外名校验）
        bad_alias = client.post("/api/api-keys", json={
            "name": "bad",
            "model_aliases": "fast=missing-model",
        })
        assert bad_alias.status_code == 400
        bad_at_name = client.post("/api/api-keys", json={
            "name": "bad-at",
            "model_aliases": "foo@bar=glm-5.3",
        })
        assert bad_at_name.status_code == 400

        created = client.post("/api/api-keys", json={
            "name": "multi",
            "provider_binding": "codearts,raccoon",
            "model_aliases": "fast=glm-5.3@codearts",
        })
        assert created.status_code == 200, created.text
        key_row = created.json()
        assert key_row["provider_binding"] == "codearts,raccoon"
        assert key_row["model_aliases"] == "fast=glm-5.3@codearts"
        multi_key = key_row["api_key"]

        # /v1/models 仅包含白名单内渠道的模型，不含 trae-only
        multi_headers = {"Authorization": f"Bearer {multi_key}"}
        models = client.get("/v1/models", headers=multi_headers).json()["data"]
        model_ids = {m["id"] for m in models}
        assert {"glm-5.3", "glm-5.4"} <= model_ids
        assert "trae-only" not in model_ids

        # /v1/user/balance 返回白名单内两家渠道额度
        bal = client.get("/v1/user/balance", headers=multi_headers).json()
        assert {p["provider"] for p in bal["providers"]} == {"codearts", "raccoon"}

        # Key 级别名 fast → glm-5.3@codearts 命中 codearts
        chat = client.post(
            "/v1/chat/completions",
            headers={"Authorization": f"Bearer {multi_key}"},
            json={"model": "fast", "messages": [{"role": "user", "content": "hi"}]},
        )
        assert chat.status_code == 200, chat.text
        assert ca.calls[-1] == "glm-5.3"

        # 强制请求白名单外渠道 trae → 400
        blocked = client.post(
            "/v1/chat/completions",
            headers={"Authorization": f"Bearer {multi_key}"},
            json={"model": "trae-only@trae", "messages": [{"role": "user", "content": "hi"}]},
        )
        assert blocked.status_code == 400

        # 目录证明模型仅在白名单外渠道（trae）→ 400
        foreign = client.post(
            "/v1/chat/completions",
            headers={"Authorization": f"Bearer {multi_key}"},
            json={"model": "trae-only", "messages": [{"role": "user", "content": "hi"}]},
        )
        assert foreign.status_code == 400

        # Anthropic count_tokens / Gemini countTokens 也支持 Key 级别名
        ct = client.post(
            "/v1/messages/count_tokens",
            headers={"x-api-key": multi_key},
            json={"model": "fast", "messages": [{"role": "user", "content": "hi"}]},
        )
        assert ct.status_code == 200
        gct = client.post(
            "/v1beta/models/fast:countTokens",
            headers={"x-goog-api-key": multi_key},
            json={"contents": [{"role": "user", "parts": [{"text": "hi"}]}]},
        )
        assert gct.status_code == 200

        # 多选白名单与分组绑定兼容：绑定 codearts 分组成功，编辑清除别名成功
        upd = client.put(f"/api/api-keys/{key_row['id']}", json={
            "group_ids": [g_ca],
            "model_aliases": "",
        })
        assert upd.status_code == 200
        assert set(upd.json()["changed"]) == {"group_ids", "model_aliases"}


def test_miora_preflight_respects_multiselect_binding():
    rows = [
        Candidate(credential_id="m1", provider="miora"),
        Candidate(credential_id="c1", provider="codearts"),
    ]

    class _Creds:
        def candidates(self, providers=None, **_kwargs):
            if not providers:
                return list(rows)
            allowed = set(providers)
            return [row for row in rows if row.provider in allowed]

    services = SimpleNamespace(
        settings=SimpleNamespace(default_model="glm-5.3"),
        model_aliases={
            "miora": {"miora-only": "miora-only", "glm-5.3": "glm-5.3", "gpt-6-sol": "gpt-6-sol"},
            "codearts": {"glm-5.3": "glm-5.3"},
        },
        credentials=_Creds(),
    )
    req_miora_only = parse_chat_request({
        "model": "miora-only",
        "messages": [{"role": "user", "content": "hi"}],
    })
    req_shared = parse_chat_request({
        "model": "glm-5.3",
        "messages": [{"role": "user", "content": "hi"}],
    })
    req_retired = parse_chat_request({
        "model": "gpt-6-sol",
        "messages": [{"role": "user", "content": "hi"}],
    })
    # 多选含 miora 且模型仅 miora 提供 → 进入 miora 账号目录校验
    assert miora_account_scope(services, req_miora_only, "miora,codearts") == ("m1",)
    # 多选含 miora 且两家都有 → 不强制锁死 miora 账号集合
    assert miora_account_scope(services, req_shared, "miora,codearts") == ()
    # 多选不含 miora → 直接跳过
    assert miora_account_scope(services, req_miora_only, "codearts,raccoon") == ()
    # 退役模型仅单绑 miora 或 @miora 时前置拦截，多选不误拦
    reject_retired_miora(services, req_retired, "miora,codearts")
    with pytest.raises(InvalidRequest):
        reject_retired_miora(services, req_retired, "miora")


async def test_multiselect_binding_keeps_native_tools_preference_in_complete_and_stream():
    db = Database(":memory:")
    apply_schema(db.connect())
    try:
        creds = CredentialRepository(db, CredentialCipher(SECRET))
        c_miora = creds.add(provider="miora", credential_data={"access_token": "m"})
        c_ca = creds.add(provider="codearts", credential_data={"ak": "1"})
        # 给 Miora 更高优先级（更早到期），确保若未优先原生工具渠道则会选中 Miora
        creds.save_quota(c_miora, Quota(remaining=50, total=100, cycle_end=1_800_000_000))
        creds.save_quota(c_ca, Quota(remaining=50, total=100, cycle_end=1_900_000_000))

        miora = _StubProvider("miora", [Model(id="glm-5.3", name="GLM-5.3")])
        codearts = _StubProvider("codearts", [Model(id="glm-5.3", name="GLM-5.3")])
        executor = Executor(ExecutorDeps(
            providers={"miora": miora, "codearts": codearts},
            credentials=creds,
            scheduler=Scheduler(),
            default_model="glm-5.3",
            model_aliases={
                "miora": {"glm-5.3": "glm-5.3"},
                "codearts": {"glm-5.3": "glm-5.3"},
            },
        ))
        tool_body = {
            "model": "glm-5.3",
            "messages": [{"role": "user", "content": "hi"}],
            "tools": [{"type": "function", "function": {"name": "ping", "parameters": {}}}],
        }
        # 多选白名单（非流式）：仍优先走原生工具渠道 codearts
        await executor.complete(
            parse_chat_request(tool_body),
            provider_binding="miora,codearts",
        )
        assert len(codearts.calls) == 1 and len(miora.calls) == 0

        # 多选白名单（流式）：同样优先走原生工具渠道 codearts
        stream_req = parse_chat_request({**tool_body, "stream": True})
        frames = [frame async for frame in executor.stream(
            stream_req, provider_binding="miora,codearts")]
        assert frames
        assert len(codearts.calls) == 2 and len(miora.calls) == 0

        # 单选 miora 或显式 @miora：强制走 miora，不越权切去 codearts
        await executor.complete(
            parse_chat_request(tool_body),
            provider_binding="miora",
        )
        await executor.complete(
            parse_chat_request({**tool_body, "model": "glm-5.3@miora"}),
            provider_binding="miora,codearts",
        )
        assert len(miora.calls) == 2 and len(codearts.calls) == 2
    finally:
        db.close()


def test_chat_media_gate_rejects_miora_media_model_under_multiselect_binding():
    image = Model(
        id="gpt-image-2",
        name="GPT Image 2",
        gateway_endpoints=("/v1/images/generations",),
    )
    text = Model(id="glm-5.3", name="GLM 5.3", gateway_endpoints=("/v1/chat/completions",))
    rows = [
        Candidate(credential_id="m1", provider="miora"),
        Candidate(credential_id="c1", provider="codearts"),
    ]

    class _Creds:
        def candidates(self, providers=None, **_kwargs):
            allowed = set(providers) if providers else {"miora", "codearts"}
            return [row for row in rows if row.provider in allowed]

    services = SimpleNamespace(
        settings=SimpleNamespace(default_model="glm-5.3", model_aliases=""),
        registry={"miora": object(), "codearts": object()},
        credentials=_Creds(),
        model_list_cache={
            "miora": {"gpt-image-2": image, "glm-5.3": text},
            "codearts": {"glm-5.3": text},
        },
        model_aliases={
            "miora": {"gpt-image-2": "gpt-image-2", "glm-5.3": "glm-5.3"},
            "codearts": {"glm-5.3": "glm-5.3"},
        },
    )
    multi = ApiKeyPrincipal(username="alice", provider_binding="miora,codearts")
    req_plain = parse_chat_request({
        "model": "gpt-image-2",
        "messages": [{"role": "user", "content": "draw"}],
    })
    req_forced = parse_chat_request({
        "model": "gpt-image-2@miora",
        "messages": [{"role": "user", "content": "draw"}],
    })
    req_text = parse_chat_request({
        "model": "glm-5.3",
        "messages": [{"role": "user", "content": "hi"}],
    })
    # 多选含 miora + 未绑账号：目录收窄到 miora 后正确拦截纯生图模型（裸名与 @miora 均拦截）
    with pytest.raises(InvalidRequest, match="/v1/images/generations"):
        ensure_chat_endpoint(services, req_plain, multi)
    with pytest.raises(InvalidRequest, match="/v1/images/generations"):
        ensure_chat_endpoint(services, req_forced, multi)
    # 文本模型放行
    ensure_chat_endpoint(services, req_text, multi)
    # 白名单不含 miora 时不在媒体门禁误拦（留给执行层按渠道归属 400）
    no_miora = ApiKeyPrincipal(username="alice", provider_binding="codearts,raccoon")
    ensure_chat_endpoint(services, req_plain, no_miora)


async def test_preflight_miora_validate_only_runs_for_miora_only_model_under_multiselect():
    rows = [
        Candidate(credential_id="m1", provider="miora"),
        Candidate(credential_id="c1", provider="codearts"),
    ]

    class _Creds:
        def candidates(self, providers=None, **_kwargs):
            if not providers:
                return list(rows)
            allowed = set(providers)
            return [row for row in rows if row.provider in allowed]

    services = SimpleNamespace(
        settings=SimpleNamespace(default_model="glm-5.3"),
        model_aliases={
            "miora": {"miora-only": "miora-only"},
            "codearts": {"glm-5.3": "glm-5.3"},
        },
        credentials=_Creds(),
        model_list_cache={"miora": {"miora-only": Model(id="miora-only")}},
    )
    req = parse_chat_request({
        "model": "miora-only",
        "messages": [{"role": "user", "content": "hi"}],
        "temperature": 0.5,
    })
    miora_ids = miora_account_scope(services, req, "miora,codearts")
    assert miora_ids == ("m1",)
    principal = ApiKeyPrincipal(username="alice", provider_binding="miora,codearts")
    with pytest.raises(InvalidRequest):
        await preflight_miora(
            services,
            req,
            principal,
            provider_binding="miora" if miora_ids else "miora,codearts",
            validate_only=True,
        )


def test_apply_binding_unknown_model_keeps_full_multiselect_binding():
    """多选白名单 + 目录非空但模型未命中目录时，保留全部白名单渠道而非误拒。"""
    executor = Executor(ExecutorDeps(
        providers={},
        credentials=SimpleNamespace(),
        scheduler=Scheduler(),
        default_model="glm-5.3",
        model_aliases={"codearts": {"glm-5.3": "glm-5.3"}},
    ))
    target = ModelTarget(model="unlisted-model", providers=("codearts", "miora"), forced=False)
    narrowed = executor._apply_binding(target, "codearts,miora")
    assert narrowed == ModelTarget(
        model="unlisted-model", providers=("codearts", "miora"), forced=True)

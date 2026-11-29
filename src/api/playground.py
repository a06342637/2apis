"""Playground：会话鉴权的调试端点（无需 API Key，与 /v1 走同一执行引擎）。

**按人再判一次出站策略**：会话 Cookie 只回答「你是谁」，不回答「你能用哪些
模型、一天能用多少」。缺这一步时任何登录用户（含 viewer）都能直调任意模型，
把 Key 的模型白名单与配额整体绕过——管理台是「人能进门」的地方，进门之后的
出站策略必须落在人身上（`users.allowed_models` / `users.quota`）。

会话推理与 `/v1` 使用同一套模型校验、暂停与流式生命周期，只保留用户级配额，
不生成 API Key 身份。模型目录和其他管理台功能不受推理暂停开关影响。
"""

from __future__ import annotations

from fastapi import APIRouter, Depends, Request

from ..compat.openai.request import parse_chat_request
from ..key_quota import load_key_quota
from .deps import (
    ApiKeyPrincipal,
    Services,
    _ensure_not_paused,
    csrf_protected,
    principal_from_request,
    read_json_body,
)
from .endpoints import dispatch_chat
from .models import serve_display_models, serve_models


def create_router(services: Services) -> APIRouter:
    router = APIRouter()
    executor = services.executor

    @router.get("/api/playground/models")
    async def playground_list_models(request: Request,
                                     include_unavailable: bool = False,
                                     principal=Depends(principal_from_request)):
        # 管理台入口用 stale-while-revalidate：先回缓存的旧列表，过期渠道后台刷，
        # 不把 zen 探活的十几秒压在打开页面上。request 用于把能力分表
        # （app.state.model_benchmarks）随条目透出，与 /v1/models 同一口径。
        #
        # 按人过滤：会话的主体是**用户**而不是 Key，所以只用用户级白名单
        # （`users.allowed_models`，Key 级留空）。缺这一步时受限用户在列表侧
        # 仍能枚举全池模型——调用侧虽然会拦，但模型名本身就是信息。
        # 取不到策略行按「不限制」放行，与调用侧的宽容读路径一致。
        policy = services.user_repo.get(principal.username) or {}
        if include_unavailable:
            return await serve_display_models(
                services, request, str(policy.get("allowed_models") or ""))
        return await serve_models(
            services, request=request,
            user_allowed_models=str(policy.get("allowed_models") or ""))

    @router.post("/api/playground/chat/completions")
    async def playground_chat(request: Request,
                              _csrf: None = Depends(csrf_protected),
                              principal=Depends(principal_from_request)):
        """会话内直接调试：与外部 /v1 走同一执行引擎，用量记到当前用户。

        不走 API Key 鉴权——调试是管理台自带能力，不应强迫用户先造一个 Key；
        但**策略**照 Key 那套判：模型白名单不通过 → 400，配额超限 → 429。
        用户被删/被禁用不在这里判：`principal_from_request` 已按 DB 现读校验。
        取不到策略行时按「不限制」放行，与 Key 配额的宽容读路径一致——脏数据
        不该把调试入口锁死。
        """
        _ensure_not_paused(services)
        chat_request = parse_chat_request(await read_json_body(request))
        record = services.user_repo.get(principal.username) or {}
        policy = ApiKeyPrincipal(
            username=principal.username,
            user_allowed_models=str(record.get("allowed_models") or ""),
            user_quota=load_key_quota(record.get("quota")),
        )
        return await dispatch_chat(
            services, executor, services.settings, request, policy, chat_request,
            admit_user_only=True,
        )

    return router

"""小浣熊专属出口代理管理端点：查询 / 保存热生效 / 在线检测连通性。"""

from __future__ import annotations

import asyncio
import json
import logging
from typing import Any

from fastapi import APIRouter, Body, Depends, Request, Response
from pydantic import ValidationError

from ..audit.actions import ACTION_SETTINGS_UPDATE
from ..auth.rbac import require_admin
from ..compat.openai.request import InvalidRequest
from ..provider.raccoon.proxy_service import RaccoonProxyError, RaccoonProxyService
from .deps import Services, csrf_protected, principal_from_request, request_ip

logger = logging.getLogger(__name__)


def _format_validation_error(error: ValidationError) -> str:
    rows = error.errors(include_input=False, include_context=False, include_url=False)
    parts: list[str] = []
    for row in rows:
        loc = ".".join(str(part) for part in row["loc"])
        msg = str(row["msg"]).removeprefix("Value error, ")
        parts.append(f"{loc}: {msg}" if loc else msg)
    return "；".join(parts)


def create_router(proxy_service: RaccoonProxyService, services: Services) -> APIRouter:
    router = APIRouter(prefix="/api/raccoon/proxy")

    async def call(function, *args):
        try:
            return await asyncio.to_thread(function, *args)
        except ValidationError as error:
            raise InvalidRequest(_format_validation_error(error)) from None
        except RaccoonProxyError as error:
            raise InvalidRequest(str(error)) from None

    @router.get("")
    async def get_proxy(response: Response, principal=Depends(principal_from_request)):
        require_admin(principal)
        response.headers["Cache-Control"] = "no-store"
        return await call(proxy_service.status)

    @router.put("")
    async def update_proxy(
        payload: dict[str, Any],
        request: Request,
        _csrf=Depends(csrf_protected),
        principal=Depends(principal_from_request),
    ):
        require_admin(principal)
        result = await call(proxy_service.save, payload)
        runtime = result["runtime"]
        logger.info(
            "管理员 %s 更新小浣熊出口代理：mode=%s summary=%s",
            principal.username, runtime["mode"], runtime["summary"],
        )
        services.audit.record(
            actor=principal.username,
            action=ACTION_SETTINGS_UPDATE,
            target="raccoon_proxy",
            detail=json.dumps(
                {"mode": runtime["mode"], "summary": runtime["summary"]},
                ensure_ascii=False,
            ),
            ip=request_ip(request, services.settings),
        )
        return result

    @router.post("/test")
    async def test_proxy(
        payload: dict[str, Any] | None = Body(default=None),
        _csrf=Depends(csrf_protected),
        principal=Depends(principal_from_request),
    ):
        require_admin(principal)
        draft = payload if payload else None
        return await call(proxy_service.test, draft)

    return router

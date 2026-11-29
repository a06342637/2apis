"""The HTTP exception adapter does not turn submitted failures into credential errors."""

import httpx
import pytest
from fastapi import FastAPI

from src.provider.miora.client import MioraCloudToolBlocked, MioraEmptyResponse
from src.webapp.handlers import register_exception_handlers


@pytest.mark.parametrize("failure,status", [
    (MioraCloudToolBlocked, 422), (MioraEmptyResponse, 502),
])
async def test_failed_turn_http_status_and_payload(failure, status):
    app = FastAPI()
    register_exception_handlers(app)

    @app.get("/test")
    async def fail():
        raise failure("not public", public="safe description")

    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app),
                                 base_url="http://testserver") as client:
        response = await client.get("/test")
    assert response.status_code == status
    assert response.json()["error"] == {"message": "safe description", "type": "api_error",
                                        "code": failure.error_code, "status": status}

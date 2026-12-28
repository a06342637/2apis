"""小浣熊上游客户端 + Provider 实现。

标准 OpenAI 协议，只有三处渠道私有：Bearer 是网页会话 JWT、免费档看
`billing_effective_multiplier`、未知模型会静默回落（用上游回显的 `model`
兜住）。额度按请求扣积分（每笔 1 分，与 token 量无关）。
"""

from __future__ import annotations

import asyncio
import contextlib
import copy
import json
import logging
import re
import time
from collections.abc import AsyncIterator, Callable
from dataclasses import dataclass, field
from typing import Any
from urllib.parse import parse_qs, urlparse
from weakref import WeakValueDictionary

import httpx

from ...compat.openai.request import InvalidRequest
from ...engine.sse import iter_frames
from ...provider import base
from ...provider.base import ActivityResult, CheckinResult, ErrKind, Event, EventKind, Model, Quota
from ...tasks.pacer import Pacer, paced
from ..admission import DirectLifetime, IdentityCache, Lifetime, ProviderAdmission, Readiness
from ..http_json import json_or_raise
from ..lazy_clients import LazyClients
from ..openai_chunk import is_blank_tool_call
from . import activity as raccoon_activity
from . import credential as raccoon_credential
from . import events as raccoon_events
from . import login as raccoon_login
from .credential import RaccoonCredential

logger = logging.getLogger(__name__)

#: 上游主机（网页与 API 同域）
RACCOON_HOST = "https://xiaohuanxiong.com"
CHAT_QUEUE_TIMEOUT_SECONDS = 30.0
EP_CHAT = "/api/web/llm/v2/chat/completions"
EP_MODELS = "/api/web/llm/v2/model_catalog"
EP_BALANCE = "/api/web/points/v1/balance"
EP_POINTS_TASKS = "/api/web/points/v1/tasks"
EP_GRANT_DESKTOP = "/api/web/desktop/v1/login/points/grant"
EP_GRANT_MOBILE = "/api/web/mobile/v1/login/points/grant"
EP_EXCHANGE_AUTH_CODE = "/api/web/auth/v1/login_with_authorization_code"
EP_BILLS = "/api/web/points/v2/bills"
#: 新人三端积分配置：register_pack 注册即自动到账，无主动领取接口；
#: desktop_login / mobile_login 可由纯网页 token + X-Client-Platform 幂等领取各 3000 分。
NEW_USER_TASK_ORDER: tuple[str, ...] = ("register_pack", "desktop_login", "mobile_login")
NEW_USER_TASK_META: dict[str, dict[str, Any]] = {
    "register_pack": {
        "label": "注册礼包",
        "points": 3000,
        "claimable": False,
        "description": "注册时由服务端自动发放，无需手动领取",
    },
    "desktop_login": {
        "label": "桌面端登录奖励",
        "points": 3000,
        "claimable": True,
        "endpoint": EP_GRANT_DESKTOP,
        "platform": "desktop-windows",
        "description": "模拟桌面端登录发放 +3000 积分（幂等）",
    },
    "mobile_login": {
        "label": "移动端登录奖励",
        "points": 3000,
        "claimable": True,
        "endpoint": EP_GRANT_MOBILE,
        "platform": "mobile-android",
        "description": "模拟移动端登录发放 +3000 积分（幂等）",
    },
}
CLAIMABLE_NEW_USER_TARGETS: tuple[str, ...] = ("desktop_login", "mobile_login")
NEW_USER_CLIENT_VERSION = "v1.1.3"
#: 流水过滤口径：`all` 混消费；`income` 只留发放（签到/到期阶梯用后者）
BILL_TYPE_ALL = "all"
BILL_TYPE_INCOME = "income"
EP_REFRESH = "/api/web/auth/v1/refresh"
EP_HEARTBEAT = "/api/web/auth/v1/devices_current_heartbeat"
#: 网页会话级「页面访问」：每日积分延期/账单物化的触发点（心跳不算）
EP_USER_INFO = "/api/web/auth/v1/user_info"
#: 密码登录（**现行**）：`{nation_code, phone, password}`，后两者 AES-CFB 加密
#: （见 `login.py`）。`nation_code` 带 `+` 前缀（`"+86"`），与旧接口不同。
#:
#: 2026-11-19 更正：浏览器前端早已改用 IAM 登录链路，旧的
#: `POST /api/web/auth/v1/login_with_password` 虽然仍回 200 并给出可用 token，
#: 但**不再补发当天 `daily_grant`**——这是「按需登录成功却依然没积分」的根因。
EP_LOGIN = "/api/iam/v1/auth/login/password/phone"
#: IAM 登录后的**必需**一步：不确认的 token 打任何 `/api/web/*` 都回
#: `400 200901 iam_confirm_required`（实测 2026-11-19）。浏览器在拿到 token 后
#: 立刻发这一枪，之后才去 `user_info`。
EP_IAM_CONFIRM = "/api/web/auth/v1/iam/confirm"
#: 设备绑定：浏览器登录后立刻调用，把**新会话**绑到当前设备上。不绑的会话是
#: `session_without_bound_device`（`trusted=false`），心跳恒 400，也不能延期。
EP_BIND_DEVICE = "/api/web/auth/v1/devices_current_bind"
#: 网页应用首页（`/work` 产品）。积分**真正入账**发生在这个页面启动时：
#: 2026-11-19 实测 0347e5 用 IAM 登录后 7 分钟仍无 `daily_grant`，一打开
#: `/work/home` 就在 09:48:16 到账；834993 同样在页面加载 6 秒后到账。
#: 只打 `user_info`/`balance` 复现不出来（见 `activity.py` 模块文档）。
EP_PAGE_HOME = "/work/home?lang=zh"
#: 页面启动时前端依次拉的几个接口，按浏览器实测顺序串起来（都幂等只读）。
EP_AGREEMENT_CHECK = "/api/iam/v1/products/work/agreement/check"
EP_OFFICE_SETTING = "/api/web/office/v3/setting_info"
EP_ONLINE_ACTIVITY = "/api/web/office/v3/online_activities/current"
#: 活动上报（`event_name=activity`），前端每次页面加载都打；`machine_id` 是
#: 官方 bundle 里写死的常量，照抄即可（服务端按它识别「真人客户端」）。
EP_METRICS = "/api/web/b/v1/m"
PAGE_MACHINE_ID = ("simulator-f31d2afc795804bbff66711fdc50fd44228798698e70"
                   "438c70d4ba1501b248b8")

#: 官方 LLM 子进程的 User-Agent（openai SDK 形态）；不带也不影响调用，
#: 带上只是为了不把自己标成脚本——本渠道没有其它指纹伪装。
OFFICIAL_UA = "AsyncOpenAI/Python 2.8.0"
#: 登录请求单独用浏览器 UA：这是网页表单的真实来源，用 SDK UA 提交登录态
#: 没有先例，换来的是额外的风控风险，不值得省。
LOGIN_UA = ("Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
            "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/156.0.0.0 Safari/537.36")


def validate_admission_payload(payload: dict) -> None:
    effort = payload.get("reasoning_effort")
    if effort is not None and (not isinstance(effort, str)
                               or effort not in ("low", "medium", "high", "max")):
        raise InvalidRequest("Raccoon reasoning_effort only supports low / medium / high / max")


def prepare_body(payload: dict[str, Any], model: str) -> dict[str, Any]:
    """下游请求体 → 上游请求体：深拷 messages、写死 model、强制 stream。

    `messages` 必须深拷贝：下游可能原地改写，不能穿透回引擎持有的
    `request.raw`（会话粘性指纹与续写都读它）。非流式由引擎聚合，故 `stream`
    无条件置 true——与其余渠道同口径，少一条分支。
    """
    validate_admission_payload(payload)
    body = dict(payload)
    if body.get("reasoning_effort") is None:
        body.pop("reasoning_effort", None)
    messages = copy.deepcopy(payload.get("messages"))
    base.normalize_developer_role(messages)
    if isinstance(messages, list):
        for message in messages:
            if isinstance(message, dict) and message.get("role") == "assistant":
                message.pop("reasoning_content", None)
    body["messages"] = messages
    body["model"] = model
    body["stream"] = True
    if body.get("stream_options") is None:
        body["stream_options"] = {"include_usage": True}
    _apply_sampling_constraints(body, model)
    return body


_KIMI_K3_CONSTRAINTS: dict[str, float | int] = {
    "top_p": 0.95, "presence_penalty": 0, "frequency_penalty": 0,
}
_MODEL_SEP = re.compile(r"[._\s]+")


def _is_kimi_k3(model: str) -> bool:
    """`model` 是否 Kimi-K3：按规范化后的独立分段判定，不做子串包含（COD-313）。"""
    name = str(model or "").strip().lower()
    name = name.rsplit("/", 1)[-1].rsplit(":", 1)[-1]
    if name.startswith("sn-"):
        name = name[len("sn-"):]
    name = _MODEL_SEP.sub("-", name)
    return name == "kimi-k3" or name.startswith("kimi-k3-")


def _apply_sampling_constraints(body: dict[str, Any], model: str) -> None:
    """Kimi-K3 采样参数约束：仅当显式包含该键且数值不等时改写。"""
    if not _is_kimi_k3(model):
        return
    for key, want in _KIMI_K3_CONSTRAINTS.items():
        if key not in body:
            continue
        value = body[key]
        if isinstance(value, bool) or not isinstance(value, (int, float)):
            continue
        if value != want:
            body[key] = want


def request_headers(token: str, *, accept: str = "text/event-stream",
                    device_id: str = "", origin: str = RACCOON_HOST) -> dict[str, str]:
    """上游请求头；`device_id` 非空时补浏览器设备头族以规避 200108/200109 风控。"""
    headers = {
        "Authorization": f"Bearer {token}",
        "Content-Type": "application/json",
        "Accept": accept,
        "User-Agent": OFFICIAL_UA,
    }
    if device_id:
        headers.update({
            "Accept-Language": "zh-CN,zh;q=0.9",
            "x-client-device-id": device_id,
            "x-client-platform": "web",
            "x-client-version": "156.0.0.0",
            "x-raccoon-language": "zh",
            "Origin": origin,
            "Referer": f"{origin}/work/home?lang=zh",
        })
    return headers


def bind_device_body(device_id: str) -> dict[str, Any]:
    """设备绑定请求体（上游契约：`client_device_id_source="web"`, `push_permission="denied"`）。"""
    return {
        "application": "web",
        "client_device_id": device_id,
        "client_device_id_source": "web",
        "client_platform": "web",
        "client_version": "156.0.0.0",
        "device_name": "MacBook Pro",
        "os": "macOS",
        "os_version": "15.5",
        "push_permission": "denied",
    }


class UpstreamHTTPError(base.UpstreamHTTPError):
    """上游非 2xx；`kind()` 走本渠道状态码规则，200108 自动补 12h retry_at。"""

    classify_status = staticmethod(raccoon_events.classify_status)

    def __init__(self, status: int, body: bytes, *,
                 retry_at: int | None = None,
                 retry_after_seconds: float | None = None) -> None:
        if retry_at is None:
            now = int(time.time())
            hint = raccoon_events.risk_control_retry_at(body, now)
            if status == 429 and hint is None:
                hint = raccoon_events.http_reset_epoch(body, now)
            if hint is not None:
                retry_at = hint
                retry_after_seconds = float(hint - now)
        super().__init__(status, body, retry_at=retry_at,
                         retry_after_seconds=retry_after_seconds)


class UpstreamProtocolViolation(base.UpstreamProtocolViolation):
    """上游返回了本渠道约定之外的东西（模型回显不一致等）。"""


class ModelServiceDenied(base.UpstreamAccessDenied):
    """A structured 200114 from the chat endpoint, never inferred from free text."""

    def __init__(self, headers: Any) -> None:
        super().__init__("raccoon 200114",
                         public="upstream denied access; no automatic replay performed")
        self.retry_at = base.parse_retry_after(headers, int(time.time()))


class EdgeBlocked(base.UpstreamTurnFailure):
    """Confirmed edge denial, not a login or account failure."""

    error_code = "upstream_edge_blocked"
    status_code = 403


class RaccoonQueueTimeout(UpstreamProtocolViolation):
    """Local waiting is not an upstream credential failure."""

    error_code = "local_queue_timeout"
    summary = "Raccoon local queue timed out"


class LoginRejected(base.UpstreamReloginRequired):
    """密码登录被上游拒绝（账号密码错 / 格式不符）。

    继承 `UpstreamReloginRequired` 是刻意的：这类失败**重试无意义**，再试只会
    累积风控与锁定风险。签到任务捕获它之后把凭证标成「需重新登录」并停手，
    与「刷新令牌已作废」同一处置（见 `tasks/refresh.py` 的同名分支）。
    """


_BIND_LOCKS: dict[str, asyncio.Lock] = {}


def _bind_lock(key: str) -> asyncio.Lock:
    """按凭证 uid 互斥设备绑定，防止签到与活跃上报并发重复 bind 触发 mismatch。"""
    lock = _BIND_LOCKS.get(key)
    if lock is None:
        lock = asyncio.Lock()
        _BIND_LOCKS[key] = lock
    return lock


def _annotate_waf_403(response: Any, raw: bytes) -> bytes:
    """火山引擎 WAF 拦截（空体 403 + x-tt-system-error）补可读诊断，避免日志只剩空冒号。"""
    if response.status_code != 403 or raw.strip():
        return raw
    headers = getattr(response, "headers", None) or {}
    tt_err = headers.get("x-tt-system-error", "")
    proxy_status = headers.get("proxy-status", "")
    details = [
        part for part in (
            f"x-tt-system-error={tt_err}" if tt_err else "",
            f"proxy-status={proxy_status}" if proxy_status else "",
        )
        if part
    ]
    suffix = f" ({', '.join(details)})" if details else ""
    return (
        f"upstream WAF/edge blocked{suffix}; "
        "configure mainland China egress via PROVIDER_PROXIES (raccoon=...)"
    ).encode()


async def _raccoon_json_or_raise(response: Any, label: str, *,
                                 message: str | None = None) -> Any:
    if response.status_code == 403:
        raw = await base.read_body_bounded(response)
        raise UpstreamHTTPError(403, _annotate_waf_403(response, raw))
    return await json_or_raise(
        response, UpstreamHTTPError, label,
        message=message, violation_cls=UpstreamProtocolViolation)


class RaccoonClient(LazyClients):
    """上游 HTTP 客户端。host 可覆盖，便于测试与灰度。"""

    def __init__(
        self,
        *,
        host: str = RACCOON_HOST,
        stream_client: httpx.AsyncClient | None = None,
        short_client: httpx.AsyncClient | None = None,
        proxy: str | None = None,
        proxy_resolver: Callable[[], str | None] | None = None,
    ) -> None:
        self.host = host.rstrip("/")
        self._stream_client = stream_client
        self._short_client = short_client
        self._proxy = proxy
        self._proxy_resolver = proxy_resolver

    async def stream_chat(self, payload: dict[str, Any], model: str,
                          token: str, device_id: str = "") -> AsyncIterator[Event]:
        """POST chat/completions 并逐事件产出；非 2xx 抛 UpstreamHTTPError。

        **模型回显校验**：上游对未知模型名静默回落默认模型（实测 2026-11-04），
        首帧带 `model` 时立即比对，不一致抛协议违规——宁可这次请求失败，也不让
        客户端「问 A 答 B」。
        """
        body = prepare_body(payload, model)
        expected = model.strip().lower()
        async with self._stream.stream(
            "POST", f"{self.host}{EP_CHAT}", json=body,
            headers=request_headers(token, device_id=device_id, origin=self.host),
        ) as response:
            if response.status_code >= 400:
                raw = _annotate_waf_403(response, await base.read_body_bounded(response))
                if response.status_code == 403 and raccoon_events.is_access_denied_body(raw):
                    raise ModelServiceDenied(response.headers)
                if (response.status_code == 403 and response.headers.get("x-tt-system-error")
                        and raccoon_events.classify_status(403, raw) in (
                            base.ErrKind.OTHER, base.ErrKind.REQUEST)):
                    raise EdgeBlocked("raccoon edge blocked", public="upstream edge blocked access")
                raise UpstreamHTTPError(response.status_code, raw,
                                        **base.retry_hints(response.headers, body=raw))
            async for frame in iter_frames(response.aiter_bytes()):
                for event in raccoon_events.parse_frame(frame):
                    if event.kind is EventKind.ERROR:
                        if response.status_code == 200 and raccoon_events.is_access_denied_code(
                                event.error_code):
                            raise ModelServiceDenied(response.headers)
                        hints = base.retry_hints(response.headers)
                        if hints["retry_at"] is not None:
                            event.retry_at = hints["retry_at"]
                            event.retry_after_seconds = hints["retry_after_seconds"]
                    echoed = event.model
                    if isinstance(echoed, str) and echoed.strip() \
                            and echoed.strip().lower() != expected:
                        raise UpstreamProtocolViolation(
                            f"model echo mismatch: asked {model!r}, "
                            f"upstream returned {echoed!r}")
                    yield event

    async def fetch_models(self, token: str) -> list[Model]:
        """GET 模型目录：一层的 `categories[].models[]`，按 id 去重。"""
        response = await self._short.get(
            f"{self.host}{EP_MODELS}",
            headers=request_headers(token, accept="application/json"))
        data = await _raccoon_json_or_raise(
            response, "models", message="non-JSON models response")
        payload = data.get("data") if isinstance(data, dict) else None
        categories = payload.get("categories") if isinstance(payload, dict) else None
        if not isinstance(categories, list):
            raise UpstreamProtocolViolation("models response missing categories")
        models: dict[str, Model] = {}
        for category in categories:
            if not isinstance(category, dict):
                continue
            items = category.get("models")
            if not isinstance(items, list):
                continue
            for item in items:
                model = _model_from_item(item)
                if model is not None:
                    models.setdefault(model.id.lower(), model)
        if not models:
            raise UpstreamProtocolViolation("models api returned no models")
        return list(models.values())

    async def fetch_quota(self, token: str) -> Quota:
        """GET 积分余额 + 流水 → 额度（含四个池的明细与逐笔到期阶梯）。

        上游只给「当前可用」一个总数，没有总量/消费口径；`total=remaining`
        （健康度恒 100 直到 0）。**不编造**其它来源：日额度耗尽与余额耗尽是
        两回事，猜错会让调度把备用渠道误判为已耗尽。

        明细（`packages`）来自 balance 的四个池，逐笔到期（`expiry_ladder`）
        来自流水的 `daily_grant`——两者口径不同，不能互相换算，故分开取。
        流水失败**不影响**余额结论（余额是本接口的主要产物，到期阶梯只是
        调度排序的加分项）：流水拿不到就退化成「无阶梯」。
        """
        response = await self._short.get(
            f"{self.host}{EP_BALANCE}",
            headers=request_headers(token, accept="application/json"))
        data = await _raccoon_json_or_raise(
            response, "balance", message="non-JSON balance response")
        payload = data.get("data") if isinstance(data, dict) else None
        points = payload.get("available_points") if isinstance(payload, dict) else None
        if not isinstance(points, (int, float)) or isinstance(points, bool):
            raise UpstreamProtocolViolation("balance response missing available_points")
        remaining = float(points)
        now = int(time.time())
        # 流水只取一次：明细（逐笔发放 + 到期）与到期阶梯同一份数据，避免
        # 两个请求之间上游又发了一笔导致面板与阶梯对不上。
        items = await self._fetch_income(token)
        packages = raccoon_activity.quota_packages(payload, items)
        # 阶梯与明细同源：组头「窗口内到期」按明细里每笔的**剩余**算，
        # 不再用「发放额」（那样会把已消耗的部分也算成将要过期）。
        ladder = raccoon_activity.ladder_from_packages(packages)
        return Quota(remaining=remaining, total=remaining, packages=packages or None,
                     zero_evidence=(items is not None and data.get("code", 0) == 0
                                    and base.matching_amounts(points)),
                     expiry_ladder=ladder, probed_at=now)

    async def _fetch_income(self, token: str) -> list[Any] | None:
        """发放流水（`type=income`）；失败返回 None（不阻断额度探测）。"""
        try:
            return await self.fetch_bills(token, bill_type=BILL_TYPE_INCOME)
        except (UpstreamHTTPError, UpstreamProtocolViolation):
            return None

    async def fetch_bills(self, token: str,
                          limit: int = raccoon_activity.BILL_LOOKBACK,
                          bill_type: str = BILL_TYPE_ALL) -> list[Any]:
        """GET 积分流水（最近 `limit` 条）。

        `type` 是上游的**服务端过滤**：`all` 混着逐次调用的消费流水，
        `income` 只留发放（`daily_grant` / `reward_grant`）。签到与到期阶梯
        必须用 `income`——`all` 里消费占绝大多数，活跃账号的每日发放会被
        挤出条数窗口（实测 2026-11-10：055920 的 11-09 那笔排在第 62 条，
        60 条窗口里一条 grant 都看不到，于是误报「今日尚未发放」）。
        """
        response = await self._short.get(
            f"{self.host}{EP_BILLS}",
            params={"paging.limit": limit, "type": bill_type},
            headers=request_headers(token, accept="application/json"))
        data = await _raccoon_json_or_raise(
            response, "bills", message="non-JSON bills response")
        payload = data.get("data") if isinstance(data, dict) else None
        items = payload.get("items") if isinstance(payload, dict) else None
        if not isinstance(items, list):
            raise UpstreamProtocolViolation("bills response missing items")
        return items

    async def visit(self, token: str) -> dict[str, Any]:
        """GET 网页会话 `user_info`：模拟一次页面访问（幂等、只读）。

        为什么仍然要它：**不是为了签出积分**（2026-11-18 复测：只拿旧 token 打
        `user_info` 不会补发 `daily_grant`，见 `activity.py` 模块文档），而是为了
        拿到 `trusted_device`——会话是否已被上游判为不可信、需不需要重登，只有
        这个接口会说。另有一个副作用：刷新设备/会话的 `last_seen_at`，让会话
        看起来仍是活的。积分补发只发生在**新登录会话**（`login()`）。
        """
        response = await self._short.get(
            f"{self.host}{EP_USER_INFO}",
            headers=request_headers(token, accept="application/json"))
        data = await _raccoon_json_or_raise(
            response, "user_info", message="non-JSON user_info response")
        payload = data.get("data") if isinstance(data, dict) else None
        return payload if isinstance(payload, dict) else {}

    async def heartbeat(self, token: str, device_id: str) -> dict[str, Any]:
        """POST 设备心跳（网页端真实接口，幂等）。

        缺 `x-client-*` 头族会回 `100002 params_invalid_error` /
        `param client headers required invalid`——实测 2026-11-04。
        """
        headers = request_headers(token, accept="application/json")
        headers.update(raccoon_activity.heartbeat_headers(device_id))
        response = await self._short.post(
            f"{self.host}{EP_HEARTBEAT}", headers=headers)
        data = await _raccoon_json_or_raise(
            response, "heartbeat", message="non-JSON heartbeat response")
        if isinstance(data, dict) and data.get("code", 0) != 0:
            raise UpstreamProtocolViolation("heartbeat returned a business error")
        payload = data.get("data") if isinstance(data, dict) else None
        return payload if isinstance(payload, dict) else {}

    async def fetch_new_user_tasks(self, token: str) -> list[dict[str, Any]]:
        """GET 新人任务状态（register_pack / desktop_login / mobile_login）。"""
        headers = {
            **request_headers(token, accept="application/json, text/plain, */*"),
            "User-Agent": LOGIN_UA,
            "X-Raccoon-Language": "zh-Hans",
            "Origin": self.host,
            "Referer": f"{self.host}/events/tasks",
        }
        response = await self._short.get(f"{self.host}{EP_POINTS_TASKS}", headers=headers)
        data = await _raccoon_json_or_raise(
            response, "points/tasks", message="non-JSON points tasks response")
        payload = data.get("data") if isinstance(data, dict) else None
        raw_states = (payload.get("new_user_task_states")
                      if isinstance(payload, dict) else None)
        state_map: dict[str, str] = {}
        if isinstance(raw_states, list):
            for entry in raw_states:
                if not isinstance(entry, dict):
                    continue
                key = entry.get("key")
                status = entry.get("status")
                if isinstance(key, str) and isinstance(status, str):
                    state_map[key.strip()] = status.strip()
        tasks: list[dict[str, Any]] = []
        for key in NEW_USER_TASK_ORDER:
            meta = NEW_USER_TASK_META[key]
            status = state_map.get(key) or ("completed" if key == "register_pack" else "unknown")
            tasks.append({
                "key": key,
                "label": meta["label"],
                "points": meta["points"],
                "claimable": meta["claimable"],
                "description": meta["description"],
                "status": status,
                "completed": status == "completed",
            })
        return tasks

    async def grant_client_points(self, token: str, target: str) -> dict[str, Any]:
        """POST 领取桌面端或移动端新人登录积分（各 +3000，幂等）。"""
        meta = NEW_USER_TASK_META.get(target)
        if meta is None or not meta.get("claimable"):
            raise ValueError(f"unsupported raccoon point target: {target!r}")
        headers = {
            **request_headers(token, accept="application/json, text/plain, */*"),
            "User-Agent": LOGIN_UA,
            "X-Raccoon-Language": "zh-Hans",
            "X-Client-Platform": meta["platform"],
            "X-Client-Version": NEW_USER_CLIENT_VERSION,
            "Origin": self.host,
            "Referer": f"{self.host}/events/tasks",
        }
        response = await self._short.post(f"{self.host}{meta['endpoint']}", headers=headers)
        data = await _raccoon_json_or_raise(
            response, f"points/grant/{target}",
            message="non-JSON points grant response")
        if not isinstance(data, dict) or data.get("code", 0) != 0:
            raise UpstreamProtocolViolation(
                f"raccoon grant {target} returned a business error")
        payload = data.get("data")
        if not isinstance(payload, dict):
            raise UpstreamProtocolViolation(
                f"raccoon grant {target} response missing data")
        granted = bool(payload.get("granted"))
        popup = payload.get("popup") if isinstance(payload.get("popup"), dict) else {}
        raw_points = popup.get("points")
        points = (int(raw_points)
                  if isinstance(raw_points, (int, float)) and not isinstance(raw_points, bool)
                  else (meta["points"] if granted else 0))
        display_name = (popup.get("display_name")
                        if isinstance(popup.get("display_name"), str)
                        and popup.get("display_name").strip()
                        else meta["label"])
        return {
            "key": target,
            "label": meta["label"],
            "display_name": display_name,
            "granted": granted,
            "already_claimed": not granted,
            "points": points if granted else 0,
        }

    async def exchange_authorization_code(self, code: str) -> dict[str, Any]:
        """POST 桌面授权换码 → 全新 30 天会话（新 sid / 新 exp）。"""
        response = await self._short.post(
            f"{self.host}{EP_EXCHANGE_AUTH_CODE}",
            json={"authorization_code": code},
            headers={
                "Content-Type": "application/json",
                "Accept": "application/json",
                "User-Agent": LOGIN_UA,
                "Origin": self.host,
                "Referer": f"{self.host}/authorize",
            },
        )
        data = await _raccoon_json_or_raise(
            response, "login_with_authorization_code",
            message="non-JSON authorization code exchange response")
        if not isinstance(data, dict) or data.get("code", 0) != 0:
            raise UpstreamProtocolViolation(
                "raccoon authorization code exchange returned a business error")
        payload = data.get("data")
        if not isinstance(payload, dict) or not RaccoonCredential.from_dict(payload).access_token:
            raise UpstreamProtocolViolation(
                "raccoon authorization code exchange response missing access_token")
        return payload

    async def request_external_renew(
        self,
        endpoint: str,
        *,
        payload: dict[str, Any],
        bearer_token: str = "",
        timeout: float = 120.0,
    ) -> dict[str, Any]:
        """调用管理员配置的外部续签服务；接受 authorization_code 或直接返回 access_token。"""
        headers = {
            "Content-Type": "application/json",
            "Accept": "application/json",
            "User-Agent": OFFICIAL_UA,
        }
        if bearer_token:
            headers["Authorization"] = f"Bearer {bearer_token}"
        response = await self._short.post(
            endpoint, json=payload, headers=headers, timeout=timeout)
        data = await _raccoon_json_or_raise(
            response, "external_renew",
            message="non-JSON external renew response")
        if not isinstance(data, dict):
            raise UpstreamProtocolViolation("external renew response must be a JSON object")
        inner = data.get("data") if isinstance(data.get("data"), dict) else data
        raw_code = inner.get("authorization_code") or inner.get("code")
        if isinstance(raw_code, str) and raw_code.strip():
            extracted = extract_authorization_code(raw_code)
            if extracted:
                return await self.exchange_authorization_code(extracted)
        if RaccoonCredential.from_dict(inner).access_token:
            return inner
        raise UpstreamProtocolViolation(
            "external renew response missing authorization_code or access_token")

    async def refresh_token(self, refresh_token: str) -> dict[str, Any]:
        """仅提交刷新票据；不把访问令牌当成刷新失败时的隐式替代。"""
        response = await self._short.post(
            f"{self.host}{EP_REFRESH}", json={"refresh_token": refresh_token})
        data = await _raccoon_json_or_raise(response, "refresh")
        if not isinstance(data, dict) or data.get("code", 0) != 0:
            raise UpstreamProtocolViolation("raccoon refresh returned a business error")
        payload = data.get("data")
        if not isinstance(payload, dict) or not RaccoonCredential.from_dict(payload).access_token:
            raise UpstreamProtocolViolation("raccoon refresh response missing access_token")
        return payload

    async def bind_device(self, token: str, device_id: str) -> dict[str, Any] | None:
        """把当前会话绑定到一台设备（浏览器登录后立刻做的动作，幂等）。

        为什么登录后必须绑：实测新登录的会话是 `session_without_bound_device`
        （`needs_bind=true`, `trusted=false`），此时心跳恒回
        `400 200811 device_bind_required`，且「当天登录后延期 7 天」的判定也
        不成立——浏览器正是靠这一步把会话变成 trusted。

        失败返回 None 而不是抛：绑定只影响「会话可信」，登录本身已经成功
        （token 能聊天、能触发当天补发），不该因为绑定失败把登录整体判负。
        """
        headers = request_headers(token, accept="application/json",
                                  device_id=device_id, origin=self.host)
        payload = bind_device_body(device_id)
        try:
            response = await self._short.post(
                f"{self.host}{EP_BIND_DEVICE}", json=payload, headers=headers)
        except httpx.HTTPError:
            return None
        if response.status_code >= 400:
            return None
        try:
            data = response.json()
        except ValueError:
            return None
        if isinstance(data, dict) and data.get("code", 0) != 0:
            return None
        body = data.get("data") if isinstance(data, dict) else None
        return body if isinstance(body, dict) else {}

    async def login(self, phone: str, password: str) -> dict[str, Any]:
        """手机号 + 密码登录 → `{access_token, refresh_token}`（新会话）。

        走**现行 IAM 链路**：`POST /api/iam/v1/auth/login/password/phone` →
        `POST /api/web/auth/v1/iam/confirm`。加密口径见 `login.py`。

        为什么必须换链路（2026-11-19 实测，勿回退）：旧接口
        `login_with_password` 仍可用、仍发 token，但服务端**不再补发当天
        `daily_grant`**；换成 IAM 登录 + confirm 后同样的账号当天就能拿到 300。
        这解释了此前「自动登录成功、签到仍然没积分」。

        `refresh_token` 在网页会话下与 access 同源（实测 `POST /refresh` 原样
        换回同一张），故只取 `access_token`，不落 refresh。

        抛错口径：

        * 密码短于上游下限 → `LoginRejected`（本地拦，省一次必然被拒的请求）；
        * `401 AUTH_ACCOUNT_OR_PASSWORD_INVALID` / `400 COMMON_INVALID_ARGUMENT`
          → `LoginRejected`：**重试无意义**，只会累积风控与锁定风险；
        * 其余 4xx/5xx → `UpstreamHTTPError`（网络/上游故障，可稍后再试）。
        """
        if len(password) < raccoon_login.MIN_PASSWORD_LENGTH:
            raise LoginRejected(
                f"登录密码少于 {raccoon_login.MIN_PASSWORD_LENGTH} 位，"
                "上游不接受（密码错误或未设置密码请改用网页登录后重贴凭据）")
        body = {
            "nation_code": raccoon_login.NATION_CODE,
            "phone": raccoon_login.encrypt_param(
                raccoon_login.normalize_phone(phone)),
            "password": raccoon_login.encrypt_param(password),
        }
        response = await self._short.post(
            f"{self.host}{EP_LOGIN}", json=body,
            headers={"Content-Type": "application/json",
                     "Accept": "application/json",
                     "Accept-Language": "zh-Hans",
                     "Origin": self.host,
                     "Referer": f"{self.host}/login?lang=zh",
                     "User-Agent": LOGIN_UA})
        raw = await base.read_body_bounded(response)
        if response.status_code >= 400:
            # 账号密码错与参数格式错都属于「这张凭证自愈不了」，不能当网络故障
            # 反复重试——上游对连续失败会加验证码甚至锁号。
            lowered = raw.lower()
            if b"auth_account_or_password_invalid" in lowered \
                    or b"common_invalid_argument" in lowered:
                raise LoginRejected(
                    "上游拒绝登录（手机号或密码错误/格式不符）：请核对凭据里的 "
                    f"phone/password，或改用网页登录后重贴 token（原始响应：{raw[:160]!r}）")
            raise UpstreamHTTPError(response.status_code, raw)
        data = await json_or_raise(
            response, UpstreamHTTPError, "login",
            message="non-JSON login response",
            violation_cls=UpstreamProtocolViolation)
        payload = data.get("data") if isinstance(data, dict) else None
        token = payload.get("access_token") if isinstance(payload, dict) else None
        if not isinstance(token, str) or not token.strip():
            raise UpstreamProtocolViolation("login response missing access_token")
        # IAM 确认是**必需**的：不确认的 token 打 `/api/web/*` 全 400
        # `200901 iam_confirm_required`，等于换了一张不能用的会话。
        await self.confirm_iam(token)
        return payload

    async def page_boot(self, token: str, device_id: str, *,
                        bind: bool = True) -> dict[str, Any] | None:
        """模拟浏览器打开 `/work/home` 的启动序列 —— 每日积分的**实际入账点**。

        为什么登录之外还要这一步（2026-11-19 实测，勿删）：拿 IAM 登录得到的新
        会话只打 `user_info` / `balance`，当天 `daily_grant` 依然不来；把浏览器
        那个页面加载（首页 HTML + 一组启动 XHR + 活动上报）走一遍，积分就在几秒
        内入账。也就是说上游把「补发」挂在**页面启动**这一事件上，而不是登录本
        身——只做 login + bind 的旧实现因此长期「登录成功但没积分」。

        全部幂等只读（`b/v1/m` 只是埋点）。**尽力而为**：每一步的失败都吞掉，
        因为签到判定仍以流水为准，这里失败最多是这一轮少到一笔，不该把登录整体
        判负。返回绑定响应（拿得到时），供调用方写回设备 id。
        """
        headers = {**request_headers(token, accept="application/json"),
                   "Cookie": f"xhx_token={token}",
                   "Accept-Language": "zh-CN,zh;q=0.9",
                   "X-Client-Platform": "web",
                   "X-Client-Version": "156.0.0.0",
                   "X-Client-Device-ID": device_id,
                   "X-Raccoon-Language": "zh",
                   "Origin": self.host,
                   "Referer": f"{self.host}/work/home?lang=zh"}
        # ① 首页 HTML：真正的「页面加载」事件（SSR 侧才看得到浏览器会话）
        with contextlib.suppress(httpx.HTTPError):
            await self._short.get(f"{self.host}{EP_PAGE_HOME}",
                                  headers={**headers, "Accept": "text/html"})
        # ② 页面启动时的接口序列（顺序与浏览器实测一致）
        for path in (EP_AGREEMENT_CHECK, EP_OFFICE_SETTING, EP_ONLINE_ACTIVITY):
            with contextlib.suppress(httpx.HTTPError):
                await self._short.get(f"{self.host}{path}", headers=headers)
        # ③ 绑定 + 心跳：把新会话变成 trusted，同日才认「登录过」
        bound = await self.bind_device(token, device_id) if bind else None
        if isinstance(bound, dict) and isinstance(bound.get("device_id"), str) \
                and bound["device_id"]:
            device_id = bound["device_id"]
        with contextlib.suppress(httpx.HTTPError):
            await self.heartbeat(token, device_id)
        # ④ 活动上报：`machine_id` 是官方 bundle 写死的常量
        with contextlib.suppress(httpx.HTTPError):
            await self._short.post(
                f"{self.host}{EP_METRICS}",
                headers={**headers, "Content-Type": "application/json"},
                json={
                    "common_header": {"client_agent": LOGIN_UA,
                                      "machine_id": PAGE_MACHINE_ID},
                    "metrics": [{"metric_type": "event", "event": {
                        "event_name": "activity",
                        "event_params": {"id": "1", "name": "activity",
                                         "prompt": str(int(time.time() * 1000))}}}],
                })
        return bound

    async def confirm_iam(self, token: str) -> dict[str, Any]:
        """IAM 登录后确认（浏览器同款第二步，幂等）。

        不调这一步的会话对 `/api/web/*` 一律不可用（`400 200901
        iam_confirm_required`），签到/绑定/流水全部读不到。失败抛
        `UpstreamHTTPError`：确认不成功说明这次登录拿不到可用会话，调用方
        应把它当登录失败处理，而不是把半张会话落库。
        """
        response = await self._short.post(
            f"{self.host}{EP_IAM_CONFIRM}",
            json={"registration_attribution": {"registration_source": "web"}},
            headers={**request_headers(token, accept="application/json"),
                     "Origin": self.host,
                     "Referer": f"{self.host}/"})
        data = await json_or_raise(
            response, UpstreamHTTPError, "iam/confirm",
            message="non-JSON iam/confirm response",
            violation_cls=UpstreamProtocolViolation)
        return data if isinstance(data, dict) else {}


def extract_authorization_code(raw: str) -> str:
    """提取小浣熊桌面授权码：兼容裸 code、JSON、query 串和 `office-raccoon://` 回调地址。"""
    text = (raw or "").strip()
    if not text:
        return ""
    if text.startswith(("{", "[")):
        try:
            parsed_json = json.loads(text)
        except ValueError:
            return ""
        if isinstance(parsed_json, dict):
            candidate = (parsed_json.get("authorization_code")
                         or parsed_json.get("code")
                         or (parsed_json.get("data") or {}).get("authorization_code")
                         if isinstance(parsed_json.get("data"), dict)
                         else (parsed_json.get("authorization_code") or parsed_json.get("code")))
            return candidate.strip() if isinstance(candidate, str) else ""
        return ""
    if "://" in text:
        parsed_url = urlparse(text)
        for source in (parsed_url.query, parsed_url.fragment):
            values = parse_qs(source)
            for key in ("authorization_code", "code"):
                items = values.get(key)
                if items and items[0].strip():
                    return items[0].strip()
        return ""
    if "=" in text and not any(ch.isspace() for ch in text):
        values = parse_qs(text.lstrip("?#"))
        for key in ("authorization_code", "code"):
            items = values.get(key)
            if items and items[0].strip():
                return items[0].strip()
    if any(ch.isspace() for ch in text):
        return ""
    return text


def extract_account_identity(
    user_info: dict[str, Any] | None, *, fallback_uid: str = "",
) -> tuple[str, str]:
    """从 `/api/web/auth/v1/user_info` 提取 `(phone, uid)`（命名用：手机号优先、兜底 uid）。"""
    sources: list[dict[str, Any]] = []
    if isinstance(user_info, dict):
        sources.append(user_info)
        nested = user_info.get("user")
        if isinstance(nested, dict):
            sources.append(nested)
    phone = ""
    uid = ""
    for src in sources:
        if not phone:
            for key in ("phone", "phone_number", "mobile", "masked_phone", "tel"):
                value = src.get(key)
                if isinstance(value, str) and value.strip():
                    phone = value.strip()
                    break
        if not uid:
            for key in ("uid", "user_id", "id"):
                value = src.get(key)
                if isinstance(value, int) and not isinstance(value, bool) and value > 0:
                    uid = str(value)
                    break
                if isinstance(value, str) and value.strip():
                    uid = value.strip()
                    break
    return phone, uid or fallback_uid.strip()


def _positive_int(value: Any) -> int | None:
    if isinstance(value, int) and not isinstance(value, bool) and value > 0:
        return value
    return None


def _model_from_item(item: Any) -> Model | None:
    """目录条目 → 中立 Model；缺 id 的条目跳过。

    倍率取 `billing_effective_multiplier`（含限时优惠后的**实际**倍率）：
    0 就是免费（调度器会优先选），非 0 透传。上下文/输出上限从上游
    `params.context_window` / `params.max_tokens` 读取，缺失或无效留 None（不猜）。
    """
    if not isinstance(item, dict):
        return None
    model_id = item.get("name") or item.get("model_name")
    if not isinstance(model_id, str) or not model_id.strip():
        return None
    tags = item.get("tags")
    tag_set = {str(tag).lower() for tag in tags} if isinstance(tags, list) else set()
    rate = item.get("billing_effective_multiplier")
    params = item.get("params")
    max_input = (_positive_int(params.get("context_window"))
                 if isinstance(params, dict) else None)
    max_output = (_positive_int(params.get("max_tokens"))
                  if isinstance(params, dict) else None)
    return Model(
        id=model_id.strip(),
        name=model_id.strip(),
        credit_rate=(float(rate)
                     if isinstance(rate, (int, float)) and not isinstance(rate, bool)
                     else None),
        max_input_tokens=max_input,
        max_output_tokens=max_output,
        supports_images=("vision" in tag_set) if tag_set else None,
        supports_tool_call=True,
        supports_reasoning=("reasoning" in tag_set) if tag_set else None,
    )


@dataclass(slots=True)
class _StreamTiming:
    """仅记录到达时间/上游自报计数；不保留正文、工具参数或身份。"""

    started: float
    upstream_ttfb_ms: int | None = None
    first_progress_ms: float | None = None
    first_content_ms: float | None = None
    first_tool_ms: float | None = None
    last_progress_ms: float = 0.0
    usage_reported: bool = False
    output_tokens: int | None = None
    reasoning_tokens: int | None = None
    usage_after_progress: bool = False
    finish_seen: bool = False
    error_seen: bool = False

    def observe(self, event: Event, now: float) -> None:
        elapsed = round(max(0.0, (now - self.started) * 1000), 3)
        if self.upstream_ttfb_ms is None:
            self.upstream_ttfb_ms = int(elapsed)
        text = event.kind in (EventKind.CONTENT, EventKind.REASONING) and bool(event.content)
        tool = event.kind is EventKind.TOOL_CALLS and any(
            isinstance(call, dict) and not is_blank_tool_call(call)
            for call in event.tool_calls or []
        )
        if event.kind is EventKind.CONTENT and text and self.first_content_ms is None:
            self.first_content_ms = elapsed
        if tool and self.first_tool_ms is None:
            self.first_tool_ms = elapsed
        if text or tool:
            if self.first_progress_ms is None:
                self.first_progress_ms = elapsed
            self.last_progress_ms = elapsed
            # 前置 usage 或中途 usage 不冒充最终完整计数。
            self.usage_after_progress = False
            self.finish_seen = False
        if event.kind is EventKind.USAGE and event.usage is not None:
            self.usage_reported = True
            self.output_tokens = event.usage.output_tokens
            self.reasoning_tokens = event.usage.reasoning_tokens
            self.usage_after_progress = True
        if event.kind is EventKind.FINISH:
            self.finish_seen = True
        if event.kind is EventKind.ERROR:
            self.error_seen = True

    def summary(self, outcome: str, now: float) -> dict[str, Any]:
        window_ms = (None if self.first_progress_ms is None else
                     round(max(0.0, self.last_progress_ms - self.first_progress_ms), 3))
        usage_complete = (outcome == "completed" and self.output_tokens is not None
                          and self.usage_after_progress)
        # 完整上报 + 至少 200ms 的首末进展到达窗口才估速。output_tokens 包含
        # 思考时不重复相加；思考计数未知时不猜正文 token/TPS。不是解码速率。
        tps = None
        if usage_complete and window_ms is not None and window_ms >= 200:
            tps = round(self.output_tokens * 1000 / window_ms, 3)
        return {
            "outcome": outcome,
            "timing_origin": "upstream_start",
            "rate_scope": "total_output_arrival",
            "upstream_ttfb_ms": self.upstream_ttfb_ms,
            "first_progress_ms": self.first_progress_ms,
            "first_content_ms": self.first_content_ms,
            "first_tool_ms": self.first_tool_ms,
            "stream_elapsed_ms": int(round(max(0.0, (now - self.started) * 1000), 3)),
            "arrival_window_ms": window_ms,
            "usage_reported": self.usage_reported,
            "usage_complete": usage_complete,
            "output_tokens": self.output_tokens,
            "reasoning_known": self.reasoning_tokens is not None,
            "reasoning_tokens": self.reasoning_tokens,
            "total_observed_tps": tps,
        }


@dataclass(slots=True)
class RaccoonProvider:
    """Provider 协议实现。

    登录轨道不实现：凭证来自浏览器会话，只能由用户从 DevTools 复制后经
    「JSON 导入」录入（见 `credential.py`）。因此这里没有 `start_auth` /
    `poll_auth` / `complete_callback`——写了也只是永远不被调用的死代码；
    与 Zen/Kilo 的「按方法缺失自然跳过」同一分工。
    """

    client: RaccoonClient = field(default_factory=RaccoonClient)
    pacer: Any | None = None
    renew_endpoint: Callable[[], str] | str = ""
    renew_token: Callable[[], str] | str = ""
    renew_timeout: Callable[[], float] | float = 120.0

    id: str = "raccoon"
    # 最近一次目录里的模型（小写）；用于发请求前的廉价校验。空集表示还没拉过
    # 目录，放行（真实保护靠上游回显的 `model`）。`init=False` 让它不参与构造。
    known_models: set[str] = field(default_factory=set, init=False)
    _identity_cache: IdentityCache = field(default_factory=IdentityCache, init=False)
    _admissions: WeakValueDictionary[int, ProviderAdmission] = field(
        default_factory=WeakValueDictionary, init=False,
    )

    def invalidate_readiness(self, credential_id: str) -> None:
        self._identity_cache.invalidate(credential_id)

    def readiness_for(self, credential_id: str,
                      load_data: Callable[[str], dict | None]) -> Readiness:
        key = self._identity_cache.get(credential_id)
        if key is None:
            data = load_data(credential_id)
            if data is None:
                return Readiness("", 0, None, "credential_missing")
            key = self.credential_from(data).uid or "raccoon"
            self._identity_cache.put(credential_id, key)
        running = self.pacer.running(key) if isinstance(self.pacer, Pacer) else 0
        wait = self.pacer.minimum_wait(key) if isinstance(self.pacer, Pacer) else 0.0
        return Readiness(key, running, wait, "capacity_busy" if wait is None else "", key)

    def supports_local_admission(self) -> bool:
        """Only owned Pacer leases support local admission; old gates use stream_chat."""
        return self.pacer is None or isinstance(self.pacer, Pacer)

    def validate_admission_payload(self, payload: dict) -> None:
        validate_admission_payload(payload)

    async def try_admit(self, credential_id: str, credential_data: dict, *,
                        lifetime: Lifetime) -> ProviderAdmission | None:
        if not self.supports_local_admission():
            raise ValueError("Raccoon legacy pacer requires stream_chat, not local admission")
        if lifetime.closed:
            return None
        credential = self.credential_from(credential_data)
        if not credential.access_token:
            raise UpstreamProtocolViolation("raccoon credential missing token")
        key = credential.uid or "raccoon"
        self._identity_cache.put(credential_id, key)
        lease = self.pacer.try_acquire(key) if isinstance(self.pacer, Pacer) else None
        if isinstance(self.pacer, Pacer) and lease is None:
            return None
        admission: ProviderAdmission | None = None
        registry = self._admissions
        try:
            admission = ProviderAdmission(self.id, key, credential_data, lifetime)
            if lease is not None:
                admission.add_gate(lease.release)
            admission_key = id(admission)
            registry[admission_key] = admission
            admission.add_gate(lambda: registry.pop(admission_key, None))
            return admission
        except BaseException:
            # The executor does not own a handle until this transaction returns successfully.
            if admission is not None:
                admission.release()
                registry.pop(id(admission), None)
            if lease is not None:
                lease.release()
            raise

    async def stream_chat_admitted(self, admission: ProviderAdmission, payload: dict,
                                   model: str) -> AsyncIterator[Event]:
        if (not isinstance(admission, ProviderAdmission)
                or self._admissions.get(id(admission)) is not admission
                or admission.provider_id != self.id):
            raise ValueError("Raccoon admission does not belong to this provider")
        admission.claim()
        try:
            credential = self.credential_from(admission.credential_data)
            if (credential.uid or "raccoon") != admission.capacity_key:
                raise ValueError("Raccoon admission credential identity changed")
            self.validate_admission_payload(payload)
            self._validate_chat_credential(credential, model)
            device_id = raccoon_credential.derive_device_id(credential.uid)
            async with contextlib.aclosing(self._timed_stream(
                    payload, model, credential.access_token, device_id)) as stream:
                async for event in stream:
                    yield event
        finally:
            admission.finish_stream()

    async def _timed_stream(self, payload: dict, model: str, token: str, device_id: str,
                            *, pacer_wait_ms: int | None = None) -> AsyncIterator[Event]:
        """准入之后轻量观察，逐事件直传；所有退出路径仅汇报一份受控数值摘要。

        首事件 TTFB 保持兼容，不冒充正文/进展；所有到达时间均不含 Pacer 等待。
        consumer 背压和网络批量会影响 arrival 观测速率，不能当成模型 decode TPS。
        """
        timing = _StreamTiming(time.monotonic())
        try:
            log_model = base.header_model_name(model)
        except base.InvalidModelName:
            log_model = "invalid_model"  # 仅日志回退，不改变上游请求/错误语义。
        outcome = "incomplete"
        try:
            async with contextlib.aclosing(self.client.stream_chat(
                    payload, model, token, device_id=device_id)) as stream:
                async for event in stream:
                    first = timing.upstream_ttfb_ms is None
                    timing.observe(event, time.monotonic())
                    if first:
                        # 保留旧首事件日志格式；准入接口的排队时间未知，不伪填 0。
                        # model 只在兼容日志中保留，不进入受控 timing_summary。
                        if pacer_wait_ms is None:
                            logger.info(
                                "raccoon stream_chat timing model=%s upstream_ttfb_ms=%d",
                                log_model, timing.upstream_ttfb_ms,
                            )
                        else:
                            logger.info(
                                "raccoon stream_chat timing model=%s "
                                "pacer_wait_ms=%d upstream_ttfb_ms=%d",
                                log_model, pacer_wait_ms, timing.upstream_ttfb_ms,
                            )
                    yield event
            if timing.error_seen:
                outcome = "error"
            elif timing.finish_seen:
                outcome = "completed"
        except asyncio.CancelledError:
            outcome = "cancelled"
            raise
        except GeneratorExit:
            outcome = "closed"
            raise
        except BaseException:
            outcome = "error"
            raise
        finally:
            logger.info("raccoon stream_chat timing_summary %s",
                        json.dumps(timing.summary(outcome, time.monotonic()), sort_keys=True))

    def _validate_chat_credential(self, credential: RaccoonCredential, model: str) -> None:
        if not credential.access_token:
            raise UpstreamProtocolViolation("raccoon credential missing token")
        if self.known_models and model.strip().lower() not in self.known_models:
            raise UpstreamHTTPError(
                404, b'{"error":{"message":"model not found in raccoon catalog"}}')

    def _renew_endpoint_url(self) -> str:
        raw = self.renew_endpoint() if callable(self.renew_endpoint) else self.renew_endpoint
        return str(raw or "").strip()

    def _renew_bearer(self) -> str:
        raw = self.renew_token() if callable(self.renew_token) else self.renew_token
        return str(raw or "").strip()

    def _renew_timeout_seconds(self) -> float:
        raw = self.renew_timeout() if callable(self.renew_timeout) else self.renew_timeout
        return max(5.0, float(raw))

    def has_external_renew(self) -> bool:
        return bool(self._renew_endpoint_url())

    def can_direct_refresh(self, credential_data: dict) -> bool:
        credential = self.credential_from(credential_data)
        if self.has_external_renew() and credential.access_token:
            return True
        return bool(credential.phone and credential.password)

    def import_credential(self, raw: dict) -> dict:
        """导入入参 → 落库形态；token 为空直接报错（不让空凭证进池）。"""
        credential = RaccoonCredential.from_import(raw)
        if not credential.access_token:
            raise UpstreamProtocolViolation(
                "missing access token: paste the xhx_token cookie value "
                "or {\"access_token\": \"...\"}")
        return credential.to_dict()

    def credential_from(self, credential_data: dict) -> RaccoonCredential:
        return RaccoonCredential.from_dict(credential_data)

    def _merge_refreshed_credential(
        self, old: RaccoonCredential, payload: dict[str, Any], *, require_newer: bool = True,
    ) -> dict[str, Any]:
        updated = RaccoonCredential.from_import(payload)
        if not updated.access_token:
            raise UpstreamProtocolViolation("renewed raccoon credential missing access_token")
        if old.uid and updated.uid and old.uid != updated.uid:
            raise UpstreamProtocolViolation(
                f"renewed raccoon token belongs to another uid ({updated.uid} != {old.uid})")
        if require_newer and old.expires_at > 0 and updated.expires_at > 0 \
                and updated.expires_at <= old.expires_at:
            raise UpstreamProtocolViolation(
                "renewed raccoon token did not extend expiry time")
        updated.uid = updated.uid or old.uid
        updated.nickname = old.nickname or updated.nickname
        updated.phone = old.phone or updated.phone
        updated.password = old.password or updated.password
        return updated.to_dict()

    async def refresh(self, credential_data: dict, *, credential_id: str = "") -> dict:
        """续签出真正的新 30 天会话。

        实测上游 `/api/web/auth/v1/refresh` 不会延长 exp/sid，故彻底不再调用它：
        1. 若管理员在「小浣熊账号」配置了外部续签服务，走外部服务换码/换票；
        2. 否则若凭证存有 phone + password，走无验证码 IAM 密码登录链路；
        3. 否则明确报错，引导使用「重新提取 Key → 桌面授权换码」或配置外部续签服务。
        """
        credential = self.credential_from(credential_data)
        endpoint = self._renew_endpoint_url()
        if endpoint:
            if not credential.access_token:
                raise UpstreamProtocolViolation("raccoon credential missing token")
            payload = await self.client.request_external_renew(
                endpoint,
                payload={
                    "provider": self.id,
                    "credential_id": credential_id,
                    "uid": credential.uid,
                    "access_token": credential.access_token,
                    "expires_at": credential.expires_at,
                },
                bearer_token=self._renew_bearer(),
                timeout=self._renew_timeout_seconds(),
            )
            merged = self._merge_refreshed_credential(credential, payload, require_newer=True)
            refreshed = RaccoonCredential.from_dict(merged)
            if refreshed.uid:
                await self.client.bind_device(
                    refreshed.access_token,
                    raccoon_credential.derive_device_id(refreshed.uid))
            return merged
        if credential.phone and credential.password:
            relogged = await self.relogin(credential_data)
            if relogged is not None:  # pragma: no branch - phone/password 均非空时必返回 dict
                return relogged
        raise UpstreamProtocolViolation(
            "纯 Token 小浣熊账号不支持直接刷新，请在「任务与配置 → 网关配置 → 小浣熊账号」"
            "配置外部续签服务，或点击「重新提取 Key」通过桌面授权换码续签。")

    async def exchange_authorization_code(
        self, credential_data: dict, raw_code: str,
    ) -> dict[str, Any]:
        """用用户在浏览器拿到的 authorization_code（或回调地址）换新 30 天凭证。"""
        code = extract_authorization_code(raw_code)
        if not code:
            raise UpstreamProtocolViolation(
                "未识别到有效的 authorization_code，请粘贴授权码或 office-raccoon:// 回调地址。")
        credential = self.credential_from(credential_data)
        payload = await self.client.exchange_authorization_code(code)
        merged = self._merge_refreshed_credential(credential, payload, require_newer=False)
        refreshed = RaccoonCredential.from_dict(merged)
        if refreshed.uid:
            await self.client.bind_device(
                refreshed.access_token,
                raccoon_credential.derive_device_id(refreshed.uid))
        return merged

    async def get_new_user_tasks(self, credential_data: dict) -> dict[str, Any]:
        """查询三端新人积分任务状态（register_pack / desktop_login / mobile_login）。"""
        credential = RaccoonCredential.from_dict(credential_data)
        if not credential.access_token:
            raise UpstreamProtocolViolation("raccoon credential missing token")
        tasks = await self.client.fetch_new_user_tasks(credential.access_token)
        return {"tasks": tasks}

    async def claim_new_user_points(
        self, credential_data: dict, targets: tuple[str, ...] | list[str] | None = None,
    ) -> dict[str, Any]:
        """按指定端领取小浣熊新人积分（默认同时尝试桌面端与移动端，幂等）。"""
        credential = RaccoonCredential.from_dict(credential_data)
        if not credential.access_token:
            raise UpstreamProtocolViolation("raccoon credential missing token")
        selected = tuple(targets) if targets is not None else CLAIMABLE_NEW_USER_TARGETS
        if not selected:
            raise ValueError("targets must not be empty")
        results: list[dict[str, Any]] = []
        total_points = 0
        for target in selected:
            if target not in CLAIMABLE_NEW_USER_TARGETS:
                raise ValueError(f"unsupported raccoon point target: {target!r}")
            item = await self.client.grant_client_points(credential.access_token, target)
            results.append(item)
            total_points += int(item.get("points") or 0)
        tasks: list[dict[str, Any]] = []
        with contextlib.suppress(httpx.HTTPError, UpstreamHTTPError, UpstreamProtocolViolation):
            tasks = await self.client.fetch_new_user_tasks(credential.access_token)
        return {
            "results": results,
            "granted_points": total_points,
            "tasks": tasks,
        }

    async def resolve_default_nickname(self, credential_data: dict) -> str:
        """导入后自动命名：优先手机号，抓不到回落数字 uid 或 JWT sub。"""
        credential = RaccoonCredential.from_dict(credential_data)
        if credential.phone:
            return credential.phone
        if credential.access_token:
            with contextlib.suppress(httpx.HTTPError, UpstreamHTTPError, UpstreamProtocolViolation):
                user_info = await self.client.visit(credential.access_token)
                phone, uid = extract_account_identity(user_info, fallback_uid=credential.uid)
                if phone:
                    return phone
                if uid:
                    return uid
        return credential.uid

    def credential_expires_at(self, credential_data: dict) -> int:
        """JWT `exp`：供管理台提示「30 天后要重新取」；0 = 未知。"""
        return RaccoonCredential.from_dict(credential_data).expires_at

    def set_login_secret(self, credential_data: dict, phone: str,
                         password: str) -> dict:
        """写入/清除按需登录用的手机号与密码（管理台入口在
        `PUT /api/credentials/{id}/login-secret`）。

        两个都空 = 清除（按需登录随之停用，签到回落到「需人工重登」提示）。
        只动这两个字段，其余凭证内容原样保留——运营改密码不该把 token 冲掉。
        """
        data = dict(credential_data)
        data["phone"] = phone
        data["password"] = password
        return data

    def classify(self, status: int, body: bytes) -> ErrKind:
        return raccoon_events.classify_status(status, body)

    async def probe_quota(self, credential_data: dict) -> Quota:
        credential = RaccoonCredential.from_dict(credential_data)
        if not credential.access_token:
            return Quota(probe_failed=True, probed_at=int(time.time()))
        return await self.client.fetch_quota(credential.access_token)

    # ---------------------------------------------------------- 签到 / 活跃

    async def _bind_unbound_session(
            self, credential: RaccoonCredential,
            user_info: dict[str, Any] | None) -> dict[str, Any] | None:
        if not credential.uid or not raccoon_activity.session_can_bind(user_info):
            return user_info
        token = credential.access_token
        async with _bind_lock(credential.uid):
            fresh: dict[str, Any] | None = None
            with contextlib.suppress(httpx.HTTPError, UpstreamHTTPError,
                                     UpstreamProtocolViolation):
                fresh = await self.client.visit(token)
            current = fresh if fresh is not None else user_info
            if not raccoon_activity.session_can_bind(current):
                return current
            bound = await self.client.bind_device(
                token, raccoon_credential.derive_device_id(credential.uid))
            if bound is not None:
                with contextlib.suppress(httpx.HTTPError, UpstreamHTTPError,
                                         UpstreamProtocolViolation):
                    return await self.client.visit(token)
            return current

    async def checkin(self, credential_data: dict) -> CheckinResult:
        """「签到」= 页面访问 + （未到账时）页面启动 + 核对流水。

        上游没有领取接口（见 `activity.py` 模块文档），故本方法是**幂等只读**
        的组合：`user_info`（顺带读会话信任状态）→ bills 先看今天有没有 →
        没有就走一遍 `page_boot`（浏览器打开 `/work/home` 的启动序列，每日积分
        的**实际入账点**）→ 再读 bills 核对。只认流水，不看 HTTP 200——否则会
        重演「界面显示签到成功、积分没到」。

        **不能把「账户里还有旧积分」当今天已签**：上游当天没登录就不会补发
        `daily_grant`（2026-11-18 复测，见 `activity.py`）。旧实现这么做，导致
        缺当天登录的号连续两天报「今日额度可用 300」的假绿。

        页面访问失败不阻断核对：签到本身还带了余额与流水两个请求，只要流水能
        读出来就照样能判定；失败原因会经 `user_info` 的 `trusted_device` 反映。
        """
        credential = RaccoonCredential.from_dict(credential_data)
        if not credential.access_token:
            return CheckinResult(ok=False, message="凭证缺少 token")
        started = time.time()
        # ① 页面级访问，同时拿到会话信任状态（需重登的唯一机器可读信号）
        user_info: dict[str, Any] | None = None
        with contextlib.suppress(UpstreamHTTPError, UpstreamProtocolViolation):
            user_info = await self.client.visit(credential.access_token)
        # ② 先看今天到底有没有到账：已有就直接判定，不白走一遍页面启动
        #    （页面启动有 5~6 个请求，签到每小时一轮，不该每轮都打）
        items: list[Any] | None = None
        with contextlib.suppress(UpstreamHTTPError, UpstreamProtocolViolation):
            items = await self.client.fetch_bills(credential.access_token,
                                                  bill_type=BILL_TYPE_INCOME)
        if items is not None and raccoon_activity.pick_today_grant(
                items, raccoon_activity.now_cst()) is not None:
            return raccoon_activity.checkin_result(
                items, started, user_info=user_info)
        user_info = await self._bind_unbound_session(credential, user_info)
        # ③ 还没到账 → 补一遍**页面启动**（每日积分的实际入账点，见
        #    `client.page_boot`）。这一步而不是「重新登录」才是当天已登录却没
        #    拿到积分时的正解：token 有效时新登录未必被上游当作「又一天登录」。
        if not raccoon_activity.session_needs_relogin(user_info) \
                and credential.uid:
            with contextlib.suppress(httpx.HTTPError):
                await self.client.page_boot(
                    credential.access_token,
                    raccoon_activity.session_device_id(user_info)
                    or raccoon_credential.derive_device_id(credential.uid), bind=False)
        # ④ 触达积分服务并重读流水核对（必须用 `income` 过滤——`all` 里消费
        #    流水占绝大多数，活跃账号的每日发放会被挤出条数窗口）。
        with contextlib.suppress(httpx.HTTPError, UpstreamHTTPError, UpstreamProtocolViolation):
            await self.client.fetch_quota(credential.access_token)
        try:
            items = await self.client.fetch_bills(credential.access_token,
                                                  bill_type=BILL_TYPE_INCOME)
        except UpstreamHTTPError as error:
            return CheckinResult(ok=False, message=f"流水查询失败（HTTP {error.status}）")
        except UpstreamProtocolViolation:
            return CheckinResult(ok=False, message="流水响应格式异常")
        return raccoon_activity.checkin_result(items, started, user_info=user_info)

    async def checkin_status(self, credential_data: dict) -> dict:
        """只读签到状态：「今天到底有没有发过积分」。

        与 `checkin` 的区别：这里不触发任何访问，只读流水。判据与 `checkin`
        **同一口径**（`pick_today_grant`）——今天没有 `daily_grant` 就是未签，
        绝不拿「账户里还有旧积分」冒充今天已签（旧实现这么干，见 `activity.py`）。
        """
        credential = RaccoonCredential.from_dict(credential_data)
        if not credential.access_token:
            return {"active": False, "today_checked_in": False}
        items = await self.client.fetch_bills(credential.access_token,
                                              bill_type=BILL_TYPE_INCOME)
        row = raccoon_activity.pick_today_grant(items, raccoon_activity.now_cst())
        credit = float(row.get("points") or 0) if row is not None else None
        return {
            "active": True,
            "today_checked_in": credit is not None,
            "today_credit": credit,
            "activity_name": "每日积分（当天网页登录后发放）",
        }

    def checkin_scope(self, credential_data: dict) -> str:
        """签到隔离键：uid；身份未知返回空串（调用方回落凭证 ID）。

        与 CodeArts / Qoder 同取向：返回空串而非 `raccoon|`——后者会让同渠道
        所有身份未知的凭证算出同一 scope，`CheckinTask` 的 seen 集合只跑第一个。
        """
        uid = RaccoonCredential.from_dict(credential_data).uid
        return f"raccoon|{uid}" if uid else ""

    async def relogin(self, credential_data: dict) -> dict[str, Any] | None:
        """按需登录：手机号 + 密码换一份**新会话**凭据（没有登录凭据时返回 None）。

        为什么需要它：上游只在**当天第一次登录**时补发每日 300 分，而旧 token
        无论怎么访问都不会触发（见 `activity.py`）。`RefreshTask` 的 refresh
        轨道在这里没用——`/refresh` 只是原样换回同一张 token（sid 与 iat 都不变，
        实测），产生不了「新登录」这一事件。所以只能真登录。

        **登录链路必须是 IAM 那条**（`client.login` 内部已含 `iam/confirm`）：
        旧的 `login_with_password` 能换 token 但不再补发当天积分，2026-11-19
        三大号「自动登录成功、签到仍无积分」就是栽在这上面。

        返回的 dict 沿用落库形态并保留 `phone` / `password`（否则下一次按需登录
        就没凭据了）；`uid` / `nickname` / `expires_at` 从新 token 的 claims 重解。

        `LoginRejected`（账号密码错/格式不符）向上抛：调用方应把凭证标成
        「需重新登录」并停止重试，避免连续失败把账号打进风控或锁号。
        """
        credential = RaccoonCredential.from_dict(credential_data)
        if not credential.phone or not credential.password:
            return None
        payload = await self.client.login(credential.phone, credential.password)
        refreshed = RaccoonCredential.from_import({
            "access_token": payload["access_token"],
            "refresh_token": payload.get("refresh_token"),
            "phone": credential.phone,
            "password": credential.password,
            "nickname": credential.nickname,
        })
        # 登录后走一遍**页面启动**（浏览器同款流程）：绑设备 + 首页加载 + 活动
        # 上报。只 bind 不加载页面的会话 trusted 虽为 true，当天积分仍不到账
        # （2026-11-19 实测）；页面启动失败不判登录失败（token 已可用）。
        if refreshed.uid:
            await self.client.page_boot(
                refreshed.access_token,
                raccoon_credential.derive_device_id(refreshed.uid))
        return refreshed.to_dict()

    async def activity(self, credential_data: dict) -> ActivityResult:
        """活跃上报：页面访问 + 设备心跳（都幂等、只读）。

        心跳只刷新设备 `last_seen_at`；`user_info` 的 `trusted_device` 才是会话
        状态的真相（`needs_relogin` / `device_bind_state`）。进入
        `device_session_mismatch` 后心跳恒回 `400 200811 device_bind_required`，
        而该状态**无法自愈**（`devices_current_bind` 同样 400、`refresh` 只换同一
        张 token）——只能让用户在网页重新登录后重新导入，故这里点名说出来，
        而不是回一句「心跳失败（HTTP 400）」。
        """
        credential = RaccoonCredential.from_dict(credential_data)
        if not credential.access_token:
            return ActivityResult(ok=False, message="凭证缺少 token")
        token = credential.access_token
        visit_error: str | None = None
        user_info: dict[str, Any] | None = None
        try:
            user_info = await self.client.visit(token)
        except UpstreamHTTPError as error:
            visit_error = f"页面访问失败（HTTP {error.status}）"
        except UpstreamProtocolViolation:
            visit_error = "页面访问响应格式异常"
        user_info = await self._bind_unbound_session(credential, user_info)
        relogin = raccoon_activity.session_needs_relogin(user_info)
        if relogin:
            # 心跳在这种会话下必然 400：不再白发一次，直接报可操作原因。
            # 走到这里说明 visit 成功并拿到了 trusted_device，故没有 visit_error
            # 可拼（visit 抛异常时 user_info 为空，relogin 也必为空）。
            return ActivityResult(ok=False, user_id=credential.uid, message=relogin)
        try:
            payload = await self.client.heartbeat(
                token, raccoon_activity.session_device_id(user_info)
                or raccoon_credential.derive_device_id(credential.uid))
        except UpstreamHTTPError as error:
            message = f"心跳失败（HTTP {error.status}）"
            if raccoon_activity.heartbeat_needs_relogin(error.body):
                message += f"；{raccoon_activity.RELOGIN_HINT}"
            if visit_error:
                message += f"；{visit_error}"
            return ActivityResult(ok=False, message=message)
        except UpstreamProtocolViolation:
            message = "心跳响应格式异常"
            if visit_error:
                message += f"；{visit_error}"
            return ActivityResult(ok=False, message=message)
        seen = payload.get("last_seen_at")
        trusted = payload.get("trusted_device")
        detail = "设备心跳已上报"
        if isinstance(seen, str) and seen:
            detail += f"（上游 last_seen_at={seen}）"
        if trusted is False:
            detail += f"；{raccoon_activity.RELOGIN_HINT}"
        if visit_error:
            return ActivityResult(ok=False, user_id=credential.uid,
                                  message=f"{visit_error}；{detail}")
        return ActivityResult(ok=True, message=f"页面访问已上报；{detail}",
                              user_id=credential.uid)

    def activity_scope(self, credential_data: dict) -> str:
        """活跃上报隔离键：uid（同账号多凭证共享「每天一次」）。"""
        uid = RaccoonCredential.from_dict(credential_data).uid
        return f"raccoon|{uid}" if uid else ""

    async def list_models(self, credential_data: dict) -> list[Model]:
        credential = RaccoonCredential.from_dict(credential_data)
        if not credential.access_token:
            raise UpstreamProtocolViolation("raccoon credential missing token")
        models = await self.client.fetch_models(credential.access_token)
        self.known_models = {model.id.lower() for model in models}
        return models

    async def stream_chat(self, credential_data: dict, payload: dict,
                          model: str) -> AsyncIterator[Event]:
        self.validate_admission_payload(payload)
        credential = RaccoonCredential.from_dict(credential_data)
        self._validate_chat_credential(credential, model)
        if self.supports_local_admission():
            try:
                async with asyncio.timeout(CHAT_QUEUE_TIMEOUT_SECONDS):
                    lifetime = DirectLifetime()
                    while (admission := await self.try_admit("", credential_data,
                                                            lifetime=lifetime)) is None:
                        await self.pacer.wait_change(0.05)
            except TimeoutError as error:
                raise RaccoonQueueTimeout("Raccoon local queue timed out") from error
            try:
                async with contextlib.aclosing(
                    self.stream_chat_admitted(admission, payload, model)
                ) as stream:
                    async for event in stream:
                        yield event
            finally:
                admission.release()
            return
        # Old fake pacers only implement wait_turn/release; production uses try_admit.
        key = credential.uid or "raccoon"
        device_id = raccoon_credential.derive_device_id(credential.uid)
        wait_started = time.monotonic()
        async with paced(self.pacer, key):
            pacer_wait_ms = int((time.monotonic() - wait_started) * 1000)
            async with contextlib.aclosing(self._timed_stream(
                    payload, model, credential.access_token, device_id,
                    pacer_wait_ms=pacer_wait_ms)) as stream:
                async for event in stream:
                    yield event

    async def aclose(self) -> None:
        await self.client.aclose()
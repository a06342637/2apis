"""小浣熊凭证归一：JWT / 裸 token / 整段 cookie。"""

from __future__ import annotations

import base64
import json

import pytest

from src.provider.raccoon.credential import (
    RaccoonCredential,
    jwt_claims,
    token_from_cookie,
)


def _jwt(claims: dict) -> str:
    def seg(value: dict) -> str:
        raw = json.dumps(value).encode("utf-8")
        return base64.urlsafe_b64encode(raw).decode("ascii").rstrip("=")

    return f"{seg({'alg': 'RS256'})}.{seg(claims)}.sig"


BOX = _jwt({"sub": "pu-01a", "exp": 1796391693, "name": "Raccoon"})


def test_jwt_claims_parses_and_rejects_non_jwt():
    assert jwt_claims(BOX) == {"sub": "pu-01a", "exp": 1796391693,
                               "name": "Raccoon"}
    assert jwt_claims("not-a-jwt") == {}
    assert jwt_claims("a..c") == {}


def test_jwt_claims_handles_bad_base64_and_non_object():
    assert jwt_claims("a.!!!.c") == {}
    bad_json = base64.urlsafe_b64encode(b"\xff\xfe").decode("ascii").rstrip("=")
    assert jwt_claims(f"a.{bad_json}.c") == {}
    scalar = base64.urlsafe_b64encode(b"123").decode("ascii").rstrip("=")
    assert jwt_claims(f"a.{scalar}.c") == {}


def test_token_from_cookie():
    assert token_from_cookie("a=1; xhx_token=abc; b=2") == "abc"
    assert token_from_cookie("xhx_token=abc") == "abc"
    assert token_from_cookie("a=1; b=2") == ""
    # 没有 `=` 的段不应崩
    assert token_from_cookie("junk; xhx_token=v") == "v"


def test_from_dict_and_to_dict_round_trip():
    credential = RaccoonCredential.from_dict(
        {"access_token": "t", "uid": "u", "nickname": "n", "expires_at": 5})
    assert credential.to_dict() == {"access_token": "t", "uid": "u",
                                    "nickname": "n", "expires_at": 5,
                                    "phone": "", "password": ""}


def test_from_dict_treats_bad_expiry_as_zero():
    for value in (True, "5", None, 5.5):
        assert RaccoonCredential.from_dict(
            {"access_token": "t", "expires_at": value}).expires_at == 0


def test_from_import_accepts_raw_jwt_and_extracts_claims():
    credential = RaccoonCredential.from_import(BOX)
    assert credential.access_token == BOX
    assert credential.uid == "pu-01a"
    assert credential.nickname == "Raccoon"
    assert credential.expires_at == 1796391693


def test_from_import_accepts_all_token_keys():
    for key in ("access_token", "token", "jwt", "xhx_token"):
        credential = RaccoonCredential.from_import({key: BOX})
        assert credential.access_token == BOX


def test_from_import_accepts_cookie_string():
    credential = RaccoonCredential.from_import({"cookie": f"a=1; xhx_token={BOX}"})
    assert credential.access_token == BOX


def test_from_import_explicit_fields_win():
    credential = RaccoonCredential.from_import(
        {"access_token": BOX, "uid": "explicit", "nickname": "昵称"})
    assert credential.uid == "explicit"
    assert credential.nickname == "昵称"


def test_from_import_user_id_and_user_name_fallbacks():
    credential = RaccoonCredential.from_import(
        {"access_token": "plain", "user_id": "u2", "user_name": "名字"})
    assert (credential.uid, credential.nickname) == ("u2", "名字")


def test_from_import_rejects_empty_shapes():
    for raw in (None, 3, {}, {"cookie": "a=1"}, {"access_token": "   "}):
        assert RaccoonCredential.from_import(raw).access_token == ""


def test_from_token_handles_missing_claims():
    credential = RaccoonCredential.from_import({"access_token": "plain"})
    assert (credential.access_token, credential.uid, credential.nickname,
            credential.expires_at) == ("plain", "", "", 0)


def test_from_token_falls_back_to_uid_claim_and_nickname():
    token = _jwt({"uid": "u3", "nickname": "nick", "exp": "bad"})
    credential = RaccoonCredential.from_import({})
    assert credential.to_dict() == {"access_token": "", "uid": "", "nickname": "",
                                    "expires_at": 0, "phone": "", "password": ""}
    credential = RaccoonCredential.from_import({"token": token})
    assert credential.uid == "u3"
    assert credential.nickname == "nick"
    assert credential.expires_at == 0

def test_derive_device_id_is_stable_and_shaped_like_upstream():
    from src.provider.raccoon.credential import derive_device_id

    first = derive_device_id("pu-01a")
    assert first == derive_device_id("pu-01a")          # 同一账号永远同一台「设备」
    assert first != derive_device_id("pu-other")        # 不同账号不能撞设备
    # 上游实测形态：dev<hex>-<uuid>，且**必须 ≤ 64 字符**
    # （devices_current_bind 超长回 500 "value too long for character varying(64)"，
    #  绑定失败 → 会话 session_without_bound_device、心跳恒 400）
    assert first.startswith("dev")
    assert len(first) <= 64
    body = first[3:]
    hex_part, _, uuid_part = body.partition("-")
    assert len(hex_part) == 16 and all(c in "0123456789abcdef" for c in hex_part)
    assert len(uuid_part.split("-")) == 5
    # uid 缺失时用 anonymous 占位（可用但会被关联），不是随机值
    assert derive_device_id("") == derive_device_id("")


def test_import_keeps_optional_login_credentials():
    """可选的 `phone` / `password` 原样落库：按需登录要用它们换新会话。

    接受 `phone` / `phone_number` 两种写法（用户从后台复制的字段名不一定一致）；
    密码不做任何格式纠错——对不对由上游登录接口裁决。
    """
    for key in ("phone", "phone_number"):
        credential = RaccoonCredential.from_import(
            {"access_token": BOX, key: "+86 139-0000-0001",
             "password": "Abcd123456"})
        assert credential.phone == "+86 139-0000-0001"
        assert credential.password == "Abcd123456"
        assert credential.to_dict()["phone"] == "+86 139-0000-0001"


def test_from_dict_without_login_credentials_defaults_empty():
    credential = RaccoonCredential.from_dict({"access_token": "t"})
    assert credential.phone == "" and credential.password == ""


@pytest.mark.parametrize("expires, seconds", [
    (1798455885000, 1798455885), (1798455885, 1798455885),
    (0, 0), (-1, 0), (True, 0), ("1798455885000", 0)])
def test_reference_account_import_falls_back_to_exported_expiry(expires, seconds):
    raw = {"access_token": "plain", "refresh_token": "refresh", "name": " account ",
           "user_id": "known-user", "expires_at": expires, "id": "acct-other",
           "enabled": False, "priority": 100, "cooldown_until": 123}
    stored = RaccoonCredential.from_import(raw).to_dict()
    assert stored == {"access_token": "plain", "refresh_token": "refresh", "uid": "known-user",
                      "nickname": "account", "expires_at": seconds, "phone": "", "password": ""}
    assert RaccoonCredential.from_dict(stored).refresh_token == "refresh"


def test_reference_account_prefers_jwt_sub_and_exp_and_refreshes_only_when_capable():
    credential = RaccoonCredential.from_import({"access_token": BOX, "user_id": "",
                                               "expires_at": 1, "refresh_token": " refresh "})
    assert credential.uid == "pu-01a" and credential.expires_at == 1796391693
    # 纯 token（哪怕带了 refresh_token）不能延长 30 天 exp，不触发预刷新
    assert not credential.needs_refresh(10, 1796391683)
    # 启用外部续签服务时，只在窗口内触发
    assert not credential.needs_refresh(10, 1796391682, external_renew=True)
    assert credential.needs_refresh(10, 1796391683, external_renew=True)
    # 保存了 phone + password 时，在窗口内触发 IAM 登录续签
    with_secret = RaccoonCredential.from_import({
        "access_token": BOX, "phone": "13900000001", "password": "secret-password",
    })
    assert not with_secret.needs_refresh(10, 1796391682)
    assert with_secret.needs_refresh(10, 1796391683)
    assert not RaccoonCredential(refresh_token="refresh").needs_refresh(10, 1, external_renew=True)


def test_from_import_extracts_cookie_accidentally_pasted_into_access_token():
    credential = RaccoonCredential.from_import({
        "access_token": f"foo=1; xhx_token={BOX}; bar=2",
    })
    assert credential.access_token == BOX
    assert credential.uid == "pu-01a"
    # 含 xhx_token= 但值为空时保持原样（不误清空）
    empty_cookie = RaccoonCredential.from_import({"access_token": "xhx_token= ; other=1"})
    assert empty_cookie.access_token == "xhx_token= ; other=1"

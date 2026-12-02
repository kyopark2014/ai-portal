"""MCP Gateway 접속 토큰 — Cognito 사용자·그룹·토큰.

신원은 Cognito Hosted UI → Entra OIDC federation 로그인이다. 포털은 OAuth refresh_token
(쿠키)으로 access JWT 를 재발급한다. Federated Username 은 `EntraID_<sub>` 이므로
그룹 부여/폐기는 email → ListUsers 로 Username 을 찾은 뒤 수행한다.

  - **Cognito 그룹** `mcp:<gateway-id>`: 토큰 발급 시(또는 승인 필요 runtime 승인 시) 그룹에 넣는다.
  - 토큰은 Registry 등록된 Gateway 를 쓸 수 있는 사람에게 발급한다(JWT/IAM Gateway 는 usage_free).
  - 액세스 토큰은 Cognito 수명(최대 24시간). 리프레시는 Hosted UI 로그인 때 받은 refresh_token.
  - 토큰은 DB 에 저장하지 않는다. 요청할 때 refresh 로 그때그때 발급한다.

Cognito 를 쓸 수 없으면(미설치·권한) 모든 동작은 막히고 이유를 알려준다(fail closed).
"""
from __future__ import annotations

import os
import re
from typing import Any

import boto3
from botocore.exceptions import BotoCoreError, ClientError
from fastapi import APIRouter, Depends, HTTPException, Request

from . import auth, catalog, usage

router = APIRouter(prefix="/api")
_GW = re.compile(r"^[A-Za-z0-9_-]{4,100}$")


def settings() -> dict[str, str]:
    """Cognito 설정. 환경 변수가 우선, 없으면 config.json(installer 가 기록)."""
    g = lambda env, key: os.environ.get(env, "") or catalog.config_value(key)
    return {"pool": g("COGNITO_USER_POOL_ID", "cognito_user_pool_id"), "client": g("COGNITO_CLIENT_ID", "cognito_client_id"),
            "region": g("COGNITO_REGION", "cognito_region") or "us-east-1", "domain": g("COGNITO_DOMAIN", "cognito_domain")}


def _cognito():
    return boto3.client("cognito-idp", region_name=settings()["region"])


def _need() -> dict[str, str]:
    s = settings()
    if not s["pool"] or not s["client"]:
        raise HTTPException(503, "MCP 접속 토큰을 쓸 수 없습니다(Cognito 가 설치되지 않았습니다)")
    return s


def _err(e: Exception) -> HTTPException:
    code = e.response["Error"]["Code"] if isinstance(e, ClientError) else type(e).__name__
    return HTTPException(502, f"Cognito 오류: {code}")


def group_name(gateway_id: str) -> str:
    if not _GW.match(gateway_id or ""):
        raise ValueError("bad gateway id")
    return f"mcp:{gateway_id}"                          # Cognito 그룹 이름: 이 gateway 의 사용 승인


def username_for(email: str) -> str:
    """email attribute 로 Cognito Username 을 찾는다(Entra federated: EntraID_<sub>)."""
    s, c = _need(), _cognito()
    email = email.lower()
    try:
        # 정확 일치 필터. federated 사용자는 Username 이 이메일이 아니다.
        r = c.list_users(UserPoolId=s["pool"], Filter=f'email = "{email}"', Limit=1)
        users = r.get("Users") or []
        if users:
            return users[0]["Username"]
        # 레거시 native 사용자(Username=email) 호환
        try:
            return c.admin_get_user(UserPoolId=s["pool"], Username=email)["Username"]
        except ClientError as e:
            if e.response["Error"]["Code"] != "UserNotFoundException":
                raise
        raise HTTPException(409, "Cognito 사용자가 없습니다. 포털에 다시 로그인한 뒤 시도하세요")
    except HTTPException:
        raise
    except (ClientError, BotoCoreError) as e:
        raise _err(e)


def ensure_group(gateway_id: str) -> str:
    s, c, g = _need(), _cognito(), group_name(gateway_id)
    try:
        c.create_group(UserPoolId=s["pool"], GroupName=g, Description=f"사용이 승인된 사용자 ({gateway_id})")
    except ClientError as e:
        if e.response["Error"]["Code"] != "GroupExistsException":
            raise _err(e)
    return g


def grant(email: str, gateway_id: str) -> None:
    """사용 승인: 이 gateway 의 그룹에 넣는다(사용자는 Entra 로그인으로 이미 존재)."""
    uname = username_for(email)
    g = ensure_group(gateway_id)
    s = settings()
    try:
        _cognito().admin_add_user_to_group(UserPoolId=s["pool"], Username=uname, GroupName=g)
    except (ClientError, BotoCoreError) as e:
        raise _err(e)


def revoke(email: str, gateway_id: str) -> None:
    """사용 취소: 그룹에서 빼고, 이미 발급된 리프레시 토큰을 모두 폐기한다."""
    s = settings()
    if not s["pool"]:
        return
    c = _cognito()
    try:
        uname = username_for(email)
    except HTTPException:
        return
    try:
        c.admin_remove_user_from_group(UserPoolId=s["pool"], Username=uname, GroupName=group_name(gateway_id))
    except ClientError as e:
        if e.response["Error"]["Code"] not in ("UserNotFoundException", "ResourceNotFoundException"):
            raise _err(e)
    try:
        c.admin_user_global_sign_out(UserPoolId=s["pool"], Username=uname)
    except ClientError as e:
        if e.response["Error"]["Code"] != "UserNotFoundException":
            raise _err(e)


def refresh_from_request(request: Request) -> str:
    try:
        return auth.read_refresh_cookie(request.cookies.get(auth.RT_COOKIE_NAME))
    except auth.AuthError:
        raise HTTPException(401, "MCP 토큰을 발급하려면 다시 로그인하세요")


def issue(refresh_token: str) -> dict[str, Any]:
    """refresh_token 으로 access JWT 발급. Gateway 호출용."""
    s, c = _need(), _cognito()
    try:
        r = c.initiate_auth(
            ClientId=s["client"], AuthFlow="REFRESH_TOKEN_AUTH",
            AuthParameters={"REFRESH_TOKEN": refresh_token},
        )["AuthenticationResult"]
    except (ClientError, BotoCoreError) as e:
        raise _err(e)
    out = {"access_token": r["AccessToken"], "expires_in": r["ExpiresIn"],
           "token_type": "Bearer", "client_id": s["client"], "region": s["region"]}
    # Cognito 는 refresh 회전 시에만 새 refresh_token 을 줄 수 있다
    if r.get("RefreshToken"):
        out["refresh_token"] = r["RefreshToken"]
    else:
        out["refresh_token"] = refresh_token
    return out


@router.get("/mcp/{item_id}/token")
def get_token(item_id: int, request: Request, user: auth.User = Depends(auth.current_user)):
    """이 MCP(Gateway)의 접속 토큰. Registry 등록된 Gateway 를 쓸 수 있는 사람에게 준다(JWT/IAM 은 usage_free)."""
    it = usage._item(item_id, user)                      # 보이지 않는 항목은 404
    if it["kind"] != "mcp":
        raise HTTPException(404, "not found")
    gid = (it["data"] or {}).get("gateway_id")
    if (it["data"] or {}).get("kind") != "gateway" or not gid:
        raise HTTPException(409, "접속 토큰은 AgentCore Gateway 에만 발급합니다")
    usage.require_use(it, user)                          # Gateway 는 usage_free, 그 외는 승인 전이면 403
    _need()                                              # Cognito 미설정이면 503 (refresh 쿠키보다 먼저)
    rt = refresh_from_request(request)
    out = issue(rt)
    grant(user.email, gid)                               # Cognito 그룹을 맞춘다(인터셉터 인가는 approved_users)
    out["group"] = group_name(gid)
    return out

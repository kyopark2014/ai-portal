"""MCP Gateway 접속 토큰: 사용 승인 ↔ Cognito 그룹, refresh 로 access JWT 발급. 실제 Cognito 는 moto."""
import base64
import json

import boto3
import pytest
from fastapi.testclient import TestClient
from moto import mock_aws

from application import admins, auth, catalog, db, mcp_token, policy, server

ADMIN, OWNER, USER, OTHER = "e2npark@gmail.com", "owner@x.com", "user@x.com", "other@x.com"
GW = "gw-ai-portal-us-east-1-abc123"


def _create_user(c, pool, client_id, email):
    email = email.lower()
    c.admin_create_user(UserPoolId=pool, Username=email, MessageAction="SUPPRESS",
                        UserAttributes=[{"Name": "email", "Value": email}, {"Name": "email_verified", "Value": "true"}])
    pw = "TempPass1!aaaa"
    c.admin_set_user_password(UserPoolId=pool, Username=email, Password=pw, Permanent=True)
    r = c.admin_initiate_auth(UserPoolId=pool, ClientId=client_id, AuthFlow="ADMIN_USER_PASSWORD_AUTH",
                              AuthParameters={"USERNAME": email, "PASSWORD": pw})["AuthenticationResult"]
    return r["RefreshToken"]


@pytest.fixture
def env(monkeypatch, tmp_path):
    monkeypatch.setenv("SESSION_SIGNING_KEY", "k"); monkeypatch.setenv("PORTAL_DB_PATH", str(tmp_path / "t.db"))
    monkeypatch.setenv("ADMIN_EMAILS", ADMIN); monkeypatch.setenv("REGISTRY_ID", "REG")
    monkeypatch.setattr(auth, "_key", None); monkeypatch.setattr(catalog, "start_sync", lambda force=False: False)
    admins.reset_cache(); policy.reset_cache()
    monkeypatch.setenv("AWS_ACCESS_KEY_ID", "x"); monkeypatch.setenv("AWS_SECRET_ACCESS_KEY", "x")
    with mock_aws():
        c = boto3.client("cognito-idp", region_name="us-east-1")
        pool = c.create_user_pool(PoolName="p", UsernameAttributes=["email"], AdminCreateUserConfig={"AllowAdminCreateUserOnly": True})["UserPool"]["Id"]
        cl = c.create_user_pool_client(
            UserPoolId=pool, ClientName="c",
            ExplicitAuthFlows=["ALLOW_ADMIN_USER_PASSWORD_AUTH", "ALLOW_REFRESH_TOKEN_AUTH"],
        )["UserPoolClient"]["ClientId"]
        monkeypatch.setattr(mcp_token, "settings", lambda: {"pool": pool, "client": cl, "region": "us-east-1", "domain": "x.auth.us-east-1.amazoncognito.com"})
        yield c, pool, cl


def client(email, refresh=None):
    c = TestClient(server.app)
    c.cookies.set(auth.COOKIE_NAME, auth.make_session(email, "N", ""))
    if refresh:
        c.cookies.set(auth.RT_COOKIE_NAME, auth.make_refresh_cookie(refresh))
    return c


def gateway_item(owner=OWNER, status="APPROVED", authorizer="CUSTOM_JWT"):
    i = db.insert_item("mcp", "gw-x", "", owner, {"kind": "gateway", "authorizer": authorizer, "gateway_id": GW, "endpoint": "https://e/mcp"})
    db.update_item(i, registry_id="REG", registry_record_id="rec123456", registry_status=status); return i


def groups(c, pool, email):
    try:
        uname = mcp_token.username_for(email)
        return [g["GroupName"] for g in c.admin_list_groups_for_user(UserPoolId=pool, Username=uname)["Groups"]]
    except Exception:  # noqa: BLE001
        return []


def test_username_for_finds_existing_user(env):
    c, pool, cl = env
    _create_user(c, pool, cl, USER)
    u1 = mcp_token.username_for(USER)
    u2 = mcp_token.username_for(USER.upper())
    assert u1 and u1 == u2
    attrs = {a["Name"]: a["Value"] for a in c.admin_get_user(UserPoolId=pool, Username=u1)["UserAttributes"]}
    assert attrs.get("email", "").lower() == USER.lower()


def test_jwt_gateway_token_is_issued_without_usage_approval(env):
    """JWT Gateway 는 usage_free — Registry APPROVED 만이면 토큰 발급·그룹 부여."""
    c, pool, cl = env; i = gateway_item()
    rt = _create_user(c, pool, cl, USER)
    assert client(USER, rt).post(f"/api/mcp/{i}/usage").status_code == 409            # 신청 자체가 불필요
    t = client(USER, rt).get(f"/api/mcp/{i}/token").json()
    assert t["token_type"] == "Bearer" and t["expires_in"] > 0 and t["refresh_token"] and t["group"] == f"mcp:{GW}"
    assert groups(c, pool, USER) == [f"mcp:{GW}"]
    payload = json.loads(base64.urlsafe_b64decode(t["access_token"].split(".")[1] + "=="))
    assert payload.get("token_use") == "access" and payload.get("client_id")


def test_bound_runtime_approval_still_syncs_gateway_group(env):
    """승인 필요 runtime 을 승인하면 묶인 gateway Cognito 그룹에 넣는다."""
    c, pool, cl = env
    gateway_item()
    _create_user(c, pool, cl, USER)
    rt = db.insert_item("mcp", "hr", "", OWNER,
                        {"kind": "runtime", "auth": "JWT", "approval_required": True,
                         "approval_gateway_id": GW, "endpoint": "https://h"})
    db.update_item(rt, registry_id="REG", registry_record_id="recHr00001", registry_status="APPROVED")
    client(USER).post(f"/api/mcp/{rt}/usage")
    r = client(ADMIN).post(f"/api/usage-requests/{rt}/{USER}/decision", json={"decision": "APPROVED"})
    assert r.status_code == 200 and "token_sync_error" not in r.json()
    assert groups(c, pool, USER) == [f"mcp:{GW}"]
    assert client(USER).delete(f"/api/mcp/{rt}/usage").status_code == 200
    assert groups(c, pool, USER) == []


def test_other_jwt_gateway_token_is_also_usage_free(env):
    c, pool, cl = env
    a = gateway_item()
    b = db.insert_item("mcp", "gw-y", "", OWNER,
                       {"kind": "gateway", "authorizer": "CUSTOM_JWT", "gateway_id": "gw-other-xyz789", "endpoint": "https://e/mcp"})
    db.update_item(b, registry_id="REG", registry_record_id="rec777777", registry_status="APPROVED")
    rt = _create_user(c, pool, cl, USER)
    assert client(USER, rt).get(f"/api/mcp/{a}/token").status_code == 200
    assert client(USER, rt).get(f"/api/mcp/{b}/token").status_code == 200
    assert set(groups(c, pool, USER)) == {f"mcp:{GW}", "mcp:gw-other-xyz789"}


def test_owner_and_admin_get_jwt_gateway_token_and_non_gateway_has_no_token(env):
    c, pool, cl = env
    i = gateway_item(); plain = db.insert_item("mcp", "m", "", OWNER, {"endpoint": "https://e/mcp"})
    db.update_item(plain, registry_id="REG", registry_record_id="rec999999", registry_status="APPROVED")
    ort = _create_user(c, pool, cl, OWNER)
    art = _create_user(c, pool, cl, ADMIN)
    assert client(OWNER, ort).get(f"/api/mcp/{i}/token").status_code == 200
    assert client(ADMIN, art).get(f"/api/mcp/{i}/token").status_code == 200
    assert client(OWNER, ort).get(f"/api/mcp/{plain}/token").status_code == 409


def test_unregistered_gateway_is_invisible_to_others(env):
    i = gateway_item(status="DRAFT")
    assert client(USER).get(f"/api/mcp/{i}/token").status_code == 404


def test_cognito_down_does_not_break_the_runtime_approval_record(env, monkeypatch):
    c, pool, cl = env
    gateway_item()
    _create_user(c, pool, cl, USER)
    rt = db.insert_item("mcp", "hr", "", OWNER,
                        {"kind": "runtime", "auth": "JWT", "approval_required": True,
                         "approval_gateway_id": GW, "endpoint": "https://h"})
    db.update_item(rt, registry_id="REG", registry_record_id="recHr00002", registry_status="APPROVED")
    client(USER).post(f"/api/mcp/{rt}/usage")
    monkeypatch.setattr(mcp_token, "grant", lambda *a: (_ for _ in ()).throw(RuntimeError("down")))
    r = client(ADMIN).post(f"/api/usage-requests/{rt}/{USER}/decision", json={"decision": "APPROVED"})
    assert r.status_code == 200 and r.json()["token_sync_error"] == "RuntimeError"
    assert db.get_usage_request(rt, USER)["status"] == "APPROVED"


def test_without_cognito_everything_is_blocked_with_a_reason(monkeypatch, tmp_path):
    monkeypatch.setenv("SESSION_SIGNING_KEY", "k"); monkeypatch.setenv("PORTAL_DB_PATH", str(tmp_path / "t.db"))
    monkeypatch.setenv("ADMIN_EMAILS", ADMIN); monkeypatch.setattr(auth, "_key", None)
    i = gateway_item()
    assert client(OWNER).get(f"/api/mcp/{i}/token").status_code == 503


def test_token_requires_refresh_cookie(env):
    c, pool, cl = env
    i = gateway_item()
    _create_user(c, pool, cl, USER)
    assert client(USER).get(f"/api/mcp/{i}/token").status_code == 401


def test_jwt_gateway_chat_issues_a_fresh_token_without_usage_approval(env, monkeypatch):
    from application import mcp_test
    c, pool, cl = env
    i = db.insert_item("mcp", "gw-x", "", OWNER, {"kind": "gateway", "authorizer": "CUSTOM_JWT", "gateway_id": GW, "endpoint": "https://e/mcp"})
    db.update_item(i, registry_id="REG", registry_record_id="rec123456", registry_status="APPROVED")
    monkeypatch.setenv("HARNESS_ARN", "arn:aws:bedrock-agentcore:us-west-2:1:harness/h")
    seen = {}
    monkeypatch.setattr(mcp_test, "_stream_harness", lambda arn, user, sid, hist, system=None, tools=None: seen.update(tools=tools, who=user.email) or {"ok": 1})
    body = {"session_id": "s" * 36, "messages": [{"role": "user", "content": "hi"}]}
    rt = _create_user(c, pool, cl, USER)
    assert client(USER, rt).post(f"/api/mcp/{i}/chat", json=body).status_code == 200
    cfg = seen["tools"][0]["config"]["remoteMcp"]
    assert cfg["url"] == "https://e/mcp" and cfg["headers"]["Authorization"].startswith("Bearer ey")
    payload = json.loads(base64.urlsafe_b64decode(cfg["headers"]["Authorization"].split(".")[1] + "=="))
    assert payload.get("token_use") == "access"
    assert groups(c, pool, USER) == [f"mcp:{GW}"]

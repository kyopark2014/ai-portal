import pytest
from fastapi.testclient import TestClient

from application import admins, auth, aws, catalog, db, policy, server

ADMIN, OWNER, USER, REV, OTHER = "e2npark@gmail.com", "owner@x.com", "user@x.com", "rev@x.com", "other@x.com"


@pytest.fixture
def env(monkeypatch, tmp_path):
    monkeypatch.setenv("SESSION_SIGNING_KEY", "k"); monkeypatch.setenv("PORTAL_DB_PATH", str(tmp_path / "t.db"))
    monkeypatch.setenv("ADMIN_EMAILS", ADMIN); monkeypatch.setenv("REGISTRY_ID", "REG"); monkeypatch.setenv("HARNESS_ARN", "arn:aws:bedrock-agentcore:us-west-2:1:harness/h")
    monkeypatch.setattr(auth, "_key", None); monkeypatch.setattr(catalog, "start_sync", lambda force=False: False)
    monkeypatch.setattr(aws, "account_id", lambda: "123456789012")
    admins.reset_cache(); policy.reset_cache()


def client(email):
    c = TestClient(server.app); c.cookies.set(auth.COOKIE_NAME, auth.make_session(email, "N", "")); return c


def mcp(status="APPROVED", rec="rec123456", owner=OWNER, **data):
    i = db.insert_item("mcp", "m", "", owner, {"endpoint": "https://e/mcp", "headers": [], **data})
    db.update_item(i, registry_id="REG", registry_record_id=rec, registry_status=status); return i


def test_request_only_after_registration_is_complete(env):
    for st in ("DRAFT", "PENDING_APPROVAL", "REJECTED"):
        i = mcp(st, rec=f"rec{st[:4]}12345")
        assert client(USER).post(f"/api/mcp/{i}/usage").status_code == 404                      # 등록이 끝나지 않은 MCP 는 남에게 보이지도 않는다
        s = client(OWNER).get(f"/api/mcp/{i}/usage").json()                                      # 소유자에게는 '아직 등록 전' 으로 보이고, 소유자도 쓰려면 신청이 필요하다
        assert s["registered"] is False and s["can_request"] is False and s["can_use"] is False
    ok = mcp("APPROVED")
    s = client(USER).get(f"/api/mcp/{ok}/usage").json()
    assert s["registered"] is True and s["status"] == "NONE" and s["can_request"] is True and s["can_use"] is False


def test_request_flow_pending_then_approved_by_a_reviewer(env):
    i = mcp()
    r = client(USER).post(f"/api/mcp/{i}/usage").json()
    assert r["status"] == "PENDING" and r["can_use"] is False and r["can_request"] is False
    assert client(USER).post(f"/api/mcp/{i}/usage").status_code == 409                          # 중복 신청 불가
    assert client(ADMIN).get("/api/usage-requests").json()["requests"][0]["email"] == USER
    d = client(ADMIN).post(f"/api/usage-requests/{i}/{USER}/decision", json={"decision": "APPROVED", "reason": "ok"}).json()
    assert d["status"] == "APPROVED" and "[by e2npark@gmail.com]" in d["reason"]
    s = client(USER).get(f"/api/mcp/{i}/usage").json()
    assert s["status"] == "APPROVED" and s["can_use"] is True and s["can_request"] is False
    assert client(USER).post(f"/api/mcp/{i}/usage").status_code == 409                          # 이미 승인됨


def test_using_the_mcp_is_blocked_until_approved(env, monkeypatch):
    i = mcp()
    body = {"session_id": "s" * 36, "messages": [{"role": "user", "content": "hi"}]}
    assert client(USER).post(f"/api/mcp/{i}/test").status_code == 403                           # 연결 테스트
    assert client(USER).post(f"/api/mcp/{i}/chat", json=body).status_code == 403                # harness 테스트
    assert client(USER).get("/api/catalog/mcp").json()["items"][0]["id"] == i                   # 목록·상세는 보인다
    assert client(USER).get(f"/api/mcp/{i}/usage").status_code == 200
    db.put_usage_request(i, USER, "PENDING"); db.put_usage_request(i, USER, "APPROVED", decided_by="a")
    assert client(USER).post(f"/api/mcp/{i}/test").status_code != 403                           # 승인 후에는 통과(여기서는 네트워크 오류 등 다른 결과)


def test_owner_must_apply_and_be_approved_like_anyone_else(env):
    i = mcp()
    s = client(OWNER).get(f"/api/mcp/{i}/usage").json()
    assert s["can_use"] is False and s["can_request"] is True and s["status"] == "NONE"          # 내가 만들었어도 바로 쓸 수는 없다
    assert client(OWNER).post(f"/api/mcp/{i}/usage").json()["status"] == "PENDING"
    client(ADMIN).post(f"/api/usage-requests/{i}/{OWNER}/decision", json={"decision": "APPROVED"})
    assert client(OWNER).get(f"/api/mcp/{i}/usage").json()["can_use"] is True
    assert client(OWNER).delete(f"/api/mcp/{i}/usage").json()["can_use"] is False                 # 소유자도 사용 취소할 수 있다


def test_admin_applies_and_cancels_like_anyone_else(env):
    i = mcp()
    s = client(ADMIN).get(f"/api/mcp/{i}/usage").json()
    assert s["can_use"] is False and s["can_request"] is True and s["status"] == "NONE"
    client(ADMIN).post(f"/api/mcp/{i}/usage")
    client(ADMIN).post(f"/api/usage-requests/{i}/{ADMIN}/decision", json={"decision": "APPROVED"})
    assert client(ADMIN).get(f"/api/mcp/{i}/usage").json()["can_use"] is True
    r = client(ADMIN).delete(f"/api/mcp/{i}/usage")                       # 관리자도 사용 승인을 취소할 수 있다
    assert r.status_code == 200 and r.json()["status"] == "NONE" and r.json()["can_use"] is False


def test_non_mcp_items_have_no_usage_request_and_stay_open(env):
    p = db.insert_item("prompt", "p", "", OWNER, {}); db.update_item(p, registry_status="APPROVED")
    assert client(USER).get(f"/api/mcp/{p}/usage").status_code == 404                           # prompt 는 사용 신청 대상이 아니다
    from application import usage
    assert usage.can_use(db.get_item(p), auth.User(USER, "N", "", "user")) is True


def test_gateways_are_usage_free_but_all_runtimes_need_request(env):
    """IAM/JWT Gateway 만 Registry 등록 후 사용 신청 없이 «사용 가능».
    모든 runtime MCP(승인 프로세스 유무 무관)와 직접 등록 MCP 는 사용 신청이 필요하다.
    동기화만 된(Registry 미등록) Gateway 는 사용 불가."""
    from application import usage
    synced = db.insert_item("mcp", "gateway-websearch", "", OWNER,
                            {"kind": "gateway", "authorizer": "AWS_IAM", "gateway_id": "gw-sync", "endpoint": "https://s"})
    u = auth.User(USER, "N", "", "user")
    assert usage.usage_free(db.get_item(synced)) and not usage.can_use(db.get_item(synced), u)
    rt = db.insert_item("mcp", "korea_weather", "", OWNER,
                        {"kind": "runtime", "auth": "IAM", "approval_required": False, "endpoint": "https://w", "arn": "arn:x"})
    db.update_item(rt, registry_id="REG", registry_record_id="recIAMRuntime1", registry_status="APPROVED")
    gw = db.insert_item("mcp", "gw-websearch", "", OWNER,
                        {"kind": "gateway", "authorizer": "AWS_IAM", "gateway_id": "gw-i", "endpoint": "https://g", "region": "us-west-2"})
    db.update_item(gw, registry_id="REG", registry_record_id="recIAMGateway1", registry_status="APPROVED")
    jwt_gw = db.insert_item("mcp", "gw-ai-portal", "", OWNER,
                            {"kind": "gateway", "authorizer": "CUSTOM_JWT", "gateway_id": "gw-j", "endpoint": "https://j"})
    db.update_item(jwt_gw, registry_id="REG", registry_record_id="recJWTGateway1", registry_status="APPROVED")
    assert not usage.usage_free(db.get_item(rt)) and not usage.can_use(db.get_item(rt), u)
    assert usage.usage_free(db.get_item(gw)) and usage.can_use(db.get_item(gw), u)
    assert usage.usage_free(db.get_item(jwt_gw)) and usage.can_use(db.get_item(jwt_gw), u)
    s = client(USER).get(f"/api/mcp/{rt}/usage").json()
    assert s["can_use"] is False and s["usage_free"] is False and s["can_request"] is True
    assert client(USER).post(f"/api/mcp/{rt}/usage").status_code == 200
    jwt_s = client(USER).get(f"/api/mcp/{jwt_gw}/usage").json()
    assert jwt_s["can_use"] is True and jwt_s["usage_free"] is True and jwt_s["can_request"] is False
    assert client(USER).post(f"/api/mcp/{jwt_gw}/usage").status_code == 409
    items = client(USER).get("/api/catalog/mcp").json()["items"]
    weather = next(i for i in items if i["name"] == "korea_weather")
    assert weather["usable"] is not True
    jwt_card = next(i for i in items if i["name"] == "gw-ai-portal")
    assert jwt_card["usable"] is True
    sync_card = next(i for i in client(OWNER).get("/api/catalog/mcp").json()["items"] if i["name"] == "gateway-websearch")
    assert sync_card.get("usable") is not True
    direct = mcp()
    assert client(USER).get(f"/api/mcp/{direct}/usage").json()["can_use"] is False
    bound = db.insert_item("mcp", "hr", "", OWNER,
                           {"kind": "runtime", "auth": "JWT", "approval_required": True, "approval_gateway_id": "gw-j", "endpoint": "https://h"})
    db.update_item(bound, registry_id="REG", registry_record_id="recBoundHrAdv01", registry_status="APPROVED")
    assert client(USER).get(f"/api/mcp/{bound}/usage").json()["can_request"] is True
    assert client(USER).get(f"/api/mcp/{bound}/usage").json()["can_use"] is False


def test_rejection_requires_a_reason_and_allows_reapplying(env):
    i = mcp(); client(USER).post(f"/api/mcp/{i}/usage")
    assert client(ADMIN).post(f"/api/usage-requests/{i}/{USER}/decision", json={"decision": "REJECTED", "reason": " "}).status_code == 422
    client(ADMIN).post(f"/api/usage-requests/{i}/{USER}/decision", json={"decision": "REJECTED", "reason": "목적 불분명"})
    s = client(USER).get(f"/api/mcp/{i}/usage").json()
    assert s["status"] == "REJECTED" and "목적 불분명" in s["reason"] and s["can_use"] is False and s["can_request"] is True
    assert client(USER).post(f"/api/mcp/{i}/usage").json()["status"] == "PENDING"               # 다시 신청 가능
    assert client(ADMIN).post(f"/api/usage-requests/{i}/{USER}/decision", json={"decision": "APPROVED"}).status_code == 200
    assert client(ADMIN).post(f"/api/usage-requests/{i}/{USER}/decision", json={"decision": "REJECTED", "reason": "x"}).status_code == 409   # 이중 처리 불가


def test_reviewer_handles_only_their_mcp_requests(env):
    a, b = mcp(rec="recAAAAAA1"), mcp(rec="recBBBBBB1")
    ssm_store = {}
    class S:
        def get_parameter(self, Name):
            from botocore.exceptions import ClientError
            if Name not in ssm_store: raise ClientError({"Error": {"Code": "ParameterNotFound", "Message": "x"}}, "GetParameter")
            return {"Parameter": {"Value": ssm_store[Name]}}
        def put_parameter(self, Name, Value, **k): ssm_store[Name] = Value
    admins._ssm = lambda: S(); admins.reset_cache()
    admins.add_reviewer("recAAAAAA1", REV)
    client(USER).post(f"/api/mcp/{a}/usage"); client(USER).post(f"/api/mcp/{b}/usage")
    ids = {r["item_id"] for r in client(REV).get("/api/usage-requests").json()["requests"]}
    assert ids == {a}                                                                            # 자기에게 지정된 MCP 의 신청만 보인다
    assert client(REV).post(f"/api/usage-requests/{b}/{USER}/decision", json={"decision": "APPROVED"}).status_code == 404
    assert client(REV).post(f"/api/usage-requests/{a}/{USER}/decision", json={"decision": "APPROVED"}).status_code == 200
    assert client(OTHER).get("/api/usage-requests").status_code == 403 and client(OTHER).post(f"/api/usage-requests/{a}/{USER}/decision", json={"decision": "APPROVED"}).status_code == 404


def test_auto_review_approves_usage_requests_immediately_with_an_audit_mark(env, monkeypatch):
    class S:
        store = {}
        def get_parameter(self, Name):
            from botocore.exceptions import ClientError
            if Name not in self.store: raise ClientError({"Error": {"Code": "ParameterNotFound", "Message": "x"}}, "GetParameter")
            return {"Parameter": {"Value": self.store[Name]}}
        def put_parameter(self, Name, Value, **k): self.store[Name] = Value
    s = S(); monkeypatch.setattr(policy, "_ssm", lambda: s); policy.reset_cache()
    client(ADMIN).put("/api/policy", json={"auto_review": True})
    i = mcp()
    r = client(USER).post(f"/api/mcp/{i}/usage").json()
    assert r["status"] == "APPROVED" and r["can_use"] is True
    assert "[auto-review]" in db.get_usage_request(i, USER)["reason"]
    assert db.get_usage_request(i, USER)["decided_by"] == "auto-review"


def test_deleting_the_mcp_removes_its_usage_requests(env, monkeypatch):
    class R:
        def delete_registry_record(self, **k): pass
    monkeypatch.setattr(aws, "registry_client", lambda: R())
    i = mcp(); client(USER).post(f"/api/mcp/{i}/usage")
    assert client(ADMIN).delete(f"/api/catalog/mcp/{i}").status_code == 200
    assert db.list_usage_requests(item_id=i) == []


def test_cancel_usage_removes_approval_without_consent(env):
    i = mcp()
    client(USER).post(f"/api/mcp/{i}/usage")
    client(ADMIN).post(f"/api/usage-requests/{i}/{USER}/decision", json={"decision": "APPROVED"})
    assert client(USER).get(f"/api/mcp/{i}/usage").json()["can_use"] is True
    r = client(USER).delete(f"/api/mcp/{i}/usage")                       # 동의 없이 즉시 취소
    assert r.status_code == 200 and r.json()["status"] == "NONE" and r.json()["can_use"] is False
    assert client(USER).delete(f"/api/mcp/{i}/usage").status_code == 404
    assert client(OWNER).delete(f"/api/mcp/{i}/usage").status_code == 404  # 신청 내역이 없으면 취소할 것이 없다
    assert client(USER).post(f"/api/mcp/{i}/usage").json()["status"] == "PENDING"  # 다시 신청 가능


def test_card_shows_usable_only_when_the_viewer_may_use_it(env):
    i = mcp()
    def usable(c): return next(x for x in c.get("/api/catalog/mcp").json()["items"] if x["id"] == i).get("usable")
    assert usable(client(USER)) is False and usable(client(OWNER)) is False and usable(client(ADMIN)) is False
    client(USER).post(f"/api/mcp/{i}/usage"); assert usable(client(USER)) is False
    client(ADMIN).post(f"/api/usage-requests/{i}/{USER}/decision", json={"decision": "APPROVED"}); assert usable(client(USER)) is True
    client(USER).delete(f"/api/mcp/{i}/usage"); assert usable(client(USER)) is False


def test_status_at_changes_only_when_the_status_changes(env):
    import time
    i = mcp(); it = db.get_item(i); t0 = it["status_changed_at"]
    time.sleep(0.02)
    db.update_item(i, description="x")                       # 동기화·설명 수정: 상태 시각 불변
    db.update_item(i, registry_status="APPROVED")            # 같은 상태 재기록(새로고침): 불변
    assert db.get_item(i)["status_changed_at"] == t0
    view = client(OWNER).get("/api/catalog/mcp").json()["items"][0]
    assert view["status_at"] == t0
    db.update_item(i, registry_status="DEPRECATED")
    assert db.get_item(i)["status_changed_at"] > t0


def gw_item():
    i = db.insert_item("mcp", "gw-x", "", OWNER, {"kind": "gateway", "gateway_id": "gw-x-111111", "endpoint": "https://e/mcp"})
    db.update_item(i, registry_id="REG", registry_record_id="rec123456", registry_status="APPROVED"); return i


def approved_users(i): return db.get_item(i)["data"].get("approved_users")


def test_approved_users_are_recorded_on_the_mcp_item_per_user(env):
    i = gw_item()
    client(USER).post(f"/api/mcp/{i}/usage")
    assert approved_users(i) in (None, [])                                          # 신청만으로는 승인자가 아니다
    client(ADMIN).post(f"/api/usage-requests/{i}/{USER}/decision", json={"decision": "APPROVED"})
    assert approved_users(i) == [USER]
    client(ADMIN).post(f"/api/mcp/{i}/usage")                                       # 다른 사람(관리자)이 신청해도 USER 의 상태는 그대로
    assert approved_users(i) == [USER] and db.get_usage_request(i, ADMIN)["status"] == "PENDING"
    client(ADMIN).post(f"/api/usage-requests/{i}/{ADMIN}/decision", json={"decision": "APPROVED"})
    assert approved_users(i) == sorted([USER, ADMIN])


def test_rejection_and_cancel_remove_only_that_user_from_the_list(env):
    i = gw_item()
    for u in (USER, ADMIN):
        client(u).post(f"/api/mcp/{i}/usage"); client(ADMIN).post(f"/api/usage-requests/{i}/{u}/decision", json={"decision": "APPROVED"})
    assert client(USER).delete(f"/api/mcp/{i}/usage").status_code == 200
    assert approved_users(i) == [ADMIN]
    client(ADMIN).delete(f"/api/mcp/{i}/usage")
    assert approved_users(i) == []


def test_auto_review_also_records_the_approved_user(env, monkeypatch):
    from application import policy
    monkeypatch.setattr(policy, "get", lambda: {"auto_review": True, "changed_by": "t", "changed_at": 0})
    i = gw_item(); client(USER).post(f"/api/mcp/{i}/usage")
    assert approved_users(i) == [USER]


def test_approved_users_are_hidden_from_non_admins(env):
    i = gw_item(); client(USER).post(f"/api/mcp/{i}/usage")
    client(ADMIN).post(f"/api/usage-requests/{i}/{USER}/decision", json={"decision": "APPROVED"})
    pick = lambda c: next(x for x in c.get("/api/catalog/mcp").json()["items"] if x["id"] == i)["data"]
    assert pick(client(ADMIN)).get("approved_users") == [USER] and "approved_users" not in pick(client(USER))


def agent(status="APPROVED", rec="agrec12345", owner=OWNER):
    arn = "arn:aws:bedrock-agentcore:us-west-2:123456789012:harness/ai_portal-XyZ789"
    i = db.insert_item("agent", "ag", "", owner, {"agent_type": "harness", "arn": arn},
                       source="portal", ext_id="harness:ai_portal-XyZ789")
    db.update_item(i, registry_id="REG", registry_record_id=rec, registry_status=status); return i


def test_agent_usage_request_flow_and_iam_chat_gate(env, monkeypatch):
    from application import agent_test
    i = agent()
    body = {"session_id": "s" * 36, "messages": [{"role": "user", "content": "hi"}]}
    assert client(USER).get(f"/api/agent/{i}/usage").json()["can_request"] is True
    monkeypatch.setattr(agent_test, "_harness_events", lambda *a, **k: iter([{"t": "ok"}]))
    assert client(USER).post(f"/api/agents/{i}/chat", json=body).status_code == 200             # IAM(기본) agent 는 사용 승인 전에도 테스트 가능
    assert client(USER).post(f"/api/agent/{i}/usage").json()["status"] == "PENDING"
    assert client(USER).post(f"/api/mcp/{i}/usage").status_code == 404                           # 종류가 다르면 찾지 못한다
    req = client(ADMIN).get("/api/usage-requests").json()["requests"][0]
    assert req["email"] == USER and req["mcp"]["kind"] == "agent"
    assert client(ADMIN).post(f"/api/usage-requests/{i}/{USER}/decision", json={"decision": "APPROVED"}).status_code == 200
    assert client(USER).post(f"/api/agents/{i}/chat", json=body).status_code == 200
    assert client(OWNER).post(f"/api/agents/{i}/chat", json=body).status_code == 200            # IAM agent 는 소유자도 승인 전에 테스트할 수 있다
    client(OWNER).post(f"/api/agent/{i}/usage")
    client(ADMIN).post(f"/api/usage-requests/{i}/{OWNER}/decision", json={"decision": "APPROVED"})
    assert client(OWNER).post(f"/api/agents/{i}/chat", json=body).status_code == 200
    assert client(USER).delete(f"/api/agent/{i}/usage").json()["status"] == "NONE"


def test_runtime_register_requires_gateway_and_binds_target(env, monkeypatch):
    """Runtime MCP 등록 시 Gateway 선택이 필수이고, 선택하면 해당 Gateway 에 Target 으로 붙인다."""
    gw = db.insert_item("mcp", "gw-team", "", OWNER,
                        {"kind": "gateway", "authorizer": "AWS_IAM", "gateway_id": "gw-iam-1",
                         "endpoint": "https://gw.example", "status": "READY", "region": "us-west-2"})
    db.update_item(gw, registry_id="REG", registry_record_id="recGwTeam0001", registry_status="APPROVED")
    rt = db.insert_item("mcp", "rt-weather", "", OWNER,
                        {"kind": "runtime", "auth": "IAM", "endpoint": "https://rt.example/mcp",
                         "arn": "arn:aws:bedrock-agentcore:us-west-2:1:runtime/rt", "status": "READY", "region": "us-west-2"})
    a = client(OWNER)
    assert a.post(f"/api/catalog/mcp/{rt}/register").status_code == 422
    assert a.post(f"/api/catalog/mcp/{rt}/register", json={}).status_code == 422
    bound = []
    monkeypatch.setattr(aws, "ensure_runtime_gateway_target",
                        lambda gid, name, endpoint, timeout=120: bound.append((gid, name, endpoint)) or "tgt-1")
    monkeypatch.setattr(aws, "create_record",
                        lambda rid, it: {"recordArn": "arn:aws:bedrock:us-west-2:1:registry/REG/record/recRt1", "status": "CREATING"})
    r = a.post(f"/api/catalog/mcp/{rt}/register", json={"gateway_item_id": gw}).json()
    assert bound == [("gw-iam-1", "rt-weather", "https://rt.example/mcp")]
    assert r["data"]["approval_gateway_id"] == "gw-iam-1"
    assert r["data"]["approval_gateway_item_id"] == gw
    assert r["data"]["approval_target_id"] == "tgt-1"
    assert r["data"]["approval_required"] is True
    assert r["registry_record_id"]
    gws = a.get("/api/gateways").json()["items"]
    assert any(x["id"] == gw for x in gws)


def test_runtime_register_adopts_existing_registry_after_target_bound(env, monkeypatch):
    """Gateway Target 은 이미 있는데 Registry record 만 충돌하면 기존 record 에 다시 연결한다."""
    from botocore.exceptions import ClientError
    class Reg:
        def list_registry_records(self, registryId, **k):
            return {"registryRecords": [{"recordId": "recLast30", "name": "last30days", "status": "DRAFT", "recordType": "MCP"}]}
        def get_registry_record(self, registryId, recordId):
            return {"recordId": "recLast30", "name": "last30days", "status": "DRAFT", "recordType": "MCP"}
    monkeypatch.setenv("REGISTRY_ID", "REG")
    monkeypatch.setattr(aws, "registry_client", lambda: Reg())
    monkeypatch.setattr(aws, "ensure_runtime_gateway_target", lambda *a, **k: "tgt-ready")
    monkeypatch.setattr(aws, "create_record", lambda *a, **k: (_ for _ in ()).throw(
        ClientError({"Error": {"Code": "ConflictException",
                               "Message": "A record with name 'last30days' and version '1.0' already exists in registry wb1WP3SlmofUBcbJ"}},
                    "CreateRegistryRecord")))
    gw = db.insert_item("mcp", "gw-team", "", OWNER,
                        {"kind": "gateway", "authorizer": "AWS_IAM", "gateway_id": "gw-iam-1",
                         "endpoint": "https://gw.example", "status": "READY", "region": "us-west-2"})
    rt = db.insert_item("mcp", "last30days", "", OWNER,
                        {"kind": "runtime", "auth": "IAM", "endpoint": "https://rt.example/mcp",
                         "arn": "arn:aws:bedrock-agentcore:us-west-2:1:runtime/last30days",
                         "status": "READY", "region": "us-west-2",
                         "approval_required": True, "approval_gateway_id": "gw-iam-1",
                         "approval_gateway_item_id": gw, "approval_gateway_name": "gw-team",
                         "approval_target_id": "tgt-ready"})
    r = client(OWNER).post(f"/api/catalog/mcp/{rt}/register", json={"gateway_item_id": gw})
    assert r.status_code == 200
    assert r.json()["registry_record_id"] == "recLast30" and r.json()["registry_status"] == "DRAFT"


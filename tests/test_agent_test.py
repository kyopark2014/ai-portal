import json

import pytest
from fastapi.testclient import TestClient

from application import agent_test, auth, aws, catalog, db, server

RT = "arn:aws:bedrock-agentcore:us-west-2:123456789012:runtime/agentic_work-AbC123"
HN = "arn:aws:bedrock-agentcore:us-west-2:123456789012:harness/ai_portal-XyZ789"


@pytest.fixture
def env(monkeypatch, tmp_path):
    monkeypatch.setenv("SESSION_SIGNING_KEY", "k")
    monkeypatch.setenv("PORTAL_DB_PATH", str(tmp_path / "t.db"))
    monkeypatch.setattr(auth, "_key", None)
    monkeypatch.setattr(catalog, "start_sync", lambda force=False: False)


def client(email="a@x.com"):
    c = TestClient(server.app)
    c.cookies.set(auth.COOKIE_NAME, auth.make_session(email, "N", ""))
    return c


def agent(data, name="ag", grant=True):
    iid = db.insert_item("agent", name, "", "a@x.com", data)
    if grant:                                           # Registry 등록 + 사용 승인(JWT Agent 등)
        db.update_item(iid, registry_id="REG", registry_record_id=f"recAg{iid:06d}", registry_status="APPROVED")
        db.put_usage_request(iid, "a@x.com", "PENDING"); db.put_usage_request(iid, "a@x.com", "APPROVED", decided_by="t")
    return iid


BODY = {"session_id": "s" * 36, "messages": [{"role": "user", "content": "hi"}]}


def events(r):
    return [json.loads(l[5:]) for l in r.text.split("\n\n") if l.startswith("data:")]


def test_target_selection_and_refusals(env):
    from fastapi import HTTPException
    assert agent_test.target_of({"data": {"arn": RT, "agent_type": "runtime", "protocol": "HTTP"}}) == ("runtime", RT)
    assert agent_test.target_of({"data": {"arn": HN, "agent_type": "harness"}}) == ("harness", HN)
    for data in ({}, {"arn": "not-an-arn"}, {"arn": "arn:aws:s3:::bucket"},
                 {"arn": RT, "agent_type": "runtime", "protocol": "MCP"},
                 {"arn": "arn:aws:bedrock-agentcore:us-west-2:123456789012:runtime/harness_ai_portal-R1"}):
        with pytest.raises(HTTPException) as e:
            agent_test.target_of({"data": data})
        assert e.value.status_code == 422


def test_requires_login_and_validates(env):
    assert TestClient(server.app).post("/api/agents/1/chat", json=BODY).status_code == 401
    c, iid = client(), agent({"arn": RT, "agent_type": "runtime"})
    assert c.post(f"/api/agents/{iid}/chat", json={**BODY, "messages": [{"role": "assistant", "content": "x"}]}).status_code == 422
    assert c.post("/api/agents/999/chat", json=BODY).status_code == 404
    mcp = db.insert_item("mcp", "m", "", "a@x.com", {})
    assert c.post(f"/api/agents/{mcp}/chat", json=BODY).status_code == 404          # agent 가 아닌 항목
    assert c.post(f"/api/agents/{agent({})}/chat", json=BODY).status_code == 422    # ARN 없음


def test_runtime_streams_text_and_tools_with_agentic_work_payload(env, monkeypatch):
    seen = {}
    class Body:
        def iter_lines(self):
            yield b'data: {"data": "he"}'
            yield b'data: {"data": "llo"}'
            yield b'data: {"toolResult": "12:00", "tool": "get_current_time", "toolUseId": "t"}'
            yield b'data: {"result": {"messages": [{"role": "assistant", "content": "hello"}]}}'
    class RTc:
        def invoke_agent_runtime(self, **kw):
            seen.update(kw)
            return {"contentType": "text/event-stream; charset=utf-8", "response": Body()}
    monkeypatch.setattr(aws.boto3, "client", lambda *a, **k: RTc())
    iid = agent({"arn": RT, "agent_type": "runtime", "protocol": "HTTP"})
    evs = events(client().post(f"/api/agents/{iid}/chat", json={**BODY, "messages": [
        {"role": "user", "content": "a"}, {"role": "assistant", "content": "b"}, {"role": "user", "content": "c"}]}))
    assert "".join(e.get("t", "") for e in evs) == "hello"              # 최종 result 와 중복되지 않는다
    assert {"tool_call": "get_current_time", "input": ""} in evs
    assert any(e.get("tool_result") == "12:00" and e.get("tool") == "get_current_time" for e in evs)
    p = json.loads(seen["payload"])
    assert p["prompt"].endswith("c") and "[이전 대화]" in p["prompt"] and "사용자: a" in p["prompt"]
    assert p["guardrail_enabled"] is False and p["memory_enabled"] is False
    assert "model_name" not in p                                        # agent 별 기본 모델을 쓴다
    assert "@" not in p["user_id"] and "@" not in seen["runtimeUserId"] and seen["qualifier"] == "DEFAULT"


def test_runtime_passes_through_agent_mcp_app(env, monkeypatch):
    """runtime 이 보낸 완전한 mcpApp 은 truncate 된 toolResult 로 다시 만들지 않고 그대로 전달한다."""
    full = '{"region":{"stn_id":"109","name":"서울"},"pad":"' + ("y" * 9000) + '"}'
    mcp_app = {
        "resourceUri": "ui://kma-short-term/weather.html",
        "html": "<html>weather</html>",
        "mcpServer": "korea-weather",
        "tool": "get_weather",
        "toolResult": {"content": [{"type": "text", "text": full}]},
    }

    class Body:
        def iter_lines(self):
            payload = {
                "toolResult": full[:8000],
                "tool": "get_weather",
                "toolUseId": "t1",
                "mcpApp": mcp_app,
            }
            yield ("data: " + json.dumps(payload, ensure_ascii=False)).encode()
            yield b'data: {"data": "ok"}'

    class RTc:
        def invoke_agent_runtime(self, **kw):
            return {"contentType": "text/event-stream; charset=utf-8", "response": Body()}

    monkeypatch.setattr(aws.boto3, "client", lambda *a, **k: RTc())
    iid = agent({"arn": RT, "agent_type": "runtime", "protocol": "HTTP"})
    evs = events(client().post(f"/api/agents/{iid}/chat", json=BODY))
    res = next(e for e in evs if e.get("mcpApp"))
    assert res["mcpApp"]["html"] == "<html>weather</html>"
    assert res["mcpApp"]["toolResult"]["content"][0]["text"] == full
    assert len(res["tool_result"]) == 4000  # 표시용 truncate


def test_runtime_result_only_and_non_sse(env, monkeypatch):
    class Body:
        def __init__(self, lines): self.lines = lines
        def iter_lines(self): yield from self.lines
        def read(self): return b'{"result": {"messages": [{"content": "plain"}]}}'
    class RTc:
        def __init__(self, ct, body): self.ct, self.body = ct, body
        def invoke_agent_runtime(self, **kw): return {"contentType": self.ct, "response": self.body}
    iid = agent({"arn": RT, "agent_type": "runtime"})
    monkeypatch.setattr(aws.boto3, "client", lambda *a, **k: RTc("text/event-stream", Body(
        [b'data: {"result": {"messages": [{"content": "only-result"}]}}'])))
    assert "".join(e.get("t", "") for e in events(client().post(f"/api/agents/{iid}/chat", json=BODY))) == "only-result"
    monkeypatch.setattr(aws.boto3, "client", lambda *a, **k: RTc("application/json", Body([])))
    assert "".join(e.get("t", "") for e in events(client().post(f"/api/agents/{iid}/chat", json=BODY))) == "plain"


def test_harness_uses_invoke_harness_without_forced_tools(env, monkeypatch):
    seen = {}
    class RTc:
        def invoke_harness(self, **kw):
            seen.update(kw)
            return {"stream": iter([{"contentBlockDelta": {"contentBlockIndex": 0, "delta": {"text": "yo"}}},
                                    {"metadata": {"usage": {"inputTokens": 1, "outputTokens": 2}}}])}
    monkeypatch.setattr(aws.boto3, "client", lambda *a, **k: RTc())
    iid = agent({"arn": HN, "agent_type": "harness"})
    evs = events(client().post(f"/api/agents/{iid}/chat", json=BODY))
    assert evs[0] == {"t": "yo"} and any(e.get("done") for e in evs)
    assert "tools" not in seen and seen["harnessArn"] == HN and "@" not in seen["actorId"]


def test_sessions_are_isolated_per_user_and_errors_are_events(env, monkeypatch):
    seen = []
    class RTc:
        def invoke_agent_runtime(self, **kw):
            seen.append(kw["runtimeSessionId"]); raise RuntimeError("boom")
    monkeypatch.setattr(aws.boto3, "client", lambda *a, **k: RTc())
    iid = agent({"arn": RT, "agent_type": "runtime"})
    db.update_item(iid, registry_status="APPROVED")   # 다른 사용자가 보려면 승인된 항목이어야 한다
    db.put_usage_request(iid, "b@x.com", "PENDING"); db.put_usage_request(iid, "b@x.com", "APPROVED", decided_by="t")   # 사용 승인
    r = client("a@x.com").post(f"/api/agents/{iid}/chat", json=BODY)
    client("b@x.com").post(f"/api/agents/{iid}/chat", json=BODY)
    assert r.status_code == 200 and '"error": "boom"' in r.text and seen[0] != seen[1]


def test_internal_harness_runtimes_are_not_synced(env, monkeypatch):
    monkeypatch.setattr(aws, "list_all_prompts", lambda: [])
    monkeypatch.setattr(aws, "list_harnesses", lambda: [])
    monkeypatch.setattr(aws, "list_gateways", lambda reg=None: [])
    monkeypatch.setattr(aws, "runtime_info", lambda rid: {"protocol": "HTTP", "auth": "IAM"})
    monkeypatch.setattr(aws, "list_runtimes", lambda: [
        {"agentRuntimeId": "agentic_work-A1", "agentRuntimeName": "agentic_work", "agentRuntimeArn": RT, "status": "READY"},
        {"agentRuntimeId": "harness_ai_portal-R1", "agentRuntimeName": "harness_ai_portal", "agentRuntimeArn": "x", "status": "READY"}])
    catalog.sync_all()
    names = [i["name"] for i in db.list_items("agent")]
    assert names == ["agentic_work"] and db.list_items("agent")[0]["data"]["protocol"] == "HTTP"


def test_jwt_harness_is_called_with_users_bearer_token(env, monkeypatch):
    from application import mcp_token
    seen = {}
    monkeypatch.setattr(mcp_token, "refresh_from_request", lambda req: "rt")
    monkeypatch.setattr(mcp_token, "issue", lambda rt: {"access_token": "TOK-a@x.com"})
    monkeypatch.setattr(aws, "get_harness", lambda hid: {"status": "READY"})
    monkeypatch.setattr(agent_test, "_harness_events",
                        lambda arn, history, user, session, system=None, bearer=None, tools=None, skills=None:
                        (seen.update(b=bearer, tools=tools, skills=skills, system=system), iter([{"t": "ok"}]))[1])
    iid = agent({"arn": HN, "agent_type": "harness", "auth": "JWT"})
    r = client().post(f"/api/agents/{iid}/chat", json=BODY)
    assert r.status_code == 200 and seen["b"] == "TOK-a@x.com" and "TOK-" not in r.text
    assert any((s.get("s3") or {}).get("uri", "").endswith("skills/doc-sharing/") for s in (seen.get("skills") or []))
    from application import mcp_test
    aid = mcp_test.actor_id("a@x.com")
    assert seen["system"] and f"actor_id: {aid}" in seen["system"][0]["text"]
    assert f"/mnt/workspace/{aid}/artifacts" in seen["system"][0]["text"]


def test_jwt_gateway_mcp_injected_as_remote_mcp_on_invoke(env, monkeypatch):
    """에이전트에 JWT Gateway MCP 가 있으면 호출마다 remote_mcp+Bearer 로 tools 를 넘긴다."""
    from application import mcp_token
    seen, granted = {}, []
    mid = db.insert_item("mcp", "gw-jwt", "", "a@x.com",
                         {"kind": "gateway", "authorizer": "CUSTOM_JWT", "gateway_id": "gw-j1",
                          "endpoint": "https://j.example/mcp", "region": "us-west-2"})
    db.update_item(mid, registry_id="REG", registry_record_id="recGwJwt01", registry_status="APPROVED")
    db.put_usage_request(mid, "a@x.com", "PENDING"); db.put_usage_request(mid, "a@x.com", "APPROVED", decided_by="t")
    monkeypatch.setattr(mcp_token, "grant", lambda email, gid: granted.append((email, gid)))
    monkeypatch.setattr(mcp_token, "refresh_from_request", lambda req: "rt")
    monkeypatch.setattr(mcp_token, "issue", lambda rt: {"access_token": "TOK-a@x.com"})
    monkeypatch.setattr(aws, "get_harness", lambda hid: {"status": "READY"})
    monkeypatch.setattr(agent_test, "_harness_events",
                        lambda arn, history, user, session, system=None, bearer=None, tools=None, skills=None:
                        (seen.update(b=bearer, tools=tools, skills=skills), iter([{"t": "ok"}]))[1])
    iid = agent({"arn": HN, "agent_type": "harness", "auth": "JWT", "mcp_ids": [mid], "jwt_mcp": True})
    r = client().post(f"/api/agents/{iid}/chat", json=BODY)
    assert r.status_code == 200, r.text
    assert granted == [("a@x.com", "gw-j1")] and seen["b"] == "TOK-a@x.com"
    t = seen["tools"][0]
    assert t["type"] == "remote_mcp"
    assert t["config"]["remoteMcp"]["url"] == "https://j.example/mcp"
    assert t["config"]["remoteMcp"]["headers"]["Authorization"] == "Bearer TOK-a@x.com"


def test_jwt_harness_unsigned_request_carries_authorization_header(env, monkeypatch):
    sent = {}

    class FakeClient:
        class meta:
            class events:
                @staticmethod
                def register(name, fn):
                    p = {"headers": {}}; fn(p); sent["headers"] = p["headers"]; sent["event"] = name
        def invoke_harness(self, **kw):
            sent["kw"] = kw
            return {"stream": iter([])}
    monkeypatch.setattr(aws.boto3, "client", lambda *a, **k: (sent.update(cfg=k["config"]), FakeClient())[1])
    list(agent_test._harness_events(HN, [{"role": "user", "content": "hi"}], auth.User("a@x.com", "N", "", "user"), "s" * 40, None, "TOK"))
    assert sent["headers"] == {"Authorization": "Bearer TOK"} and sent["event"].endswith("InvokeHarness")
    assert sent["cfg"].signature_version is not None and "runtimeUserId" not in sent["kw"]


def test_empty_assistant_turns_are_dropped_and_empty_user_turns_refused(env, monkeypatch):
    seen = []
    monkeypatch.setattr(agent_test, "_harness_events",
                        lambda arn, history, user, session, system=None, bearer=None, tools=None, skills=None:
                        (seen.append(history), iter([{"t": "ok"}]))[1])
    monkeypatch.setattr(aws, "get_harness", lambda hid: {"status": "READY"})
    iid = agent({"arn": HN, "agent_type": "harness"})
    msgs = [{"role": "user", "content": "q1"}, {"role": "assistant", "content": ""}, {"role": "user", "content": "q2"}]
    assert client().post(f"/api/agents/{iid}/chat", json={**BODY, "messages": msgs}).status_code == 200
    assert [m["content"] for m in seen[0]] == ["q1", "q2"]                       # 에러로 빈 응답은 이력에서 빠진다
    bad = [{"role": "user", "content": " "}]
    assert client().post(f"/api/agents/{iid}/chat", json={**BODY, "messages": bad}).status_code == 422


def test_harness_still_creating_gives_a_clear_409(env, monkeypatch):
    monkeypatch.setattr(aws, "get_harness", lambda hid: {"status": "CREATING"})
    iid = agent({"arn": HN, "agent_type": "harness"})
    r = client().post(f"/api/agents/{iid}/chat", json=BODY)
    assert r.status_code == 409 and "준비되지 않았습니다" in r.json()["detail"]


def test_iam_agent_chat_needs_no_usage_approval_but_jwt_does(env, monkeypatch):
    class RTc:
        def invoke_agent_runtime(self, **kw): raise RuntimeError("boom")
    monkeypatch.setattr(aws.boto3, "client", lambda *a, **k: RTc())
    iam = agent({"arn": RT, "agent_type": "runtime", "auth": "IAM"}, grant=False)       # 등록·사용 승인 전
    assert client("a@x.com").post(f"/api/agents/{iam}/chat", json=BODY).status_code == 200
    assert client("b@x.com").post(f"/api/agents/{iam}/chat", json=BODY).status_code == 404   # 남의 미등록 항목은 여전히 안 보인다
    jwt = agent({"arn": HN, "agent_type": "harness", "auth": "JWT"}, grant=False)
    assert client("a@x.com").post(f"/api/agents/{jwt}/chat", json=BODY).status_code == 403   # JWT 는 승인 뒤에만

"""MCP 등록·연결 테스트는 공인 endpoint 만 호출하고, 내부 응답 본문을 돌려주지 않는다."""
import json

import pytest
from fastapi.testclient import TestClient

from application import auth, catalog, db, server
from conftest import grant_use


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


@pytest.mark.parametrize("endpoint", [
    "http://127.0.0.1/mcp",
    "http://localhost/mcp",
    "http://[::1]/mcp",
    "http://10.0.0.8/mcp",
    "http://192.168.1.9/mcp",
    "http://169.254.169.254/latest/meta-data",
    "http://100.64.0.1/mcp",
    "http://2130706433/mcp",
    "http://[::ffff:127.0.0.1]/mcp",
    "https://user:pass@example.com/mcp",
])
def test_create_mcp_rejects_non_public_endpoints(env, endpoint):
    r = client().post("/api/mcp", json={"name": "m", "endpoint": endpoint})
    assert r.status_code == 422


def test_create_mcp_rejects_host_header_override(env):
    r = client().post("/api/mcp", json={
        "name": "m", "endpoint": "https://mcp.example/mcp",
        "headers": [{"key": "Host", "value": "169.254.169.254"}],
    })
    assert r.status_code == 422


def test_create_mcp_rejects_hostname_that_resolves_privately(env, monkeypatch):
    monkeypatch.setattr(catalog, "_lookup_host_ips", lambda host: ["127.0.0.1"])
    r = client().post("/api/mcp", json={"name": "m", "endpoint": "https://evil.example/mcp"})
    assert r.status_code == 422


def _approved_mcp(endpoint, headers=None):
    iid = db.insert_item("mcp", "m", "", "a@x.com", {
        "kind": "custom", "endpoint": endpoint, "headers": headers or [],
    })
    db.update_item(iid, registry_status="APPROVED")
    grant_use(iid, "a@x.com")
    return iid


def test_mcp_probe_refuses_stored_private_endpoint_without_http(env, monkeypatch):
    called = {"n": 0}

    class Boom:
        def __init__(self, *a, **k):
            called["n"] += 1
        def __enter__(self):
            return self
        def __exit__(self, *a):
            return False
        def post(self, *a, **k):
            raise AssertionError("private endpoint must not be requested")

    monkeypatch.setattr("httpx.Client", Boom)
    iid = _approved_mcp("http://169.254.169.254/latest/meta-data")
    r = client().post(f"/api/mcp/{iid}/test")
    assert r.status_code == 422 and called["n"] == 0


def test_mcp_probe_pins_public_ip_and_summarizes_tools(env, monkeypatch):
    seen = []

    class Resp:
        def __init__(self, status, payload, headers=None):
            self.status_code = status
            self.headers = headers or {}
            self._payload = payload
            self.content = json.dumps(payload).encode()
            self.text = self.content.decode()
        def json(self):
            return self._payload

    class FakeClient:
        def __init__(self, *a, **k):
            assert k.get("follow_redirects") is False
        def __enter__(self):
            return self
        def __exit__(self, *a):
            return False
        def post(self, url, headers=None, json=None, extensions=None):
            seen.append({"url": url, "headers": dict(headers or {}), "json": json, "extensions": extensions})
            if json and json.get("method") == "tools/list":
                return Resp(200, {"jsonrpc": "2.0", "id": 2, "result": {"tools": [{"name": "search"}, {"name": "read"}]}})
            return Resp(200, {"jsonrpc": "2.0", "id": 1, "result": {}}, {"mcp-session-id": "s1"})

    monkeypatch.setattr(catalog, "_lookup_host_ips", lambda host: ["8.8.8.8"])
    monkeypatch.setattr("httpx.Client", FakeClient)
    iid = _approved_mcp("https://mcp.example/mcp", headers=[
        {"key": "Authorization", "value": "Bearer SECRET"},
        {"key": "Host", "value": "127.0.0.1"},
    ])
    r = client().post(f"/api/mcp/{iid}/test")
    assert r.status_code == 200
    body = r.json()
    assert body["status"] == 200 and body["tools_status"] == 200
    assert body["body"] == "tools: search, read"
    assert "SECRET" not in r.text
    assert seen and all(call["url"].startswith("https://8.8.8.8/") for call in seen)
    assert all(call["headers"].get("Host") == "mcp.example" for call in seen)
    assert all(call["headers"].get("Authorization") == "Bearer SECRET" for call in seen)
    assert all((call["extensions"] or {}).get("sni_hostname") == "mcp.example" for call in seen)
    assert seen[1]["headers"].get("mcp-session-id") == "s1"

import time

import pytest
from fastapi.testclient import TestClient

from application import auth, server


@pytest.fixture(autouse=True)
def env(monkeypatch):
    monkeypatch.setenv("SESSION_SIGNING_KEY", "test-key")
    monkeypatch.setenv("ADMIN_EMAILS", "e2npark@gmail.com")
    monkeypatch.setenv("COGNITO_CLIENT_ID", "cid")
    monkeypatch.setenv("COGNITO_DOMAIN", "example.auth.us-east-1.amazoncognito.com")
    monkeypatch.setenv("COGNITO_ISSUER_URL", "https://cognito-idp.us-east-1.amazonaws.com/us-east-1_x")
    monkeypatch.setenv("COGNITO_USER_POOL_ID", "us-east-1_x")
    monkeypatch.setattr(auth, "_key", None)
    monkeypatch.setattr(server.catalog, "start_sync", lambda force=False: False)


def _finish_login(client, email, monkeypatch):
    """callback 경로를 mock 해 세션 쿠키를 세팅한다."""
    monkeypatch.setattr(auth, "read_pkce_cookie", lambda c: ("verifier", "state"))
    monkeypatch.setattr(auth, "exchange_code", lambda *a, **k: {
        "id_token": "idt", "refresh_token": "rt-value",
    })
    monkeypatch.setattr(auth, "verify_id_token", lambda t: {"email": email, "name": "N", "picture": ""})
    return client.get("/api/auth/callback", params={"code": "c", "state": "state"}, follow_redirects=False)


def test_admin_and_user_roles(monkeypatch):
    c = TestClient(server.app)
    assert c.get("/api/me").status_code == 401
    r = _finish_login(c, "E2NPark@gmail.com", monkeypatch)
    assert r.status_code == 302
    assert c.get("/api/me").json()["role"] == "admin"
    assert c.get("/api/admin/ping").status_code == 200
    c2 = TestClient(server.app)
    _finish_login(c2, "someone@example.com", monkeypatch)
    assert c2.get("/api/me").json()["role"] == "user"
    assert c2.get("/api/admin/ping").status_code == 403


def test_invalid_callback_rejected(monkeypatch):
    c = TestClient(server.app)
    monkeypatch.setattr(auth, "read_pkce_cookie", lambda cookie: ("v", "state"))
    monkeypatch.setattr(auth, "exchange_code", lambda *a, **k: (_ for _ in ()).throw(auth.AuthError("bad")))
    assert c.get("/api/auth/callback", params={"code": "c", "state": "state"}).status_code == 401


def test_tampered_and_expired_session():
    good = auth.make_session("a@b.com", "A", "")
    head, payload, sig = good.split(".")
    with pytest.raises(auth.AuthError):
        auth.read_session(f"{head}.{payload}.{sig[:-2]}xx")
    with pytest.raises(auth.AuthError):
        auth.read_session("v1." + auth._b64e(b'{"e":"e2npark@gmail.com","x":9999999999}') + "." + sig)
    import os
    os.environ["SESSION_MAX_AGE_SECONDS"] = "1"
    old = auth.make_session("a@b.com", "A", "")
    time.sleep(2)
    with pytest.raises(auth.AuthError):
        auth.read_session(old)
    del os.environ["SESSION_MAX_AGE_SECONDS"]


def test_logout_clears(monkeypatch):
    c = TestClient(server.app)
    _finish_login(c, "a@b.com", monkeypatch)
    assert c.get("/api/me").status_code == 200
    c.post("/api/auth/logout")
    assert c.get("/api/me").status_code == 401


def test_login_start_redirects(monkeypatch):
    c = TestClient(server.app)
    r = c.get("/api/auth/login", follow_redirects=False)
    assert r.status_code == 302
    assert "amazoncognito.com/oauth2/authorize" in r.headers["location"]
    assert "identity_provider=EntraID" in r.headers["location"]
    assert auth.PKCE_COOKIE_NAME in r.cookies

"""Cognito Hosted UI(Entra OIDC) + HMAC 서명 세션 쿠키 + 역할 판정.

앱은 Entra 토큰을 직접 검증하지 않는다. Cognito authorization code + PKCE 로
id_token/refresh_token 을 받고, 포털 API 는 portal_session(이메일) 쿠키로 인가한다.
역할은 쿠키에 저장하지 않고 요청마다 이메일로 계산하므로 ADMIN_EMAILS 변경이 즉시 반영된다.
"""
from __future__ import annotations

import base64
import hashlib
import hmac
import json
import os
import secrets
import time
import urllib.parse
import urllib.request
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Optional

from fastapi import HTTPException, Request

COOKIE_NAME = "portal_session"
RT_COOKIE_NAME = "cognito_rt"
PKCE_COOKIE_NAME = "cognito_pkce"
COOKIE_VERSION = "v1"
_KEY_FILE = Path(__file__).resolve().parent / "data" / ".session_signing_key"
_key: Optional[bytes] = None
_jwks_cache: dict[str, Any] = {"exp": 0.0, "keys": []}


class AuthError(Exception):
    """토큰/세션이 유효하지 않다 (401)."""


@dataclass(frozen=True)
class User:
    email: str
    name: str
    picture: str
    role: str  # "admin" | "user"


def admin_emails() -> set[str]:
    raw = os.environ.get("ADMIN_EMAILS", "e2npark@gmail.com")
    return {e.strip().lower() for e in raw.split(",") if e.strip()}


def role_for(email: str) -> str:
    """관리자 = 환경 변수의 최초 관리자 + 화면에서 추가한 관리자(SSM). 매 요청마다 계산하므로 추가/제거가 바로 반영된다."""
    from . import admins
    return "admin" if admins.is_admin(email) else "user"


def max_age() -> int:
    try:
        v = int(os.environ.get("SESSION_MAX_AGE_SECONDS", "") or 86400)
    except ValueError:
        return 86400
    return v if v > 0 else 86400


def _signing_key() -> bytes:
    global _key
    if _key:
        return _key
    env = os.environ.get("SESSION_SIGNING_KEY", "").strip()
    if env:
        _key = env.encode()
        return _key
    if _KEY_FILE.exists():
        _key = _KEY_FILE.read_bytes().strip()
    else:
        _KEY_FILE.parent.mkdir(parents=True, exist_ok=True)
        _key = secrets.token_urlsafe(48).encode()
        _KEY_FILE.write_bytes(_key)
        _KEY_FILE.chmod(0o600)
    return _key


def _b64e(b: bytes) -> str:
    return base64.urlsafe_b64encode(b).decode().rstrip("=")


def _b64d(s: str) -> bytes:
    return base64.urlsafe_b64decode(s + "=" * (-len(s) % 4))


def _sign(payload: str) -> str:
    return _b64e(hmac.new(_signing_key(), payload.encode(), hashlib.sha256).digest())


def make_session(email: str, name: str, picture: str) -> str:
    payload = _b64e(json.dumps(
        {"e": email.lower(), "n": name, "p": picture, "x": int(time.time()) + max_age()},
        separators=(",", ":"),
    ).encode())
    return f"{COOKIE_VERSION}.{payload}.{_sign(payload)}"


def read_session(cookie: Optional[str]) -> User:
    if not cookie:
        raise AuthError("no session")
    parts = cookie.split(".")
    if len(parts) != 3 or parts[0] != COOKIE_VERSION:
        raise AuthError("malformed session")
    if not hmac.compare_digest(_sign(parts[1]), parts[2]):
        raise AuthError("bad signature")
    try:
        d = json.loads(_b64d(parts[1]))
    except Exception as e:  # noqa: BLE001
        raise AuthError("bad payload") from e
    if int(d.get("x", 0)) < time.time():
        raise AuthError("expired")
    email = str(d["e"])
    return User(email=email, name=str(d.get("n") or email), picture=str(d.get("p") or ""), role=role_for(email))


def make_refresh_cookie(refresh_token: str) -> str:
    """Cognito refresh_token 을 HMAC 으로 감싼다(HttpOnly 쿠키)."""
    payload = _b64e(json.dumps(
        {"rt": refresh_token, "x": int(time.time()) + max_age()},
        separators=(",", ":"),
    ).encode())
    return f"{COOKIE_VERSION}.{payload}.{_sign(payload)}"


def read_refresh_cookie(cookie: Optional[str]) -> str:
    if not cookie:
        raise AuthError("no refresh token")
    parts = cookie.split(".")
    if len(parts) != 3 or parts[0] != COOKIE_VERSION:
        raise AuthError("malformed refresh")
    if not hmac.compare_digest(_sign(parts[1]), parts[2]):
        raise AuthError("bad refresh signature")
    try:
        d = json.loads(_b64d(parts[1]))
    except Exception as e:  # noqa: BLE001
        raise AuthError("bad refresh payload") from e
    if int(d.get("x", 0)) < time.time():
        raise AuthError("refresh expired")
    rt = str(d.get("rt") or "")
    if not rt:
        raise AuthError("empty refresh")
    return rt


def make_pkce_cookie(verifier: str, state: str) -> str:
    payload = _b64e(json.dumps(
        {"v": verifier, "s": state, "x": int(time.time()) + 600},
        separators=(",", ":"),
    ).encode())
    return f"{COOKIE_VERSION}.{payload}.{_sign(payload)}"


def read_pkce_cookie(cookie: Optional[str]) -> tuple[str, str]:
    if not cookie:
        raise AuthError("no pkce")
    parts = cookie.split(".")
    if len(parts) != 3 or parts[0] != COOKIE_VERSION:
        raise AuthError("malformed pkce")
    if not hmac.compare_digest(_sign(parts[1]), parts[2]):
        raise AuthError("bad pkce signature")
    try:
        d = json.loads(_b64d(parts[1]))
    except Exception as e:  # noqa: BLE001
        raise AuthError("bad pkce payload") from e
    if int(d.get("x", 0)) < time.time():
        raise AuthError("pkce expired")
    return str(d["v"]), str(d["s"])


def cognito_settings() -> dict[str, str]:
    from . import catalog
    g = lambda env, key: os.environ.get(env, "") or catalog.config_value(key)
    pool = g("COGNITO_USER_POOL_ID", "cognito_user_pool_id")
    region = g("COGNITO_REGION", "cognito_region") or "us-east-1"
    issuer = g("COGNITO_ISSUER_URL", "cognito_issuer_url") or (
        f"https://cognito-idp.{region}.amazonaws.com/{pool}" if pool else "")
    return {
        "pool": pool,
        "client": g("COGNITO_CLIENT_ID", "cognito_client_id"),
        "region": region,
        "domain": g("COGNITO_DOMAIN", "cognito_domain"),
        "issuer": issuer,
    }


def pkce_pair() -> tuple[str, str]:
    verifier = secrets.token_urlsafe(64)
    challenge = _b64e(hashlib.sha256(verifier.encode()).digest())
    return verifier, challenge


def authorize_url(redirect_uri: str, state: str, challenge: str) -> str:
    s = cognito_settings()
    if not s["domain"] or not s["client"]:
        raise AuthError("Cognito not configured")
    q = urllib.parse.urlencode({
        "response_type": "code",
        "client_id": s["client"],
        "redirect_uri": redirect_uri,
        "scope": "openid email profile",
        "state": state,
        "code_challenge": challenge,
        "code_challenge_method": "S256",
        "identity_provider": "EntraID",
    })
    return f"https://{s['domain']}/oauth2/authorize?{q}"


def logout_url(logout_uri: str) -> str:
    s = cognito_settings()
    if not s["domain"] or not s["client"]:
        return logout_uri
    q = urllib.parse.urlencode({"client_id": s["client"], "logout_uri": logout_uri})
    return f"https://{s['domain']}/logout?{q}"


def exchange_code(code: str, redirect_uri: str, verifier: str) -> dict[str, Any]:
    s = cognito_settings()
    if not s["domain"] or not s["client"]:
        raise AuthError("Cognito not configured")
    body = urllib.parse.urlencode({
        "grant_type": "authorization_code",
        "client_id": s["client"],
        "code": code,
        "redirect_uri": redirect_uri,
        "code_verifier": verifier,
    }).encode()
    req = urllib.request.Request(
        f"https://{s['domain']}/oauth2/token", data=body, method="POST",
        headers={"Content-Type": "application/x-www-form-urlencoded"},
    )
    try:
        with urllib.request.urlopen(req, timeout=20) as resp:
            return json.loads(resp.read().decode())
    except Exception as e:  # noqa: BLE001
        raise AuthError(f"token exchange failed: {e}") from e


def _jwks(issuer: str) -> list[dict]:
    now = time.time()
    if _jwks_cache["keys"] and _jwks_cache["exp"] > now:
        return _jwks_cache["keys"]
    url = f"{issuer.rstrip('/')}/.well-known/jwks.json"
    with urllib.request.urlopen(url, timeout=10) as resp:
        keys = json.loads(resp.read().decode()).get("keys") or []
    _jwks_cache["keys"] = keys
    _jwks_cache["exp"] = now + 3600
    return keys


def _rsa_key(jwk: dict):
    from cryptography.hazmat.primitives.asymmetric import rsa
    from cryptography.hazmat.backends import default_backend
    n = int.from_bytes(_b64d(jwk["n"]), "big")
    e = int.from_bytes(_b64d(jwk["e"]), "big")
    return rsa.RSAPublicNumbers(e, n).public_key(default_backend())


def verify_id_token(token: str) -> dict:
    """Cognito id_token 서명·iss·aud·exp·email 을 검증한다."""
    import jwt  # PyJWT
    s = cognito_settings()
    if not s["issuer"] or not s["client"]:
        raise AuthError("Cognito not configured")
    try:
        header = jwt.get_unverified_header(token)
        kid = header.get("kid")
        jwk = next((k for k in _jwks(s["issuer"]) if k.get("kid") == kid), None)
        if not jwk:
            _jwks_cache["exp"] = 0
            jwk = next((k for k in _jwks(s["issuer"]) if k.get("kid") == kid), None)
        if not jwk:
            raise AuthError("jwks kid not found")
        claims = jwt.decode(
            token, _rsa_key(jwk), algorithms=["RS256"],
            audience=s["client"], issuer=s["issuer"],
            options={"require": ["exp", "iss", "aud", "sub"]},
        )
    except AuthError:
        raise
    except Exception as e:  # noqa: BLE001
        raise AuthError(f"invalid id_token: {e}") from e
    email = (claims.get("email") or "").strip().lower()
    if not email:
        raise AuthError("email missing in id_token")
    claims["email"] = email
    return claims


def cookie_secure(request: Request) -> bool:
    return os.environ.get("COOKIE_SECURE") == "1" or request.headers.get("x-forwarded-proto") == "https"


def portal_origin(request: Request) -> str:
    env = os.environ.get("PORTAL_ORIGIN", "").strip().rstrip("/")
    if env:
        return env
    proto = request.headers.get("x-forwarded-proto") or request.url.scheme
    host = request.headers.get("x-forwarded-host") or request.headers.get("host") or request.url.netloc
    return f"{proto}://{host}".rstrip("/")


def current_user(request: Request) -> User:
    try:
        return read_session(request.cookies.get(COOKIE_NAME))
    except AuthError:
        raise HTTPException(401, "unauthenticated")

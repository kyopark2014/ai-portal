"""AI Portal — FastAPI (REST API + 빌드된 React SPA 서빙)."""
from __future__ import annotations

import logging
import os
import secrets
from pathlib import Path

from fastapi import Depends, FastAPI, HTTPException, Request, Response
from fastapi.responses import FileResponse, RedirectResponse
from fastapi.staticfiles import StaticFiles

from . import admins, agent_create, agent_test, approvals, auth, catalog, chat, db, gateway_body_logs, mcp_apps, mcp_test, mcp_token, logs, playground_api, usage

DIST = Path(__file__).resolve().parent / "web" / "dist"
_docs = os.environ.get("ENABLE_API_DOCS") == "1"
app = FastAPI(
    title="AI Portal",
    docs_url="/docs" if _docs else None,
    redoc_url=None,
    openapi_url="/openapi.json" if _docs else None,
)


# script-src 에 'unsafe-inline' 이 필요하다:
# - MCP Apps(weather 등)는 sandboxed srcdoc iframe 으로 렌더되며 부모 문서 CSP 를 상속한다.
# - 'unsafe-inline' 이 없으면 iframe UI 스크립트·bootstrap 이 막혀 예보가 비어 보인다
#   (agentic-work b19eda4 와 동일).
_CONTENT_SECURITY_POLICY = (
    "default-src 'self'; "
    "script-src 'self' 'unsafe-inline'; "
    "style-src 'self' 'unsafe-inline' https://fonts.googleapis.com; "
    "img-src 'self' data: blob: https:; "
    "font-src 'self' data: https://fonts.gstatic.com; "
    "connect-src 'self'; "
    "frame-src 'self'; "
    "frame-ancestors 'none'; "
    "base-uri 'self'; "
    "form-action 'self'; "
    "object-src 'none'"
)


@app.middleware("http")
async def security_headers(request: Request, call_next):
    resp = await call_next(request)
    resp.headers.setdefault("X-Content-Type-Options", "nosniff")
    resp.headers.setdefault("Referrer-Policy", "strict-origin-when-cross-origin")
    resp.headers.setdefault("X-Frame-Options", "DENY")
    # MCP Apps srcdoc 이 부모 CSP 를 상속하므로 script-src 'unsafe-inline' 을 반드시 포함한다.
    resp.headers["Content-Security-Policy"] = _CONTENT_SECURITY_POLICY
    if request.url.path.startswith("/api/"):
        resp.headers.setdefault("Cache-Control", "no-store")
    return resp


current_user = auth.current_user


def require_admin(user: auth.User = Depends(current_user)) -> auth.User:
    if user.role != "admin":
        raise HTTPException(403, "admin only")
    return user


def _user_json(u: auth.User) -> dict:
    # can_review: 관리자이거나 한 record 라도 reviewer 로 지정됨 → 화면의 "승인" 메뉴 표시 여부. 실제 권한은 서버가 요청마다 판단한다.
    try:
        reviewing = len(admins.reviewing(u.email))
    except Exception:  # noqa: BLE001 — 저장소 장애여도 로그인/조회는 막지 않는다(fail closed: reviewer 로 보지 않음)
        reviewing = 0
    return {"email": u.email, "name": u.name, "picture": u.picture, "role": u.role,
            "can_review": u.role == "admin" or reviewing > 0, "reviewing": reviewing}


@app.get("/api/health")
def health():
    return {"status": "ok"}


@app.get("/api/config")
def public_config():
    """브라우저에 필요한 공개 값만 반환한다."""
    # cognitoClientId: 비밀이 아닌 공개 앱 클라이언트 ID(시크릿 없음). MCP '사용 방법' 예제에 들어간다.
    s = mcp_token.settings()
    return {"projectName": "AI Portal", "authProvider": "entra",
            "cognitoClientId": s["client"], "cognitoDomain": s.get("domain", ""),
            "loginPath": "/api/auth/login"}


@app.get("/api/auth/login")
def login_start(request: Request):
    """Cognito Hosted UI → EntraID 로 리다이렉트(PKCE)."""
    verifier, challenge = auth.pkce_pair()
    state = secrets.token_urlsafe(24)
    origin = auth.portal_origin(request)
    redirect_uri = f"{origin}/api/auth/callback"
    try:
        url = auth.authorize_url(redirect_uri, state, challenge)
    except auth.AuthError as e:
        logging.getLogger("uvicorn.error").warning("login start failed: %s", e)
        raise HTTPException(503, "Cognito 로그인을 시작할 수 없습니다")
    resp = RedirectResponse(url, status_code=302)
    secure = auth.cookie_secure(request)
    resp.set_cookie(
        auth.PKCE_COOKIE_NAME, auth.make_pkce_cookie(verifier, state),
        max_age=600, httponly=True, secure=secure, samesite="lax", path="/",
    )
    return resp


@app.get("/api/auth/callback")
def login_callback(request: Request, code: str = "", state: str = "", error: str = ""):
    """Cognito authorization code → portal_session + cognito_rt 쿠키."""
    if error:
        raise HTTPException(401, f"login error: {error}")
    if not code or not state:
        raise HTTPException(400, "missing code/state")
    try:
        verifier, expect_state = auth.read_pkce_cookie(request.cookies.get(auth.PKCE_COOKIE_NAME))
    except auth.AuthError as e:
        logging.getLogger("uvicorn.error").warning("pkce cookie: %s", e)
        raise HTTPException(401, "login session expired")
    if not secrets.compare_digest(state, expect_state):
        raise HTTPException(401, "state mismatch")
    origin = auth.portal_origin(request)
    redirect_uri = f"{origin}/api/auth/callback"
    try:
        tokens = auth.exchange_code(code, redirect_uri, verifier)
        claims = auth.verify_id_token(tokens["id_token"])
    except auth.AuthError as e:
        logging.getLogger("uvicorn.error").warning("login callback failed: %s", e)
        raise HTTPException(401, "invalid cognito credential")
    except KeyError:
        raise HTTPException(401, "token response incomplete")
    email = claims["email"]
    name = claims.get("name") or email
    picture = claims.get("picture") or ""
    session = auth.make_session(email, name, picture)
    secure = auth.cookie_secure(request)
    resp = RedirectResponse(f"{origin}/", status_code=302)
    resp.set_cookie(
        auth.COOKIE_NAME, session, max_age=auth.max_age(),
        httponly=True, secure=secure, samesite="lax", path="/",
    )
    if tokens.get("refresh_token"):
        resp.set_cookie(
            auth.RT_COOKIE_NAME, auth.make_refresh_cookie(tokens["refresh_token"]),
            max_age=auth.max_age(), httponly=True, secure=secure, samesite="lax", path="/",
        )
    resp.delete_cookie(auth.PKCE_COOKIE_NAME, path="/")
    try:
        db.record_login(email, name)
    except Exception:  # noqa: BLE001
        pass
    catalog.start_sync()
    return resp


@app.post("/api/auth/logout")
def logout(request: Request, response: Response):
    response.delete_cookie(auth.COOKIE_NAME, path="/")
    response.delete_cookie(auth.RT_COOKIE_NAME, path="/")
    response.delete_cookie(auth.PKCE_COOKIE_NAME, path="/")
    # 클라이언트가 Cognito Hosted UI 로그아웃으로 이어가도록 URL 을 돌려준다.
    origin = auth.portal_origin(request)
    return {"ok": True, "logoutUrl": auth.logout_url(f"{origin}/")}


@app.get("/api/me")
def me(user: auth.User = Depends(current_user)):
    return _user_json(user)


@app.get("/api/admin/ping")
def admin_ping(user: auth.User = Depends(require_admin)):
    """관리자 전용 엔드포인트의 골격(이후 승인 큐 등이 이 의존성을 쓴다)."""
    return {"ok": True, "admin": user.email}


app.include_router(catalog.router)
app.include_router(chat.router)
app.include_router(mcp_test.router)
app.include_router(mcp_apps.router)
app.include_router(agent_create.router)
app.include_router(agent_test.router)
app.include_router(approvals.router)
app.include_router(approvals.admins_router)
app.include_router(approvals.reviewers_router)
app.include_router(usage.router)
app.include_router(mcp_token.router)
app.include_router(approvals.dashboard_router)
app.include_router(logs.router)
app.include_router(gateway_body_logs.router)
app.include_router(playground_api.router)


# ── Playground (/playground): 같은 컨테이너·같은 도메인·같은 세션 쿠키. 별도 React 앱(playground/)을 빌드해 둔 것을 서빙한다 ──
PG_DIST = Path(__file__).resolve().parent / "playground_web" / "dist"
if (PG_DIST / "assets").is_dir():
    app.mount("/playground/assets", StaticFiles(directory=PG_DIST / "assets"), name="playground-assets")


@app.get("/playground", include_in_schema=False)
@app.get("/playground/{path:path}", include_in_schema=False)
def playground_spa(path: str = ""):
    target = (PG_DIST / path).resolve()
    if path and target.is_file() and PG_DIST.resolve() in target.parents:     # favicon 같은 정적 파일
        return FileResponse(target)
    index = PG_DIST / "index.html"
    if not index.is_file():
        raise HTTPException(503, "playground not built (run ./run_local.sh)")
    return FileResponse(index, headers={"Cache-Control": "no-cache"})


# ── SPA ──
if (DIST / "assets").is_dir():
    app.mount("/assets", StaticFiles(directory=DIST / "assets"), name="assets")


@app.get("/{path:path}", include_in_schema=False)
def spa(path: str):
    if path.startswith("api/"):
        raise HTTPException(404)
    target = (DIST / path).resolve()
    if path and target.is_file() and DIST.resolve() in target.parents:
        return FileResponse(target)
    index = DIST / "index.html"
    if not index.is_file():
        raise HTTPException(503, "frontend not built (run ./run_local.sh)")
    return FileResponse(index, headers={"Cache-Control": "no-cache"})

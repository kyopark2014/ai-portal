"""MCP 테스트: 선택한 MCP(직접 등록 / AgentCore Gateway)를 harness agent 의 도구로 붙여 대화한다.

harness `ai_portal`(installer.py --harness-only)의 InvokeHarness 를 호출하고, 호출마다 `tools` 로
테스트 대상 MCP 를 지정한다. 스트림의 텍스트와 도구 호출/결과를 SSE 로 중계한다.

  - Gateway(IAM)   → agentcore_gateway 도구 (harness 실행 역할이 SigV4 로 호출)
  - Gateway(JWT)   → remote_mcp + Authorization: Bearer (포털이 실행자 Cognito 토큰 발급)
  - 직접 등록 MCP  → remote_mcp 도구 (url + 사용자가 입력한 헤더)
"""
from __future__ import annotations

import hashlib
import json
import logging
import re
import uuid
from typing import Any, Iterator

from botocore.config import Config
from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import StreamingResponse
from pydantic import BaseModel, Field

from . import auth, aws, catalog, db

log = logging.getLogger("mcp_test")
router = APIRouter(prefix="/api")
MAX_TURNS = 20
MAX_CHARS = 30000
_TOOLNAME = re.compile(r"[^A-Za-z0-9_-]+")


def actor_id(email: str) -> str:
    """메모리 actorId 형식 [a-zA-Z0-9][a-zA-Z0-9-_/]* 에 맞춘 안정적인 사용자 식별자(이메일 원문은 쓰지 않는다)."""
    return "u-" + uuid.uuid5(uuid.NAMESPACE_URL, email.lower()).hex[:24]


def harness_arn() -> str:
    import os
    return os.environ.get("HARNESS_ARN") or catalog.config_value("harness_arn")


def tool_for(item: dict, bearer: str | None = None) -> dict:
    """MCP 항목 → InvokeHarness tools 항목.

    JWT(Cognito) 인증 Gateway 는 harness 의 IAM 서명으로 부를 수 없으므로, 포털이 이 사용자의 액세스 토큰을 발급해(bearer)
    `Authorization: Bearer` 헤더를 붙인 remote MCP 로 연결한다. 토큰은 호출마다 새로 만들고 저장·로그하지 않는다."""
    d = item["data"]
    name = _TOOLNAME.sub("_", item["name"])[:40] or "mcp"
    if d.get("kind") == "runtime":
        # 승인 프로세스: 연결된 JWT Gateway 를 MCP 로 붙여 테스트한다(인터셉터가 사용 승인을 검사).
        if d.get("approval_required"):
            url = d.get("approval_gateway_endpoint") or ""
            if not d.get("approval_gateway_id") or not url:
                raise HTTPException(422, "승인 프로세스용 JWT Gateway 를 먼저 연결하세요")
            if not bearer:
                raise HTTPException(422, "JWT Gateway 를 테스트하려면 접속 토큰이 필요합니다")
            return {"type": "remote_mcp", "name": name, "config": {"remoteMcp": {
                "url": url, "headers": {"Authorization": f"Bearer {bearer}"}}}}
        if d.get("auth") == "JWT":                      # 승인 불필요: runtime 을 직접 호출(인터셉터 없음)
            if not bearer:
                raise HTTPException(422, "JWT 인증 MCP 를 테스트하려면 접속 토큰이 필요합니다")
            return {"type": "remote_mcp", "name": name, "config": {"remoteMcp": {"url": d["endpoint"], "headers": {"Authorization": f"Bearer {bearer}"}}}}
        gid = catalog.config_value("gateway_iam_id")      # 승인 불필요 IAM runtime: 레거시 포털 IAM Gateway target 경유
        if not gid:
            raise HTTPException(503, "포털 IAM Gateway(gateway_iam_id)가 없습니다. 승인 프로세스로 JWT Gateway 에 묶거나, "
                                     "에이전트에는 JWT Gateway MCP 를 쓰세요(installer 는 gw-ai-portal-iam 을 만들지 않습니다)")
        arn = f"arn:aws:bedrock-agentcore:{aws.region()}:{aws.account_id()}:gateway/{gid}"
        return {"type": "agentcore_gateway", "name": name, "config": {"agentCoreGateway": {"gatewayArn": arn}}}
    if d.get("kind") == "gateway" and d.get("authorizer") == "CUSTOM_JWT":
        if not bearer:
            raise HTTPException(422, "JWT 인증 Gateway 를 테스트하려면 접속 토큰이 필요합니다")
        if not d.get("endpoint"):
            raise HTTPException(422, "endpoint 가 없습니다")
        return {"type": "remote_mcp", "name": name, "config": {"remoteMcp": {"url": d["endpoint"], "headers": {"Authorization": f"Bearer {bearer}"}}}}
    if d.get("kind") == "gateway":
        if d.get("authorizer") != "AWS_IAM":
            raise HTTPException(422, f"{d.get('authorizer')} 인증 Gateway 는 테스트할 수 없습니다 (AWS_IAM, CUSTOM_JWT 만 지원)")
        gid = d["gateway_id"]
        reg = d.get("region") or aws.region()
        arn = f"arn:aws:bedrock-agentcore:{reg}:{aws.account_id()}:gateway/{gid}"
        return {"type": "agentcore_gateway", "name": name, "config": {"agentCoreGateway": {"gatewayArn": arn}}}
    if not d.get("endpoint"):
        raise HTTPException(422, "endpoint 가 없습니다")
    cfg: dict[str, Any] = {"url": d["endpoint"]}
    if d.get("headers"):
        cfg["headers"] = {h["key"]: h["value"] for h in d["headers"]}
    return {"type": "remote_mcp", "name": name, "config": {"remoteMcp": cfg}}


def relay_harness_stream(stream) -> Iterator[dict]:
    """InvokeHarness 이벤트 스트림 → 정규화 이벤트(t / tool_start / tool_call / tool_result / stop / done / error)."""
    from . import mcp_apps_host

    tools: dict[int, dict] = {}
    tool_results: dict[int, str] = {}
    mcp_app_sent: set[int] = set()
    last_tool_name = ""
    last_tool_input = ""
    result_len = 0
    for ev in stream:
        if "contentBlockStart" in ev:
            st = ev["contentBlockStart"].get("start", {})
            idx = ev["contentBlockStart"].get("contentBlockIndex", 0)
            if "toolUse" in st:
                tools[idx] = {"name": st["toolUse"].get("name", ""), "input": ""}
                last_tool_name = tools[idx]["name"] or last_tool_name
                yield {"tool_start": tools[idx]["name"], "i": idx}
        elif "contentBlockDelta" in ev:
            idx = ev["contentBlockDelta"].get("contentBlockIndex", 0)
            dl = ev["contentBlockDelta"].get("delta", {})
            if dl.get("text"):
                yield {"t": dl["text"]}
            elif "toolUse" in dl and idx in tools:
                tools[idx]["input"] += dl["toolUse"].get("input", "")
            elif "toolResult" in dl:
                chunk = "".join(b.get("text", "") for b in dl["toolResult"] if isinstance(b, dict))
                tool_results[idx] = tool_results.get(idx, "") + chunk
                full = tool_results[idx]
                room = max(0, 8000 - result_len)          # 화면/브라우저 보호: 결과 텍스트는 8000자로 제한
                result_len += len(chunk)
                # agentic-work 와 같이 완전한 JSON 일 때만 mcpApp 을 붙인다.
                # 잘린 조각으로 빈 예보 iframe 이 먼저 마운트되지 않게 한다.
                mcp_app = mcp_apps_host.build_app_payload_if_ready(last_tool_name, full)
                if room or mcp_app:
                    payload = {
                        "tool_result": chunk[:room] if room else "",
                        "i": idx,
                        "tool": last_tool_name or None,
                    }
                    if mcp_app:
                        payload["mcpApp"] = mcp_app
                        mcp_app_sent.add(idx)
                    yield payload
        elif "contentBlockStop" in ev:
            idx = ev["contentBlockStop"].get("contentBlockIndex", 0)
            # 입력이 비어 있어도 tool_call 을 낸다(인자 없는 도구). playground 는 tool_start 카드를 이걸로 upsert 한다.
            if idx in tools:
                t = tools.pop(idx)
                last_tool_name = t["name"] or last_tool_name
                last_tool_input = t["input"]
                yield {"tool_call": t["name"], "input": t["input"][:2000], "i": idx}
            elif idx in tool_results and idx not in mcp_app_sent:
                # 스트림이 잘려 완전 JSON 을 못 받은 weather 결과는 로컬로 다시 채워 iframe 에 넘긴다.
                full = tool_results[idx]
                text = full
                mcp_app = mcp_apps_host.build_app_payload_if_ready(last_tool_name, text)
                if not mcp_app:
                    refilled = mcp_apps_host.refill_weather_tool_result(last_tool_name, last_tool_input)
                    if refilled:
                        text = refilled
                        mcp_app = mcp_apps_host.build_app_payload_if_ready(last_tool_name, text)
                if mcp_app:
                    mcp_app_sent.add(idx)
                    yield {
                        "tool_result": "",
                        "i": idx,
                        "tool": last_tool_name or None,
                        "mcpApp": mcp_app,
                    }
        elif "messageStop" in ev:
            for idx, full in list(tool_results.items()):
                if idx in mcp_app_sent:
                    continue
                mcp_app = mcp_apps_host.build_app_payload_if_ready(last_tool_name, full)
                if not mcp_app:
                    refilled = mcp_apps_host.refill_weather_tool_result(last_tool_name, last_tool_input)
                    if refilled:
                        mcp_app = mcp_apps_host.build_app_payload_if_ready(last_tool_name, refilled)
                if mcp_app:
                    mcp_app_sent.add(idx)
                    yield {
                        "tool_result": "",
                        "i": idx,
                        "tool": last_tool_name or None,
                        "mcpApp": mcp_app,
                    }
            yield {"stop": ev["messageStop"].get("stopReason")}
        elif "metadata" in ev:
            u = ev["metadata"].get("usage", {})
            yield {"done": True, "usage": {"input_tokens": u.get("inputTokens"), "output_tokens": u.get("outputTokens")}}
        else:
            for k in ("internalServerException", "validationException", "runtimeClientError"):
                if k in ev:
                    yield {"error": ev[k].get("message", k)}
                    return


_WEB = re.compile(r"^(?P<repo>https://[^/]+/[^/]+/[^/]+?)(?:\.git)?/(?:tree|blob)/(?P<ref>[^/]+)/(?P<path>.+?)/?$")


def skill_source(item: dict) -> dict:
    """Skill 항목 → InvokeHarness `skills` 항목.

    Git 은 harness 가 `git clone` 하므로 GitHub 웹 주소(.../tree/<ref>/<path>)를 그대로 줄 수 없다.
    repo URL 과 하위 경로로 분리해서 넘긴다. 사용자가 subdirectory 를 따로 적었으면 그것이 우선한다.
    """
    d = item["data"]
    if d.get("source_type") == "s3":
        uri = d.get("s3_uri", "")
        if not uri.startswith("s3://"):
            raise HTTPException(422, "S3 skill 의 URI 가 올바르지 않습니다")
        # 소유자의 skills/{uid}/ 하위 또는 항목의 s3_prefix 아래만 허용 — 다른 사용자의 비공개 skill 을 harness 로 읽지 못하게 한다
        owner = item.get("owner") or ""
        if not catalog.s3_uri_belongs_to_owner(uri, owner, d.get("s3_prefix") or ""):
            raise HTTPException(403, "S3 skill URI 가 소유자의 폴더 아래에 있지 않습니다")
        return {"s3": {"uri": uri if uri.endswith("/") else uri + "/"}}
    url = (d.get("git_url") or "").strip()
    path = (d.get("subdirectory") or "").strip().strip("/")
    m = _WEB.match(url)
    if m:                                    # 웹 주소 → repo + 하위 경로
        url, path = m["repo"], path or m["path"]
    elif url.endswith("/") or url.endswith(".git"):
        url = url[:-4] if url.endswith(".git") else url.rstrip("/")
    if not url.startswith("https://"):
        raise HTTPException(422, "Git skill 은 https:// 주소만 테스트할 수 있습니다")
    git: dict[str, Any] = {"url": url}
    if path:
        git["path"] = path
    if d.get("credential_provider_arn"):
        git["auth"] = {"credentialArn": d["credential_provider_arn"],
                       **({"username": d["git_username"]} if d.get("git_username") else {})}
    return {"git": git}


# ── S3 skill 을 세션 전용 경로로 복사해 harness 에 준다 ──────────────────────────────
# harness 실행 역할은 모든 사용자가 공유한다. 사용자의 skills/{uid}/ 를 역할이 직접 읽게 하면 harness 안의 쉘(악성 skill·프롬프트 인젝션)이
# 다른 사용자의 비공개 skill 까지 읽을 수 있다. 그래서 호출 때마다 skill 을 skill-runs/{runtimeSessionId}/ 로 복사하고,
# 역할은 자기 세션 경로(aws:AgentCoreRuntimeSourceSid)와 공용 doc-sharing 만 읽게 한다.
SKILL_RUN_PREFIX = "skill-runs/"
_PUBLIC_SKILL_PREFIX = "skills/doc-sharing/"
_staged: dict[tuple[str, str], str] = {}        # (session, src uri) → 복사 시점의 내용 서명. 같은 대화의 반복 호출은 건너뛴다


def _split_s3_uri(uri: str) -> tuple[str, str]:
    bucket, _, key = uri[len("s3://"):].partition("/")
    return bucket, key


def stage_skills_for_session(skills: list[dict] | None, session: str) -> list[dict] | None:
    """InvokeHarness `skills` 의 S3 항목을 skill-runs/{session}/{n}/ 로 복사한 URI 로 바꾼다. git·공용 doc-sharing 은 그대로 둔다.

    호출 전에 skill_source() 가 소유자 검증을 마친 항목만 넘겨야 한다."""
    if not skills:
        return skills
    out: list[dict] = []
    s3 = None
    for n, sk in enumerate(skills):
        uri = (sk.get("s3") or {}).get("uri", "")
        if not uri.startswith("s3://"):
            out.append(sk)
            continue
        bucket, key = _split_s3_uri(uri)
        key = key if key.endswith("/") else key + "/"
        if key.startswith(_PUBLIC_SKILL_PREFIX) or not key.startswith("skills/"):
            if not key.startswith(_PUBLIC_SKILL_PREFIX):
                raise HTTPException(403, "허용되지 않는 S3 skill 경로입니다")
            out.append(sk)
            continue
        s3 = s3 or aws.client("s3")
        dest = f"{SKILL_RUN_PREFIX}{session}/{n}/"
        objs: list[tuple[str, str]] = []
        for page in s3.get_paginator("list_objects_v2").paginate(Bucket=bucket, Prefix=key):
            objs += [(o["Key"], f'{o["Key"]}|{o.get("ETag", "")}') for o in page.get("Contents", []) if not o["Key"].endswith("/")]
        if not objs:
            raise HTTPException(422, "S3 skill 폴더가 비어 있습니다")
        sig = hashlib.sha256("\n".join(sorted(sg for _, sg in objs)).encode()).hexdigest()
        if _staged.get((session, uri)) != sig:
            from concurrent.futures import ThreadPoolExecutor
            with ThreadPoolExecutor(max_workers=8) as ex:
                list(ex.map(lambda o: s3.copy_object(
                    Bucket=bucket, Key=dest + o[0][len(key):], CopySource={"Bucket": bucket, "Key": o[0]}), objs))
            _staged[(session, uri)] = sig
        out.append({"s3": {"uri": f"s3://{bucket}/{dest}"}})
    return out


class Msg(BaseModel):
    role: str = Field(pattern="^(user|assistant)$")
    content: str = Field(max_length=8000)        # 에러·중단으로 비어 버린 assistant 턴은 허용하고 아래에서 걸러낸다


def clean_history(msgs: list[Msg]) -> list[dict]:
    """빈 assistant 턴을 버린다. 그 외 빈 메시지(사용자)는 거절한다."""
    out = [m.model_dump() for m in msgs if not (m.role == "assistant" and not m.content.strip())]
    if not out or any(not m["content"].strip() for m in out):
        raise HTTPException(422, "빈 메시지는 보낼 수 없습니다")
    return out


class McpChatIn(BaseModel):
    prompt_id: int | None = None          # 선택: harness 의 system prompt 로 쓸 prompt. 없으면 기본(harness_prompt)
    messages: list[Msg] = Field(min_length=1, max_length=MAX_TURNS)
    session_id: str = Field(min_length=33, max_length=100, pattern=r"^[A-Za-z0-9_-]+$")


@router.get("/mcp/test-status")
def status(user: auth.User = Depends(auth.current_user)):
    return {"ready": bool(harness_arn()), "harness_arn": harness_arn()}


# harness 기본 이미지(Amazon Linux 2023)에는 node/npm 이 없다. harness-work(220e457)처럼 호출 전에 세션마다 한 번 설치한다.
# 단, 이 이미지는 apt-get 이 아니라 microdnf(`dnf` 로 연결됨, -q 옵션 미지원)라 dnf 를 먼저 쓰고 apt-get 은 폴백으로 둔다.
NODE_INSTALL_COMMAND = (
    "command -v node >/dev/null 2>&1 && command -v npm >/dev/null 2>&1 "
    "|| dnf install -y nodejs npm "
    "|| apt-get install -y -qq --no-install-recommends nodejs npm "
    "|| (apt-get update -qq && apt-get install -y -qq --no-install-recommends nodejs npm)"
)
_node_ready: set[str] = set()


def ensure_node_installed(rt, arn: str, session: str) -> None:
    """세션에 nodejs/npm 을 설치한다(세션당 1회, best effort — 실패해도 대화는 계속한다).

    InvokeAgentRuntimeCommand 는 harness 가 관리하는 runtime ARN 이 아니라 **harness ARN** 을 받는다.
    """
    if session in _node_ready:
        return
    try:
        r = rt.invoke_agent_runtime_command(agentRuntimeArn=arn, runtimeSessionId=session,
                                            body={"command": NODE_INSTALL_COMMAND, "timeout": 300})
        code, err = None, []
        for ev in r.get("stream") or []:
            ch = ev.get("chunk") or {}
            if ch.get("contentStop"):
                code = ch["contentStop"].get("exitCode")
            e = (ch.get("contentDelta") or {}).get("stderr")
            if e:
                err.append(e)
        if code == 0:
            _node_ready.add(session)
        else:
            log.warning("node/npm install exit=%s: %s", code, "".join(err)[-300:])
    except Exception as e:  # noqa: BLE001
        log.warning("node/npm install failed (continuing): %s", type(e).__name__)


def _stream_harness(arn: str, user: auth.User, session_id: str, history: list[dict], *, node: bool = False,
                    system: list[dict] | None = None, **extra: Any) -> StreamingResponse:
    """harness `ai_portal` 을 호출해 SSE 로 중계한다. extra 는 tools / skills 등 호출별 구성."""
    msgs = [{"role": m["role"], "content": [{"text": m["content"]}]} for m in history]
    # 세션 ID 에 사용자를 섞어 다른 사용자의 harness 세션을 재사용하지 못하게 한다
    session = f"{uuid.uuid5(uuid.NAMESPACE_URL, user.email)}-{session_id}"[:100]

    def sse() -> Iterator[bytes]:
        def enc(e: dict) -> bytes:
            return f"data: {json.dumps(e, ensure_ascii=False)}\n\n".encode()
        try:
            rt = aws.boto3.client("bedrock-agentcore", region_name=aws.region(),
                                  config=Config(read_timeout=300, connect_timeout=10, retries={"max_attempts": 0}))
            if node and session not in _node_ready:
                yield enc({"status": "실행 환경에 Node.js 를 준비하는 중…"})     # 첫 호출에 설치로 20초 안팎 걸린다
                ensure_node_installed(rt, arn, session)
            if extra.get("skills"):
                extra["skills"] = stage_skills_for_session(extra["skills"], session)
            r = rt.invoke_harness(harnessArn=arn, runtimeSessionId=session, runtimeUserId=actor_id(user.email),
                                  actorId=actor_id(user.email), messages=msgs,
                                  **({"systemPrompt": system} if system else {}), **extra)
            yield from (enc(ev) for ev in relay_harness_stream(r["stream"]))
        except Exception as e:  # noqa: BLE001 — botocore 오류를 사용자 메시지로
            msg = getattr(e, "response", {}).get("Error", {}).get("Message") if hasattr(e, "response") else None
            yield enc({"error": (msg or str(e) or type(e).__name__)[:400]})

    return StreamingResponse(sse(), media_type="text/event-stream",
                             headers={"Cache-Control": "no-store", "X-Accel-Buffering": "no"})


def _prepare(item_id: int, kind: str, body: McpChatIn, user: auth.User) -> tuple[dict, str, list[dict]]:
    history = clean_history(body.messages)
    if history[-1]["role"] != "user":
        raise HTTPException(422, "마지막 메시지는 user 여야 합니다")
    if sum(len(m["content"]) for m in history) > MAX_CHARS:
        raise HTTPException(422, "대화가 너무 깁니다. 새 대화를 시작하세요")
    it = catalog.visible_item(item_id, user, kind)
    from . import usage
    usage.require_test(it, user)                                       # Gateway(IAM·JWT)는 승인 없이, 그 외 MCP 는 사용 승인 뒤에만 harness 로 호출해 볼 수 있다
    arn = harness_arn()
    if not arn:
        raise HTTPException(503, "테스트용 harness 가 없습니다. `python installer.py --harness-only` 를 실행하세요")
    return it, arn, history


@router.post("/mcp/{item_id}/chat")
def chat(item_id: int, body: McpChatIn, request: Request, user: auth.User = Depends(auth.current_user)):
    it, arn, history = _prepare(item_id, "mcp", body, user)
    bearer = None
    d = it["data"] or {}
    if d.get("kind") == "runtime" and d.get("approval_required"):
        # 승인 프로세스: 연결된 JWT Gateway 로 테스트(그룹·토큰 발급은 CUSTOM_JWT Gateway 와 같다)
        gid = d.get("approval_gateway_id") or ""
        if not gid or not d.get("approval_gateway_endpoint"):
            raise HTTPException(422, "승인 프로세스용 JWT Gateway 를 먼저 연결하세요")
        from . import mcp_token
        mcp_token.grant(user.email, gid)
        bearer = mcp_token.issue(mcp_token.refresh_from_request(request))["access_token"]
    elif d.get("kind") == "runtime" and d.get("auth") != "JWT":
        try:
            aws.ensure_runtime_gateway_target(catalog.config_value("gateway_iam_id"), it["name"], d.get("endpoint", ""))
        except Exception as e:  # noqa: BLE001
            raise HTTPException(502, f"Gateway target 준비 실패: {str(e)[:300]}")
    elif d.get("kind") == "runtime":
        from . import mcp_token
        bearer = mcp_token.issue(mcp_token.refresh_from_request(request))["access_token"]
    if d.get("kind") == "gateway" and d.get("authorizer") == "CUSTOM_JWT":
        from . import mcp_token
        gid = it["data"].get("gateway_id", "")
        mcp_token.grant(user.email, gid)                              # 사용 승인된 사람(또는 소유자)만 여기까지 온다 → 그룹을 맞춘다
        bearer = mcp_token.issue(mcp_token.refresh_from_request(request))["access_token"]
    return _stream_harness(arn, user, body.session_id, history, system=catalog.harness_system_prompt(user, body.prompt_id),
                           tools=[tool_for(it, bearer)])


@router.post("/skills/{item_id}/chat")
def chat_skill(item_id: int, body: McpChatIn, user: auth.User = Depends(auth.current_user)):
    """선택한 skill 을 harness `ai_portal` 의 skills 로 붙여 대화한다 (MCP 테스트와 같은 방식)."""
    it, arn, history = _prepare(item_id, "skill", body, user)
    return _stream_harness(arn, user, body.session_id, history, node=True,
                           system=catalog.harness_system_prompt(user, body.prompt_id), skills=[skill_source(it)])

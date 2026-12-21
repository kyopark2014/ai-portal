"""Agent 테스트: 선택한 agent 에 프롬프트를 보내고 응답/도구 호출을 SSE 로 중계한다.

  - harness                → InvokeHarness  (messages 대화).
      create 때 bake 된 IAM/직접 MCP 도구 + 호출마다 넘기는 JWT Gateway(`remote_mcp`+Bearer).
  - runtime (HTTP/…)       → InvokeAgentRuntime. agentic-work 와 같은 payload 로 호출한다.
  - runtime (MCP 프로토콜) → 대화형 agent 가 아니라 MCP 서버라서 지원하지 않는다 (MCP 탭에서 테스트).
  - harness 가 만든 내부 runtime(harness_*) 은 직접 호출할 수 없다 (동기화에서 제외).

runtime 의 payload 규약은 agent 마다 다르다. 알려진 형식(`prompt` + agentic-work 필드)을 보내고,
응답은 SSE 의 data/result/toolResult 이벤트를 해석한다. 규약이 다른 agent 는 응답이 비어 있을 수 있다.
"""
from __future__ import annotations

import json
import re
import uuid
from typing import Any, Iterator

from botocore import UNSIGNED
from botocore.config import Config
from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import StreamingResponse
from pydantic import BaseModel, Field

from . import agent_create, auth, aws, catalog, db, mcp_test, mcp_token, usage

router = APIRouter(prefix="/api")
MAX_TURNS = 20
MAX_CHARS = 30000
_ARN = re.compile(r"^arn:aws:bedrock-agentcore:[a-z0-9-]+:\d{12}:(runtime|harness)/[A-Za-z0-9_-]+$")
_cfg = Config(read_timeout=300, connect_timeout=10, retries={"max_attempts": 0})


class Msg(BaseModel):
    role: str = Field(pattern="^(user|assistant)$")
    content: str = Field(max_length=8000)        # 에러·중단으로 비어 버린 assistant 턴은 허용하고 아래에서 걸러낸다


def clean_history(msgs: list[Msg]) -> list[dict]:
    """빈 assistant 턴을 버린다. 그 외 빈 메시지(사용자)는 거절한다."""
    out = [m.model_dump() for m in msgs if not (m.role == "assistant" and not m.content.strip())]
    if not out or any(not m["content"].strip() for m in out):
        raise HTTPException(422, "빈 메시지는 보낼 수 없습니다")
    return out


class AgentChatIn(BaseModel):
    prompt_id: int | None = None          # 선택: harness agent 의 system prompt. 없으면 기본(harness_prompt)
    messages: list[Msg] = Field(min_length=1, max_length=MAX_TURNS)
    session_id: str = Field(min_length=33, max_length=100, pattern=r"^[A-Za-z0-9_-]+$")


def _region_of(arn: str) -> str:
    return arn.split(":")[3]


def _is_canonical_agent(it: dict) -> bool:
    """ARN 이 이 포털에서 만들어졌거나(create_harness 로 ext_id='harness:…'), AWS 에서 동기화된(source='aws') 항목인가.
    둘 다 아니면 사용자가 임의로 등록한 ARN 이라 그대로 믿을 수 없다(다른 소유자의 하네스·관리자 전용 runtime·다른 계정 runtime)."""
    if (it.get("source") or "") == "aws":
        return True
    ext = it.get("ext_id") or ""
    return (it.get("source") or "") == "portal" and ext.startswith("harness:")


def _canonical_agent_for(arn: str) -> dict | None:
    """같은 ARN 을 가리키는 canonical agent 항목(동기화된 것 또는 포털이 만든 harness)을 찾는다.
    없으면 None. 여러 개면 가장 먼저 찾은 것을 쓴다(동일 ARN 은 ext_id 유니크·sync 로 유일해야 한다)."""
    for other in db.list_items("agent"):
        if ((other.get("data") or {}).get("arn") or "") == arn and _is_canonical_agent(other):
            return other
    return None


def _assert_arn_usable(it: dict, arn: str, user: auth.User | None) -> None:
    """user 가 이 ARN 을 테스트해도 되는지 확인한다(ARN 을 호출 대상 자원으로 믿기 전에).

    - canonical 항목(source='aws' 또는 포털이 create_harness 로 만든 것) 이면 허용한다. 사용·가시성 검사는 호출자
      쪽(visible_item·require_test·playground usable_agent)에서 이미 했다.
    - 그 외(사용자가 등록한 custom/clone) 이면 같은 ARN 을 가리키는 canonical 형제 항목이 있어야 하고, 호출자는
      그 형제를 쓸 수 있어야 한다(소유자이거나 Registry APPROVED + 사용 승인).
    """
    if _is_canonical_agent(it):
        return
    sib = _canonical_agent_for(arn)
    if sib is None:
        raise HTTPException(403, "이 ARN 은 포털이 관리하는 agent 가 아닙니다. 등록된 agent 항목으로만 테스트할 수 있습니다")
    if user is None:
        return                                         # 호출자 없는 경로에서는 canonical 형제가 있는 것만으로 통과
    is_admin = user.role == "admin"
    if not db.is_visible(sib, user.email, is_admin):
        raise HTTPException(403, "이 ARN 을 테스트하려면 원본 agent 항목을 먼저 Registry 에 등록해야 합니다")
    owner_or_admin = is_admin or (sib.get("owner") == user.email)
    if not owner_or_admin and not usage.can_use(sib, user) and not usage.test_without_approval(sib):
        raise HTTPException(403, "이 ARN 을 테스트하려면 원본 agent 항목의 사용 승인을 받아야 합니다")


def target_of(item: dict, user: auth.User | None = None) -> tuple[str, str]:
    """agent 항목 → (종류, ARN). 테스트할 수 없으면 사유와 함께 422/403.

    user 가 주어지면 ARN 이 호출자에게 실제로 허용되는지도 함께 검사한다. 호출 경로는 모두 user 를 넘긴다;
    목록 필터(playground) 같은 호출자-무관 경로에서는 canonical 여부만 본다."""
    d = item["data"]
    arn = d.get("arn", "")
    if not arn or not _ARN.match(arn):
        raise HTTPException(422, "호출할 수 있는 ARN 이 없는 agent 입니다 (AgentCore harness/runtime 만 테스트할 수 있습니다)")
    parts = arn.split(":")
    if parts[4] != aws.account_id():                     # 다른 계정의 ARN 은 신뢰할 수 없다(mcpApp 등도 그대로 중계된다)
        raise HTTPException(422, "다른 AWS 계정의 ARN 은 호출할 수 없습니다")
    if parts[5].startswith("runtime/harness_"):
        raise HTTPException(422, "harness 가 관리하는 내부 runtime 은 직접 호출할 수 없습니다. harness 항목으로 테스트하세요")
    if d.get("agent_type") == "runtime" and (d.get("protocol") or "").upper() == "MCP":
        raise HTTPException(422, "MCP 프로토콜 runtime 은 대화형 agent 가 아니라 MCP 서버입니다. MCP 탭에서 테스트하세요")
    _assert_arn_usable(item, arn, user)
    return ("harness" if ":harness/" in arn else "runtime"), arn


def _runtime_payload(prompt: str, history: list[dict], user: auth.User, session: str) -> bytes:
    """agentic-work 의 payload 규약. 모르는 필드는 무시되고, 대화 이력은 prompt 에 이어 붙인다."""
    if len(history) > 1:
        convo = "\n".join(f"{'사용자' if m['role'] == 'user' else '어시스턴트'}: {m['content']}" for m in history[:-1])
        prompt = f"[이전 대화]\n{convo}\n\n[현재 요청]\n{prompt}"
    return json.dumps({
        # model_name 은 보내지 않는다: agent 마다 형식이 달라(표시 이름 vs 모델 ID) 강제하면 깨진다.
        # 생략하면 각 agent 가 자기 기본 모델을 쓴다.
        "prompt": prompt, "mcp_servers": [], "skill_list": [],
        "user_id": mcp_test.actor_id(user.email), "runtime_session_id": session,
        "guardrail_enabled": False, "memory_enabled": False, "files": [], "task_id": "",
    }).encode()


def _runtime_events(arn: str, payload: bytes, session: str, user: auth.User) -> Iterator[dict]:
    rt = aws.boto3.client("bedrock-agentcore", region_name=_region_of(arn), config=_cfg)
    r = rt.invoke_agent_runtime(agentRuntimeArn=arn, runtimeSessionId=session, payload=payload, qualifier="DEFAULT",
                                runtimeUserId=mcp_test.actor_id(user.email))
    ct = r.get("contentType", "")
    if "text/event-stream" not in ct:           # SSE 가 아니면 본문 전체를 한 번에 낸다
        body = r["response"].read().decode("utf-8", "replace")
        try:
            j = json.loads(body)
            body = j.get("result", {}).get("messages", [{}])[-1].get("content") if isinstance(j, dict) and "result" in j else body
        except ValueError:
            pass
        yield {"t": str(body)[:20000]}
        return
    streamed = False
    for line in r["response"].iter_lines():
        l = line.decode("utf-8", "replace")
        if not l.startswith("data:"):
            continue
        try:
            e = json.loads(l[5:])
        except ValueError:
            continue
        if not isinstance(e, dict):
            continue
        if isinstance(e.get("data"), str):
            streamed = True
            yield {"t": e["data"]}
        elif "toolResult" in e:
            from . import mcp_apps_host

            tool_name = e.get("tool", "tool")
            result_text = str(e["toolResult"])
            yield {"tool_call": tool_name, "input": ""}
            payload = {"tool_result": result_text[:4000], "tool": tool_name}
            # agentic-work 등은 truncate 된 toolResult 와 별도로 완전한 mcpApp 을 보낸다.
            # 있으면 그대로 전달하고, 없을 때만 완전 JSON 으로 fallback(또는 weather 재조회)한다.
            mcp_app = e.get("mcpApp")
            if not (isinstance(mcp_app, dict) and mcp_app.get("html")):
                mcp_app = mcp_apps_host.build_app_payload_if_ready(tool_name, result_text)
                if not mcp_app:
                    refilled = mcp_apps_host.refill_weather_tool_result(tool_name)
                    if refilled:
                        mcp_app = mcp_apps_host.build_app_payload_if_ready(tool_name, refilled)
            if mcp_app:
                payload["mcpApp"] = mcp_app
            yield payload
        elif "result" in e and not streamed:      # 스트리밍 조각 없이 최종 결과만 온 경우
            msgs = (e["result"] or {}).get("messages") or []
            if msgs:
                yield {"t": str(msgs[-1].get("content", ""))}
        elif "error" in e:
            yield {"error": str(e["error"])[:400]}
            return


def _harness_events(arn: str, history: list[dict], user: auth.User, session: str,
                    system: list[dict] | None = None, bearer: str | None = None,
                    tools: list[dict] | None = None, skills: list[dict] | None = None) -> Iterator[dict]:
    """bearer 가 있으면 JWT 인증 harness: SigV4 서명을 끄고 Authorization: Bearer 헤더로 호출한다.
    tools/skills 가 있으면 이 호출에만 목록을 덮어쓴다(JWT Gateway remote_mcp · doc-sharing 주입)."""
    region = _region_of(arn)
    if bearer:
        rt = aws.boto3.client("bedrock-agentcore", region_name=region, config=Config(
            signature_version=UNSIGNED, read_timeout=300, connect_timeout=10, retries={"max_attempts": 0}))
        rt.meta.events.register("before-call.bedrock-agentcore.InvokeHarness",
                                lambda params, **kw: params["headers"].__setitem__("Authorization", f"Bearer {bearer}"))
    else:
        rt = aws.boto3.client("bedrock-agentcore", region_name=region, config=_cfg)
    msgs = [{"role": m["role"], "content": [{"text": m["content"]}]} for m in history]
    extra: dict[str, Any] = {"systemPrompt": system} if system else {}
    if tools is not None:
        extra["tools"] = tools
    if skills is not None:
        extra["skills"] = mcp_test.stage_skills_for_session(skills, session)
    if not bearer:                                  # JWT 호출의 사용자는 토큰이 정한다 (IAM 호출에서만 runtimeUserId 를 지정)
        extra["runtimeUserId"] = mcp_test.actor_id(user.email)
    r = rt.invoke_harness(harnessArn=arn, runtimeSessionId=session, actorId=mcp_test.actor_id(user.email),
                          messages=msgs, **extra)
    yield from mcp_test.relay_harness_stream(r["stream"])


def history_of(body: AgentChatIn) -> list[dict]:
    """요청의 대화 이력을 검증해 정리한다(포털 테스트와 Playground 가 함께 쓴다)."""
    history = clean_history(body.messages)
    if history[-1]["role"] != "user":
        raise HTTPException(422, "마지막 메시지는 user 여야 합니다")
    if sum(len(m["content"]) for m in history) > MAX_CHARS:
        raise HTTPException(422, "대화가 너무 깁니다. 새 대화를 시작하세요")
    return history


@router.post("/agents/{item_id}/chat")
def chat(item_id: int, body: AgentChatIn, request: Request, user: auth.User = Depends(auth.current_user)):
    history = history_of(body)
    it = catalog.visible_item(item_id, user, "agent")
    usage.require_test(it, user)             # IAM 은 승인 없이, JWT(사용자의 Cognito 토큰으로 호출)는 사용 승인 뒤에만 (볼 수 없는 항목은 404)
    data = it.get("data") or {}
    mcp_ids = list(data.get("mcp_ids") or [])
    need_jwt = data.get("auth") == "JWT" or (mcp_ids and agent_create.mcp_needs_caller_jwt(mcp_ids, user))
    rt = mcp_token.refresh_from_request(request) if need_jwt else None
    return stream_agent(it, history, body.session_id, user, prompt_id=body.prompt_id, refresh_token=rt)


def agent_events(it: dict, history: list[dict], session_id: str, user: auth.User,
                 prompt_id: int | None = None, with_system: bool = True,
                 refresh_token: str | None = None) -> Iterator[dict]:
    """agent(harness/runtime)를 호출해 정규화된 이벤트(t / tool_call / tool_result / error …)를 낸다.

    호출 권한 검사는 호출한 쪽에서 끝낸 뒤 부른다. 준비 상태 검사처럼 시작 전에 알 수 있는 오류는 HTTPException 으로 **바로** 던진다
    (스트림이 시작되기 전이라 HTTP 상태로 알려진다). with_system=False(Playground) 여도 harness bake prompt 에
    actor_id·ARTIFACTS_DIR 을 붙여 systemPrompt 로 넘긴다(harness-work 와 동일)."""
    kind, arn = target_of(it, user)
    data = it["data"] or {}
    mcp_ids = list(data.get("mcp_ids") or [])
    skill_ids = list(data.get("skill_ids") or [])
    # JWT harness 입구 또는 JWT Gateway 도구 → 실행자 Cognito 토큰이 필요하다
    jwt_tools = bool(mcp_ids) and agent_create.mcp_needs_caller_jwt(mcp_ids, user)
    need_jwt = kind == "harness" and (data.get("auth") == "JWT" or jwt_tools)
    bearer = None
    tools = None
    skills = None
    if kind == "harness" and mcp_ids:
        for gid in agent_create.jwt_gateway_ids_for(mcp_ids, user):
            mcp_token.grant(user.email, gid)                     # 사용 승인된 사람만 여기까지 온다 → Cognito 그룹 맞춤
        if need_jwt:
            if not refresh_token:
                raise HTTPException(401, "MCP 토큰을 발급하려면 다시 로그인하세요")
            bearer = mcp_token.issue(refresh_token)["access_token"]
        tools = agent_create.invoke_tools(mcp_ids, user, bearer)
    elif need_jwt:
        if not refresh_token:
            raise HTTPException(401, "MCP 토큰을 발급하려면 다시 로그인하세요")
        bearer = mcp_token.issue(refresh_token)["access_token"]
    baked_system = None
    if kind == "harness":
        # 호출마다 사용자 skill + doc-sharing 을 붙여, 예전에 만든 harness 에도 산출물 공유가 되게 한다.
        try:
            skills = agent_create.merge_skills(
                agent_create._skills(skill_ids, user) if skill_ids else [])
        except HTTPException:
            skills = agent_create.merge_skills([])
        try:
            hinfo = aws.get_harness(arn.split("/")[-1])
            st = hinfo.get("status") or "READY"
            baked_system = hinfo.get("systemPrompt")
        except Exception:  # noqa: BLE001 — 상태를 못 읽으면 호출을 시도해 본다
            st = "READY"
        if st != data.get("status"):                # 방금 읽은 상태를 화면에도 반영한다(CREATING 으로 남지 않게)
            db.update_item(it["id"], data={**data, "status": st})
        if st != "READY":
            raise HTTPException(409, f"harness 가 아직 준비되지 않았습니다 (상태: {st}). 잠시 뒤 다시 시도하세요" if st in ("CREATING", "UPDATING")
                                else f"harness 를 호출할 수 없는 상태입니다 ({st})")
    # harness-work 와 같이 Invoke 때마다 systemPrompt 에 actor_id · ARTIFACTS_DIR 을 넣는다.
    # Playground(with_system=False)도 bake 된 harness prompt 를 읽어 같은 방식으로 붙인다.
    if kind == "harness":
        if with_system:
            system = catalog.harness_system_prompt(user, prompt_id)
        else:
            system = baked_system if isinstance(baked_system, list) else None
        system = agent_create.with_actor_context(system, mcp_test.actor_id(user.email))
    else:
        system = None
    # 사용자별로 세션을 분리해 다른 사용자의 agent 세션/메모리를 재사용하지 못하게 한다
    session = f"{uuid.uuid5(uuid.NAMESPACE_URL, user.email)}-{session_id}"[:100]
    if kind == "harness":
        return _harness_events(arn, history, user, session, system, bearer, tools, skills)
    return _runtime_events(arn, _runtime_payload(history[-1]["content"], history, user, session), session, user)


def stream_agent(it: dict, history: list[dict], session_id: str, user: auth.User,
                 prompt_id: int | None = None, with_system: bool = True,
                 refresh_token: str | None = None) -> StreamingResponse:
    """agent_events 를 SSE 로 중계한다(포털 테스트 화면용)."""
    src = agent_events(it, history, session_id, user, prompt_id, with_system, refresh_token=refresh_token)
    return StreamingResponse(sse_bytes(src), media_type="text/event-stream",
                             headers={"Cache-Control": "no-store", "X-Accel-Buffering": "no"})


def sse_bytes(src: Iterator[dict]) -> Iterator[bytes]:
    def enc(e: dict) -> bytes:
        return f"data: {json.dumps(e, ensure_ascii=False)}\n\n".encode()
    try:
        for ev in src:
            yield enc(ev)
        yield enc({"done": True})
    except Exception as e:  # noqa: BLE001 — botocore 오류를 사용자 메시지로
        msg = getattr(e, "response", {}).get("Error", {}).get("Message") if hasattr(e, "response") else None
        yield enc({"error": (msg or str(e) or type(e).__name__)[:400]})

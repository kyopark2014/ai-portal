"""AWS 연동: Bedrock Prompt Management, AgentCore(harness/runtime/registry), Bedrock Runtime."""
from __future__ import annotations

import json
import os
import re
from typing import Any, Optional

import boto3
from botocore.config import Config

_cfg = Config(retries={"max_attempts": 3, "mode": "standard"}, connect_timeout=5, read_timeout=30)


def account_id() -> str:
    return boto3.client("sts", region_name=region(), config=_cfg).get_caller_identity()["Account"]


def region() -> str:
    return os.environ.get("AWS_REGION") or os.environ.get("AWS_DEFAULT_REGION") or "us-west-2"


def client(service: str):
    return boto3.client(service, region_name=region(), config=_cfg)


_VAR = re.compile(r"\{\{\s*([A-Za-z_][A-Za-z0-9_]*)\s*\}\}")


def prompt_variables(text: str) -> list[str]:
    return list(dict.fromkeys(_VAR.findall(text or "")))


def render_prompt(text: str, values: dict[str, str]) -> str:
    return _VAR.sub(lambda m: str(values.get(m.group(1), m.group(0))), text)


# ── Prompt management ───────────────────────────────────────────────
def _variant_of(p: dict) -> dict:
    variants = p.get("variants") or []
    default = p.get("defaultVariant")
    for v in variants:
        if v.get("name") == default:
            return v
    return variants[0] if variants else {}


def prompt_from_get(p: dict) -> dict:
    v = _variant_of(p)
    tc = v.get("templateConfiguration", {})
    text = (tc.get("text") or {}).get("text", "")
    if not text and tc.get("chat"):
        sys_ = " ".join(b.get("text", "") for b in tc["chat"].get("system", []))
        msgs = " ".join(b.get("text", "") for m in tc["chat"].get("messages", []) for b in m.get("content", []))
        text = (sys_ + "\n" + msgs).strip()
    return {
        "prompt_id": p["id"], "arn": p["arn"].rsplit(":", 1)[0] if re.search(r":\d+$", p["arn"]) else p["arn"],
        "version": p.get("version", "DRAFT"),
        "text": text, "model_id": v.get("modelId", ""), "variant": v.get("name", "default"),
        "variables": prompt_variables(text),
    }


def get_prompt(prompt_id: str) -> dict:
    return client("bedrock-agent").get_prompt(promptIdentifier=prompt_id)


def create_prompt(name: str, description: str, text: str, model_id: str) -> dict:
    variant: dict[str, Any] = {
        "name": "default", "templateType": "TEXT",
        "templateConfiguration": {"text": {"text": text, "inputVariables": [{"name": v} for v in prompt_variables(text)]}},
    }
    if model_id:
        variant["modelId"] = model_id
    kw: dict[str, Any] = {"name": name, "defaultVariant": "default", "variants": [variant]}
    if description:
        kw["description"] = description
    return client("bedrock-agent").create_prompt(**kw)


def update_prompt(prompt_id: str, name: str, description: str, text: str, model_id: str) -> dict:
    variant: dict[str, Any] = {
        "name": "default", "templateType": "TEXT",
        "templateConfiguration": {"text": {"text": text, "inputVariables": [{"name": v} for v in prompt_variables(text)]}},
    }
    if model_id:
        variant["modelId"] = model_id
    kw: dict[str, Any] = {"promptIdentifier": prompt_id, "name": name, "defaultVariant": "default", "variants": [variant]}
    if description:
        kw["description"] = description
    return client("bedrock-agent").update_prompt(**kw)


def create_prompt_version(prompt_id: str, description: str = "") -> dict:
    """현재 DRAFT 를 불변 버전("1","2",…)으로 게시한다."""
    kw = {"promptIdentifier": prompt_id}
    if description:
        kw["description"] = description[:200]
    return client("bedrock-agent").create_prompt_version(**kw)


def _opt(v: Any) -> dict:
    """UpdateRegistryRecord 의 optional 필드 래퍼."""
    return {"optionalValue": v}


def _wrap_update_descriptors(descriptors: dict) -> dict:
    """Create 형태 descriptors → UpdateRegistryRecord optionalValue 래핑."""
    out: dict[str, Any] = {}
    for key, val in descriptors.items():
        if key in ("custom", "mcpServer", "a2aAgentCard"):
            out[key] = _opt({"data": _opt(val["data"])})
        elif key == "agentSkillsDefinition":
            inner: dict[str, Any] = {"data": _opt(val["data"])}
            md = (val.get("additionalData") or {}).get("skillMd") or {}
            if md.get("data") is not None:
                inner["additionalData"] = _opt({"skillMd": _opt({"data": _opt(md["data"])})})
            out[key] = _opt(inner)
    return _opt(out)


def update_record(registry_id: str, record_id: str, item: dict) -> dict:
    p = record_params(item)
    desc = {"custom": p["descriptors"]["custom"]} if item["kind"] == "prompt" else p["descriptors"]
    return registry_client().update_registry_record(
        registryId=registry_id, recordId=record_id, name=slug(item["name"]),
        displayName=_opt(item["name"]),
        description=_opt((item["description"] or item["name"])[:4096]),
        recordType=p["recordType"], descriptors=_wrap_update_descriptors(desc))


def delete_prompt(prompt_id: str) -> None:
    client("bedrock-agent").delete_prompt(promptIdentifier=prompt_id)


def list_all_prompts() -> list[dict]:
    c = client("bedrock-agent")
    out, token = [], None
    while True:
        r = c.list_prompts(maxResults=100, **({"nextToken": token} if token else {}))
        out += r.get("promptSummaries", [])
        token = r.get("nextToken")
        if not token:
            return out


# ── AgentCore: harness / runtime ───────────────────────────────────
def _paginate(fn, key: str, **kw) -> list[dict]:
    out, token = [], None
    while True:
        r = fn(**kw, **({"nextToken": token} if token else {}))
        out += r.get(key, [])
        token = r.get("nextToken")
        if not token:
            return out


def list_harnesses() -> list[dict]:
    return _paginate(client("bedrock-agentcore-control").list_harnesses, "harnesses")


def get_harness(harness_id: str) -> dict:
    return client("bedrock-agentcore-control").get_harness(harnessId=harness_id)["harness"]


def get_runtime_status(runtime_id: str) -> str:
    return client("bedrock-agentcore-control").get_agent_runtime(agentRuntimeId=runtime_id).get("status", "")


def delete_harness(harness_id: str) -> None:
    client("bedrock-agentcore-control").delete_harness(harnessId=harness_id)


def runtime_info(runtime_id: str) -> dict:
    """runtime 의 serverProtocol(HTTP/MCP/A2A) 과 인증 방식(JWT/IAM). 조회 실패 시 빈 값."""
    try:
        g = client("bedrock-agentcore-control").get_agent_runtime(agentRuntimeId=runtime_id)
        return {"protocol": (g.get("protocolConfiguration") or {}).get("serverProtocol", ""),
                "auth": "JWT" if g.get("authorizerConfiguration") else "IAM"}
    except Exception:  # noqa: BLE001
        return {"protocol": "", "auth": ""}


def project_name() -> str:
    return os.environ.get("PROJECT_NAME") or "ai-portal"


def gateway_role_arn() -> str:
    """설치기가 만든 Gateway 서비스 역할 ARN (`role-gateway-for-<project>-<region>`)."""
    return f"arn:aws:iam::{account_id()}:role/role-gateway-for-{project_name()}-{region()}"


def _portal_config() -> dict:
    from pathlib import Path
    try:
        return json.loads((Path(__file__).resolve().parent / "config.json").read_text())
    except (OSError, ValueError):
        return {}


def ensure_gateway_can_invoke_runtime() -> None:
    """Gateway 역할이 AgentCore Runtime 을 호출할 수 있게 한다(이미 있으면 덮어쓴다). 권한 없으면 조용히 넘어간다."""
    role_name = gateway_role_arn().rsplit("/", 1)[-1]
    try:
        client("iam").put_role_policy(
            RoleName=role_name, PolicyName="portal-invoke-runtime",
            PolicyDocument=json.dumps({
                "Version": "2012-10-17",
                "Statement": [{
                    "Sid": "InvokeAgentRuntime", "Effect": "Allow",
                    "Action": ["bedrock-agentcore:InvokeAgentRuntime", "bedrock-agentcore:InvokeAgentRuntimeForUser"],
                    "Resource": [f"arn:aws:bedrock-agentcore:{region()}:{account_id()}:runtime/*"],
                }],
            }))
    except Exception:  # noqa: BLE001
        pass


def create_jwt_gateway(name: str, description: str = "") -> dict:
    """CUSTOM_JWT AgentCore Gateway 를 만든다(포털 Cognito + interceptor 재사용). READY 가 될 때까지 기다린다.

    반환: {gateway_id, gateway_arn, gateway_url, name, status, region, authorizer}
    """
    import time
    cfg = _portal_config()
    interceptor = (cfg.get("gateway_interceptor_lambda_arn") or cfg.get("interceptor_lambda_arn") or "").strip()
    discovery = (cfg.get("cognito_discovery_url") or "").strip()
    client_id = (cfg.get("cognito_client_id") or "").strip()
    if not interceptor:
        raise RuntimeError("config.json 에 gateway_interceptor_lambda_arn 이 없습니다. installer.py 를 먼저 실행하세요")
    if not discovery or not client_id:
        raise RuntimeError("config.json 에 Cognito(discovery_url/client_id) 가 없습니다. installer.py 를 먼저 실행하세요")
    role = gateway_role_arn()
    c = client("bedrock-agentcore-control")
    created = c.create_gateway(
        name=name,
        description=(description or f"{name} MCP gateway (Cognito JWT auth, monitored by interceptor)")[:200],
        roleArn=role, protocolType="MCP",
        authorizerType="CUSTOM_JWT",
        authorizerConfiguration={"customJWTAuthorizer": {
            "discoveryUrl": discovery, "allowedClients": [client_id]}},
        interceptorConfigurations=[{
            "interceptor": {"lambda": {"arn": interceptor}},
            "interceptionPoints": ["REQUEST", "RESPONSE"],
            "inputConfiguration": {"passRequestHeaders": True},
        }],
        tags={"Project": project_name(), "CreatedBy": "ai-portal"})
    gid = created["gatewayId"]
    deadline = time.time() + 180
    while True:
        cur = c.get_gateway(gatewayIdentifier=gid)
        st = cur.get("status", "")
        if st == "READY":
            return {"gateway_id": gid, "gateway_arn": cur.get("gatewayArn", ""),
                    "gateway_url": cur.get("gatewayUrl", ""), "name": name, "status": st,
                    "region": region(), "authorizer": "CUSTOM_JWT"}
        if st.endswith("FAILED") or time.time() > deadline:
            raise RuntimeError(f"Gateway {name}: {st or 'timeout'} {cur.get('statusReasons') or cur.get('statusReason', '')}")
        time.sleep(3)


def _is_not_found(e: Exception) -> bool:
    code = ""
    if hasattr(e, "response") and isinstance(getattr(e, "response", None), dict):
        code = (e.response.get("Error") or {}).get("Code", "")  # type: ignore[attr-defined]
    return "NotFound" in str(code) or "not found" in str(e).lower()


def remove_runtime_gateway_target(gateway_id: str, name: str, target_id: str | None = None, timeout: int = 120) -> None:
    """Gateway 에서 runtime MCP target 을 제거한다. 없거나 이미 지워졌으면 무시한다."""
    import time
    if not gateway_id:
        return
    c = client("bedrock-agentcore-control")
    tid = target_id
    tname = re.sub(r"[^A-Za-z0-9]+", "-", name).strip("-")[:100] or "mcp"
    if not tid:
        for t in c.list_gateway_targets(gatewayIdentifier=gateway_id).get("items", []):
            if t.get("name") == tname:
                tid = t["targetId"]
                break
    if not tid:
        return
    try:
        c.delete_gateway_target(gatewayIdentifier=gateway_id, targetId=tid)
    except Exception as e:  # noqa: BLE001
        if _is_not_found(e):
            return
        raise
    deadline = time.time() + timeout
    while time.time() < deadline:
        try:
            st = c.get_gateway_target(gatewayIdentifier=gateway_id, targetId=tid).get("status", "")
            if st.endswith("FAILED"):
                raise RuntimeError(f"Gateway target {tname} 삭제 실패: {st}")
        except Exception as e:  # noqa: BLE001
            if _is_not_found(e):
                return
            if isinstance(e, RuntimeError):
                raise
        time.sleep(2)
    # 타임아웃이어도 삭제는 요청됐으므로 호출부는 바인딩을 지운다


def ensure_runtime_gateway_target(gateway_id: str, name: str, endpoint: str, timeout: int = 120) -> str:
    """runtime MCP 를 Gateway 의 target 으로 붙인다(이미 있으면 그대로). READY 가 될 때까지 기다리고 targetId 를 돌려준다.

    target 이름은 gateway 안에서 유일해야 하고 영문·숫자·하이픈만 쓸 수 있어 record 이름(slug)을 하이픈으로 바꿔 쓴다.
    runtime target 은 GATEWAY_IAM_ROLE + iamCredentialProvider(bedrock-agentcore) 가 필수다(hr-advisor installer 와 같다).
    """
    import time
    ensure_gateway_can_invoke_runtime()
    c = client("bedrock-agentcore-control")
    tname = re.sub(r"[^A-Za-z0-9]+", "-", name).strip("-")[:100] or "mcp"
    found = None
    for t in c.list_gateway_targets(gatewayIdentifier=gateway_id).get("items", []):
        if t.get("name") == tname:
            found = t
            break
    if found is None:
        found = c.create_gateway_target(
            gatewayIdentifier=gateway_id, name=tname, description=f"portal runtime MCP: {name}"[:200],
            targetConfiguration={"mcp": {"mcpServer": {"endpoint": endpoint}}},
            credentialProviderConfigurations=[{"credentialProviderType": "GATEWAY_IAM_ROLE", "credentialProvider": {
                "iamCredentialProvider": {"service": "bedrock-agentcore", "region": region()}}}])
    deadline = time.time() + timeout
    while True:
        st = c.get_gateway_target(gatewayIdentifier=gateway_id, targetId=found["targetId"]).get("status", "")
        if st == "READY":
            return found["targetId"]
        if st.endswith("FAILED") or time.time() > deadline:
            raise RuntimeError(f"Gateway target {tname}: {st or 'timeout'}")
        time.sleep(3)


def runtime_mcp_url(arn: str) -> str:
    """MCP 프로토콜 runtime 의 호출 URL (AgentCore Runtime MCP 규약)."""
    from urllib.parse import quote
    reg = arn.split(":")[3] if arn.count(":") > 3 else region()
    return f"https://bedrock-agentcore.{reg}.amazonaws.com/runtimes/{quote(arn, safe='')}/invocations?qualifier=DEFAULT"


def runtime_protocol(runtime_id: str) -> str:
    return runtime_info(runtime_id)["protocol"]


def list_runtimes() -> list[dict]:
    return _paginate(client("bedrock-agentcore-control").list_agent_runtimes, "agentRuntimes")


def gateway_regions() -> list[str]:
    """Gateway 를 조회할 리전들. GATEWAY_REGIONS(쉼표 구분)로 바꿀 수 있고, 기본은 현재 리전 + us-east-1."""
    raw = os.environ.get("GATEWAY_REGIONS", "").strip()
    regs = [r.strip() for r in raw.split(",") if r.strip()] if raw else [region(), "us-east-1"]
    return list(dict.fromkeys(regs))


def list_gateways(reg: str | None = None) -> list[dict]:
    return _paginate(boto3.client("bedrock-agentcore-control", region_name=reg or region(), config=_cfg).list_gateways, "items")


def get_gateway(gateway_id: str, reg: str | None = None) -> dict:
    return boto3.client("bedrock-agentcore-control", region_name=reg or region(), config=_cfg).get_gateway(
        gatewayIdentifier=gateway_id)


def delete_gateway(gateway_id: str, reg: str | None = None, timeout: int = 300) -> None:
    """AgentCore Gateway 를 target 부터 지운다. 이미 없으면 무시한다.

    target 이 남아 있으면 gateway 삭제가 거부되므로 전부 지운 뒤 gateway 를 삭제하고,
    ResourceNotFound 가 될 때까지 기다린다.
    """
    import time
    if not gateway_id:
        return
    c = boto3.client("bedrock-agentcore-control", region_name=reg or region(), config=_cfg)
    try:
        for t in c.list_gateway_targets(gatewayIdentifier=gateway_id).get("items", []):
            tid = t.get("targetId")
            if not tid:
                continue
            try:
                c.delete_gateway_target(gatewayIdentifier=gateway_id, targetId=tid)
            except Exception as e:  # noqa: BLE001
                if not _is_not_found(e):
                    raise
        deadline = time.time() + timeout
        while time.time() < deadline:
            left = c.list_gateway_targets(gatewayIdentifier=gateway_id).get("items", [])
            if not left:
                break
            time.sleep(3)
        else:
            raise RuntimeError(f"Gateway {gateway_id} target 삭제가 끝나지 않았습니다")
        c.delete_gateway(gatewayIdentifier=gateway_id)
    except Exception as e:  # noqa: BLE001
        if _is_not_found(e):
            return
        raise
    deadline = time.time() + timeout
    while time.time() < deadline:
        try:
            c.get_gateway(gatewayIdentifier=gateway_id)
        except Exception as e:  # noqa: BLE001
            if _is_not_found(e):
                return
            raise
        time.sleep(3)
    raise RuntimeError(f"Gateway {gateway_id} 삭제가 끝나지 않았습니다")


def list_gateway_targets(gateway_id: str, reg: str | None = None) -> list[dict]:
    """Gateway 에 붙은 target 목록(name·targetId·status). 삭제 확인·에이전트 생성 UI 용."""
    if not gateway_id:
        return []
    c = boto3.client("bedrock-agentcore-control", region_name=reg or region(), config=_cfg)
    out = []
    for t in c.list_gateway_targets(gatewayIdentifier=gateway_id).get("items", []):
        name = t.get("name")
        if not name:
            continue
        out.append({"name": name, "target_id": t.get("targetId", ""), "status": t.get("status", "")})
    return out


def list_gateway_target_names(gateway_id: str, reg: str | None = None) -> list[str]:
    """Gateway 에 붙은 target 이름 목록(예: knowledge-mcp, hr-advisor)."""
    return [t["name"] for t in list_gateway_targets(gateway_id, reg)]


# ── Registry ────────────────────────────────────────────────────────
def slug(name: str, maxlen: int = 64) -> str:
    s = re.sub(r"[^A-Za-z0-9_]+", "_", name).strip("_") or "item"
    if not s[0].isalpha():
        s = "r_" + s
    return s[:maxlen]


def skill_slug(name: str) -> str:
    """SKILL record 의 name 규칙: 소문자/숫자/하이픈 1-64자, 하이픈으로 시작·끝 금지, 연속 하이픈 금지."""
    s = re.sub(r"[^a-z0-9]+", "-", name.lower()).strip("-")
    return (s[:64].strip("-")) or "skill"


def record_params(item: dict) -> dict:
    """포털 항목 → CreateRegistryRecord 의 (recordType, descriptors). agent-registry 스키마."""
    k, d = item["kind"], item["data"]
    name, desc = item["name"], item["description"] or item["name"]
    if k == "mcp":
        server = {"name": f"io.portal/{re.sub(r'[^A-Za-z0-9._-]+', '-', name).strip('-') or 'mcp'}",
                  "description": desc, "version": "1.0.0",
                  "remotes": [{"type": "streamable-http", "url": d["endpoint"]}]}
        return {"recordType": "MCP", "descriptors": {"mcpServer": {"data": json.dumps(server)}}}
    if k == "agent":
        card = {"protocolVersion": "0.3.0", "name": name, "description": desc,
                "url": d.get("invoke_url") or d.get("arn") or "https://example.invalid/",
                "version": "1.0.0", "capabilities": {},
                "defaultInputModes": ["text"], "defaultOutputModes": ["text"],
                "skills": [{"id": slug(name), "name": name, "description": desc, "tags": [d.get("agent_type", "agent")]}]}
        return {"recordType": "AGENT", "descriptors": {"a2aAgentCard": {"data": json.dumps(card)}}}
    if k == "skill":
        # SKILL.md frontmatter 는 YAML 이다. 설명에 ':' '#' 줄바꿈 등이 있으면 따옴표 없이는 깨지므로(예: "GIT skill: https://…")
        # JSON 문자열(= 유효한 YAML 큰따옴표 문자열)로 감싼다. AWS 한도: description 1024자.
        fm_desc = json.dumps(desc[:1024], ensure_ascii=False)
        md = f"---\nname: {json.dumps(skill_slug(name))}\ndescription: {fm_desc}\n---\n\n# {name}\n\n{desc}\n\nSource: {d.get('source_label', '')}\n"
        definition = {"name": name, "description": desc[:1024], "source": {k2: v for k2, v in d.items()
                      if k2 in ("source_type", "git_url", "subdirectory", "s3_uri", "object_version")}}
        return {"recordType": "SKILL", "descriptors": {"agentSkillsDefinition": {
            "data": json.dumps(definition), "additionalData": {"skillMd": {"data": md}}}}}
    if k == "prompt":
        # 본문은 Prompt Management 에만 있다. Registry 는 불변 버전을 가리키는 포인터만 가진다.
        body = {"type": "bedrock-prompt", "promptId": d["prompt_id"], "promptArn": d["arn"],
                "version": d["version"], "versionArn": f"{d['arn']}:{d['version']}",
                "modelId": d.get("model_id", ""), "variables": d.get("variables", [])}
        return {"recordType": "CUSTOM", "descriptors": {"custom": {"data": json.dumps(body)}}}
    raise ValueError(k)


def create_record(registry_id: str, item: dict) -> dict:
    p = record_params(item)
    return registry_client().create_registry_record(
        registryId=registry_id, name=slug(item["name"]), displayName=item["name"],
        description=(item["description"] or item["name"])[:4096], recordVersion="1.0", **p)


def registry_client():
    """AWS Agent Registry control plane (agent-registry 네임스페이스)."""
    return client("agent-registry-control")


def record_id_from_arn(arn: str) -> Optional[str]:
    return arn.rsplit("/", 1)[-1] if arn else None

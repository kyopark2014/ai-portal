#!/usr/bin/env python3
"""AI Portal installer (boto3). agentic-work/installer.py 의 구조를 따르되 이 프로젝트에 필요한 것만 만든다.

단계 (모두 idempotent — 다시 실행해도 된다):
  1. Agent Registry  `ai-portal` (agent-registry 네임스페이스; + 승인 요청 메일 알림: EventBridge → SNS 이메일)
  2. Secrets Manager     세션 서명 키
  3. IAM                 ECS execution / task role
  4. 네트워크            VPC, public subnet x2, ALB SG, ECS SG
  5. ALB                 CloudFront 에서 오는 요청(secret header)만 통과
  6. ECR + 이미지 빌드   linux/arm64 (Fargate ARM)
  7. ECS Fargate         cluster / task / service (desired=1)
  8. CloudFront          https 진입점 (*.cloudfront.net)
  +  Harness agent       `ai_portal` (MCP 테스트용. AgentCore Harness + 전용 실행 역할)
  +  HR Advisor          Aurora DB + `runtime/hr-advisor/installer.py` → `gw-ai-portal` target

사용:
  python installer.py --registry-only       # Registry 만 생성
  python installer.py --notifications-only  # 승인 요청 메일 알림(SNS + EventBridge)만 구성
  python installer.py --harness-only        # MCP 테스트용 harness agent `ai_portal` 만 생성
  python installer.py --gateway-only        # AgentCore Gateway `gw-ai-portal`·`gw-websearch` (+ target, interceptor Lambda) 만 생성
  python installer.py --hr-only             # Aurora + HR Advisor MCP Runtime(+ gw-ai-portal target)만 구성
  python installer.py                       # 전체 설치
  python installer.py --skip-docker-build   # 인프라만 갱신(ECR 최신 이미지 재사용)
  python installer.py --image-only          # 이미지 빌드/푸시 후 서비스 재배포
  python installer.py --gateway-body-logs-only  # Gateway 본문 로그 Glue/IAM 만 갱신
"""
from __future__ import annotations

import argparse
import csv
import importlib.util
import json
import logging
import os
import platform
import re
import secrets
import subprocess
import sys
import time
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

import boto3
from botocore.exceptions import ClientError

# ── Configuration ───────────────────────────────────────────────────
project_name = "ai-portal"  # Registry 이름이기도 하다
region = "us-west-2"
VPC_CIDR = "10.23.0.0/16"
CONTAINER_PORT = 8501
ADMIN_EMAILS = "e2npark@gmail.com"

ROOT = Path(__file__).resolve().parent
CONFIG_PATH = ROOT / "application" / "config.json"

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
logger = logging.getLogger("installer")

session = boto3.Session(region_name=region)
sts = session.client("sts")
account_id = sts.get_caller_identity()["Account"]
ec2 = session.client("ec2")
iam = session.client("iam")
ecr = session.client("ecr")
ecs = session.client("ecs")
elbv2 = session.client("elbv2")
logs = session.client("logs")
secretsmanager = session.client("secretsmanager")
cloudfront = session.client("cloudfront")
events = session.client("events")
s3 = session.client("s3")
firehose = session.client("firehose")
glue = session.client("glue")
athena = session.client("athena")
agentcore = session.client("bedrock-agentcore-control")   # harness / gateway / runtime
agent_registry = session.client("agent-registry-control")  # Registry (구 bedrock-agentcore Registry 네임스페이스는 2026-10-30 종료)
rds = session.client("rds")
rds_data = session.client("rds-data")

TAGS = [{"Key": "Project", "Value": project_name}]
BUCKET_NAME = f"storage-for-{project_name}-{account_id}-{region}"    # agentic-work 와 같은 규칙

# HR Advisor (Aurora + runtime/hr-advisor MCP)
HR_MCP_DIR = ROOT / "runtime" / "hr-advisor"
HR_CONFIG_PATH = HR_MCP_DIR / "config.json"
HR_CSV_PATH = HR_MCP_DIR / "hr_data_sample.csv"
HR_DB_CLUSTER_ID = f"{project_name}-hr"
HR_DB_INSTANCE_ID = f"{project_name}-hr-instance"
HR_DB_NAME = "hrdb"
HR_DB_MASTER_USER = "hradmin"
HR_DB_SUBNET_GROUP = f"{project_name}-hr-subnet"
HR_DB_SG_NAME = f"hr-aurora-for-{project_name}"
HR_GATEWAY_TARGET_NAME = "hr-advisor"
HR_DEFAULT_MODEL_ID = "global.anthropic.claude-sonnet-4-6"
HR_TAGS = TAGS + [{"Key": "Component", "Value": "hr-advisor"}]


# ── 요청 로그(MCP): interceptor → Firehose → S3(logs/) → Athena ──
LOG_RETENTION_DAYS = 90
LOG_STREAM = f"firehose-{project_name}-logs"
LOG_FIREHOSE_ROLE = f"role-firehose-for-{project_name}-{region}"
LOG_GLUE_DB = project_name.replace("-", "_")                       # ai_portal
LOG_GLUE_TABLE = "request_logs"
LOG_ATHENA_WORKGROUP = f"{project_name}-logs"
LOG_ATHENA_SCAN_LIMIT = 10 * 1024 ** 3                              # 쿼리 하나가 스캔할 수 있는 상한(10GB). 넘으면 취소된다

# ── Gateway 본문 로그(읽기 전용 카탈로그): Firehose/버킷은 awsome-ai-gateway Terraform 소유 ──
# Athena/Glue 는 포털 리전(us-west-2). S3 버킷은 Gateway 리전(ap-northeast-2) — cross-region 조회.
GATEWAY_BODY_LOG_TABLE = "gateway_body_logs"
GATEWAY_BODY_LOG_REGION = "ap-northeast-2"
GATEWAY_BODY_LOG_PROJECT = "llm-gateway"
GATEWAY_BODY_LOG_ENV = "prod"
# Cognito User Pool (Gateway OIDC). 이메일↔sso_subject 조인에 쓴다.
GATEWAY_COGNITO_USER_POOL_ID = "ap-northeast-2_xa33nFlY3"
GATEWAY_COGNITO_REGION = "ap-northeast-2"


def gateway_body_log_bucket() -> str:
    cfg = load_config()
    return (cfg.get("gateway_body_log_bucket")
            or f"{GATEWAY_BODY_LOG_PROJECT}-{GATEWAY_BODY_LOG_ENV}-gateway-body-logs-{account_id}")


# ── helpers ─────────────────────────────────────────────────────────
def load_config() -> Dict[str, Any]:
    try:
        return json.loads(CONFIG_PATH.read_text())
    except (FileNotFoundError, json.JSONDecodeError):
        return {}


def save_config(**updates: Any) -> Dict[str, Any]:
    cfg = {**load_config(), "projectName": project_name, "accountId": account_id, "region": region, **updates}
    CONFIG_PATH.parent.mkdir(parents=True, exist_ok=True)
    CONFIG_PATH.write_text(json.dumps(cfg, indent=2, ensure_ascii=False) + "\n")
    _sync_hr_advisor_config(cfg)
    return cfg


def _sync_hr_advisor_config(cfg: Dict[str, Any]) -> None:
    """MCP 이미지가 읽을 runtime/hr-advisor/config.json 에 HR 키를 동기화."""
    hr_keys = {
        k: cfg[k]
        for k in (
            "projectName",
            "accountId",
            "region",
            "hr_aurora_cluster_id",
            "hr_aurora_cluster_arn",
            "hr_aurora_secret_arn",
            "hr_aurora_database",
            "hr_advisor_model_id",
            "hr_advisor_mcp_runtime_arn",
            "hr_advisor_mcp_url",
            "hr_advisor_mcp_role",
            "hr_advisor_mcp_ecr_repository",
            "hr_advisor_mcp_image_tag",
        )
        if k in cfg
    }
    if not hr_keys:
        return
    HR_MCP_DIR.mkdir(parents=True, exist_ok=True)
    HR_CONFIG_PATH.write_text(
        json.dumps(hr_keys, indent=2, ensure_ascii=False) + "\n", encoding="utf-8"
    )


def read_env_file(key: str) -> str:
    p = ROOT / ".env"
    if os.environ.get(key):
        return os.environ[key]
    if p.exists():
        for line in p.read_text().splitlines():
            m = re.match(rf"\s*{key}\s*=\s*(.*)$", line)
            if m:
                return m.group(1).strip().strip('"')
    return ""


def run(cmd: List[str], **kw: Any) -> subprocess.CompletedProcess:
    logger.info("$ %s", " ".join(cmd))
    return subprocess.run(cmd, check=True, **kw)


# ── 1. Registry (agent-registry 네임스페이스) ────────────────────────
def find_registry(name: str = project_name) -> Optional[Dict[str, Any]]:
    token = None
    while True:
        r = agent_registry.list_registries(**({"nextToken": token} if token else {}))
        for reg in r.get("registries", []):
            if reg["name"] == name:
                return reg
        token = r.get("nextToken")
        if not token:
            return None


def create_registry(auto_approval: bool = False) -> Dict[str, str]:
    """Agent Registry `ai-portal` 을 만든다(이미 있으면 재사용). 인증은 IAM, 승인은 수동.

    agent-registry 네임스페이스 API: discoveryConfiguration.authorizerType,
    approvalConfiguration.autoApprovalRules (["APPROVE_ALL"] 또는 []).
    """
    logger.info("[1/8] Agent Registry '%s'", project_name)
    reg = find_registry()
    if reg:
        logger.warning("Registry already exists: %s (%s)", reg["registryId"], reg["status"])
    else:
        r = agent_registry.create_registry(
            name=project_name,
            description="AI Portal — MCP servers, agents, skills and prompts catalog",
            discoveryConfiguration={"authorizerType": "AWS_IAM"},
            approvalConfiguration={"autoApprovalRules": ["APPROVE_ALL"] if auto_approval else []},
        )
        logger.info("Created: %s", r["registryArn"])
        reg = None
    for _ in range(60):
        reg = find_registry()
        if reg and reg["status"] == "READY":
            break
        if reg and reg["status"].endswith("FAILED"):
            raise RuntimeError(f"Registry {reg['status']}: {reg.get('statusReason', '')}")
        time.sleep(5)
    else:
        raise TimeoutError("Registry did not become READY")
    info = {"registry_id": reg["registryId"], "registry_arn": reg["registryArn"]}
    save_config(**info)
    logger.info("✓ Registry READY: %s", reg["registryId"])
    return info


# ── 1b. 승인 요청 알림 (Basic: EventBridge → SNS 이메일) ─────────────
APPROVAL_DETAIL_TYPE = "Registry Record State changed to Pending Approval"
# agent-registry 네임스페이스 EventBridge source (구 aws.bedrock-agentcore Registry 는 종료됨)
APPROVAL_PATTERN = {"source": ["aws.agent-registry"], "detail-type": [APPROVAL_DETAIL_TYPE]}


def portal_origin() -> str:
    """승인 링크의 기준 주소. 배포 후엔 CloudFront 주소, 그 전엔 config.json/ .env 의 값(없으면 로컬)."""
    return (read_env_file("PORTAL_ORIGIN") or load_config().get("sharing_url") or "http://localhost:8501").rstrip("/")


NOTIFY_SENDER_LOCAL = "ai-portal"                       # 발신 주소: ai-portal@<도메인>
NOTIFY_FUNCTION = f"{project_name}-approval-notify"
NOTIFY_ROLE = f"role-lambda-notify-for-{project_name}-{region}"


def _notify_sender() -> str:
    return f"AI Portal <{NOTIFY_SENDER_LOCAL}@{DOMAIN.split('.', 1)[1]}>"      # portal.my-agentic-ai.click → my-agentic-ai.click


def _package_notify_zip() -> bytes:
    import io
    import zipfile
    src = ROOT / "lambda-notify" / "lambda_function.py"
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as zf:
        zf.write(src, arcname="lambda_function.py")
    return buf.getvalue()


def _ensure_notify_role() -> str:
    trust = {"Version": "2012-10-17", "Statement": [{"Effect": "Allow", "Principal": {"Service": "lambda.amazonaws.com"},
             "Action": "sts:AssumeRole"}]}
    try:
        arn = iam.get_role(RoleName=NOTIFY_ROLE)["Role"]["Arn"]
    except ClientError as e:
        if e.response["Error"]["Code"] != "NoSuchEntity":
            raise
        arn = iam.create_role(RoleName=NOTIFY_ROLE, AssumeRolePolicyDocument=json.dumps(trust), Tags=TAGS)["Role"]["Arn"]
        time.sleep(10)
    iam.attach_role_policy(RoleName=NOTIFY_ROLE, PolicyArn="arn:aws:iam::aws:policy/service-role/AWSLambdaBasicExecutionRole")
    iam.put_role_policy(RoleName=NOTIFY_ROLE, PolicyName="notify-permissions", PolicyDocument=json.dumps({
        "Version": "2012-10-17", "Statement": [
            {"Sid": "ReadApprovers", "Effect": "Allow", "Action": "ssm:GetParameter",
             "Resource": [f"arn:aws:ssm:{region}:{account_id}:parameter/{project_name}/admins",
                          f"arn:aws:ssm:{region}:{account_id}:parameter/{project_name}/reviewers"]},
            # SES 는 발신 ID 뿐 아니라 수신 주소(identity/<주소>)도 리소스로 검사한다. 수신자는 관리자 목록에서 동적으로
            # 정해지므로 리소스는 이 계정의 SES ID 전체로 열고, 대신 "보낸 사람" 을 조건으로 우리 주소 하나에 고정한다.
            {"Sid": "SendMail", "Effect": "Allow", "Action": "ses:SendEmail",
             "Resource": [f"arn:aws:ses:{region}:{account_id}:identity/*"],
             "Condition": {"StringEquals": {"ses:FromAddress": f"{NOTIFY_SENDER_LOCAL}@{DOMAIN.split('.', 1)[1]}"}}}]}))
    return arn


def ensure_approval_notifications(registry_id: str, origin: Optional[str] = None) -> Dict[str, str]:
    """Registry 레코드가 PENDING_APPROVAL 이 되면 **지정된 승인자 한 명에게만**(지정이 없으면 모든 관리자에게) 메일을 보낸다.

    EventBridge → Lambda(lambda-notify) → SES. SNS 토픽은 구독자 전원에게 가므로 쓰지 않는다.
    메일의 링크 → 포털 로그인(Google) → 해당 record 검토 화면.
    """
    origin = (origin or portal_origin()).rstrip("/")
    lam = session.client("lambda")
    logger.info("[1b] Approval notifications → Lambda %s (SES sender %s, link base %s)", NOTIFY_FUNCTION, _notify_sender(), origin)
    role = _ensure_notify_role()
    cfg = {"Environment": {"Variables": {
        "SENDER": _notify_sender(), "PORTAL_ORIGIN": origin, "ADMIN_EMAILS": ADMIN_EMAILS,
        "ADMINS_PARAM": f"/{project_name}/admins", "REVIEWERS_PARAM": f"/{project_name}/reviewers"}},
        "Timeout": 30, "MemorySize": 128}
    zipped = _package_notify_zip()
    try:
        lam.get_function(FunctionName=NOTIFY_FUNCTION)
        lam.update_function_code(FunctionName=NOTIFY_FUNCTION, ZipFile=zipped)
        lam.get_waiter("function_updated").wait(FunctionName=NOTIFY_FUNCTION)
        lam.update_function_configuration(FunctionName=NOTIFY_FUNCTION, Role=role, **cfg)
    except lam.exceptions.ResourceNotFoundException:
        for attempt in range(6):                 # 새 역할 전파 대기
            try:
                lam.create_function(FunctionName=NOTIFY_FUNCTION, Runtime="python3.12", Role=role, Handler="lambda_function.handler",
                                    Code={"ZipFile": zipped}, Tags={"Project": project_name}, **cfg)
                break
            except ClientError as e:
                if e.response["Error"]["Code"] == "InvalidParameterValueException" and attempt < 5:
                    time.sleep(8)
                    continue
                raise
    lam.get_waiter("function_active_v2").wait(FunctionName=NOTIFY_FUNCTION)
    fn_arn = lam.get_function(FunctionName=NOTIFY_FUNCTION)["Configuration"]["FunctionArn"]

    rule_name = f"{project_name}-approval-requested"
    rule_arn = f"arn:aws:events:{region}:{account_id}:rule/{rule_name}"
    pattern = {**APPROVAL_PATTERN, "detail": {"registryId": [registry_id]}}
    events.put_rule(Name=rule_name, EventPattern=json.dumps(pattern), State="ENABLED", Tags=TAGS,
                    Description=f"{project_name}: record submitted for approval → mail to the assigned approver")
    try:                                          # 이 규칙만 Lambda 를 호출할 수 있게 한다
        lam.add_permission(FunctionName=NOTIFY_FUNCTION, StatementId="events-invoke", Action="lambda:InvokeFunction",
                           Principal="events.amazonaws.com", SourceArn=rule_arn)
    except lam.exceptions.ResourceConflictException:
        pass
    events.put_targets(Rule=rule_name, Targets=[{"Id": "notify", "Arn": fn_arn}])
    try:                                          # 예전 SNS 대상은 제거(이중 발송 방지)
        events.remove_targets(Rule=rule_name, Ids=["email"])
    except ClientError:
        pass
    save_config(approval_lambda=NOTIFY_FUNCTION, approval_rule=rule_name, approval_link_base=origin, approval_sender=_notify_sender())
    return {"lambda": NOTIFY_FUNCTION, "rule": rule_name, "link_base": origin}


# ── 1c. Harness agent (MCP 테스트용) ─────────────────────────────────
HARNESS_MODEL_ID = "us.anthropic.claude-sonnet-5-5"
HARNESS_SYSTEM_PROMPT = (
    "당신은 MCP 서버/Gateway 의 도구를 시험하는 테스트 에이전트입니다. 사용자의 요청을 수행하기 위해 "
    "사용 가능한 도구를 호출하고, 어떤 도구를 어떤 인자로 호출했는지와 결과를 간결하게 알려 주세요. "
    "도구가 없거나 실패하면 그 사실과 오류 내용을 그대로 설명하세요.")
DOC_SHARING_PROMPT = (
    "## Artifact sharing (REQUIRED) — doc-sharing skill\n"
    "- 결과 파일을 만들었다면 최종 답변 전에 반드시 **doc-sharing** skill의 share_artifact.py를 실행하세요.\n"
    "- 로컬 경로(`/tmp/...`, `/mnt/workspace/...`)만 안내하는 것은 금지입니다.\n"
    "- 스크립트가 반환한 `url`(presigned 다운로드 링크)을 최종 답변에 반드시 포함하세요.\n"
    "- InvokeHarness 호출마다 systemPrompt 에 `actor_id` 와 `ARTIFACTS_DIR` 이 명시됩니다. "
    "그 값을 그대로 쓰세요(닉네임·추측·빈 값 금지).\n")
# agentcore-harness CreateHarness 한도와 동일
HARNESS_MAX_ITERATIONS = 20
HARNESS_MAX_TOKENS = 50000
HARNESS_TIMEOUT_SECONDS = 300
DOC_SHARING_SKILL_PREFIX = "skills/doc-sharing/"


def get_max_output_tokens(model_id: str = "") -> int:
    """Bedrock Anthropic Claude 모델별 출력 토큰 상한(agentic-work runtime 과 동일)."""
    mid = (model_id or "").lower()
    if "fable" in mid:
        return 128000
    # AWS Bedrock model cards: GPT-6.3 Astra 130K; GPT-6 / 6.2 Astra 128K.
    if "gpt-6.3-astra" in mid:
        return 130000
    if "astra" in mid and "gpt-6" in mid:
        return 128000
    if "claude-sonnet-5" in mid or "claude-5-sonnet" in mid:
        return 128000
    if "claude-opus-5" in mid or "claude-5-opus" in mid:
        return 128000
    if "claude-opus-4-6" in mid or "claude-opus-4-7" in mid:
        return 128000
    if "claude-opus-4-5" in mid:
        return 64000
    if "claude-opus-4" in mid or "claude-4-opus" in mid:
        return 32000
    if "claude-sonnet-4" in mid or "claude-4-sonnet" in mid or "claude-haiku-4" in mid:
        return 64000
    return 8192


def harness_api_name() -> str:
    """CreateHarness harnessName 은 [a-zA-Z][a-zA-Z0-9_]{0,39} — 하이픈 불가."""
    n = re.sub(r"[^A-Za-z0-9_]", "_", project_name)
    if not re.match(r"^[A-Za-z][A-Za-z0-9_]{0,39}$", n):
        raise ValueError(f"harness name {n!r} is invalid")
    return n


def create_harness_role() -> str:
    """harness 실행 역할. 신뢰: bedrock-agentcore. 권한: 모델 호출 + (MCP 테스트용) Gateway 호출."""
    name = f"role-harness-for-{project_name}-{region}"
    trust = {"Version": "2012-10-17", "Statement": [{"Sid": "AllowAgentCoreAssumeHarness", "Effect": "Allow",
             "Principal": {"Service": "bedrock-agentcore.amazonaws.com"}, "Action": "sts:AssumeRole"}]}
    try:
        arn = iam.get_role(RoleName=name)["Role"]["Arn"]
    except ClientError as e:
        if e.response["Error"]["Code"] != "NoSuchEntity":
            raise
        arn = iam.create_role(RoleName=name, AssumeRolePolicyDocument=json.dumps(trust), Tags=TAGS,
                              Description="Execution role for the ai-portal MCP test harness")["Role"]["Arn"]
        logger.info("Created role %s", name)
    iam.put_role_policy(RoleName=name, PolicyName="harness-permissions", PolicyDocument=json.dumps({
        "Version": "2012-10-17", "Statement": [
            {"Sid": "BedrockModel", "Effect": "Allow", "Action": [
                "bedrock:InvokeModel", "bedrock:InvokeModelWithResponseStream",
                "bedrock:GetInferenceProfile", "bedrock:GetFoundationModel"],
             "Resource": ["arn:aws:bedrock:*::foundation-model/*", f"arn:aws:bedrock:*:{account_id}:inference-profile/*"]},
            # MCP 테스트: harness 가 IAM(SigV4)으로 Gateway 를 호출한다. 이 계정의 Gateway 로 한정.
            {"Sid": "InvokeGateways", "Effect": "Allow", "Action": ["bedrock-agentcore:InvokeGateway"],
             "Resource": [f"arn:aws:bedrock-agentcore:*:{account_id}:gateway/*"]},
            # Skill 테스트·doc-sharing: skill 읽기 + 산출물 업로드/presign
            {"Sid": "ReadSkills", "Effect": "Allow", "Action": ["s3:GetObject", "s3:GetObjectVersion"],
             "Resource": [f"arn:aws:s3:::{BUCKET_NAME}/skills/*"]},
            {"Sid": "ShareArtifacts", "Effect": "Allow",
             "Action": ["s3:PutObject", "s3:GetObject", "s3:GetObjectVersion", "s3:AbortMultipartUpload"],
             "Resource": [
                 f"arn:aws:s3:::{BUCKET_NAME}/artifacts/*",
                 f"arn:aws:s3:::{BUCKET_NAME}/images/*",
                 f"arn:aws:s3:::{BUCKET_NAME}/docs/*"]},
            {"Sid": "ListBucket", "Effect": "Allow", "Action": ["s3:ListBucket"],
             "Resource": [f"arn:aws:s3:::{BUCKET_NAME}"]},
            # harness 는 기본으로 관리형 메모리(memory/<harness>-…)를 만들고 대화 이력을 읽고 쓴다.
            {"Sid": "HarnessMemory", "Effect": "Allow", "Action": [
                "bedrock-agentcore:ListEvents", "bedrock-agentcore:CreateEvent", "bedrock-agentcore:GetEvent",
                "bedrock-agentcore:ListSessions", "bedrock-agentcore:GetMemory",
                "bedrock-agentcore:RetrieveMemoryRecords", "bedrock-agentcore:ListMemoryRecords"],
             "Resource": [f"arn:aws:bedrock-agentcore:{region}:{account_id}:memory/*"]},    # 포털에서 만든 에이전트(harness)의 메모리도 포함
        ]}))
    time.sleep(10)  # IAM 전파
    return arn


def harness_environment_variables() -> Dict[str, str]:
    # AWS_REGION / AWS_DEFAULT_REGION 은 harness 예약 변수라 설정할 수 없다.
    return {"S3_BUCKET": BUCKET_NAME}


def doc_sharing_skill_uri() -> str:
    return f"s3://{BUCKET_NAME}/{DOC_SHARING_SKILL_PREFIX}"


def ensure_doc_sharing() -> str:
    """doc-sharing skill 을 S3 에 올리고 config.json 을 채운다. 반환: s3 URI."""
    logger.info("[1c+] doc-sharing skill → s3://%s/%s", BUCKET_NAME, DOC_SHARING_SKILL_PREFIX)
    ensure_storage_bucket()
    for prefix in ("artifacts/", "images/", "docs/"):
        try:
            s3.put_object(Bucket=BUCKET_NAME, Key=prefix, Body=b"")
        except ClientError:
            pass
    skill_dir = ROOT / "skills" / "doc-sharing"
    if not skill_dir.is_dir():
        raise FileNotFoundError(f"missing skill dir: {skill_dir}")
    cfg = {"s3_bucket": BUCKET_NAME, "region": region}
    (skill_dir / "config.json").write_text(json.dumps(cfg, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    for path in skill_dir.rglob("*"):
        if not path.is_file():
            continue
        key = DOC_SHARING_SKILL_PREFIX + str(path.relative_to(skill_dir)).replace("\\", "/")
        extra = {"ContentType": "application/json"} if path.suffix == ".json" else (
            {"ContentType": "text/markdown; charset=utf-8"} if path.suffix == ".md" else (
                {"ContentType": "text/x-python"} if path.suffix == ".py" else {}))
        if extra:
            s3.upload_file(str(path), BUCKET_NAME, key, ExtraArgs=extra)
        else:
            s3.upload_file(str(path), BUCKET_NAME, key)
    uri = doc_sharing_skill_uri()
    save_config(doc_sharing_skill_uri=uri)
    logger.info("✓ doc-sharing ready: %s", uri)
    return uri


def _wait_harness_ready(harness_id: str) -> Dict[str, Any]:
    for _ in range(60):
        cur = agentcore.get_harness(harnessId=harness_id)["harness"]
        if cur["status"] == "READY":
            return cur
        if cur["status"].endswith("FAILED"):
            raise RuntimeError(f"Harness {cur['status']}: {cur.get('failureReason', '')}")
        time.sleep(5)
    raise TimeoutError(f"Harness {harness_id} did not become READY")


def _append_doc_sharing_prompt(system: Any) -> list:
    text = ""
    if isinstance(system, list):
        for block in system:
            if isinstance(block, dict) and block.get("text"):
                text = str(block["text"]).rstrip()
                break
    elif isinstance(system, str):
        text = system.rstrip()
    if "doc-sharing" in text and "share_artifact.py" in text:
        return [{"text": text}] if text else [{"text": DOC_SHARING_PROMPT.strip()}]
    merged = f"{text}\n\n{DOC_SHARING_PROMPT}".strip() if text else DOC_SHARING_PROMPT.strip()
    return [{"text": merged}]


def _portal_harness_ids() -> List[str]:
    """포털이 쓰거나 만든 harness ID 목록(태그 API 가 비는 경우가 있어 DB·config 기준)."""
    ids: set[str] = set()
    cfg = load_config()
    if cfg.get("harness_id"):
        ids.add(cfg["harness_id"])
    if cfg.get("harness_arn") and "/harness/" in cfg["harness_arn"]:
        ids.add(cfg["harness_arn"].rsplit("/", 1)[-1])
    # DynamoDB 포털 agent 항목 (pk = ITEM#agent)
    try:
        ddb = session.resource("dynamodb").Table(DDB_TABLE)
        from boto3.dynamodb.conditions import Key
        start = None
        while True:
            kw = {"KeyConditionExpression": Key("pk").eq("ITEM#agent")}
            if start:
                kw["ExclusiveStartKey"] = start
            resp = ddb.query(**kw)
            for it in resp.get("Items", []):
                data = it.get("data") or {}
                if isinstance(data, str):
                    try:
                        data = json.loads(data)
                    except ValueError:
                        data = {}
                if (data.get("agent_type") or "") != "harness":
                    continue
                arn = data.get("arn") or ""
                if "/harness/" in arn:
                    ids.add(arn.rsplit("/", 1)[-1])
                ext = it.get("ext_id") or ""
                if isinstance(ext, str) and ext.startswith("harness:"):
                    ids.add(ext.split(":", 1)[1])
            start = resp.get("LastEvaluatedKey")
            if not start:
                break
    except Exception as e:  # noqa: BLE001
        logger.warning("  portal harness scan skipped: %s", e)
    # 이름 규칙: ai_portal + 포털에서 만든 hr_* 등
    token = None
    while True:
        kw: Dict[str, Any] = {"maxResults": 50}
        if token:
            kw["nextToken"] = token
        resp = agentcore.list_harnesses(**kw)
        for h in resp.get("harnesses", []):
            name = h.get("harnessName") or ""
            if name == harness_api_name() or name.startswith("hr_"):
                ids.add(h["harnessId"])
        token = resp.get("nextToken")
        if not token:
            break
    return sorted(ids)


def refresh_portal_harness_sharing() -> None:
    """포털 harness 들에 S3 env · doc-sharing skill · 공유 프롬프트를 반영한다."""
    uri = doc_sharing_skill_uri()
    env = harness_environment_variables()
    updated = 0
    for hid in _portal_harness_ids():
        try:
            cur = _wait_harness_ready(hid)
        except Exception as e:  # noqa: BLE001
            logger.warning("  skip harness %s: %s", hid, e)
            continue
        skills = list(cur.get("skills") or [])
        if not any((s.get("s3") or {}).get("uri", "").rstrip("/") == uri.rstrip("/") for s in skills):
            skills.append({"s3": {"uri": uri if uri.endswith("/") else uri + "/"}})
        prompt = _append_doc_sharing_prompt(cur.get("systemPrompt"))
        logger.info("  Updating harness sharing: %s", hid)
        agentcore.update_harness(
            harnessId=hid,
            environmentVariables=env,
            skills=skills,
            systemPrompt=prompt,
        )
        _wait_harness_ready(hid)
        updated += 1
    logger.info("✓ refreshed sharing on %d portal harness(es)", updated)


def ensure_harness() -> Dict[str, str]:
    """MCP 테스트용 harness agent `ai_portal` 을 만든다(이미 있으면 재사용). 도구는 호출 때마다 지정한다."""
    ensure_doc_sharing()
    logger.info("[1c] Harness agent '%s'", harness_api_name())
    api_name = harness_api_name()
    h = next((x for x in agentcore.list_harnesses().get("harnesses", []) if x.get("harnessName") == api_name), None)
    role = create_harness_role()      # 역할/정책은 harness 가 이미 있어도 항상 맞춘다(새 권한이 추가되면 기존 설치에도 반영되도록)
    model_cfg = {"bedrockModelConfig": {
        "modelId": HARNESS_MODEL_ID, "maxTokens": get_max_output_tokens(HARNESS_MODEL_ID)}}
    system = _append_doc_sharing_prompt(HARNESS_SYSTEM_PROMPT)
    skills = [{"s3": {"uri": doc_sharing_skill_uri()}}]
    env = harness_environment_variables()
    created = False
    if not h:
        for attempt in range(6):
            try:
                h = agentcore.create_harness(
                    harnessName=api_name, executionRoleArn=role,
                    model=model_cfg,
                    systemPrompt=system,
                    skills=skills,
                    environmentVariables=env,
                    maxIterations=HARNESS_MAX_ITERATIONS, maxTokens=HARNESS_MAX_TOKENS,
                    timeoutSeconds=HARNESS_TIMEOUT_SECONDS,
                    tags={"Project": project_name})["harness"]
                created = True
                break
            except ClientError as e:
                if e.response["Error"]["Code"] in ("ValidationException",) and "assume" in str(e).lower() and attempt < 5:
                    time.sleep(10)   # 새 역할이 아직 전파되지 않음
                    continue
                raise
        logger.info("Created harness: %s", h["harnessId"])
    cur = _wait_harness_ready(h["harnessId"])
    if not created:
        # 한도·공유 env/skill/프롬프트를 맞춘다.
        logger.info("Updating harness defaults/sharing (%s)", cur["harnessId"])
        agentcore.update_harness(
            harnessId=cur["harnessId"], model=model_cfg,
            systemPrompt=system, skills=skills, environmentVariables=env,
            maxIterations=HARNESS_MAX_ITERATIONS, maxTokens=HARNESS_MAX_TOKENS,
            timeoutSeconds=HARNESS_TIMEOUT_SECONDS)
        cur = _wait_harness_ready(h["harnessId"])
    refresh_portal_harness_sharing()
    info = {"harness_id": cur["harnessId"], "harness_arn": cur["arn"], "harness_name": api_name}
    save_config(**info)
    logger.info("✓ Harness READY: %s", cur["arn"])
    return info


# ── 1d. AgentCore Gateway (gw-<project>) + interceptor Lambda ─────────────
def gateway_name(rgn: str) -> str:
    return f"gw-{project_name}" if rgn == region else f"gw-{project_name}-{rgn}"   # 포털 리전의 gateway: gw-ai-portal


GATEWAY_NAME = gateway_name(region)                           # gw-ai-portal (예전 이름. 이름은 바꿀 수 없어 옛 gateway 가 남아 있을 수 있다)
# 포털 리전(us-west-2): JWT Gateway 만 만든다. (예전 `gw-ai-portal-jwt`·`gw-ai-portal-iam` 은 더 이상 생성하지 않는다.)
#   gw-ai-portal : Cognito JWT 인증 (Claude Code·에이전트 호출 시 Bearer)  → config.json 의 gateway_*
PORTAL_JWT_GATEWAY_NAME = f"gw-{project_name}"             # = GATEWAY_NAME (gw-ai-portal)
TARGET_NAME = "knowledge-mcp"                              # gw-ai-portal 의 기본 MCP server target (AWS Knowledge MCP)
INTERCEPTOR_FUNCTION = f"lambda-{project_name}-intercepter"   # lambda-ai-portal-intercepter (이름 철자는 요청대로)
# IAM 역할은 전역이라 이름에 리전을 넣는다(리전마다 따로). us-west-2 의 기존 이름은 그대로다.
def interceptor_role_name(rgn: str) -> str: return f"role-lambda-interceptor-for-{project_name}-{rgn}"
def gateway_role_name(rgn: str) -> str: return f"role-gateway-for-{project_name}-{rgn}"
# web-search gateway(AWS 관리형 web-search connector, IAM). us-west-2 도 지원하므로 포털과 같은 리전을 쓴다.
# JWT 버전(`gw-websearch-jwt`)·예전 us-east-1(`gw-websearch-iam`)은 만들지 않는다.
WEBSEARCH_REGION = "us-west-2"
WEBSEARCH_GATEWAY_NAME = "gw-websearch"
WEBSEARCH_TARGET_NAME = "websearch"
# 주의: gateway 이름은 UpdateGateway 로 바꿀 수 없다("Name cannot be updated"). 예전 이름(gw-websearch-jwt·gw-websearch-iam·
# target-ai-portal-websearch 등)은 그대로 남으므로 필요 없으면 직접 지운다. 설치기는 새 이름으로 새로 만든다.
# target 이 가리킬 MCP 서버. 기본값은 인증이 필요 없는 AWS Knowledge MCP 서버 — .env 의 TARGET_MCP_ENDPOINT 로 바꾼다.
DEFAULT_TARGET_ENDPOINT = "https://knowledge-mcp.global.api.aws"


def _package_lambda_zip(src: Path) -> bytes:
    import io
    import zipfile
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as zf:
        zf.write(src, arcname="lambda_function.py")
    return buf.getvalue()


def _ensure_lambda_role(name: str, desc: str) -> str:
    trust = {"Version": "2012-10-17", "Statement": [{"Effect": "Allow", "Principal": {"Service": "lambda.amazonaws.com"},
             "Action": "sts:AssumeRole"}]}
    try:
        arn = iam.get_role(RoleName=name)["Role"]["Arn"]
    except ClientError as e:
        if e.response["Error"]["Code"] != "NoSuchEntity":
            raise
        arn = iam.create_role(RoleName=name, AssumeRolePolicyDocument=json.dumps(trust), Tags=TAGS, Description=desc)["Role"]["Arn"]
        logger.info("Created role %s", name)
        time.sleep(10)
    iam.attach_role_policy(RoleName=name, PolicyArn="arn:aws:iam::aws:policy/service-role/AWSLambdaBasicExecutionRole")
    return arn


def ensure_interceptor_lambda(rgn: str = region) -> str:
    """Gateway 로 오가는 MCP 요청·응답을 관찰하는 Lambda(gateway 와 같은 리전에 둔다). 권한은 CloudWatch Logs 쓰기뿐이다."""
    lam = session.client("lambda", region_name=rgn)
    logger.info("[1d] Interceptor Lambda %s (%s)", INTERCEPTOR_FUNCTION, rgn)
    role = _ensure_lambda_role(interceptor_role_name(rgn), f"{project_name} gateway interceptor")
    zipped = _package_lambda_zip(ROOT / "lambda-interceptor" / "lambda_function.py")
    cfg = {"Timeout": 30, "MemorySize": 128}                  # gateway 호출 경로에 있다. 콜드스타트(boto3 로딩+조회)가 몇 초 걸려 여유를 둔다
    cc = load_config()
    env_vars: Dict[str, str] = {}
    if cc.get("log_stream"):                  # 요청 로그: Firehose(us-west-2 한 곳)로 보낸다. 다른 리전 Lambda 도 같은 stream 으로 보낸다
        env_vars.update(LOG_STREAM=cc["log_stream"], LOG_REGION=region)
        iam.put_role_policy(RoleName=interceptor_role_name(rgn), PolicyName="put-request-logs", PolicyDocument=json.dumps({
            "Version": "2012-10-17", "Statement": [{"Sid": "PutRequestLogs", "Effect": "Allow", "Action": ["firehose:PutRecord"],
                                                    "Resource": [cc["log_stream_arn"]]}]}))
    iam_gw = cc.get("gateway_iam_id") if rgn == region else cc.get(f"iam_gateway_id_{rgn}")
    if iam_gw:                                # IAM 호출은 Host 헤더가 없어 어느 gateway 인지 알 수 없다 → 리전당 하나뿐인 IAM gateway 로 안다
        env_vars["IAM_GATEWAY_ID"] = iam_gw
    pool_id, pool_region = cc.get("cognito_user_pool_id", ""), cc.get("cognito_region", COGNITO_REGION)
    if pool_id:     # 인터셉터는 토큰의 사용자를 포털의 사용 승인 기록(DynamoDB)에서 요청마다 확인한다(Cognito 는 sub→이메일 조회에만 쓴다)
        env_vars.update(COGNITO_USER_POOL_ID=pool_id, COGNITO_REGION=pool_region, DDB_TABLE=DDB_TABLE, DDB_REGION=region)
        iam.put_role_policy(RoleName=interceptor_role_name(rgn), PolicyName="read-approvals", PolicyDocument=json.dumps({
            "Version": "2012-10-17", "Statement": [
                {"Sid": "ResolveUserEmail", "Effect": "Allow", "Action": ["cognito-idp:AdminGetUser"],
                 "Resource": [f"arn:aws:cognito-idp:{pool_region}:{account_id}:userpool/{pool_id}"]},
                {"Sid": "ReadUsageApprovals", "Effect": "Allow", "Action": ["dynamodb:GetItem", "dynamodb:Query"],
                 "Resource": [f"arn:aws:dynamodb:{region}:{account_id}:table/{DDB_TABLE}"]}]}))
        try:                                                   # 예전 정책(그룹 조회)은 쓰지 않는다
            iam.delete_role_policy(RoleName=interceptor_role_name(rgn), PolicyName="read-cognito-groups")
        except ClientError:
            pass
    if env_vars:
        cfg["Environment"] = {"Variables": env_vars}
    try:
        lam.get_function(FunctionName=INTERCEPTOR_FUNCTION)
        lam.update_function_code(FunctionName=INTERCEPTOR_FUNCTION, ZipFile=zipped)
        lam.get_waiter("function_updated").wait(FunctionName=INTERCEPTOR_FUNCTION)
        lam.update_function_configuration(FunctionName=INTERCEPTOR_FUNCTION, Role=role, **cfg)
    except lam.exceptions.ResourceNotFoundException:
        for attempt in range(6):                                # 새 역할 전파 대기
            try:
                lam.create_function(FunctionName=INTERCEPTOR_FUNCTION, Runtime="python3.12", Role=role, Handler="lambda_function.handler",
                                    Code={"ZipFile": zipped}, Tags={"Project": project_name}, **cfg)
                break
            except ClientError as e:
                if e.response["Error"]["Code"] == "InvalidParameterValueException" and attempt < 5:
                    time.sleep(8)
                    continue
                raise
    lam.get_waiter("function_active_v2").wait(FunctionName=INTERCEPTOR_FUNCTION)
    return lam.get_function(FunctionName=INTERCEPTOR_FUNCTION)["Configuration"]["FunctionArn"]


def ensure_gateway_role(interceptor_arn: str, rgn: str = region, gw_name: str = GATEWAY_NAME, websearch: bool = False) -> str:
    """Gateway 서비스 역할. 인터셉터 Lambda 를 호출할 수 있는 권한만 준다(IAM 인증 + MCP server target 이라 그 외는 필요 없다)."""
    trust = {"Version": "2012-10-17", "Statement": [{"Sid": "AllowAgentCoreAssumeGateway", "Effect": "Allow",
             "Principal": {"Service": "bedrock-agentcore.amazonaws.com"}, "Action": "sts:AssumeRole",
             "Condition": {"StringEquals": {"aws:SourceAccount": account_id}}}]}
    try:
        arn = iam.get_role(RoleName=gateway_role_name(rgn))["Role"]["Arn"]
    except ClientError as e:
        if e.response["Error"]["Code"] != "NoSuchEntity":
            raise
        arn = iam.create_role(RoleName=gateway_role_name(rgn), AssumeRolePolicyDocument=json.dumps(trust), Tags=TAGS,
                              Description=f"Service role of gateway {gw_name}")["Role"]["Arn"]
        logger.info("Created role %s", gateway_role_name(rgn))
    stmts = [
        {"Sid": "InvokeInterceptor", "Effect": "Allow", "Action": "lambda:InvokeFunction", "Resource": [interceptor_arn]},
        # runtime MCP target(GATEWAY_IAM_ROLE) 호출 — 포털에서 runtime 을 Gateway 에 붙일 때 필요
        {"Sid": "InvokeAgentRuntime", "Effect": "Allow",
         "Action": ["bedrock-agentcore:InvokeAgentRuntime", "bedrock-agentcore:InvokeAgentRuntimeForUser"],
         "Resource": [f"arn:aws:bedrock-agentcore:{rgn}:{account_id}:runtime/*"]},
    ]
    if websearch:                                  # web-search connector target 이 쓰는 AWS 관리형 도구
        stmts.append({"Sid": "InvokeWebSearchTool", "Effect": "Allow", "Action": ["bedrock-agentcore:InvokeWebSearch"],
                      "Resource": [f"arn:aws:bedrock-agentcore:{rgn}:aws:tool/web-search.v1"]})
    iam.put_role_policy(RoleName=gateway_role_name(rgn), PolicyName="gateway-permissions", PolicyDocument=json.dumps({
        "Version": "2012-10-17", "Statement": stmts}))
    try:                                           # 예전 이름의 정책은 정리
        iam.delete_role_policy(RoleName=gateway_role_name(rgn), PolicyName="invoke-interceptor")
    except ClientError:
        pass
    time.sleep(10)  # IAM 전파
    return arn


def find_gateway(name: str = GATEWAY_NAME, client: Any = None) -> Optional[Dict[str, Any]]:
    client = client or agentcore
    token = None
    while True:
        r = client.list_gateways(**({"nextToken": token} if token else {}))
        for g in r.get("items", []):
            if g["name"] == name:
                return g
        token = r.get("nextToken")
        if not token:
            return None


WEBSEARCH_GATEWAY_DESCRIPTION = "Websearch를 위한 AgentCore MCP gateway 입니다."


def gateway_params(role_arn: str, interceptor_arn: str, name: str = GATEWAY_NAME,
                   jwt: Optional[Dict[str, Any]] = None, description: Optional[str] = None) -> Dict[str, Any]:
    """create_gateway 인자. MCP 프로토콜, REQUEST·RESPONSE 양쪽에 같은 인터셉터.

    인증: 기본은 IAM(SigV4). jwt={"discovery_url", "client_id"} 를 주면 CUSTOM_JWT — Cognito(Entra federation)가 발급한 토큰을
    Cognito 의 discovery URL 로 검증하고, 토큰의 client_id 가 앱 클라이언트와 일치하는 요청만 통과시킨다(액세스 토큰에는 `aud` 가 없고
    `client_id` 클레임이 있어 allowedClients 로 검사한다). 호출자는 IAM 주체가 아니라 Cognito 사용자이므로 인터셉터가 토큰의
    클레임으로 사용자를 알아볼 수 있다."""
    auth = ({"authorizerType": "CUSTOM_JWT",
             "authorizerConfiguration": {"customJWTAuthorizer": {"discoveryUrl": jwt["discovery_url"], "allowedClients": [jwt["client_id"]]}}}
            if jwt else {"authorizerType": "AWS_IAM"})
    return dict(
        name=name, description=description or f"{name} MCP gateway ({'Cognito JWT' if jwt else 'IAM'} auth, monitored by interceptor)",
        roleArn=role_arn, protocolType="MCP", **auth,
        interceptorConfigurations=[{
            "interceptor": {"lambda": {"arn": interceptor_arn}},
            "interceptionPoints": ["REQUEST", "RESPONSE"],
            # JWT gateway 는 인터셉터가 Authorization 헤더의 토큰(그룹)으로 서버별 사용 승인을 검사해야 하므로 헤더를 넘긴다.
            # IAM gateway 는 넘기지 않는다(SigV4 서명이 인터셉터로 가지 않게 하고, 호출자는 context.identity 로 안다).
            "inputConfiguration": {"passRequestHeaders": bool(jwt)},
        }],
        tags={"Project": project_name})


def delete_gateway(ac: Any, gateway_id: str) -> None:
    """gateway 를 target 부터 지우고 완전히 사라질 때까지 기다린다(target 이 남아 있으면 gateway 삭제가 거부된다)."""
    for t in ac.list_gateway_targets(gatewayIdentifier=gateway_id).get("items", []):
        ac.delete_gateway_target(gatewayIdentifier=gateway_id, targetId=t["targetId"])
        logger.info("Deleting target %s (%s)", t["name"], t["targetId"])
    for _ in range(60):                                  # target 삭제는 비동기다
        if not ac.list_gateway_targets(gatewayIdentifier=gateway_id).get("items"):
            break
        time.sleep(5)
    else:
        raise TimeoutError("gateway target 삭제가 끝나지 않았습니다")
    ac.delete_gateway(gatewayIdentifier=gateway_id)
    logger.info("Deleting gateway %s", gateway_id)
    for _ in range(60):
        try:
            ac.get_gateway(gatewayIdentifier=gateway_id)
        except ClientError as e:
            if e.response["Error"]["Code"] == "ResourceNotFoundException":
                return
            raise
        time.sleep(5)
    raise TimeoutError("gateway 삭제가 끝나지 않았습니다")


def target_params(gateway_id: str, endpoint: str, name: str = TARGET_NAME) -> Dict[str, Any]:
    """create_gateway_target 인자. MCP server target(인증 없음). 인증이 필요한 서버는 credentialProviderConfigurations 를 추가한다."""
    return dict(
        gatewayIdentifier=gateway_id, name=name, description=f"{name} MCP target",
        targetConfiguration={"mcp": {"mcpServer": {"endpoint": endpoint}}})


def websearch_target_params(gateway_id: str, name: str = WEBSEARCH_TARGET_NAME) -> Dict[str, Any]:
    """create_gateway_target 인자. AWS 관리형 web-search connector(기존 managed-agent / web-search connector와 같은 구성), gateway 서비스 역할로 호출."""
    return dict(
        gatewayIdentifier=gateway_id, name=name, description=f"{name} (AgentCore web search)",
        targetConfiguration={"mcp": {"connector": {"source": {"connectorId": "web-search", "version": "1.1.0"},
                                                   "configurations": [{"name": "WebSearch", "parameterValues": {}}]}}},
        credentialProviderConfigurations=[{"credentialProviderType": "GATEWAY_IAM_ROLE"}])


def _wait(get, ok="READY", what="") -> Dict[str, Any]:
    for _ in range(60):
        cur = get()
        if cur["status"] == ok:
            return cur
        if cur["status"].endswith("FAILED"):
            raise RuntimeError(f"{what} {cur['status']}: {cur.get('statusReasons') or cur.get('statusReason', '')}")
        time.sleep(5)
    raise TimeoutError(f"{what} did not become {ok}")


def ensure_gateway(rgn: str = region, websearch: bool = False, cognito_jwt: bool = False,
                   name: Optional[str] = None, recreate: bool = False, config_prefix: Optional[str] = None) -> Dict[str, str]:
    """gateway + target + interceptor Lambda 를 rgn 에 만든다. 이미 있으면 재사용한다.

    name: gateway 이름(기본 `gw-<project>-<region>`). target: websearch=False → MCP server(`TARGET_MCP_ENDPOINT`),
    True → AWS web-search connector. config_prefix 를 주면 `config.json` 에 `<prefix>_id/arn/url/region/name/target_id` 로 기록한다
    (포털 리전 JWT gateway → `gateway_*`. websearch gateway 는 이름으로 AWS 에서 찾아 재사용하므로 두지 않는다)."""
    gw_name = name or gateway_name(rgn)
    jwt: Optional[Dict[str, Any]] = None
    if cognito_jwt:                                  # Cognito 앱 클라이언트가 발급한 토큰만 허용
        cg_info = ensure_cognito()
        jwt = {"discovery_url": cg_info["cognito_discovery_url"], "client_id": cg_info["cognito_client_id"]}
    target_name = WEBSEARCH_TARGET_NAME if websearch else TARGET_NAME
    ac = session.client("bedrock-agentcore-control", region_name=rgn)
    logger.info("[1d] AgentCore Gateway '%s' (target '%s') in %s", gw_name, target_name, rgn)
    interceptor_arn = ensure_interceptor_lambda(rgn)
    role = ensure_gateway_role(interceptor_arn, rgn, gw_name, websearch)
    gw = find_gateway(gw_name, ac)
    want = "CUSTOM_JWT" if cognito_jwt else "AWS_IAM"
    if gw and gw.get("authorizerType") != want:      # 인증 방식은 UpdateGateway 로 바꿀 수 없다 → 지우고 다시 만들어야 한다
        if not recreate:
            raise RuntimeError(f"{gw_name} 의 인증 방식이 {gw.get('authorizerType')} 입니다(기대: {want}). 인증 방식은 만든 뒤 바꿀 수 없어 "
                               f"gateway·target 을 삭제하고 다시 만들어야 하며 gateway ID·URL 이 바뀝니다. "
                               f"그래도 진행하려면 `python installer.py --gateway-only --recreate-gateway` 를 실행하세요")
        logger.warning("%s 인증 방식 변경(%s → %s): gateway %s 를 삭제하고 다시 만듭니다", gw_name, gw.get("authorizerType"), want, gw["gatewayId"])
        delete_gateway(ac, gw["gatewayId"])
        gw = None
    if gw:
        logger.warning("Gateway already exists: %s (%s)", gw["gatewayId"], gw["status"])
        gid = gw["gatewayId"]
    else:
        for attempt in range(6):
            try:
                gid = ac.create_gateway(**gateway_params(role, interceptor_arn, gw_name, jwt,
                                                       WEBSEARCH_GATEWAY_DESCRIPTION if websearch else None))["gatewayId"]
                break
            except ClientError as e:
                if e.response["Error"]["Code"] == "ValidationException" and attempt < 5:
                    time.sleep(10)                     # 새 역할/권한이 아직 전파되지 않음
                    continue
                raise
        logger.info("Created gateway: %s", gid)
    cur = _wait(lambda: ac.get_gateway(gatewayIdentifier=gid), what="Gateway")

    tgt = next((t for t in ac.list_gateway_targets(gatewayIdentifier=gid).get("items", []) if t["name"] == target_name), None)
    if tgt:
        logger.warning("Target already exists: %s (%s)", tgt["targetId"], tgt["status"])
        tid = tgt["targetId"]
    elif websearch:
        tid = ac.create_gateway_target(**websearch_target_params(gid, target_name))["targetId"]
        logger.info("Created target: %s (web-search connector)", tid)
    else:
        endpoint = read_env_file("TARGET_MCP_ENDPOINT") or DEFAULT_TARGET_ENDPOINT
        if not endpoint.startswith("https://"):
            raise ValueError(f"TARGET_MCP_ENDPOINT 는 https:// 로 시작해야 합니다: {endpoint!r}")
        tid = ac.create_gateway_target(**target_params(gid, endpoint, target_name))["targetId"]
        logger.info("Created target: %s → %s", tid, endpoint)
    _wait(lambda: ac.get_gateway_target(gatewayIdentifier=gid, targetId=tid), what="Gateway target")

    info = {"id": gid, "arn": cur["gatewayArn"], "url": cur.get("gatewayUrl", ""), "region": rgn,
            "name": gw_name, "target_id": tid, "interceptor_lambda_arn": interceptor_arn}
    if not cognito_jwt:                                # IAM gateway 의 id 를 interceptor 가 알아야 로그의 target 을 채운다(리전당 IAM gateway 하나)
        key = "gateway_iam_id" if rgn == region else f"iam_gateway_id_{rgn}"
        if load_config().get(key) != gid:
            save_config(**{key: gid})
            ensure_interceptor_lambda(rgn)
    if config_prefix:                                  # 포털 리전 gateway 는 config 에 남긴다
        pf = config_prefix
        save_config(**{f"{pf}_id": gid, f"{pf}_arn": cur["gatewayArn"], f"{pf}_url": cur.get("gatewayUrl", ""),
                       f"{pf}_region": rgn, f"{pf}_name": gw_name, f"{pf}_target_id": tid,
                       f"{pf}_interceptor_lambda_arn": interceptor_arn},
                    interceptor_lambda=INTERCEPTOR_FUNCTION, interceptor_lambda_arn=interceptor_arn)
    logger.info("✓ Gateway READY: %s", info["url"])
    return info


def ensure_gateways(recreate: bool = False) -> None:
    """gw-ai-portal (Cognito JWT, knowledge-mcp · hr-advisor),
    gw-websearch (IAM, us-west-2, target `websearch`).
    만들지 않는 것: `gw-ai-portal-iam`·`gw-ai-portal-jwt`·`gw-websearch-jwt`·`gw-websearch-iam`(us-east-1)."""
    ensure_gateway(region, cognito_jwt=True, name=PORTAL_JWT_GATEWAY_NAME, recreate=recreate, config_prefix="gateway")
    ensure_gateway(WEBSEARCH_REGION, websearch=True, cognito_jwt=False, name=WEBSEARCH_GATEWAY_NAME, recreate=recreate)


# ── HR Advisor: Aurora + runtime/hr-advisor/installer.py + Gateway target ──

def _hr_portal_vpc_and_subnets(cfg: Dict[str, Any]) -> Tuple[str, List[str]]:
    vpc_id = cfg.get("vpc_id")
    if not vpc_id:
        raise RuntimeError(
            "application/config.json 에 vpc_id 가 없습니다. "
            "먼저 `python installer.py` 로 ai-portal 네트워크를 구성하세요."
        )
    subnets = ec2.describe_subnets(Filters=[{"Name": "vpc-id", "Values": [vpc_id]}])["Subnets"]
    by_az: Dict[str, str] = {}
    for sn in sorted(subnets, key=lambda s: s["SubnetId"]):
        by_az.setdefault(sn["AvailabilityZone"], sn["SubnetId"])
    subnet_ids = list(by_az.values())
    if len(subnet_ids) < 2:
        raise RuntimeError(
            f"VPC {vpc_id} 에 서로 다른 AZ 서브넷이 2개 이상 필요합니다 "
            f"(found {len(subnet_ids)})"
        )
    return vpc_id, subnet_ids[:2]


def _ensure_hr_db_network(cfg: Dict[str, Any]) -> Dict[str, str]:
    logger.info("HR Advisor [1/4] Aurora DB subnet group / security group")
    vpc_id, subnet_ids = _hr_portal_vpc_and_subnets(cfg)
    try:
        rds.describe_db_subnet_groups(DBSubnetGroupName=HR_DB_SUBNET_GROUP)
        logger.warning("DB subnet group exists: %s", HR_DB_SUBNET_GROUP)
    except ClientError as e:
        if e.response["Error"]["Code"] != "DBSubnetGroupNotFoundFault":
            raise
        rds.create_db_subnet_group(
            DBSubnetGroupName=HR_DB_SUBNET_GROUP,
            DBSubnetGroupDescription=f"HR Advisor Aurora subnets for {project_name}",
            SubnetIds=subnet_ids,
            Tags=HR_TAGS,
        )
        logger.info("✓ Created DB subnet group: %s", HR_DB_SUBNET_GROUP)

    existing_sg = ec2.describe_security_groups(
        Filters=[
            {"Name": "group-name", "Values": [HR_DB_SG_NAME]},
            {"Name": "vpc-id", "Values": [vpc_id]},
        ]
    )["SecurityGroups"]
    if existing_sg:
        sg_id = existing_sg[0]["GroupId"]
        logger.warning("Security group exists: %s (%s)", HR_DB_SG_NAME, sg_id)
    else:
        sg_id = ec2.create_security_group(
            GroupName=HR_DB_SG_NAME,
            Description="HR Advisor Aurora (Data API; no inbound required)",
            VpcId=vpc_id,
            TagSpecifications=[{
                "ResourceType": "security-group",
                "Tags": HR_TAGS + [{"Key": "Name", "Value": HR_DB_SG_NAME}],
            }],
        )["GroupId"]
        logger.info("✓ Created security group: %s", sg_id)

    info = {
        "hr_aurora_vpc_id": vpc_id,
        "hr_aurora_subnet_group": HR_DB_SUBNET_GROUP,
        "hr_aurora_sg_id": sg_id,
    }
    save_config(**info)
    return info


def _wait_hr_cluster_available(cluster_id: str, timeout: int = 1800) -> Dict[str, Any]:
    deadline = time.time() + timeout
    while time.time() < deadline:
        cluster = rds.describe_db_clusters(DBClusterIdentifier=cluster_id)["DBClusters"][0]
        status = cluster.get("Status", "")
        logger.info("  Aurora cluster status: %s", status)
        if status == "available":
            return cluster
        if status in ("deleting", "incompatible-network", "migration-failed"):
            raise RuntimeError(f"Aurora cluster terminal status: {status}")
        time.sleep(20)
    raise TimeoutError(f"Timed out waiting for Aurora cluster {cluster_id}")


def _wait_hr_instance_available(instance_id: str, timeout: int = 1800) -> None:
    deadline = time.time() + timeout
    while time.time() < deadline:
        inst = rds.describe_db_instances(DBInstanceIdentifier=instance_id)["DBInstances"][0]
        status = inst.get("DBInstanceStatus", "")
        logger.info("  Aurora instance status: %s", status)
        if status == "available":
            return
        if status in ("deleting", "failed", "incompatible-network"):
            raise RuntimeError(f"Aurora instance terminal status: {status}")
        time.sleep(20)
    raise TimeoutError(f"Timed out waiting for Aurora instance {instance_id}")


def _ensure_hr_aurora_cluster(net: Dict[str, str]) -> Dict[str, str]:
    logger.info("HR Advisor [2/4] Aurora Serverless v2 cluster (Data API)")
    try:
        rds.describe_db_clusters(DBClusterIdentifier=HR_DB_CLUSTER_ID)
        logger.warning("Aurora cluster exists: %s", HR_DB_CLUSTER_ID)
    except ClientError as e:
        if e.response["Error"]["Code"] != "DBClusterNotFoundFault":
            raise
        logger.info("  Creating Aurora cluster: %s", HR_DB_CLUSTER_ID)
        rds.create_db_cluster(
            DBClusterIdentifier=HR_DB_CLUSTER_ID,
            Engine="aurora-postgresql",
            EngineVersion="16.8",
            DatabaseName=HR_DB_NAME,
            MasterUsername=HR_DB_MASTER_USER,
            ManageMasterUserPassword=True,
            DBSubnetGroupName=net["hr_aurora_subnet_group"],
            VpcSecurityGroupIds=[net["hr_aurora_sg_id"]],
            ServerlessV2ScalingConfiguration={
                "MinCapacity": 0.0,
                "MaxCapacity": 1.0,
                "SecondsUntilAutoPause": 1800,
            },
            StorageEncrypted=True,
            EnableHttpEndpoint=True,
            DeletionProtection=False,
            BackupRetentionPeriod=1,
            Tags=HR_TAGS,
        )

    cluster = _wait_hr_cluster_available(HR_DB_CLUSTER_ID)
    cluster_arn = cluster["DBClusterArn"]
    secret_arn = (cluster.get("MasterUserSecret") or {}).get("SecretArn") or ""
    if not secret_arn:
        time.sleep(5)
        cluster = rds.describe_db_clusters(DBClusterIdentifier=HR_DB_CLUSTER_ID)["DBClusters"][0]
        secret_arn = (cluster.get("MasterUserSecret") or {}).get("SecretArn") or ""
    if not secret_arn:
        raise RuntimeError("Aurora MasterUserSecret.SecretArn 을 찾지 못했습니다")

    if not cluster.get("HttpEndpointEnabled"):
        logger.info("  Enabling Data API (HTTP endpoint)")
        try:
            rds.enable_http_endpoint(ResourceArn=cluster_arn)
        except ClientError as e:
            logger.warning("  enable_http_endpoint: %s", e)

    try:
        rds.describe_db_instances(DBInstanceIdentifier=HR_DB_INSTANCE_ID)
        logger.warning("Aurora instance exists: %s", HR_DB_INSTANCE_ID)
    except ClientError as e:
        if e.response["Error"]["Code"] not in ("DBInstanceNotFound", "DBInstanceNotFoundFault"):
            raise
        logger.info("  Creating Aurora Serverless v2 instance: %s", HR_DB_INSTANCE_ID)
        rds.create_db_instance(
            DBInstanceIdentifier=HR_DB_INSTANCE_ID,
            DBInstanceClass="db.serverless",
            Engine="aurora-postgresql",
            DBClusterIdentifier=HR_DB_CLUSTER_ID,
            PubliclyAccessible=False,
            Tags=HR_TAGS,
        )
    _wait_hr_instance_available(HR_DB_INSTANCE_ID)

    info = {
        "hr_aurora_cluster_id": HR_DB_CLUSTER_ID,
        "hr_aurora_cluster_arn": cluster_arn,
        "hr_aurora_secret_arn": secret_arn,
        "hr_aurora_database": HR_DB_NAME,
        "hr_aurora_instance_id": HR_DB_INSTANCE_ID,
        "hr_advisor_model_id": HR_DEFAULT_MODEL_ID,
    }
    save_config(**info)
    logger.info("✓ Aurora ready: %s", cluster_arn)
    return info


def _hr_exec_sql(cluster_arn: str, secret_arn: str, sql: str) -> Dict[str, Any]:
    return rds_data.execute_statement(
        resourceArn=cluster_arn,
        secretArn=secret_arn,
        database=HR_DB_NAME,
        sql=sql.rstrip(";"),
    )


def _hr_batch_insert(
    cluster_arn: str,
    secret_arn: str,
    sql: str,
    parameter_sets: List[List[Dict[str, Any]]],
    chunk: int = 50,
) -> None:
    for i in range(0, len(parameter_sets), chunk):
        part = parameter_sets[i : i + chunk]
        rds_data.batch_execute_statement(
            resourceArn=cluster_arn,
            secretArn=secret_arn,
            database=HR_DB_NAME,
            sql=sql,
            parameterSets=part,
        )
        logger.info("  Inserted rows %s–%s", i + 1, i + len(part))


def _load_hr_sample_data(db: Dict[str, str]) -> None:
    logger.info("HR Advisor [3/4] Creating employees table and loading %s", HR_CSV_PATH.name)
    if not HR_CSV_PATH.is_file():
        raise FileNotFoundError(f"CSV not found: {HR_CSV_PATH}")

    cluster_arn = db["hr_aurora_cluster_arn"]
    secret_arn = db["hr_aurora_secret_arn"]
    ddl = """
    CREATE TABLE IF NOT EXISTS employees (
        emp_id      VARCHAR(32) PRIMARY KEY,
        name        VARCHAR(100) NOT NULL,
        gender      VARCHAR(10),
        birth_date  DATE,
        address     VARCHAR(255),
        department  VARCHAR(100),
        job_title   VARCHAR(100),
        job_grade   VARCHAR(50),
        hire_date   DATE,
        email       VARCHAR(255),
        phone       VARCHAR(50)
    )
    """
    last_err: Optional[Exception] = None
    for attempt_n in range(1, 13):
        try:
            _hr_exec_sql(cluster_arn, secret_arn, ddl)
            last_err = None
            break
        except ClientError as e:
            last_err = e
            logger.warning("  Data API not ready (attempt %s/12): %s", attempt_n, e)
            time.sleep(15)
    if last_err:
        raise last_err

    count_resp = _hr_exec_sql(cluster_arn, secret_arn, "SELECT COUNT(*) FROM employees")
    existing = int(
        (count_resp.get("records") or [[{"longValue": 0}]])[0][0].get("longValue", 0)
    )
    if existing > 0:
        logger.warning("employees 테이블에 이미 %s행이 있어 CSV 적재를 건너뜁니다", existing)
        return

    insert_sql = (
        "INSERT INTO employees "
        "(emp_id, name, gender, birth_date, address, department, "
        "job_title, job_grade, hire_date, email, phone) "
        "VALUES (:emp_id, :name, :gender, :birth_date, :address, :department, "
        ":job_title, :job_grade, :hire_date, :email, :phone)"
    )
    parameter_sets: List[List[Dict[str, Any]]] = []
    with HR_CSV_PATH.open(newline="", encoding="utf-8-sig") as f:
        for row in csv.DictReader(f):
            parameter_sets.append([
                {"name": "emp_id", "value": {"stringValue": row["emp_id"].strip()}},
                {"name": "name", "value": {"stringValue": row["name"].strip()}},
                {"name": "gender", "value": {"stringValue": row["gender"].strip()}},
                {
                    "name": "birth_date",
                    "value": {"stringValue": row["birth_date"].strip()},
                    "typeHint": "DATE",
                },
                {"name": "address", "value": {"stringValue": row["address"].strip()}},
                {"name": "department", "value": {"stringValue": row["department"].strip()}},
                {"name": "job_title", "value": {"stringValue": row["job_title"].strip()}},
                {"name": "job_grade", "value": {"stringValue": row["job_grade"].strip()}},
                {
                    "name": "hire_date",
                    "value": {"stringValue": row["hire_date"].strip()},
                    "typeHint": "DATE",
                },
                {"name": "email", "value": {"stringValue": row["email"].strip()}},
                {"name": "phone", "value": {"stringValue": row["phone"].strip()}},
            ])

    _hr_batch_insert(cluster_arn, secret_arn, insert_sql, parameter_sets)
    verify = _hr_exec_sql(cluster_arn, secret_arn, "SELECT COUNT(*) FROM employees")
    total = int((verify.get("records") or [[{"longValue": 0}]])[0][0].get("longValue", 0))
    logger.info("✓ Loaded %s employee rows", total)
    save_config(hr_aurora_row_count=total)


def _load_hr_advisor_installer():
    path = HR_MCP_DIR / "installer.py"
    if not path.is_file():
        raise RuntimeError(f"hr-advisor installer not found: {path}")
    spec = importlib.util.spec_from_file_location("hr_advisor_installer", path)
    if spec is None or spec.loader is None:
        raise RuntimeError(f"Failed to load installer module: {path}")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def _deploy_hr_advisor_mcp(*, skip_docker: bool = False) -> Dict[str, str]:
    """IAM → Docker/ECR → AgentCore Runtime via runtime/hr-advisor/installer.py."""
    logger.info("HR Advisor [4/4] Deploying MCP via runtime/hr-advisor/installer.py")
    installer = _load_hr_advisor_installer()
    argv: List[str] = []
    if skip_docker:
        argv.append("--skip-docker-build")
    rc = installer.main(argv)
    if rc != 0:
        raise RuntimeError(f"hr-advisor/installer.py failed with exit code {rc}")

    cfg = load_config()
    hr_cfg: Dict[str, Any] = {}
    if HR_CONFIG_PATH.is_file():
        try:
            hr_cfg = json.loads(HR_CONFIG_PATH.read_text(encoding="utf-8"))
        except json.JSONDecodeError:
            hr_cfg = {}

    agent_runtime_arn = (
        hr_cfg.get("agent_runtime_arn")
        or hr_cfg.get("hr_advisor_mcp_runtime_arn")
        or cfg.get("hr_advisor_mcp_runtime_arn")
    )
    mcp_url = (
        hr_cfg.get("hr_advisor_mcp_url")
        or hr_cfg.get("mcp_url")
        or cfg.get("hr_advisor_mcp_url")
    )
    role_arn = (
        hr_cfg.get("agent_runtime_role")
        or hr_cfg.get("hr_advisor_mcp_role")
        or cfg.get("hr_advisor_mcp_role")
    )
    repository = (
        hr_cfg.get("ecr_repository")
        or hr_cfg.get("hr_advisor_mcp_ecr_repository")
        or cfg.get("hr_advisor_mcp_ecr_repository")
        or "hr_advisor"
    )
    image_tag = (
        hr_cfg.get("latest_image_tag")
        or hr_cfg.get("hr_advisor_mcp_image_tag")
        or cfg.get("hr_advisor_mcp_image_tag")
    )
    if not agent_runtime_arn or not mcp_url:
        raise RuntimeError(
            "hr-advisor/installer.py finished but runtime ARN / MCP URL are missing"
        )

    info = {
        "agent_runtime_arn": agent_runtime_arn,
        "hr_advisor_mcp_runtime_arn": agent_runtime_arn,
        "hr_advisor_mcp_url": mcp_url,
        "hr_advisor_mcp_role": role_arn,
        "hr_advisor_mcp_ecr_repository": repository,
        "hr_advisor_mcp_image_tag": image_tag,
    }
    save_config(**{k: v for k, v in info.items() if k.startswith("hr_") and v})
    logger.info("✓ HR Advisor MCP Runtime: %s", agent_runtime_arn)
    return info


def _find_gateway_target(gateway_id: str, target_name: str) -> Optional[Dict[str, Any]]:
    for target in agentcore.list_gateway_targets(gatewayIdentifier=gateway_id).get("items") or []:
        if target.get("name") == target_name:
            return target
    return None


def _wait_gateway_target_ready(gateway_id: str, target_id: str, timeout: int = 600) -> None:
    deadline = time.time() + timeout
    while time.time() < deadline:
        target = agentcore.get_gateway_target(
            gatewayIdentifier=gateway_id, targetId=target_id
        )
        status = target.get("status", "")
        if status == "READY":
            logger.info("  Gateway target ready: %s", target_id)
            return
        if status.endswith("FAILED") or status.endswith("UNSUCCESSFUL"):
            raise RuntimeError(
                f"Gateway target {target_id} terminal status: {status} "
                f"reasons={target.get('statusReasons')}"
            )
        logger.info("  Waiting for gateway target %s: %s", target_id, status)
        time.sleep(8)
    raise TimeoutError(f"Timed out waiting for gateway target {target_id}")


def _put_hr_runtime_resource_policy(agent_runtime_arn: str, gateway_role_arn: str) -> None:
    harness_role_arn = f"arn:aws:iam::{account_id}:role/role-harness-for-{project_name}-{region}"
    principals = [gateway_role_arn]
    try:
        iam.get_role(RoleName=harness_role_arn.rsplit("/", 1)[-1])
        principals.append(harness_role_arn)
    except ClientError:
        pass
    policy = {
        "Version": "2012-10-17",
        "Statement": [{
            "Sid": "AllowInvokeFromGatewayAndHarness",
            "Effect": "Allow",
            "Principal": {"AWS": principals if len(principals) > 1 else principals[0]},
            "Action": [
                "bedrock-agentcore:InvokeAgentRuntime",
                "bedrock-agentcore:InvokeAgentRuntimeForUser",
            ],
            "Resource": agent_runtime_arn,
        }],
    }
    try:
        agentcore.put_resource_policy(
            resourceArn=agent_runtime_arn,
            policy=json.dumps(policy),
        )
        logger.info("  ✓ Resource policy set on MCP Runtime")
    except ClientError as e:
        logger.warning("  Could not put resource policy on MCP Runtime: %s", e)


def _attach_hr_gateway_target(gateway_id: str, mcp_url: str) -> str:
    target_configuration = {"mcp": {"mcpServer": {"endpoint": mcp_url}}}
    credential_provider_configurations = [{
        "credentialProviderType": "GATEWAY_IAM_ROLE",
        "credentialProvider": {
            "iamCredentialProvider": {
                "service": "bedrock-agentcore",
                "region": region,
            }
        },
    }]

    last_error: Optional[Exception] = None
    target_id: Optional[str] = None
    for attempt_n in range(1, 4):
        existing = _find_gateway_target(gateway_id, HR_GATEWAY_TARGET_NAME)
        target_id = existing.get("targetId") if existing else None
        if existing and existing.get("status") == "FAILED" and target_id:
            logger.warning(
                "  Gateway target FAILED (attempt %s); deleting before recreate",
                attempt_n,
            )
            agentcore.delete_gateway_target(
                gatewayIdentifier=gateway_id, targetId=target_id
            )
            for _ in range(60):
                try:
                    agentcore.get_gateway_target(
                        gatewayIdentifier=gateway_id, targetId=target_id
                    )
                    time.sleep(5)
                except ClientError as e:
                    if e.response["Error"]["Code"] == "ResourceNotFoundException":
                        break
                    raise
            target_id = None
            time.sleep(10)

        try:
            if not target_id:
                logger.info(
                    "  Creating gateway target '%s' → %s",
                    HR_GATEWAY_TARGET_NAME,
                    mcp_url,
                )
                created = agentcore.create_gateway_target(
                    gatewayIdentifier=gateway_id,
                    name=HR_GATEWAY_TARGET_NAME,
                    description="AgentCore Runtime MCP (HR Advisor / Aurora text-to-SQL)",
                    targetConfiguration=target_configuration,
                    credentialProviderConfigurations=credential_provider_configurations,
                )
                target_id = created["targetId"]
            else:
                logger.info("  Updating gateway target %s", target_id)
                agentcore.update_gateway_target(
                    gatewayIdentifier=gateway_id,
                    targetId=target_id,
                    name=HR_GATEWAY_TARGET_NAME,
                    description="AgentCore Runtime MCP (HR Advisor / Aurora text-to-SQL)",
                    targetConfiguration=target_configuration,
                    credentialProviderConfigurations=credential_provider_configurations,
                )
            _wait_gateway_target_ready(gateway_id, target_id)
            last_error = None
            break
        except Exception as e:
            last_error = e
            logger.warning("  Gateway target attempt %s failed: %s", attempt_n, e)
            time.sleep(20)

    if last_error or not target_id:
        raise RuntimeError(f"Failed to attach gateway target: {last_error}")

    try:
        agentcore.synchronize_gateway_targets(
            gatewayIdentifier=gateway_id, targetIdList=[target_id]
        )
        _wait_gateway_target_ready(gateway_id, target_id)
    except ClientError as e:
        logger.warning("  synchronize_gateway_targets: %s", e)
    return target_id


def _ensure_hr_gateway_target(mcp_info: Dict[str, str]) -> Dict[str, str]:
    logger.info("HR Advisor: attaching MCP to gw-ai-portal")
    cfg = load_config()
    gateway_id = cfg.get("gateway_id")
    if not gateway_id:
        raise RuntimeError(
            "config.json 에 gateway_id 가 없습니다. "
            "`python installer.py --gateway-only` 를 먼저 실행하세요."
        )

    gateway_role_arn = iam.get_role(RoleName=gateway_role_name(region))["Role"]["Arn"]
    _put_hr_runtime_resource_policy(mcp_info["agent_runtime_arn"], gateway_role_arn)
    target_id = _attach_hr_gateway_target(gateway_id, mcp_info["hr_advisor_mcp_url"])
    info = {"hr_advisor_mcp_gateway_target_id": target_id}
    save_config(**info)
    logger.info("✓ Gateway target ready: %s", target_id)
    return info


def ensure_hr_advisor(*, skip_docker: bool = False) -> Dict[str, str]:
    """Aurora HR DB + hr-advisor MCP Runtime + `gw-ai-portal` target.

    MCP 배포는 `runtime/hr-advisor/installer.py` 에 위임한다.
    VPC(`vpc_id`)와 gateway(`gateway_id`)가 config.json 에 있어야 한다.
    """
    cfg = load_config()
    if not cfg.get("vpc_id"):
        raise RuntimeError("vpc_id 가 없습니다. VPC 를 먼저 구성하세요 (전체 설치 또는 create_vpc).")
    if not cfg.get("gateway_id"):
        raise RuntimeError(
            "gateway_id 가 없습니다. `python installer.py --gateway-only` 를 먼저 실행하세요."
        )
    logger.info("HR Advisor: Aurora + runtime/hr-advisor/installer.py → gw-ai-portal target")
    net = _ensure_hr_db_network(cfg)
    db = _ensure_hr_aurora_cluster(net)
    _load_hr_sample_data(db)
    mcp_info = _deploy_hr_advisor_mcp(skip_docker=skip_docker)
    target_info = _ensure_hr_gateway_target(mcp_info)
    mcp_info.update(target_info)
    return mcp_info


# ── 1d-2. Cognito (Gateway JWT 인증의 IdP) ──────────────────────────────────
# 사용자가 포털·MCP 에서 Cognito Hosted UI → Entra 로그인하면 federated 사용자가 등록되고 Cognito 가 JWT 를 발급한다.
# Gateway(CUSTOM_JWT)는 Cognito 의 discovery URL 로 토큰을 검증한다. 액세스 토큰은 최대 24시간이라 만료 없는 JWT 는 없고,
# 대신 리프레시 토큰(최대 10년)으로 새 액세스 토큰을 받는다.
COGNITO_REGION = "us-east-1"                               # 사용자 풀 리전(포털 JWT Gateway 와 별개)
COGNITO_POOL_NAME = f"{project_name}-users"
COGNITO_CLIENT_NAME = f"{project_name}-mcp-client"
ACCESS_TOKEN_HOURS = 24                                    # 액세스 토큰 최대(86400초)
REFRESH_TOKEN_DAYS = 3650                                  # 리프레시 토큰 최대(315360000초 ≈ 10년)


def cognito_pool_params() -> Dict[str, Any]:
    """사용자 풀. 로그인은 이메일, 가입은 관리자(포털)만 — 셀프 가입을 막는다."""
    return dict(PoolName=COGNITO_POOL_NAME, UsernameAttributes=["email"], AutoVerifiedAttributes=["email"],
                AdminCreateUserConfig={"AllowAdminCreateUserOnly": True},
                Schema=[{"Name": "email", "AttributeDataType": "String", "Required": True, "Mutable": True}],
                UserPoolTags={"Project": project_name})


def cognito_client_params(pool_id: str) -> Dict[str, Any]:
    """앱 클라이언트(시크릿 없음). 포털·MCP 모두 Cognito Hosted UI → Entra OIDC federation.
    액세스/리프레시 토큰은 OAuth code+PKCE 로 받고, 포털이 refresh 로 MCP access JWT 를 재발급한다.
    토큰 수명: 액세스 24시간, 리프레시 약 10년."""
    return dict(
        UserPoolId=pool_id, ClientName=COGNITO_CLIENT_NAME, GenerateSecret=False,
        AccessTokenValidity=ACCESS_TOKEN_HOURS, IdTokenValidity=ACCESS_TOKEN_HOURS, RefreshTokenValidity=REFRESH_TOKEN_DAYS,
        TokenValidityUnits={"AccessToken": "hours", "IdToken": "hours", "RefreshToken": "days"},
        # REFRESH: 포털 Hosted UI 로그인 후 MCP access JWT 재발급.
        # ADMIN_USER_PASSWORD: add_user.sh 등 서비스/수동 계정용(사람 계정은 Entra federation).
        ExplicitAuthFlows=["ALLOW_REFRESH_TOKEN_AUTH", "ALLOW_ADMIN_USER_PASSWORD_AUTH"],
        EnableTokenRevocation=True,                      # 승인 취소 시 리프레시 토큰을 폐기할 수 있다
        PreventUserExistenceErrors="ENABLED")


MCP_CALLBACK_PORT = 8484
ENTRA_IDP_NAME = "EntraID"


def _portal_origins_for_oauth() -> List[str]:
    """로컬·배포 오리진을 모두 모은다. .env PORTAL_ORIGIN 이 localhost 여도 sharing_url 은 빠지지 않게 한다."""
    cfg = load_config()
    seen: set[str] = set()
    out: List[str] = []
    for raw in (read_env_file("PORTAL_ORIGIN"), cfg.get("sharing_url"), cfg.get("approval_link_base")):
        origin = (raw or "").strip().rstrip("/")
        if not origin or origin in seen:
            continue
        if origin.startswith("https://") or origin.startswith("http://localhost"):
            seen.add(origin)
            out.append(origin)
    return out


def _portal_callback_urls() -> List[str]:
    """포털 Hosted UI 콜백 + Claude Code/로컬 MCP OAuth 콜백."""
    urls = [f"http://localhost:{MCP_CALLBACK_PORT}/callback",
            "http://localhost:8501/api/auth/callback"]
    for origin in _portal_origins_for_oauth():
        cb = f"{origin}/api/auth/callback"
        if cb not in urls:
            urls.append(cb)
    return urls


def _portal_logout_urls() -> List[str]:
    urls = ["http://localhost:8501/"]
    for origin in _portal_origins_for_oauth():
        logout = f"{origin}/"
        if logout not in urls and origin not in urls:
            urls.append(logout)
    return urls


def cognito_oauth_params() -> Dict[str, Any]:
    """포털 로그인·Claude Code MCP OAuth(authorization code + PKCE)용. IdP 는 EntraID."""
    return dict(SupportedIdentityProviders=["COGNITO", ENTRA_IDP_NAME], AllowedOAuthFlowsUserPoolClient=True,
                AllowedOAuthFlows=["code"], AllowedOAuthScopes=["openid", "email", "profile"],
                CallbackURLs=_portal_callback_urls(), LogoutURLs=_portal_logout_urls())


def ensure_entra_idp(cg: Any, pool_id: str) -> None:
    """Cognito 에 Microsoft Entra ID 를 OIDC IdP 로 둔다. 시크릿은 .env 에서만 읽고 로그에 남기지 않는다.
    Azure App Registration Redirect URI 에 Cognito .../oauth2/idpresponse 를 등록해야 한다."""
    cid = read_env_file("ENTRA_CLIENT_ID")
    secret = read_env_file("ENTRA_CLIENT_SECRET")
    issuer = read_env_file("ENTRA_OIDC_ISSUER")
    scopes = read_env_file("ENTRA_AUTHORIZE_SCOPES") or "openid email profile"
    if not cid or not secret or not issuer:
        raise RuntimeError(
            "ENTRA_CLIENT_ID / ENTRA_CLIENT_SECRET / ENTRA_OIDC_ISSUER 가 .env 에 필요합니다 "
            "(예: https://login.microsoftonline.com/<tenant-id>/v2.0)")
    params = dict(
        UserPoolId=pool_id, ProviderName=ENTRA_IDP_NAME,
        ProviderDetails={
            "client_id": cid, "client_secret": secret, "authorize_scopes": scopes,
            "oidc_issuer": issuer, "attributes_request_method": "GET",
        },
        AttributeMapping={"email": "email", "username": "sub", "name": "name"})
    try:
        cg.create_identity_provider(ProviderType="OIDC", **params)
        logger.info("Created Entra ID OIDC identity provider")
    except ClientError as e:
        if e.response["Error"]["Code"] != "DuplicateProviderException":
            raise
        cg.update_identity_provider(**params)
        logger.info("Entra ID identity provider exists (설정 갱신)")


def remove_google_idp(cg: Any, pool_id: str) -> None:
    """앱 클라이언트가 Entra 만 쓰도록 전환된 뒤 레거시 Google IdP 를 제거한다."""
    try:
        cg.delete_identity_provider(UserPoolId=pool_id, ProviderName="Google")
        logger.info("Removed legacy Google identity provider")
    except ClientError as e:
        if e.response["Error"]["Code"] not in ("ResourceNotFoundException", "InvalidParameterException"):
            logger.warning("Google IdP 삭제 건너뜀: %s", e.response["Error"].get("Code"))


def cognito_domain_prefix() -> str:
    """Hosted UI 도메인 prefix. 계정별로 유일해야 해서 account_id 를 붙인다."""
    return f"{project_name}-{account_id}"


def ensure_cognito_domain(cg: Any, pool_id: str) -> str:
    """Claude Code OAuth 에 필요한 Cognito Hosted UI 도메인을 만든다.

    도메인이 없으면 OIDC discovery 가 cognito-idp…/authorize 를 가리키고, 그 URL 은
    BadRequest("The server did not understand the operation…") 를 반환한다.
    정상 authorize 는 https://<prefix>.auth.<region>.amazoncognito.com/oauth2/authorize.
    """
    prefix = cognito_domain_prefix()
    desc = cg.describe_user_pool(UserPoolId=pool_id)["UserPool"]
    existing = desc.get("Domain") or ""
    if existing:
        if existing != prefix:
            logger.warning("Cognito domain already set: %s (기대 prefix %s). 기존 도메인을 씁니다", existing, prefix)
        else:
            logger.warning("Cognito domain exists: %s", existing)
        return existing
    try:
        cg.create_user_pool_domain(Domain=prefix, UserPoolId=pool_id)
        logger.info("Created Cognito domain: %s", prefix)
    except ClientError as e:
        code = e.response["Error"]["Code"]
        # 다른 풀/계정이 같은 prefix 를 쓰면 InvalidParameterException. 이미 이 풀에 붙어 있으면 무시.
        if code not in ("InvalidParameterException", "ResourceConflictException"):
            raise
        again = cg.describe_user_pool(UserPoolId=pool_id)["UserPool"].get("Domain") or ""
        if again:
            logger.warning("Cognito domain race/exists: %s", again)
            return again
        raise RuntimeError(f"Cognito domain '{prefix}' 를 만들 수 없습니다: {e.response['Error'].get('Message', e)}") from e
    # ACTIVE 될 때까지 잠깐 기다린다(없으면 authorize 가 잠시 404/BadRequest 일 수 있다)
    for _ in range(30):
        st = cg.describe_user_pool_domain(Domain=prefix).get("DomainDescription", {}).get("Status")
        if st == "ACTIVE":
            break
        time.sleep(2)
    else:
        logger.warning("Cognito domain %s 가 아직 ACTIVE 가 아닙니다(Status=%s). 잠시 후 다시 시도하세요", prefix, st)
    return prefix


def ensure_cognito() -> Dict[str, str]:
    """사용자 풀 + Hosted UI 도메인 + Entra OIDC IdP + 앱 클라이언트. 이미 있으면 재사용한다(앱 클라이언트 설정은 코드와 맞춘다).
    로그인은 Cognito → Entra federation. 사용 승인은 Cognito 그룹이 아니라 포털이 MCP 항목에 기록한 승인자 목록(이메일)으로 판단한다."""
    cg = session.client("cognito-idp", region_name=COGNITO_REGION)
    logger.info("[1d-2] Cognito user pool '%s' in %s", COGNITO_POOL_NAME, COGNITO_REGION)
    pool = next((p for p in cg.list_user_pools(MaxResults=60)["UserPools"] if p["Name"] == COGNITO_POOL_NAME), None)
    if pool:
        pool_id = pool["Id"]
        logger.warning("User pool exists: %s", pool_id)
    else:
        pool_id = cg.create_user_pool(**cognito_pool_params())["UserPool"]["Id"]
        logger.info("Created user pool: %s", pool_id)
    domain_prefix = ensure_cognito_domain(cg, pool_id)
    hosted = f"{domain_prefix}.auth.{COGNITO_REGION}.amazoncognito.com"
    idp_redirect = f"https://{hosted}/oauth2/idpresponse"
    ensure_entra_idp(cg, pool_id)
    cl = next((c for c in cg.list_user_pool_clients(UserPoolId=pool_id, MaxResults=60)["UserPoolClients"]
               if c["ClientName"] == COGNITO_CLIENT_NAME), None)
    if cl:
        client_id = cl["ClientId"]
        params = cognito_client_params(pool_id); params.pop("GenerateSecret"); params["ClientId"] = client_id
        params.update(cognito_oauth_params())
        cg.update_user_pool_client(**params)
        logger.warning("App client exists: %s (설정 갱신)", client_id)
    else:
        client_id = cg.create_user_pool_client(**cognito_client_params(pool_id), **cognito_oauth_params())["UserPoolClient"]["ClientId"]
        logger.info("Created app client: %s", client_id)
    remove_google_idp(cg, pool_id)
    issuer = f"https://cognito-idp.{COGNITO_REGION}.amazonaws.com/{pool_id}"
    info = {"cognito_user_pool_id": pool_id, "cognito_client_id": client_id, "cognito_region": COGNITO_REGION,
            "cognito_discovery_url": f"{issuer}/.well-known/openid-configuration",
            "cognito_issuer_url": issuer,
            "cognito_domain": hosted, "cognito_domain_prefix": domain_prefix,
            "cognito_idp_redirect_uri": idp_redirect}
    save_config(**info)
    logger.info("✓ Cognito ready: %s (Hosted UI %s)", info["cognito_discovery_url"], hosted)
    logger.info("  Entra App Registration Redirect URI 에 추가: %s", idp_redirect)
    return info


# ── 1e. 영구 저장소 (DynamoDB) ──────────────────────────────────────────
DDB_TABLE = project_name                    # 테이블 이름 = 프로젝트 이름
PLAYGROUND_DDB_TABLE = f"{project_name}-playground"      # Playground(/playground) 대화 저장소. 포털 본 테이블과 분리한다


def _create_table(ddb: Any, name: str) -> str:
    """온디맨드 테이블(pk/sk) 하나를 만들고 삭제 보호·PITR 을 켠다. 이미 있으면 그대로 두고 ARN 을 돌려준다."""
    try:
        desc = ddb.describe_table(TableName=name)["Table"]
        logger.warning("DynamoDB table exists: %s (%s)", name, desc["TableStatus"])
    except ClientError as e:
        if e.response["Error"]["Code"] != "ResourceNotFoundException":
            raise
        ddb.create_table(TableName=name, BillingMode="PAY_PER_REQUEST", DeletionProtectionEnabled=True,
                         KeySchema=[{"AttributeName": "pk", "KeyType": "HASH"}, {"AttributeName": "sk", "KeyType": "RANGE"}],
                         AttributeDefinitions=[{"AttributeName": "pk", "AttributeType": "S"}, {"AttributeName": "sk", "AttributeType": "S"}],
                         Tags=TAGS)
        logger.info("Created DynamoDB table %s", name)
    ddb.get_waiter("table_exists").wait(TableName=name)
    try:
        ddb.update_continuous_backups(TableName=name, PointInTimeRecoverySpecification={"PointInTimeRecoveryEnabled": True})
    except ClientError as e:
        logger.warning("PITR not enabled: %s", e.response["Error"]["Code"])
    return ddb.describe_table(TableName=name)["Table"]["TableArn"]


def ensure_table() -> str:
    """포털 데이터(등록 항목·등록자·로그인 기록·설정) 저장소 + Playground 대화 저장소. 컨테이너 DB 와 달리 재배포해도 유지된다.

    온디맨드(요청당 과금)라 이 규모에서는 월 비용이 거의 없고, 삭제 보호와 PITR(35일 복구)을 켠다.
    """
    ddb = session.client("dynamodb")
    arn = _create_table(ddb, DDB_TABLE)
    pg_arn = _create_table(ddb, PLAYGROUND_DDB_TABLE)
    save_config(ddb_table=DDB_TABLE, ddb_table_arn=arn, playground_ddb_table=PLAYGROUND_DDB_TABLE, playground_ddb_table_arn=pg_arn)
    return arn


# ── 2. Secrets ──────────────────────────────────────────────────────
def ensure_storage_bucket() -> str:
    """Skill zip 저장소. skills/{user-id}/{skill 이름}/skill.zip 로 올린다. agentic-work 의 버킷 설정(공개 차단·CORS·버저닝)을 따른다."""
    try:
        s3.head_bucket(Bucket=BUCKET_NAME)
    except ClientError as e:
        if e.response["Error"]["Code"] not in ("404", "NoSuchBucket", "NotFound"):
            raise
        kw: Dict[str, Any] = {"Bucket": BUCKET_NAME}
        if region != "us-east-1":
            kw["CreateBucketConfiguration"] = {"LocationConstraint": region}
        s3.create_bucket(**kw)
        logger.info("Created bucket %s", BUCKET_NAME)
    s3.put_public_access_block(Bucket=BUCKET_NAME, PublicAccessBlockConfiguration={
        "BlockPublicAcls": True, "IgnorePublicAcls": True, "BlockPublicPolicy": True, "RestrictPublicBuckets": True})
    s3.put_bucket_versioning(Bucket=BUCKET_NAME, VersioningConfiguration={"Status": "Enabled"})   # Object version 으로 고정 가능
    s3.put_bucket_encryption(Bucket=BUCKET_NAME, ServerSideEncryptionConfiguration={"Rules": [
        {"ApplyServerSideEncryptionByDefault": {"SSEAlgorithm": "AES256"}}]})
    s3.put_bucket_tagging(Bucket=BUCKET_NAME, Tagging={"TagSet": TAGS})
    s3.put_object(Bucket=BUCKET_NAME, Key="skills/", Body=b"")
    save_config(storage_bucket=BUCKET_NAME)
    logger.info("✓ S3 bucket %s", BUCKET_NAME)
    return BUCKET_NAME


def ensure_log_pipeline() -> Dict[str, str]:
    """MCP 요청 로그 저장·조회 파이프라인.

    Firehose(동적 파티셔닝) → s3://<bucket>/logs/kind=mcp/target=<gateway-id>/dt=YYYY-MM-DD/*.json.gz (JSON Lines, gzip)
    → Glue 테이블 request_logs(파티션 프로젝션이라 크롤러·MSCK 불필요) → Athena 워크그룹(스캔 상한·결과 자동 만료).
    logs/ 는 90일 뒤 만료한다. ensure_storage_bucket() 이후에 호출한다.
    """
    logger.info("[logs] Firehose / Glue / Athena")
    ensure_storage_bucket()
    bucket_arn = f"arn:aws:s3:::{BUCKET_NAME}"
    trust = {"Version": "2012-10-17", "Statement": [{"Effect": "Allow", "Principal": {"Service": "firehose.amazonaws.com"},
                                                      "Action": "sts:AssumeRole", "Condition": {"StringEquals": {"sts:ExternalId": account_id}}}]}
    try:
        role_arn = iam.get_role(RoleName=LOG_FIREHOSE_ROLE)["Role"]["Arn"]
    except ClientError as e:
        if e.response["Error"]["Code"] != "NoSuchEntity":
            raise
        role_arn = iam.create_role(RoleName=LOG_FIREHOSE_ROLE, AssumeRolePolicyDocument=json.dumps(trust), Tags=TAGS,
                                   Description="Firehose delivery role for ai-portal request logs")["Role"]["Arn"]
        logger.info("Created role %s", LOG_FIREHOSE_ROLE)
    iam.put_role_policy(RoleName=LOG_FIREHOSE_ROLE, PolicyName="deliver-logs", PolicyDocument=json.dumps({
        "Version": "2012-10-17", "Statement": [
            {"Effect": "Allow", "Resource": [bucket_arn, f"{bucket_arn}/logs/*"],
             "Action": ["s3:AbortMultipartUpload", "s3:GetBucketLocation", "s3:GetObject", "s3:ListBucket",
                        "s3:ListBucketMultipartUploads", "s3:PutObject"]}]}))
    # 보존: logs/ 와 Athena 결과(athena-results/)만 만료한다. skills/ 는 건드리지 않는다
    rules = [
        {"ID": "expire-request-logs", "Status": "Enabled", "Filter": {"Prefix": "logs/"},
         "Expiration": {"Days": LOG_RETENTION_DAYS}, "NoncurrentVersionExpiration": {"NoncurrentDays": 1},
         "AbortIncompleteMultipartUpload": {"DaysAfterInitiation": 1}},
        {"ID": "expire-athena-results", "Status": "Enabled", "Filter": {"Prefix": "athena-results/"},
         "Expiration": {"Days": 7}, "NoncurrentVersionExpiration": {"NoncurrentDays": 1}},
    ]
    try:
        old = s3.get_bucket_lifecycle_configuration(Bucket=BUCKET_NAME)["Rules"]
    except ClientError:
        old = []
    keep = [r for r in old if r.get("ID") not in {x["ID"] for x in rules}]
    s3.put_bucket_lifecycle_configuration(Bucket=BUCKET_NAME, LifecycleConfiguration={"Rules": keep + rules})

    prefix = ("logs/kind=!{partitionKeyFromQuery:kind}/target=!{partitionKeyFromQuery:target}/dt=!{partitionKeyFromQuery:dt}/")
    cfg = {
        "RoleARN": role_arn, "BucketARN": bucket_arn, "Prefix": prefix,
        "ErrorOutputPrefix": "logs-errors/!{firehose:error-output-type}/dt=!{timestamp:yyyy-MM-dd}/",
        "BufferingHints": {"SizeInMBs": 64, "IntervalInSeconds": 300},       # 동적 파티셔닝 최소 64MB. 5분마다 또는 64MB 마다 파일이 생긴다
        "CompressionFormat": "GZIP",
        "DynamicPartitioningConfiguration": {"Enabled": True, "RetryOptions": {"DurationInSeconds": 300}},
        "ProcessingConfiguration": {"Enabled": True, "Processors": [
            {"Type": "MetadataExtraction", "Parameters": [
                {"ParameterName": "MetadataExtractionQuery", "ParameterValue": "{kind:.kind, target:.target, dt:.dt}"},
                {"ParameterName": "JsonParsingEngine", "ParameterValue": "JQ-1.6"}]},
            {"Type": "AppendDelimiterToRecord", "Parameters": [{"ParameterName": "Delimiter", "ParameterValue": "\\n"}]}]},
    }
    try:
        firehose.describe_delivery_stream(DeliveryStreamName=LOG_STREAM)
        firehose.update_destination(
            DeliveryStreamName=LOG_STREAM,
            CurrentDeliveryStreamVersionId=firehose.describe_delivery_stream(DeliveryStreamName=LOG_STREAM)
            ["DeliveryStreamDescription"]["VersionId"],
            DestinationId=firehose.describe_delivery_stream(DeliveryStreamName=LOG_STREAM)
            ["DeliveryStreamDescription"]["Destinations"][0]["DestinationId"],
            ExtendedS3DestinationUpdate=cfg)
    except ClientError as e:
        if e.response["Error"]["Code"] != "ResourceNotFoundException":
            raise
        for attempt in range(6):                                # 새 역할 전파 대기
            try:
                firehose.create_delivery_stream(DeliveryStreamName=LOG_STREAM, DeliveryStreamType="DirectPut",
                                                ExtendedS3DestinationConfiguration=cfg, Tags=TAGS)
                break
            except ClientError as ce:
                if ce.response["Error"]["Code"] == "InvalidArgumentException" and attempt < 5:
                    time.sleep(10)
                    continue
                raise
        logger.info("Created Firehose stream %s", LOG_STREAM)
    stream_arn = firehose.describe_delivery_stream(DeliveryStreamName=LOG_STREAM)["DeliveryStreamDescription"]["DeliveryStreamARN"]

    # Glue 테이블(파티션 프로젝션): kind 는 enum, target 은 쿼리에서 반드시 지정(injected), dt 는 최근 90일+여유
    try:
        glue.create_database(DatabaseInput={"Name": LOG_GLUE_DB, "Description": f"{project_name} request logs"})
    except ClientError as e:
        if e.response["Error"]["Code"] != "AlreadyExistsException":
            raise
    cols = [("ts", "string"), ("point", "string"), ("rpc_id", "string"), ("req_hash", "string"), ("gateway", "string"),
            ("method", "string"), ("mcp_target", "string"), ("tool", "string"), ("caller", "string"), ("user_email", "string"),
            ("auth", "string"), ("arguments", "string"), ("blocked", "boolean"), ("block_reason", "string"),
            ("status", "int"), ("is_error", "boolean"), ("error_message", "string"), ("resp_bytes", "bigint")]
    table = {
        "Name": LOG_GLUE_TABLE, "TableType": "EXTERNAL_TABLE",
        "PartitionKeys": [{"Name": "kind", "Type": "string"}, {"Name": "target", "Type": "string"}, {"Name": "dt", "Type": "string"}],
        "Parameters": {"classification": "json", "EXTERNAL": "TRUE", "projection.enabled": "true",
                       "projection.kind.type": "enum", "projection.kind.values": "mcp,agent",
                       "projection.target.type": "injected",
                       "projection.dt.type": "date", "projection.dt.format": "yyyy-MM-dd",
                       "projection.dt.range": f"NOW-{LOG_RETENTION_DAYS + 5}DAYS,NOW+1DAYS", "projection.dt.interval": "1",
                       "projection.dt.interval.unit": "DAYS",
                       "storage.location.template": f"s3://{BUCKET_NAME}/logs/kind=${{kind}}/target=${{target}}/dt=${{dt}}/"},
        "StorageDescriptor": {
            "Columns": [{"Name": n, "Type": t} for n, t in cols], "Location": f"s3://{BUCKET_NAME}/logs/",
            "InputFormat": "org.apache.hadoop.mapred.TextInputFormat",
            "OutputFormat": "org.apache.hadoop.hive.ql.io.HiveIgnoreKeyTextOutputFormat",
            "SerdeInfo": {"SerializationLibrary": "org.openx.data.jsonserde.JsonSerDe",
                          "Parameters": {"ignore.malformed.json": "true"}}}}
    try:
        glue.create_table(DatabaseName=LOG_GLUE_DB, TableInput=table)
    except ClientError as e:
        if e.response["Error"]["Code"] != "AlreadyExistsException":
            raise
        glue.update_table(DatabaseName=LOG_GLUE_DB, TableInput=table)

    wg = {"ResultConfiguration": {"OutputLocation": f"s3://{BUCKET_NAME}/athena-results/",
                                  "EncryptionConfiguration": {"EncryptionOption": "SSE_S3"}},
          "EnforceWorkGroupConfiguration": True, "PublishCloudWatchMetricsEnabled": False,
          "BytesScannedCutoffPerQuery": LOG_ATHENA_SCAN_LIMIT}
    try:
        athena.create_work_group(Name=LOG_ATHENA_WORKGROUP, Configuration=wg, Description=f"{project_name} request log queries", Tags=TAGS)
    except ClientError as e:
        if e.response["Error"]["Code"] != "InvalidRequestException":     # 이미 있으면 InvalidRequestException("already created")
            raise
        athena.update_work_group(WorkGroup=LOG_ATHENA_WORKGROUP, ConfigurationUpdates={
            "ResultConfigurationUpdates": wg["ResultConfiguration"], "EnforceWorkGroupConfiguration": True,
            "BytesScannedCutoffPerQuery": LOG_ATHENA_SCAN_LIMIT})
    save_config(log_stream=LOG_STREAM, log_stream_arn=stream_arn, log_glue_database=LOG_GLUE_DB, log_glue_table=LOG_GLUE_TABLE,
                log_athena_workgroup=LOG_ATHENA_WORKGROUP, log_retention_days=LOG_RETENTION_DAYS)
    logger.info("✓ logs: %s → s3://%s/logs/ → Athena %s.%s (workgroup %s, %d일 보존)", LOG_STREAM, BUCKET_NAME, LOG_GLUE_DB,
                LOG_GLUE_TABLE, LOG_ATHENA_WORKGROUP, LOG_RETENTION_DAYS)
    return {"stream": LOG_STREAM, "stream_arn": stream_arn}


def ensure_gateway_body_log_catalog() -> Dict[str, str]:
    """AWSome AI Gateway 본문 로그 S3 를 Athena 로 읽기 위한 Glue 테이블(+설정).

    버킷·Firehose 는 Gateway Terraform(`enable_body_logging`)이 만든다. 여기서는 읽기 카탈로그만.
    파티션은 쓰지 않는다 — 경로는 provider=/client=/dt= 이지만 client 값이 동적이다.
    조회 SQL 이 `"$path" LIKE '%/dt=YYYY-MM-DD/%'` 로 날짜를 좁힌다.
    """
    bucket = gateway_body_log_bucket()
    logger.info("[gateway-body-logs] Glue table %s.%s → s3://%s/", LOG_GLUE_DB, GATEWAY_BODY_LOG_TABLE, bucket)
    try:
        glue.create_database(DatabaseInput={"Name": LOG_GLUE_DB, "Description": f"{project_name} request logs"})
    except ClientError as e:
        if e.response["Error"]["Code"] != "AlreadyExistsException":
            raise

    # 스칼라 메타만 Glue 에 올린다. request_body/response_body 는 nested JSON 이라
    # SerDe 가 깨지기 쉽고 SSE 전문은 커서도 크다 → 목록은 Athena, 전문은 S3 detail API.
    cols = [
        ("request_id", "string"), ("provider", "string"), ("client", "string"),
        ("model_alias", "string"), ("status", "string"), ("is_streaming", "boolean"),
        ("user_id", "string"), ("team_id", "string"), ("sso_subject", "string"),
        ("bedrock_request_id", "string"),
        ("requested_at", "string"), ("completed_at", "string"), ("date", "string"),
        ("schema_version", "int"),
    ]
    table = {
        "Name": GATEWAY_BODY_LOG_TABLE, "TableType": "EXTERNAL_TABLE",
        "Parameters": {
            "classification": "json", "EXTERNAL": "TRUE",
            "compressionType": "gzip",
            "transient_lastDdlTime": str(int(time.time())),
        },
        "StorageDescriptor": {
            "Columns": [{"Name": n, "Type": t} for n, t in cols],
            "Location": f"s3://{bucket}/",
            "InputFormat": "org.apache.hadoop.mapred.TextInputFormat",
            "OutputFormat": "org.apache.hadoop.hive.ql.io.HiveIgnoreKeyTextOutputFormat",
            "SerdeInfo": {
                "SerializationLibrary": "org.openx.data.jsonserde.JsonSerDe",
                "Parameters": {"ignore.malformed.json": "true"},
            },
        },
    }
    try:
        glue.create_table(DatabaseName=LOG_GLUE_DB, TableInput=table)
    except ClientError as e:
        if e.response["Error"]["Code"] != "AlreadyExistsException":
            raise
        glue.update_table(DatabaseName=LOG_GLUE_DB, TableInput=table)

    pool_id = load_config().get("gateway_cognito_user_pool_id") or GATEWAY_COGNITO_USER_POOL_ID
    pool_region = load_config().get("gateway_cognito_region") or GATEWAY_COGNITO_REGION
    save_config(
        gateway_body_log_bucket=bucket,
        gateway_body_log_region=GATEWAY_BODY_LOG_REGION,
        gateway_body_log_glue_table=GATEWAY_BODY_LOG_TABLE,
        gateway_cognito_user_pool_id=pool_id,
        gateway_cognito_region=pool_region,
        log_glue_database=LOG_GLUE_DB,
        log_athena_workgroup=LOG_ATHENA_WORKGROUP,
        log_retention_days=LOG_RETENTION_DAYS,
    )
    logger.info(
        "✓ gateway-body-logs: s3://%s/ → Athena %s.%s (workgroup %s) · Cognito %s/%s",
        bucket, LOG_GLUE_DB, GATEWAY_BODY_LOG_TABLE, LOG_ATHENA_WORKGROUP, pool_region, pool_id,
    )
    return {"bucket": bucket, "table": GATEWAY_BODY_LOG_TABLE}


def ensure_session_secret() -> str:
    name = f"{project_name}/session-signing-key"
    try:
        return secretsmanager.describe_secret(SecretId=name)["ARN"]
    except ClientError as e:
        if e.response["Error"]["Code"] != "ResourceNotFoundException":
            raise
    r = secretsmanager.create_secret(Name=name, SecretString=secrets.token_urlsafe(48), Tags=TAGS)
    logger.info("Created secret %s", name)
    return r["ARN"]


def ensure_gateway_secret() -> Optional[str]:
    """AWSome AI Gateway 키를 Secrets Manager 에 둔다(없으면 프롬프트 테스트만 비활성)."""
    name = f"{project_name}/llm-gateway-key"
    value = read_env_file("LLM_GATEWAY_KEY")
    try:
        arn = secretsmanager.describe_secret(SecretId=name)["ARN"]
        if value:  # .env 의 값이 있으면 항상 최신으로 맞춘다
            secretsmanager.put_secret_value(SecretId=name, SecretString=value)
        return arn
    except ClientError as e:
        if e.response["Error"]["Code"] != "ResourceNotFoundException":
            raise
    if not value:
        logger.warning("LLM_GATEWAY_KEY 가 .env 에 없습니다 — 프롬프트 테스트가 비활성화됩니다")
        return None
    logger.info("Created secret %s", name)
    return secretsmanager.create_secret(Name=name, SecretString=value, Tags=TAGS)["ARN"]


# ── 3. IAM ──────────────────────────────────────────────────────────
ECS_TRUST = {"Version": "2012-10-17", "Statement": [{
    "Effect": "Allow", "Principal": {"Service": "ecs-tasks.amazonaws.com"}, "Action": "sts:AssumeRole",
    "Condition": {"StringEquals": {"aws:SourceAccount": account_id}}}]}


def ensure_role(name: str, managed: Optional[List[str]] = None) -> str:
    try:
        arn = iam.get_role(RoleName=name)["Role"]["Arn"]
    except ClientError as e:
        if e.response["Error"]["Code"] != "NoSuchEntity":
            raise
        arn = iam.create_role(RoleName=name, AssumeRolePolicyDocument=json.dumps(ECS_TRUST), Tags=TAGS)["Role"]["Arn"]
        logger.info("Created role %s", name)
        time.sleep(10)  # IAM propagation
    for p in managed or []:
        iam.attach_role_policy(RoleName=name, PolicyArn=p)
    return arn


def cognito_pool_arn() -> str:
    """task role 이 접근할 Cognito 사용자 풀의 ARN. 풀이 아직 없으면(Cognito 미설치) 어떤 풀과도 일치하지 않는 값으로 둔다."""
    pool_id = load_config().get("cognito_user_pool_id", "")
    return f"arn:aws:cognito-idp:{COGNITO_REGION}:{account_id}:userpool/{pool_id or 'not-installed'}"


def create_ecs_roles(secret_arns: List[str]) -> Dict[str, str]:
    logger.info("[3/8] IAM roles")
    exe = ensure_role(f"role-ecs-execution-for-{project_name}-{region}",
                      ["arn:aws:iam::aws:policy/service-role/AmazonECSTaskExecutionRolePolicy"])
    iam.put_role_policy(RoleName=f"role-ecs-execution-for-{project_name}-{region}", PolicyName="read-session-secret",
                        PolicyDocument=json.dumps({"Version": "2012-10-17", "Statement": [
                            {"Effect": "Allow", "Action": "secretsmanager:GetSecretValue", "Resource": secret_arns}]}))
    task_name = f"role-ecs-task-for-{project_name}-{region}"
    task = ensure_role(task_name)
    iam.put_role_policy(RoleName=task_name, PolicyName="portal-aws-access", PolicyDocument=json.dumps({
        "Version": "2012-10-17", "Statement": [
            {"Sid": "PromptManagement", "Effect": "Allow", "Resource": "*", "Action": [
                "bedrock:CreatePrompt", "bedrock:GetPrompt", "bedrock:UpdatePrompt", "bedrock:DeletePrompt",
                "bedrock:ListPrompts", "bedrock:CreatePromptVersion"]},
            {"Sid": "AgentCoreRead", "Effect": "Allow", "Resource": "*", "Action": [
                "bedrock-agentcore:ListHarnesses", "bedrock-agentcore:GetHarness",
                "bedrock-agentcore:ListAgentRuntimes", "bedrock-agentcore:GetAgentRuntime",
                # MCP 탭: AgentCore Gateway 동기화
                "bedrock-agentcore:ListGateways", "bedrock-agentcore:GetGateway",
                # IAM runtime MCP 테스트 / 승인 프로세스: runtime 을 Gateway 의 target 으로 붙인다
                "bedrock-agentcore:ListGatewayTargets", "bedrock-agentcore:GetGatewayTarget",
                "bedrock-agentcore:CreateGatewayTarget",
                # 승인 불필요로 바꾸거나 Gateway 를 바꿀 때 target 제거
                "bedrock-agentcore:DeleteGatewayTarget",
                # runtime MCP 승인 프로세스: JWT Gateway 를 포털에서 새로 만든다
                "bedrock-agentcore:CreateGateway"]},
            # 에이전트 생성: harness 를 만들고, Gateway 키를 AgentCore Identity 에 저장하며, harness 실행 역할을 넘긴다
            {"Sid": "CreateAgents", "Effect": "Allow", "Resource": "*", "Action": [
                # CreateHarness 에 tags 를 넘기므로 TagResource 도 필요하다(없으면 AccessDenied)
                "bedrock-agentcore:CreateHarness", "bedrock-agentcore:TagResource",
                # harness 는 내부적으로 AgentCore Runtime(+endpoint)을 만들며, 이 호출도 호출자 권한으로 검사된다
                "bedrock-agentcore:CreateAgentRuntime", "bedrock-agentcore:CreateAgentRuntimeEndpoint",
                # harness 는 기본 관리형 메모리도 만든다(CreateMemory 가 호출자 권한으로 검사됨)
                "bedrock-agentcore:CreateMemory", "bedrock-agentcore:GetMemory",
                # 생성자·관리자가 포털에서 에이전트를 지우면 harness 도 함께 지운다(harness 가 만든 runtime·메모리 정리 포함)
                "bedrock-agentcore:DeleteHarness", "bedrock-agentcore:DeleteAgentRuntime",
                "bedrock-agentcore:DeleteAgentRuntimeEndpoint", "bedrock-agentcore:DeleteMemory",
                "bedrock-agentcore:GetApiKeyCredentialProvider",
                "bedrock-agentcore:CreateApiKeyCredentialProvider", "bedrock-agentcore:GetResourceApiKey",
                "bedrock-agentcore:GetWorkloadAccessToken", "bedrock-agentcore:CreateWorkloadIdentity",
                "bedrock-agentcore:GetWorkloadIdentity",
                # harness 삭제 시 내부 runtime 의 workload identity 도 호출자 권한으로 지운다(없으면 DELETE_FAILED)
                "bedrock-agentcore:DeleteWorkloadIdentity",
                "secretsmanager:CreateSecret", "secretsmanager:TagResource"]},
            {"Sid": "PassHarnessRole", "Effect": "Allow", "Action": "iam:PassRole",
             "Resource": [
                 f"arn:aws:iam::{account_id}:role/role-harness-for-{project_name}-{region}",
                 # JWT Gateway 생성 시 설치기가 만든 gateway 서비스 역할을 넘긴다
                 f"arn:aws:iam::{account_id}:role/role-gateway-for-{project_name}-{region}",
             ],
             "Condition": {"StringEquals": {"iam:PassedToService": "bedrock-agentcore.amazonaws.com"}}},
            # Gateway 역할에 InvokeAgentRuntime 정책을 붙여 runtime target 호출을 가능하게 한다
            {"Sid": "GatewayRoleInvokeRuntime", "Effect": "Allow",
             "Action": ["iam:PutRolePolicy", "iam:GetRole"],
             "Resource": [f"arn:aws:iam::{account_id}:role/role-gateway-for-{project_name}-{region}"]},
            # Agent/MCP 테스트: 포털이 harness·runtime 을 호출한다
            {"Sid": "InvokeAgents", "Effect": "Allow", "Resource": "*", "Action": [
                "bedrock-agentcore:InvokeHarness", "bedrock-agentcore:InvokeAgentRuntime",
                "bedrock-agentcore:InvokeAgentRuntimeForUser",
                # Skill 테스트: harness 세션에 Node.js 설치
                "bedrock-agentcore:InvokeAgentRuntimeCommand"]},
            # 화면에서 추가한 관리자 목록, record 별 reviewer, 승인 자동화 정책(Auto-approval/Auto-review)은
            # 재배포로 사라지지 않도록 SSM Parameter Store 에 둔다
            {"Sid": "ApproverStore", "Effect": "Allow", "Action": ["ssm:GetParameter", "ssm:PutParameter"],
             "Resource": [f"arn:aws:ssm:{region}:{account_id}:parameter/{project_name}/admins",
                          f"arn:aws:ssm:{region}:{account_id}:parameter/{project_name}/reviewers",
                          f"arn:aws:ssm:{region}:{account_id}:parameter/{project_name}/policy"]},
            # 영구 저장소: 이 테이블 하나만. Scan 은 통계·검색을 서버에서 집계하기 위한 것(데이터가 작다)
            {"Sid": "PortalTable", "Effect": "Allow", "Resource": [f"arn:aws:dynamodb:{region}:{account_id}:table/{DDB_TABLE}"],
             "Action": ["dynamodb:GetItem", "dynamodb:PutItem", "dynamodb:UpdateItem", "dynamodb:DeleteItem", "dynamodb:Query", "dynamodb:Scan"]},
            # Skill zip 업로드/삭제: skills/ 아래만 허용
            {"Sid": "SkillStorage", "Effect": "Allow", "Resource": [f"arn:aws:s3:::{BUCKET_NAME}/skills/*"],
             "Action": ["s3:PutObject", "s3:GetObject", "s3:GetObjectVersion", "s3:DeleteObject", "s3:DeleteObjectVersion"]},
            {"Sid": "SkillStorageList", "Effect": "Allow", "Resource": [f"arn:aws:s3:::{BUCKET_NAME}"],
             "Action": ["s3:ListBucket", "s3:ListBucketVersions"]},
            # 관리자 «로그 확인»: Athena 로 logs/ 를 조회하고 결과(athena-results/)를 읽는다. 워크그룹·DB 하나로 한정
            {"Sid": "LogQuery", "Effect": "Allow", "Resource": [
                f"arn:aws:athena:{region}:{account_id}:workgroup/{LOG_ATHENA_WORKGROUP}"],
             "Action": ["athena:StartQueryExecution", "athena:GetQueryExecution", "athena:GetQueryResults", "athena:StopQueryExecution"]},
            {"Sid": "LogCatalog", "Effect": "Allow", "Action": ["glue:GetDatabase", "glue:GetTable", "glue:GetPartitions"],
             "Resource": [f"arn:aws:glue:{region}:{account_id}:catalog", f"arn:aws:glue:{region}:{account_id}:database/{LOG_GLUE_DB}",
                          f"arn:aws:glue:{region}:{account_id}:table/{LOG_GLUE_DB}/{LOG_GLUE_TABLE}",
                          f"arn:aws:glue:{region}:{account_id}:table/{LOG_GLUE_DB}/{GATEWAY_BODY_LOG_TABLE}"]},
            {"Sid": "LogRead", "Effect": "Allow", "Action": ["s3:GetObject"],
             "Resource": [f"arn:aws:s3:::{BUCKET_NAME}/logs/*", f"arn:aws:s3:::{BUCKET_NAME}/athena-results/*"]},
            {"Sid": "LogResultWrite", "Effect": "Allow", "Action": ["s3:PutObject", "s3:GetBucketLocation", "s3:ListBucket", "s3:AbortMultipartUpload"],
             "Resource": [f"arn:aws:s3:::{BUCKET_NAME}", f"arn:aws:s3:::{BUCKET_NAME}/athena-results/*"]},
            # Gateway 본문 로그(읽기 전용). 버킷은 ap-northeast-2. Athena 가 cross-region 스캔한다.
            {"Sid": "GatewayBodyLogRead", "Effect": "Allow",
             "Action": ["s3:GetObject", "s3:ListBucket", "s3:GetBucketLocation"],
             "Resource": [
                 f"arn:aws:s3:::{gateway_body_log_bucket()}",
                 f"arn:aws:s3:::{gateway_body_log_bucket()}/*",
             ]},
            # 본문 로그의 sso_subject → 이메일 조인(Gateway Cognito User Pool)
            {"Sid": "GatewayBodyLogCognito", "Effect": "Allow",
             "Resource": [
                 f"arn:aws:cognito-idp:{GATEWAY_COGNITO_REGION}:{account_id}:userpool/"
                 f"{load_config().get('gateway_cognito_user_pool_id') or GATEWAY_COGNITO_USER_POOL_ID}"
             ],
             "Action": ["cognito-idp:ListUsers", "cognito-idp:AdminGetUser"]},
            # Playground 대화 저장소(사용자·agent 별 task 와 메시지). 목록은 Query 로만 읽으므로 Scan 은 주지 않는다
            {"Sid": "PlaygroundTable", "Effect": "Allow", "Resource": [f"arn:aws:dynamodb:{region}:{account_id}:table/{PLAYGROUND_DDB_TABLE}"],
             "Action": ["dynamodb:GetItem", "dynamodb:PutItem", "dynamodb:UpdateItem", "dynamodb:DeleteItem", "dynamodb:BatchWriteItem", "dynamodb:Query"]},
            # MCP 접속 토큰: Entra federated 사용자를 email 로 찾고, gateway 별 사용 승인 그룹을 관리한다.
            # 토큰 발급은 OAuth refresh(클라이언트 InitiateAuth) — AdminInitiateAuth 불필요.
            {"Sid": "McpTokenCognito", "Effect": "Allow", "Resource": [cognito_pool_arn()],
             "Action": ["cognito-idp:ListUsers", "cognito-idp:AdminGetUser",
                        "cognito-idp:AdminAddUserToGroup", "cognito-idp:AdminRemoveUserFromGroup",
                        "cognito-idp:AdminUserGlobalSignOut", "cognito-idp:CreateGroup", "cognito-idp:GetGroup"]},
            # AWS Agent Registry (agent-registry 네임스페이스). BedrockAgentCoreFullAccess 는 포함하지 않는다.
            {"Sid": "RegistryRecords", "Effect": "Allow", "Resource": "*", "Action": [
                "agent-registry:CreateRegistry", "agent-registry:GetRegistry", "agent-registry:ListRegistries",
                "agent-registry:CreateRegistryRecord", "agent-registry:GetRegistryRecord",
                "agent-registry:ListRegistryRecords", "agent-registry:UpdateRegistryRecord",
                "agent-registry:SubmitRegistryRecordForApproval",
                # 관리자 승인/거절/deprecate, 삭제·승인 요청 취소
                "agent-registry:UpdateRegistryRecordStatus", "agent-registry:DeleteRegistryRecord"]},
        ]}))
    return {"execution_role_arn": exe, "task_role_arn": task}


# ── 4. Network ──────────────────────────────────────────────────────
def _name_filter(name: str) -> List[Dict[str, Any]]:
    return [{"Name": "tag:Name", "Values": [name]}]


def create_vpc() -> Dict[str, Any]:
    logger.info("[4/8] VPC / subnets / security groups")
    name = f"vpc-for-{project_name}"
    vpcs = ec2.describe_vpcs(Filters=_name_filter(name))["Vpcs"]
    if vpcs:
        vpc_id = vpcs[0]["VpcId"]
        logger.warning("VPC exists: %s", vpc_id)
    else:
        used = {v["CidrBlock"] for v in ec2.describe_vpcs()["Vpcs"]}
        if VPC_CIDR in used:
            raise RuntimeError(f"CIDR {VPC_CIDR} is already used by another VPC; change VPC_CIDR")
        vpc_id = ec2.create_vpc(CidrBlock=VPC_CIDR, TagSpecifications=[{"ResourceType": "vpc", "Tags": TAGS + [
            {"Key": "Name", "Value": name}]}])["Vpc"]["VpcId"]
        ec2.get_waiter("vpc_available").wait(VpcIds=[vpc_id])
        ec2.modify_vpc_attribute(VpcId=vpc_id, EnableDnsSupport={"Value": True})
        ec2.modify_vpc_attribute(VpcId=vpc_id, EnableDnsHostnames={"Value": True})

    igws = ec2.describe_internet_gateways(Filters=[{"Name": "attachment.vpc-id", "Values": [vpc_id]}])["InternetGateways"]
    if igws:
        igw = igws[0]["InternetGatewayId"]
    else:
        igw = ec2.create_internet_gateway(TagSpecifications=[{"ResourceType": "internet-gateway", "Tags": TAGS}])[
            "InternetGateway"]["InternetGatewayId"]
        ec2.attach_internet_gateway(InternetGatewayId=igw, VpcId=vpc_id)

    azs = [a["ZoneName"] for a in ec2.describe_availability_zones(
        Filters=[{"Name": "state", "Values": ["available"]}])["AvailabilityZones"]][:2]
    subnets: List[str] = []
    for i, az in enumerate(azs):
        sn_name = f"subnet-public-{i + 1}-for-{project_name}"
        found = ec2.describe_subnets(Filters=_name_filter(sn_name) + [{"Name": "vpc-id", "Values": [vpc_id]}])["Subnets"]
        if found:
            subnets.append(found[0]["SubnetId"])
            continue
        sid = ec2.create_subnet(VpcId=vpc_id, AvailabilityZone=az, CidrBlock=f"10.23.{i}.0/24",
                                TagSpecifications=[{"ResourceType": "subnet", "Tags": TAGS + [
                                    {"Key": "Name", "Value": sn_name}]}])["Subnet"]["SubnetId"]
        ec2.modify_subnet_attribute(SubnetId=sid, MapPublicIpOnLaunch={"Value": True})
        subnets.append(sid)

    rt_name = f"rt-public-for-{project_name}"
    rts = ec2.describe_route_tables(Filters=_name_filter(rt_name) + [{"Name": "vpc-id", "Values": [vpc_id]}])["RouteTables"]
    if rts:
        rt = rts[0]["RouteTableId"]
    else:
        rt = ec2.create_route_table(VpcId=vpc_id, TagSpecifications=[{"ResourceType": "route-table", "Tags": TAGS + [
            {"Key": "Name", "Value": rt_name}]}])["RouteTable"]["RouteTableId"]
        ec2.create_route(RouteTableId=rt, DestinationCidrBlock="0.0.0.0/0", GatewayId=igw)
    assoc = {a["SubnetId"] for t in ec2.describe_route_tables(RouteTableIds=[rt])["RouteTables"] for a in t["Associations"]
             if a.get("SubnetId")}
    for sid in subnets:
        if sid not in assoc:
            ec2.associate_route_table(RouteTableId=rt, SubnetId=sid)

    def sg(sg_name: str, desc: str) -> str:      # 주의: 이름이 'sg-' 로 시작하면 AWS 가 거부한다
        f = ec2.describe_security_groups(Filters=[{"Name": "group-name", "Values": [sg_name]},
                                                  {"Name": "vpc-id", "Values": [vpc_id]}])["SecurityGroups"]
        if f:
            return f[0]["GroupId"]
        return ec2.create_security_group(GroupName=sg_name, Description=desc, VpcId=vpc_id, TagSpecifications=[
            {"ResourceType": "security-group", "Tags": TAGS}])["GroupId"]

    alb_sg = sg(f"alb-sg-for-{project_name}", "ALB: CloudFront origin-facing only")
    ecs_sg = sg(f"ecs-sg-for-{project_name}", "ECS tasks: from ALB only")
    # ALB 는 CloudFront origin-facing managed prefix list 에서 오는 80 만 허용
    pl = ec2.describe_managed_prefix_lists(Filters=[
        {"Name": "prefix-list-name", "Values": ["com.amazonaws.global.cloudfront.origin-facing"]}])["PrefixLists"][0]["PrefixListId"]
    for gid, perm in (
        (alb_sg, {"IpProtocol": "tcp", "FromPort": 80, "ToPort": 80, "PrefixListIds": [{"PrefixListId": pl}]}),
        (ecs_sg, {"IpProtocol": "tcp", "FromPort": CONTAINER_PORT, "ToPort": CONTAINER_PORT,
                  "UserIdGroupPairs": [{"GroupId": alb_sg}]}),
    ):
        try:
            ec2.authorize_security_group_ingress(GroupId=gid, IpPermissions=[perm])
        except ClientError as e:
            if e.response["Error"]["Code"] != "InvalidPermission.Duplicate":
                raise
    return {"vpc_id": vpc_id, "subnets": subnets, "alb_sg": alb_sg, "ecs_sg": ecs_sg}


# ── 5. ALB ──────────────────────────────────────────────────────────
def origin_header_value() -> str:
    name = f"{project_name}/alb-origin-header"
    try:
        return secretsmanager.get_secret_value(SecretId=name)["SecretString"]
    except ClientError as e:
        if e.response["Error"]["Code"] != "ResourceNotFoundException":
            raise
    v = secrets.token_urlsafe(32)
    secretsmanager.create_secret(Name=name, SecretString=v, Tags=TAGS)
    return v


def create_alb(net: Dict[str, Any]) -> Dict[str, str]:
    logger.info("[5/8] ALB")
    alb_name = f"alb-for-{project_name}"
    try:
        alb = elbv2.describe_load_balancers(Names=[alb_name])["LoadBalancers"][0]
    except ClientError as e:
        if e.response["Error"]["Code"] != "LoadBalancerNotFound":
            raise
        alb = elbv2.create_load_balancer(Name=alb_name, Subnets=net["subnets"], SecurityGroups=[net["alb_sg"]],
                                         Scheme="internet-facing", Type="application", Tags=TAGS)["LoadBalancers"][0]
    elbv2.modify_load_balancer_attributes(LoadBalancerArn=alb["LoadBalancerArn"], Attributes=[
        {"Key": "idle_timeout.timeout_seconds", "Value": "120"}])

    tg_name = f"tg-for-{project_name}"[:32]
    try:
        tg = elbv2.describe_target_groups(Names=[tg_name])["TargetGroups"][0]["TargetGroupArn"]
    except ClientError as e:
        if e.response["Error"]["Code"] != "TargetGroupNotFound":
            raise
        tg = elbv2.create_target_group(
            Name=tg_name, Protocol="HTTP", Port=CONTAINER_PORT, VpcId=net["vpc_id"], TargetType="ip",
            HealthCheckPath="/api/health", HealthCheckIntervalSeconds=30, Tags=TAGS)["TargetGroups"][0]["TargetGroupArn"]

    hdr = origin_header_value()
    listeners = elbv2.describe_listeners(LoadBalancerArn=alb["LoadBalancerArn"])["Listeners"]
    if listeners:
        lst = listeners[0]["ListenerArn"]
        rules = elbv2.describe_rules(ListenerArn=lst)["Rules"]
        rule = next((r for r in rules if not r["IsDefault"]), None)
        if rule:
            elbv2.modify_rule(RuleArn=rule["RuleArn"], Conditions=[{"Field": "http-header", "HttpHeaderConfig": {
                "HttpHeaderName": "X-Origin-Verify", "Values": [hdr]}}], Actions=[{"Type": "forward", "TargetGroupArn": tg}])
    else:
        # 기본 동작은 403. CloudFront 가 붙이는 비밀 헤더가 있을 때만 target group 으로 전달.
        lst = elbv2.create_listener(
            LoadBalancerArn=alb["LoadBalancerArn"], Protocol="HTTP", Port=80,
            DefaultActions=[{"Type": "fixed-response", "FixedResponseConfig": {
                "StatusCode": "403", "ContentType": "text/plain", "MessageBody": "Forbidden"}}])["Listeners"][0]["ListenerArn"]
        elbv2.create_rule(ListenerArn=lst, Priority=1, Conditions=[{"Field": "http-header", "HttpHeaderConfig": {
            "HttpHeaderName": "X-Origin-Verify", "Values": [hdr]}}], Actions=[{"Type": "forward", "TargetGroupArn": tg}])
    return {"alb_arn": alb["LoadBalancerArn"], "alb_dns": alb["DNSName"], "tg_arn": tg}


# ── 6. ECR + image ──────────────────────────────────────────────────
def ensure_ecr() -> str:
    repo = f"{project_name}"
    try:
        uri = ecr.describe_repositories(repositoryNames=[repo])["repositories"][0]["repositoryUri"]
    except ClientError as e:
        if e.response["Error"]["Code"] != "RepositoryNotFoundException":
            raise
        uri = ecr.create_repository(repositoryName=repo, imageScanningConfiguration={"scanOnPush": True},
                                    tags=TAGS)["repository"]["repositoryUri"]
    return uri


def build_and_push(repo_uri: str) -> str:
    logger.info("[6/8] Docker build & push (linux/arm64)")
    tag = time.strftime("%Y%m%d-%H%M%S")
    image = f"{repo_uri}:{tag}"
    pw = session.client("ecr").get_authorization_token()["authorizationData"][0]
    import base64
    user, token = base64.b64decode(pw["authorizationToken"]).decode().split(":", 1)
    subprocess.run(["docker", "login", "--username", user, "--password-stdin", pw["proxyEndpoint"]],
                   input=token.encode(), check=True)
    if platform.machine().lower() not in ("arm64", "aarch64"):
        logger.warning("Host is not arm64; buildx will emulate (slow). QEMU must be installed.")
    run(["docker", "buildx", "build", "--platform", "linux/arm64", "-t", image, "--push", str(ROOT)])
    return image


def latest_image(repo_uri: str) -> str:
    imgs = ecr.describe_images(repositoryName=project_name)["imageDetails"]
    tagged = sorted((i for i in imgs if i.get("imageTags")), key=lambda i: i["imagePushedAt"])
    if not tagged:
        raise RuntimeError("ECR 에 이미지가 없습니다. --skip-docker-build 없이 실행하세요.")
    return f"{repo_uri}:{tagged[-1]['imageTags'][0]}"


# ── 7. ECS ──────────────────────────────────────────────────────────
def deploy_ecs(net: Dict[str, Any], alb: Dict[str, str], roles: Dict[str, str], secret_arn: str,
               image: str, public_origin: str, gateway_secret_arn: Optional[str] = None) -> str:
    logger.info("[7/8] ECS Fargate")
    cluster = f"cluster-for-{project_name}"
    ecs.create_cluster(clusterName=cluster, tags=[{"key": "Project", "value": project_name}])
    log_group = f"/ecs/{project_name}"
    try:
        logs.create_log_group(logGroupName=log_group)
    except ClientError as e:
        if e.response["Error"]["Code"] != "ResourceAlreadyExistsException":
            raise
    logs.put_retention_policy(logGroupName=log_group, retentionInDays=30)
    try:
        iam.create_service_linked_role(AWSServiceName="ecs.amazonaws.com")
    except ClientError:
        pass

    cfg = load_config()
    env = {
        "ADMIN_EMAILS": ADMIN_EMAILS,
        "COOKIE_SECURE": "1",
        "AWS_REGION": region,
        "PORTAL_DB_PATH": "/app/application/data/portal.db",
        "PORTAL_ORIGIN": public_origin,
        "LLM_GATEWAY_URL": read_env_file("LLM_GATEWAY_URL") or "https://llm.my-agentic-ai.click",
        # config.json 은 이미지에 넣지 않는다(.dockerignore) — 앱이 쓰는 값은 환경 변수로 전달한다
        "PORTAL_STORE": "dynamodb", "DDB_TABLE": DDB_TABLE,        # 재배포해도 유지되는 저장소
        "STORAGE_BUCKET": BUCKET_NAME,
        "LOG_GLUE_DB": LOG_GLUE_DB, "LOG_GLUE_TABLE": LOG_GLUE_TABLE, "LOG_ATHENA_WORKGROUP": LOG_ATHENA_WORKGROUP,
        "LOG_RETENTION_DAYS": str(LOG_RETENTION_DAYS),                             # Skill zip 업로드 버킷
        "LOG_GATEWAY_BODY_TABLE": GATEWAY_BODY_LOG_TABLE,
        "GATEWAY_BODY_LOG_BUCKET": gateway_body_log_bucket(),
        "GATEWAY_BODY_LOG_REGION": GATEWAY_BODY_LOG_REGION,
        "GATEWAY_COGNITO_USER_POOL_ID": cfg.get("gateway_cognito_user_pool_id") or GATEWAY_COGNITO_USER_POOL_ID,
        "GATEWAY_COGNITO_REGION": cfg.get("gateway_cognito_region") or GATEWAY_COGNITO_REGION,
        "PLAYGROUND_DDB_TABLE": PLAYGROUND_DDB_TABLE,              # Playground 대화(task) 저장소
        "REGISTRY_ID": cfg.get("registry_id", ""),
        "HARNESS_ARN": cfg.get("harness_arn", ""),
        "GATEWAY_REGIONS": read_env_file("GATEWAY_REGIONS"),
        # Cognito Hosted UI + Entra federation (포털 로그인·MCP JWT)
        "COGNITO_USER_POOL_ID": cfg.get("cognito_user_pool_id", ""),
        "COGNITO_CLIENT_ID": cfg.get("cognito_client_id", ""),
        "COGNITO_REGION": cfg.get("cognito_region", ""),
        "COGNITO_DOMAIN": cfg.get("cognito_domain", ""),
        "COGNITO_ISSUER_URL": cfg.get("cognito_issuer_url") or (
            f"https://cognito-idp.{cfg.get('cognito_region', COGNITO_REGION)}.amazonaws.com/{cfg['cognito_user_pool_id']}"
            if cfg.get("cognito_user_pool_id") else ""),
    }
    if not env["COGNITO_USER_POOL_ID"] or not env["COGNITO_CLIENT_ID"] or not env["COGNITO_DOMAIN"]:
        raise RuntimeError("Cognito 가 준비되지 않았습니다. ensure_cognito() / Entra .env 를 확인하세요")
    env = {k: v for k, v in env.items() if v != ""}
    td = ecs.register_task_definition(
        family=f"task-for-{project_name}", networkMode="awsvpc", requiresCompatibilities=["FARGATE"],
        cpu="512", memory="1024", executionRoleArn=roles["execution_role_arn"], taskRoleArn=roles["task_role_arn"],
        runtimePlatform={"cpuArchitecture": "ARM64", "operatingSystemFamily": "LINUX"},
        containerDefinitions=[{
            "name": "app", "image": image, "essential": True,
            "portMappings": [{"containerPort": CONTAINER_PORT}],
            "environment": [{"name": k, "value": v} for k, v in env.items()],
            "secrets": [{"name": "SESSION_SIGNING_KEY", "valueFrom": secret_arn}] + (
                [{"name": "LLM_GATEWAY_KEY", "valueFrom": gateway_secret_arn}] if gateway_secret_arn else []),
            "logConfiguration": {"logDriver": "awslogs", "options": {
                "awslogs-group": log_group, "awslogs-region": region, "awslogs-stream-prefix": "app"}},
            "readonlyRootFilesystem": False,
        }], tags=[{"key": "Project", "value": project_name}])["taskDefinition"]["taskDefinitionArn"]

    svc = f"service-for-{project_name}"
    net_cfg = {"awsvpcConfiguration": {"subnets": net["subnets"], "securityGroups": [net["ecs_sg"]],
                                       "assignPublicIp": "ENABLED"}}
    existing = ecs.describe_services(cluster=cluster, services=[svc])["services"]
    if existing and existing[0]["status"] == "ACTIVE":
        ecs.update_service(cluster=cluster, service=svc, taskDefinition=td, networkConfiguration=net_cfg,
                           forceNewDeployment=True)
    else:
        ecs.create_service(
            cluster=cluster, serviceName=svc, taskDefinition=td, desiredCount=1, launchType="FARGATE",
            networkConfiguration=net_cfg, healthCheckGracePeriodSeconds=60,
            deploymentConfiguration={"minimumHealthyPercent": 0, "maximumPercent": 100},  # SQLite 단일 writer
            loadBalancers=[{"targetGroupArn": alb["tg_arn"], "containerName": "app", "containerPort": CONTAINER_PORT}],
            tags=[{"key": "Project", "value": project_name}])
    logger.info("Waiting for service to become stable...")
    ecs.get_waiter("services_stable").wait(cluster=cluster, services=[svc],
                                           WaiterConfig={"Delay": 15, "MaxAttempts": 60})
    return td


# ── 8b. 커스텀 도메인 (Route53 은 별도 계정/프로파일에 있다) ──────────────
DOMAIN = "portal.my-agentic-ai.click"
DNS_PROFILE = "stock"                     # 이 도메인의 Route53 호스팅 영역이 있는 AWS CLI 프로파일
DNS_ZONE_NAME = "my-agentic-ai.click."
ACM_REGION = "us-east-1"                  # CloudFront 용 인증서는 반드시 us-east-1


def _dns_client():
    return boto3.Session(profile_name=DNS_PROFILE).client("route53")


def _dns_zone_id() -> str:
    r = _dns_client()
    zones = [z for z in r.list_hosted_zones()["HostedZones"] if z["Name"] == DNS_ZONE_NAME and not z["Config"]["PrivateZone"]]
    if not zones:
        raise RuntimeError(f"프로파일 {DNS_PROFILE!r} 에 호스팅 영역 {DNS_ZONE_NAME} 이 없습니다")
    return zones[0]["Id"].split("/")[-1]


def ensure_certificate(domain: str = DOMAIN) -> str:
    """CloudFront 용 ACM 인증서(us-east-1)를 만들고 DNS 검증 레코드를 등록해 발급까지 기다린다. 이미 있으면 재사용."""
    acm = session.client("acm", region_name=ACM_REGION)
    arn = None
    found = {}                                  # 같은 도메인의 인증서가 여럿일 수 있다 → 발급된 것을 우선한다
    for page in acm.get_paginator("list_certificates").paginate(CertificateStatuses=["ISSUED", "PENDING_VALIDATION"]):
        for c in page["CertificateSummaryList"]:
            if c["DomainName"] == domain:
                found.setdefault(c["Status"], c["CertificateArn"])
    arn = found.get("ISSUED") or found.get("PENDING_VALIDATION")
    if not arn:
        arn = acm.request_certificate(DomainName=domain, ValidationMethod="DNS",
                                      Tags=[{"Key": "Project", "Value": project_name}])["CertificateArn"]
        logger.info("Requested certificate for %s", domain)
    zone = _dns_zone_id()
    for _ in range(60):
        cert = acm.describe_certificate(CertificateArn=arn)["Certificate"]
        if cert["Status"] == "ISSUED":
            logger.info("✓ Certificate ISSUED: %s", arn)
            return arn
        if cert["Status"] in ("FAILED", "VALIDATION_TIMED_OUT", "REVOKED"):
            raise RuntimeError(f"certificate {cert['Status']}")
        for o in cert.get("DomainValidationOptions", []):
            rr = o.get("ResourceRecord")            # 발급 요청 직후에는 아직 없을 수 있다
            if rr:
                _dns_client().change_resource_record_sets(HostedZoneId=zone, ChangeBatch={
                    "Comment": f"ACM validation for {domain} ({project_name})",
                    "Changes": [{"Action": "UPSERT", "ResourceRecordSet": {
                        "Name": rr["Name"], "Type": rr["Type"], "TTL": 300, "ResourceRecords": [{"Value": rr["Value"]}]}}]})
        time.sleep(10)
    raise TimeoutError("certificate was not issued in time")


def set_distribution_domain(dist_id: str, domain: str, cert_arn: str) -> None:
    """CloudFront 배포에 별칭(CNAME)과 인증서를 붙인다. 이미 같은 설정이면 아무것도 하지 않는다."""
    cur = cloudfront.get_distribution_config(Id=dist_id)
    cfg = cur["DistributionConfig"]
    vc = cfg.get("ViewerCertificate", {})
    if domain in cfg.get("Aliases", {}).get("Items", []) and vc.get("ACMCertificateArn") == cert_arn:
        logger.info("Distribution already serves %s", domain)
        return
    cfg["Aliases"] = {"Quantity": 1, "Items": [domain]}
    cfg["ViewerCertificate"] = {"ACMCertificateArn": cert_arn, "SSLSupportMethod": "sni-only",
                                "MinimumProtocolVersion": "TLSv1.2_2021", "Certificate": cert_arn, "CertificateSource": "acm"}
    cloudfront.update_distribution(Id=dist_id, IfMatch=cur["ETag"], DistributionConfig=cfg)
    logger.info("Attached %s to distribution %s", domain, dist_id)


def point_dns_to_distribution(domain: str, cf_domain: str) -> None:
    """도메인(A/AAAA 별칭)을 CloudFront 로 향하게 한다. CloudFront 별칭의 호스팅 영역 ID 는 고정값(Z2FDTNDATAQYW2)."""
    changes = [{"Action": "UPSERT", "ResourceRecordSet": {
        "Name": domain + ".", "Type": t,
        "AliasTarget": {"HostedZoneId": "Z2FDTNDATAQYW2", "DNSName": cf_domain, "EvaluateTargetHealth": False}}}
        for t in ("A", "AAAA")]
    _dns_client().change_resource_record_sets(HostedZoneId=_dns_zone_id(), ChangeBatch={
        "Comment": f"{project_name}: {domain} → CloudFront", "Changes": changes})
    logger.info("DNS %s → %s", domain, cf_domain)


def setup_domain(dist_id: str, cf_domain: str, domain: str = DOMAIN) -> str:
    cert = ensure_certificate(domain)
    set_distribution_domain(dist_id, domain, cert)
    point_dns_to_distribution(domain, cf_domain)
    save_config(custom_domain=domain, certificate_arn=cert)
    return f"https://{domain}"


# ── 8. CloudFront ───────────────────────────────────────────────────
CACHING_DISABLED = "4135ea2d-6df8-44a3-9df3-4b5a84be39ad"
CACHING_OPTIMIZED = "658327ea-f89d-4fab-a63d-7e88639e58f6"
ALL_VIEWER_EXCEPT_HOST = "b689b0a8-53d0-40ab-baf2-68738e2966ac"
SECURITY_HEADERS_POLICY = "67f7725c-6f97-4210-82d7-5512b31e9d03"  # managed SecurityHeadersPolicy


DISTRIBUTION_COMMENT = "AI Portal"      # 콘솔에 보이는 CloudFront 배포 설명(이 값으로 기존 배포를 찾는다)


def rename_distribution(dist_id: str, comment: str) -> None:
    """배포 설정을 그대로 두고 Comment 만 바꾼다(UpdateDistribution 은 전체 설정을 요구하므로 읽어서 되돌려 보낸다)."""
    cur = cloudfront.get_distribution_config(Id=dist_id)
    cfg = cur["DistributionConfig"]
    cfg["Comment"] = comment
    cloudfront.update_distribution(Id=dist_id, IfMatch=cur["ETag"], DistributionConfig=cfg)
    logger.info("Renamed distribution %s → %r", dist_id, comment)


def create_cloudfront(alb_dns: str) -> Dict[str, str]:
    logger.info("[8/8] CloudFront")
    comment = DISTRIBUTION_COMMENT
    legacy = f"{project_name} portal"        # 예전 이름: 이미 만든 배포를 인식해 이름만 갱신한다(중복 생성 방지)
    for d in cloudfront.list_distributions().get("DistributionList", {}).get("Items", []) or []:
        if d["Comment"] in (comment, legacy):
            logger.warning("Distribution exists: %s", d["Id"])
            if d["Comment"] != comment:
                rename_distribution(d["Id"], comment)
            return {"distribution_id": d["Id"], "domain": d["DomainName"]}
    methods = {"Quantity": 7, "Items": ["GET", "HEAD", "OPTIONS", "PUT", "PATCH", "POST", "DELETE"],
               "CachedMethods": {"Quantity": 2, "Items": ["GET", "HEAD"]}}
    common = {"TargetOriginId": "alb", "ViewerProtocolPolicy": "redirect-to-https", "Compress": True,
              "ResponseHeadersPolicyId": SECURITY_HEADERS_POLICY, "OriginRequestPolicyId": ALL_VIEWER_EXCEPT_HOST}
    d = cloudfront.create_distribution(DistributionConfig={
        "CallerReference": f"{project_name}-{int(time.time())}", "Comment": comment, "Enabled": True,
        "HttpVersion": "http2and3", "PriceClass": "PriceClass_200", "DefaultRootObject": "",
        "Origins": {"Quantity": 1, "Items": [{
            "Id": "alb", "DomainName": alb_dns,
            "CustomHeaders": {"Quantity": 1, "Items": [{"HeaderName": "X-Origin-Verify", "HeaderValue": origin_header_value()}]},
            "CustomOriginConfig": {"HTTPPort": 80, "HTTPSPort": 443, "OriginProtocolPolicy": "http-only",
                                   "OriginReadTimeout": 60, "OriginKeepaliveTimeout": 30}}]},
        "DefaultCacheBehavior": {**common, "AllowedMethods": methods, "CachePolicyId": CACHING_DISABLED},
        "CacheBehaviors": {"Quantity": 1, "Items": [{
            **common, "PathPattern": "/assets/*", "CachePolicyId": CACHING_OPTIMIZED,
            "AllowedMethods": {"Quantity": 2, "Items": ["GET", "HEAD"],
                               "CachedMethods": {"Quantity": 2, "Items": ["GET", "HEAD"]}}}]},
    })["Distribution"]
    return {"distribution_id": d["Id"], "domain": d["DomainName"]}


# ── main ────────────────────────────────────────────────────────────
def main() -> None:
    ap = argparse.ArgumentParser(description="AI Portal installer")
    ap.add_argument("--registry-only", action="store_true", help="Registry 만 생성하고 종료")
    ap.add_argument("--notifications-only", action="store_true", help="승인 요청 메일 알림만 구성하고 종료")
    ap.add_argument("--table-only", action="store_true", help="DynamoDB 저장소 테이블만 만들고 종료")
    ap.add_argument("--logs-only", action="store_true", help="MCP 요청 로그 파이프라인(Firehose·Glue·Athena)을 만들고 interceptor 에 반영한 뒤 종료")
    ap.add_argument("--gateway-body-logs-only", action="store_true",
                    help="Gateway 본문 로그 Athena 카탈로그(Glue)+task role IAM 만 갱신하고 종료")
    ap.add_argument("--storage-only", action="store_true", help="Skill zip 용 S3 버킷만 만들고 종료")
    ap.add_argument("--harness-only", action="store_true", help="MCP 테스트용 harness agent 만 생성하고 종료")
    ap.add_argument("--doc-sharing-only", action="store_true",
                    help="doc-sharing skill 업로드 + portal harness 공유 설정만 갱신하고 종료")
    ap.add_argument("--gateway-only", action="store_true", help="AgentCore Gateway(+target, interceptor Lambda)만 생성하고 종료")
    ap.add_argument("--recreate-gateway", action="store_true",
                    help="gateway 의 인증 방식이 기대와 다르면 gateway·target 을 삭제하고 다시 만든다(ID·URL 이 바뀐다)")
    ap.add_argument("--hr-only", action="store_true",
                    help="Aurora + HR Advisor MCP Runtime을 만들고 gw-ai-portal target으로 등록")
    ap.add_argument("--domain-only", action="store_true", help="커스텀 도메인(인증서·CloudFront 별칭·DNS)만 설정하고 종료")
    ap.add_argument("--auto-approval", action="store_true", help="Registry auto-approval 켜기(기본: 꺼짐)")
    ap.add_argument("--skip-docker-build", action="store_true", help="ECR 의 최신 이미지를 재사용")
    ap.add_argument("--image-only", action="store_true", help="이미지만 빌드하고 서비스 재배포")
    args = ap.parse_args()

    logger.info("Project=%s Region=%s Account=%s", project_name, region, account_id)
    t0 = time.time()
    if args.table_only:
        ensure_table()
        return
    if args.storage_only:
        ensure_storage_bucket()
        return
    if args.logs_only:
        ensure_log_pipeline()
        ensure_gateways()          # interceptor Lambda 에 LOG_STREAM·권한을 반영한다
        return
    if args.gateway_body_logs_only:
        ensure_log_pipeline()      # workgroup·DB 가 있어야 한다
        ensure_gateway_body_log_catalog()
        secret_arn = ensure_session_secret()
        gateway_secret_arn = ensure_gateway_secret()
        create_ecs_roles([secret_arn] + ([gateway_secret_arn] if gateway_secret_arn else []))
        logger.info("✓ gateway-body-logs catalog + task role IAM 갱신(서비스 재배포는 --image-only 또는 전체 설치)")
        return
    if args.image_only:
        # 앱 코드/프론트 변경 반영: 이미지 빌드(또는 최신 재사용) 후 task env 포함 재배포
        ensure_gateway_body_log_catalog()
        secret_arn = ensure_session_secret()
        gateway_secret_arn = ensure_gateway_secret()
        roles = create_ecs_roles([secret_arn] + ([gateway_secret_arn] if gateway_secret_arn else []))
        net = create_vpc()
        alb = create_alb(net)
        repo_uri = ensure_ecr()
        image = latest_image(repo_uri) if args.skip_docker_build else build_and_push(repo_uri)
        cfg = load_config()
        origin = cfg.get("sharing_url") or f"https://{cfg.get('cloudfront_domain', '')}"
        deploy_ecs(net, alb, roles, secret_arn, image, origin, gateway_secret_arn)
        save_config(image=image)
        logger.info("✓ image-only 재배포 완료: %s", image)
        return
    if args.doc_sharing_only:
        create_harness_role()
        ensure_doc_sharing()
        refresh_portal_harness_sharing()
        return
    if args.harness_only:
        ensure_harness()
        return
    if args.gateway_only:
        ensure_gateways(args.recreate_gateway)
        return
    if args.hr_only:
        ensure_gateways()
        net = create_vpc()
        save_config(vpc_id=net["vpc_id"])
        info = ensure_hr_advisor(skip_docker=args.skip_docker_build)
        logger.info("✓ HR Advisor runtime=%s target=%s",
                    info.get("hr_advisor_mcp_runtime_arn"),
                    info.get("hr_advisor_mcp_gateway_target_id"))
        return
    if args.domain_only:
        cfg = load_config()
        if not cfg.get("distribution_id"):
            raise SystemExit("먼저 전체 설치를 실행해 CloudFront 배포를 만드세요")
        url = setup_domain(cfg["distribution_id"], cfg["cloudfront_domain"])
        save_config(sharing_url=url)
        ensure_approval_notifications(create_registry()["registry_id"], url)    # 메일 링크도 새 주소로
        logger.info("✓ %s", url)
        return
    reg = create_registry(args.auto_approval)
    ensure_approval_notifications(reg["registry_id"])
    if args.registry_only or args.notifications_only:
        return

    ensure_harness()
    ensure_log_pipeline()      # interceptor Lambda 가 LOG_STREAM 을 알아야 하므로 gateway 보다 먼저
    ensure_gateway_body_log_catalog()
    ensure_gateways()
    ensure_table()
    secret_arn = ensure_session_secret()
    gateway_secret_arn = ensure_gateway_secret()
    roles = create_ecs_roles([secret_arn] + ([gateway_secret_arn] if gateway_secret_arn else []))
    net = create_vpc()
    save_config(vpc_id=net["vpc_id"])  # HR Advisor Aurora 가 VPC 를 재사용
    hr_info = ensure_hr_advisor(skip_docker=args.skip_docker_build)
    alb = create_alb(net)
    repo_uri = ensure_ecr()
    image = latest_image(repo_uri) if args.skip_docker_build else build_and_push(repo_uri)
    cf = create_cloudfront(alb["alb_dns"])
    origin = setup_domain(cf["distribution_id"], cf["domain"])        # https://portal.my-agentic-ai.click
    deploy_ecs(net, alb, roles, secret_arn, image, origin, gateway_secret_arn)
    save_config(sharing_url=origin, cloudfront_domain=cf["domain"], distribution_id=cf["distribution_id"],
                alb_dns=alb["alb_dns"], vpc_id=net["vpc_id"], image=image)
    ensure_approval_notifications(reg["registry_id"], origin)   # 메일 링크를 배포 주소로 맞춘다
    logger.info("=" * 60)
    logger.info("✓ Done in %.0fs", time.time() - t0)
    logger.info("URL: %s", origin)
    logger.info("HR Advisor MCP: %s (gateway target %s)",
                hr_info.get("hr_advisor_mcp_runtime_arn"),
                hr_info.get("hr_advisor_mcp_gateway_target_id"))
    idp_uri = load_config().get("cognito_idp_redirect_uri") or ""
    if idp_uri:
        logger.info("할 일: Entra App Registration → Redirect URI(Web) 에 %s 추가", idp_uri)
    logger.info("(CloudFront 배포 전파에 몇 분 걸릴 수 있습니다)")


if __name__ == "__main__":
    try:
        main()
    except KeyboardInterrupt:
        sys.exit(130)

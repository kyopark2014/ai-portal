"""관리자 «Gateway 본문 로그»: AWSome AI Gateway Firehose→S3 본문 로그를 Athena 로 조회.

저장: gateway-proxy BodyLogger → Firehose →
  s3://llm-gateway-<env>-gateway-body-logs-<account>/provider=…/client=…/dt=YYYY-MM-DD/*.gz
조회: Glue 테이블(비파티션) + `"$path" LIKE '%/dt=…/%'` 로 날짜 축소. 본문 전문은 S3 detail.
사용자: Gateway Cognito(ListUsers/AdminGetUser)로 sso_subject ↔ email 조인(포털이 권한·수행).
"""
from __future__ import annotations

import csv
import gzip
import io
import json
import logging
import re
import time
from datetime import date, datetime, timedelta, timezone
from typing import Any

import boto3
from botocore.exceptions import BotoCoreError, ClientError
from fastapi import APIRouter, Depends, HTTPException, Query
from fastapi.responses import Response
from pydantic import BaseModel, Field

from . import auth, aws, catalog

log = logging.getLogger("gateway_body_logs")
router = APIRouter(prefix="/api/admin/gateway-body-logs")

MAX_ROWS = 10000
SHOW_ROWS = 500
_QID = re.compile(r"^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$")
_SAFE = re.compile(r"^[A-Za-z0-9._*:@+/-]{0,200}$")
_UUID = re.compile(r"^[0-9a-fA-F-]{36}$")

# Athena SELECT 순서(Enrich 전). prompt_preview 는 S3 에서 채운다.
ATHENA_COLUMNS = [
    "requested_at", "request_id", "user_email", "user_id", "sso_subject",
    "provider", "client", "model_alias", "status", "is_streaming", "date", "s3_path",
]
COLUMNS = ATHENA_COLUMNS + ["prompt_preview"]
PROMPT_PREVIEW_MAX = 160

# Cognito 해석 캐시(프로세스 단위). TTL 5분.
_user_cache: dict[str, tuple[float, dict[str, str]]] = {}
_USER_CACHE_TTL = 300.0


def require_admin(user: auth.User = Depends(auth.current_user)) -> auth.User:
    if user.role != "admin":
        raise HTTPException(403, "admin only")
    return user


def _cfg(env: str, key: str, default: str = "") -> str:
    import os
    return os.environ.get(env, "").strip() or catalog.config_value(key) or default


def database() -> str:
    return _cfg("LOG_GLUE_DB", "log_glue_database", "ai_portal")


def table() -> str:
    return _cfg("LOG_GATEWAY_BODY_TABLE", "gateway_body_log_glue_table", "gateway_body_logs")


def workgroup() -> str:
    return _cfg("LOG_ATHENA_WORKGROUP", "log_athena_workgroup", "ai-portal-logs")


def retention_days() -> int:
    try:
        return int(_cfg("LOG_RETENTION_DAYS", "log_retention_days", "90"))
    except ValueError:
        return 90


def body_log_bucket() -> str:
    return _cfg("GATEWAY_BODY_LOG_BUCKET", "gateway_body_log_bucket", "")


def body_log_region() -> str:
    return _cfg("GATEWAY_BODY_LOG_REGION", "gateway_body_log_region", "ap-northeast-2")


def gateway_cognito_pool() -> str:
    return _cfg("GATEWAY_COGNITO_USER_POOL_ID", "gateway_cognito_user_pool_id", "")


def gateway_cognito_region() -> str:
    return _cfg("GATEWAY_COGNITO_REGION", "gateway_cognito_region", "ap-northeast-2")


def athena():
    return aws.client("athena")


def _cognito():
    return boto3.client("cognito-idp", region_name=gateway_cognito_region())


def _s3():
    return boto3.client("s3", region_name=body_log_region())


def _err(e: Exception) -> HTTPException:
    if isinstance(e, ClientError):
        c = e.response.get("Error", {})
        return HTTPException(502, f"AWS 오류: {c.get('Code', '')} {str(c.get('Message', ''))[:300]}")
    return HTTPException(502, f"AWS 오류: {type(e).__name__}")


class QueryIn(BaseModel):
    start: date
    end: date
    user: str = Field("", max_length=200)          # 이메일 일부
    model: str = Field("", max_length=200)
    status: str = Field("", max_length=32)         # success|error|partial|"" 
    provider: str = Field("", max_length=64)
    client: str = Field("", max_length=64)
    streaming: str = Field("", max_length=8)       # "true"|"false"|""


def _validate_dates(start: date, end: date) -> None:
    today = datetime.now(timezone.utc).date()
    if end < start:
        raise HTTPException(422, "종료일이 시작일보다 빠릅니다")
    if (end - start).days > retention_days():
        raise HTTPException(422, f"조회 기간은 최대 {retention_days()}일입니다")
    if start < today - timedelta(days=retention_days()) or end > today + timedelta(days=1):
        raise HTTPException(422, f"보존 기간({retention_days()}일) 안의 날짜만 조회할 수 있습니다")


def _path_date_clause(start: date, end: date) -> str:
    """비파티션 테이블에서 날짜 프리픽스만 읽도록 `"$path"` 로 좁힌다."""
    days = []
    d = start
    while d <= end:
        days.append(d.isoformat())
        d += timedelta(days=1)
        if len(days) > retention_days() + 2:
            break
    parts = [f"\"$path\" LIKE '%/dt={x}/%'" for x in days]
    return "(" + " OR ".join(parts) + ")" if parts else "false"


def _attr_map(attrs: list[dict]) -> dict[str, str]:
    return {a["Name"]: a.get("Value", "") for a in attrs or []}


def resolve_subjects_for_email(fragment: str) -> list[str] | None:
    """이메일 일부 → Cognito Username/sub 목록. 풀 미설정이면 None(필터 생략 불가 → 422).

    매칭 0명이면 빈 리스트(호출측이 즉시 빈 결과).
    """
    pool = gateway_cognito_pool()
    if not pool:
        raise HTTPException(503, "Gateway Cognito 풀이 설정되지 않았습니다")
    frag = fragment.strip().lower()
    if not frag:
        return None
    subjects: set[str] = set()
    token = None
    try:
        while True:
            kw: dict[str, Any] = {"UserPoolId": pool, "Limit": 60}
            if token:
                kw["PaginationToken"] = token
            # 접두 검색이 가능하면 쓰고, 아니면 전체 페이지에서 contains.
            if "@" in frag or frag.replace(".", "").isalnum():
                kw["Filter"] = f'email ^= "{frag[:100]}"'
            r = _cognito().list_users(**kw)
            for u in r.get("Users") or []:
                am = _attr_map(u.get("Attributes") or [])
                email = (am.get("email") or "").lower()
                sub = am.get("sub") or u.get("Username") or ""
                if frag in email or frag in (u.get("Username") or "").lower():
                    if sub:
                        subjects.add(sub)
                    if u.get("Username"):
                        subjects.add(u["Username"])
            token = r.get("PaginationToken")
            if not token:
                break
            # Filter 가 지원되지 않거나 너무 좁으면 Filter 없이 재시도는 하지 않는다(이미 페이지 순회).
    except ClientError as e:
        code = e.response.get("Error", {}).get("Code", "")
        if code == "InvalidParameterException" and "Filter" in str(e):
            # Filter 미지원 → 전체 스캔(풀이 작다는 전제)
            return _resolve_subjects_scan(frag)
        raise _err(e) from e
    return sorted(subjects)


def _resolve_subjects_scan(frag: str) -> list[str]:
    subjects: set[str] = set()
    token = None
    while True:
        kw: dict[str, Any] = {"UserPoolId": gateway_cognito_pool(), "Limit": 60}
        if token:
            kw["PaginationToken"] = token
        r = _cognito().list_users(**kw)
        for u in r.get("Users") or []:
            am = _attr_map(u.get("Attributes") or [])
            email = (am.get("email") or "").lower()
            sub = am.get("sub") or ""
            if frag in email:
                if sub:
                    subjects.add(sub)
                if u.get("Username"):
                    subjects.add(u["Username"])
        token = r.get("PaginationToken")
        if not token:
            break
    return sorted(subjects)


def enrich_emails(rows: list[dict]) -> list[dict]:
    """행의 sso_subject → user_email. 캐시 후 미스만 Cognito AdminGetUser."""
    pool = gateway_cognito_pool()
    if not pool:
        for r in rows:
            r.setdefault("user_email", None)
        return rows
    now = time.time()
    need: set[str] = set()
    for r in rows:
        sub = (r.get("sso_subject") or "").strip()
        if not sub:
            r["user_email"] = None
            continue
        hit = _user_cache.get(sub)
        if hit and hit[0] > now:
            r["user_email"] = hit[1].get("email")
        else:
            need.add(sub)
    for sub in need:
        email = None
        try:
            u = _cognito().admin_get_user(UserPoolId=pool, Username=sub)
            am = _attr_map(u.get("UserAttributes") or [])
            email = am.get("email") or None
        except ClientError:
            email = None
        _user_cache[sub] = (now + _USER_CACHE_TTL, {"email": email or ""})
        for r in rows:
            if (r.get("sso_subject") or "").strip() == sub:
                r["user_email"] = email
    return rows


def build_sql(b: QueryIn, subjects: list[str] | None) -> tuple[str, list[str]]:
    _validate_dates(b.start, b.end)
    # provider/client 는 경로·식별자라 좁게, model 은 파라미터 바인딩이라 길이만 본다.
    for name, val in (("provider", b.provider), ("client", b.client)):
        if val and not _SAFE.match(val):
            raise HTTPException(422, f"{name} 형식이 올바르지 않습니다")
    if b.status and b.status not in ("success", "error", "partial"):
        raise HTTPException(422, "status 는 success|error|partial 만 허용됩니다")
    if b.streaming and b.streaming not in ("true", "false"):
        raise HTTPException(422, "streaming 은 true|false 만 허용됩니다")

    tbl = f'"{database()}"."{table()}"'
    where = [_path_date_clause(b.start, b.end)]
    params: list[str] = []

    if b.provider.strip():
        where.append("upper(provider) = ?")
        params.append(b.provider.strip().upper())
    if b.client.strip():
        where.append("client = ?")
        params.append(b.client.strip())
    if b.model.strip():
        where.append("lower(model_alias) LIKE ?")
        params.append(f"%{b.model.strip().lower()}%")
    if b.status:
        where.append("status = ?")
        params.append(b.status)
    if b.streaming == "true":
        where.append("is_streaming = true")
    elif b.streaming == "false":
        where.append("is_streaming = false")

    if subjects is not None:
        if not subjects:
            # 매칭 사용자 없음 → 절대 참이 아닌 조건
            where.append("1 = 0")
        else:
            # IN 절 — 값은 검증된 Cognito sub/Username 만
            safe = []
            for s in subjects[:200]:
                if re.match(r"^[A-Za-z0-9:._@-]{1,128}$", s):
                    safe.append(s)
            if not safe:
                where.append("1 = 0")
            else:
                ph = ", ".join("?" for _ in safe)
                where.append(f"(sso_subject IN ({ph}) OR user_id IN ({ph}))")
                params.extend(safe)
                params.extend(safe)

    sql = f"""
SELECT requested_at, request_id, CAST(NULL AS varchar) AS user_email, user_id, sso_subject,
       provider, client, model_alias, status, is_streaming, date, "$path" AS s3_path
FROM {tbl}
WHERE {" AND ".join(where)}
ORDER BY requested_at DESC
LIMIT {MAX_ROWS}
""".strip()
    return sql, params


@router.get("/meta")
def meta(user: auth.User = Depends(require_admin)):
    return {
        "retention_days": retention_days(),
        "bucket": body_log_bucket(),
        "table": f"{database()}.{table()}",
        "workgroup": workgroup(),
        "note": "본문은 마스킹되지 않습니다. Firehose 버퍼(~1분) 때문에 방금 요청은 잠시 뒤 보입니다.",
    }


@router.post("/query")
def start_query(body: QueryIn, user: auth.User = Depends(require_admin)):
    if not body_log_bucket():
        raise HTTPException(503, "Gateway 본문 로그 버킷이 설정되지 않았습니다(installer --gateway-body-logs-only)")
    subjects = resolve_subjects_for_email(body.user) if body.user.strip() else None
    if subjects is not None and len(subjects) == 0:
        # 빈 결과용 더미 쿼리 대신 즉시 빈 query 마커
        return {"query_id": "00000000-0000-0000-0000-000000000000", "empty": True}
    sql, params = build_sql(body, subjects)
    try:
        kw: dict[str, Any] = {
            "QueryString": sql,
            "WorkGroup": workgroup(),
            "QueryExecutionContext": {"Database": database()},
        }
        if params:
            kw["ExecutionParameters"] = params
        qid = athena().start_query_execution(**kw)["QueryExecutionId"]
    except (ClientError, BotoCoreError) as e:
        raise _err(e) from e
    log.info(
        "gateway body-log query by %s: %s~%s user=%r model=%r -> %s",
        user.email, body.start, body.end, body.user, body.model, qid,
    )
    return {"query_id": qid, "empty": False}


def _execution(qid: str) -> dict:
    if qid == "00000000-0000-0000-0000-000000000000":
        return {"WorkGroup": workgroup(), "Status": {"State": "SUCCEEDED", "StateChangeReason": "empty"},
                "Statistics": {"DataScannedInBytes": 0, "TotalExecutionTimeInMillis": 0}}
    if not _QID.match(qid):
        raise HTTPException(422, "query id 형식이 올바르지 않습니다")
    try:
        ex = athena().get_query_execution(QueryExecutionId=qid)["QueryExecution"]
    except (ClientError, BotoCoreError) as e:
        raise _err(e) from e
    if ex.get("WorkGroup") != workgroup():
        raise HTTPException(404, "조회를 찾을 수 없습니다")
    return ex


@router.get("/query/{qid}")
def query_status(qid: str, user: auth.User = Depends(require_admin)):
    ex = _execution(qid)
    st = ex.get("Status", {})
    return {
        "state": st.get("State", ""),
        "reason": st.get("StateChangeReason", ""),
        "scanned_bytes": (ex.get("Statistics") or {}).get("DataScannedInBytes"),
        "millis": (ex.get("Statistics") or {}).get("TotalExecutionTimeInMillis"),
    }


def _cell(col: str, v: str | None) -> Any:
    if v is None:
        return None
    if col == "is_streaming":
        return str(v).lower() == "true"
    return v


def fetch_rows(qid: str, limit: int) -> list[dict]:
    if qid == "00000000-0000-0000-0000-000000000000":
        return []
    ex = _execution(qid)
    state = ex["Status"]["State"]
    if state != "SUCCEEDED":
        raise HTTPException(409, f"조회가 끝나지 않았습니다({state})")
    rows: list[dict] = []
    token = None
    first = True
    try:
        while len(rows) < limit:
            kw: dict[str, Any] = {
                "QueryExecutionId": qid,
                "MaxResults": min(1000, limit - len(rows) + (1 if first else 0)),
            }
            if token:
                kw["NextToken"] = token
            r = athena().get_query_results(**kw)
            data = r["ResultSet"]["Rows"]
            if first:
                data, first = data[1:], False
            for row in data:
                vals = [c.get("VarCharValue") for c in row["Data"]]
                rows.append({c: _cell(c, v) for c, v in zip(ATHENA_COLUMNS, vals)})
            token = r.get("NextToken")
            if not token:
                break
    except (ClientError, BotoCoreError) as e:
        raise _err(e) from e
    rows = enrich_emails(rows[:limit])
    return enrich_prompt_previews(rows)


@router.get("/query/{qid}/results")
def query_results(qid: str, user: auth.User = Depends(require_admin)):
    rows = fetch_rows(qid, SHOW_ROWS + 1)
    ex = _execution(qid)
    return {
        "columns": COLUMNS,
        "rows": rows[:SHOW_ROWS],
        "truncated": len(rows) > SHOW_ROWS,
        "scanned_bytes": (ex.get("Statistics") or {}).get("DataScannedInBytes"),
    }


def _csv_safe(v: Any) -> Any:
    return "'" + v if isinstance(v, str) and v[:1] in ("=", "+", "-", "@", "\t", "\r") else v


@router.get("/query/{qid}/download")
def query_download(
    qid: str,
    format: str = Query("csv", pattern="^(csv|json)$"),
    user: auth.User = Depends(require_admin),
):
    rows = fetch_rows(qid, MAX_ROWS)
    log.info("gateway body-log download by %s: %s rows=%d format=%s", user.email, qid, len(rows), format)
    stamp = datetime.now(timezone.utc).strftime("%Y%m%d-%H%M%S")
    if format == "json":
        return Response(
            json.dumps(rows, ensure_ascii=False, indent=1),
            media_type="application/json",
            headers={"Content-Disposition": f'attachment; filename="gateway-body-logs-{stamp}.json"',
                     "Cache-Control": "no-store"},
        )
    buf = io.StringIO()
    w = csv.writer(buf)
    w.writerow(COLUMNS)
    for r in rows:
        w.writerow([_csv_safe(r.get(c)) for c in COLUMNS])
    return Response(
        "\ufeff" + buf.getvalue(),
        media_type="text/csv; charset=utf-8",
        headers={"Content-Disposition": f'attachment; filename="gateway-body-logs-{stamp}.csv"',
                 "Cache-Control": "no-store"},
    )


def _prompt_preview(req: Any, limit: int = PROMPT_PREVIEW_MAX) -> str | None:
    if not isinstance(req, dict):
        return None
    msgs = req.get("messages")
    if not isinstance(msgs, list) or not msgs:
        # OpenAI responses / input 형식 등
        inp = req.get("input")
        if isinstance(inp, str):
            return inp[:limit].replace("\n", " ")
        return None
    c = msgs[0].get("content") if isinstance(msgs[0], dict) else None
    if isinstance(c, str):
        return c[:limit].replace("\n", " ")
    if isinstance(c, list):
        texts = []
        for part in c:
            if isinstance(part, dict) and part.get("type") in ("text", "input_text"):
                texts.append(str(part.get("text", ""))[:100])
        return (" | ".join(texts)[:limit] if texts else f"parts={len(c)}")
    return None


def _s3_key_from_path(path: str, bucket: str) -> str | None:
    key = (path or "").strip()
    if not key:
        return None
    if key.startswith("s3://"):
        parts = key[5:].split("/", 1)
        if len(parts) != 2 or parts[0] != bucket:
            return None
        return parts[1]
    return key if not key.startswith("..") else None


def enrich_prompt_previews(rows: list[dict]) -> list[dict]:
    """목록용 prompt_preview. 같은 s3_path gzip 은 한 번만 읽어 request_id 맵을 만든다."""
    bucket = body_log_bucket()
    if not bucket or not rows:
        for r in rows:
            r.setdefault("prompt_preview", None)
        return rows

    wanted = {r.get("request_id") for r in rows if r.get("request_id")}
    by_key: dict[str, set[str]] = {}
    for r in rows:
        key = _s3_key_from_path(r.get("s3_path") or "", bucket)
        rid = r.get("request_id")
        if key and rid:
            by_key.setdefault(key, set()).add(rid)

    previews: dict[str, str | None] = {}
    for key, ids in by_key.items():
        try:
            raw = _s3().get_object(Bucket=bucket, Key=key)["Body"].read()
            try:
                text = gzip.decompress(raw).decode("utf-8", errors="replace")
            except OSError:
                text = raw.decode("utf-8", errors="replace")
        except (ClientError, BotoCoreError) as e:
            log.warning("prompt_preview s3 read failed key=%s err=%s", key, e)
            continue
        for line in text.splitlines():
            line = line.strip()
            if not line:
                continue
            try:
                rec = json.loads(line)
            except json.JSONDecodeError:
                continue
            rid = rec.get("request_id")
            if rid in ids or rid in wanted:
                previews[rid] = _prompt_preview(rec.get("request_body"))

    for r in rows:
        r["prompt_preview"] = previews.get(r.get("request_id"))
    return rows



def _record_from_key(bucket: str, key: str, request_id: str) -> dict | None:
    raw = _s3().get_object(Bucket=bucket, Key=key)["Body"].read()
    try:
        text = gzip.decompress(raw).decode("utf-8", errors="replace")
    except OSError:
        text = raw.decode("utf-8", errors="replace")
    for line in text.splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            rec = json.loads(line)
        except json.JSONDecodeError:
            continue
        if rec.get("request_id") != request_id:
            continue
        rows = enrich_emails([{"sso_subject": rec.get("sso_subject"), "user_id": rec.get("user_id")}])
        return {
            "request_id": rec.get("request_id"),
            "provider": rec.get("provider"),
            "client": rec.get("client"),
            "model_alias": rec.get("model_alias"),
            "status": rec.get("status"),
            "is_streaming": rec.get("is_streaming"),
            "user_id": rec.get("user_id"),
            "sso_subject": rec.get("sso_subject"),
            "user_email": rows[0].get("user_email"),
            "requested_at": rec.get("requested_at"),
            "completed_at": rec.get("completed_at"),
            "date": rec.get("date"),
            "prompt_preview": _prompt_preview(rec.get("request_body")),
            "request_body": rec.get("request_body"),
            "response_body": rec.get("response_body"),
            "error": rec.get("error"),
            "s3_key": key,
        }
    return None


@router.get("/detail")
def detail(
    request_id: str = Query(..., min_length=8, max_length=80),
    dt: str = Query(..., pattern=r"^\d{4}-\d{2}-\d{2}$"),
    s3_path: str = Query("", max_length=1024),
    user: auth.User = Depends(require_admin),
):
    """단건 본문 전문. 목록의 s3_path 가 있으면 그 객체만, 없으면 dt 파티션을 훑는다."""
    if not re.match(r"^[A-Za-z0-9._-]{8,80}$", request_id):
        raise HTTPException(422, "request_id 형식이 올바르지 않습니다")
    bucket = body_log_bucket()
    if not bucket:
        raise HTTPException(503, "Gateway 본문 로그 버킷이 설정되지 않았습니다")
    log.info("gateway body-log detail by %s: request_id=%s dt=%s", user.email, request_id, dt)
    try:
        if s3_path.strip():
            # Athena "$path" 는 s3://bucket/key
            key = s3_path.strip()
            if key.startswith("s3://"):
                parts = key[5:].split("/", 1)
                if len(parts) != 2 or parts[0] != bucket:
                    raise HTTPException(422, "s3_path 버킷이 설정의 본문 로그 버킷과 다릅니다")
                key = parts[1]
            if ".." in key or not key.endswith(".gz"):
                raise HTTPException(422, "s3_path 형식이 올바르지 않습니다")
            found = _record_from_key(bucket, key, request_id)
            if found:
                return found
            raise HTTPException(404, "해당 request_id 의 본문 로그를 찾지 못했습니다")

        prefix_hint = f"dt={dt}/"
        paginator = _s3().get_paginator("list_objects_v2")
        for page in paginator.paginate(Bucket=bucket):
            for obj in page.get("Contents") or []:
                key = obj["Key"]
                if prefix_hint not in key or not key.endswith(".gz"):
                    continue
                found = _record_from_key(bucket, key, request_id)
                if found:
                    return found
    except HTTPException:
        raise
    except (ClientError, BotoCoreError) as e:
        raise _err(e) from e
    raise HTTPException(404, "해당 request_id 의 본문 로그를 찾지 못했습니다")

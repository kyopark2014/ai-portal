import gzip
import json
from datetime import date, timedelta
from unittest.mock import MagicMock

import pytest
from fastapi.testclient import TestClient

from application import auth, catalog, gateway_body_logs as gbl, server

TODAY = date.today()
QID = "aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee"
EMPTY = "00000000-0000-0000-0000-000000000000"


class FakeAthena:
    def __init__(self):
        self.started = []
        self.state = "SUCCEEDED"

    def start_query_execution(self, **kw):
        self.started.append(kw)
        return {"QueryExecutionId": QID}

    def get_query_execution(self, QueryExecutionId):
        return {
            "QueryExecution": {
                "WorkGroup": gbl.workgroup(),
                "Status": {"State": self.state, "StateChangeReason": "r"},
                "Statistics": {"DataScannedInBytes": 4096, "TotalExecutionTimeInMillis": 800},
            }
        }

    def get_query_results(self, QueryExecutionId, MaxResults, NextToken=None):
        hdr = {"Data": [{"VarCharValue": c} for c in gbl.COLUMNS]}

        def row(email_ph, rid, sub, model="claude-sonnet-5", status="success"):
            # user_email is NULL from SQL; enrich fills it
            vals = [
                "2026-11-25T00:18:06Z", rid, None, "f4b96774-5a10-41b1-9d28-c2ce210ccb66", sub,
                "BEDROCK", "other", model, status, "true", "2026-11-25",
                "s3://llm-gateway-prod-gateway-body-logs-262976740991/provider=BEDROCK/client=other/dt=2026-11-25/x.gz",
            ]
            return {"Data": [{"VarCharValue": x} if x is not None else {} for x in vals]}

        return {
            "ResultSet": {
                "Rows": [
                    hdr,
                    row(None, "567a75a3-5808-4997-bd1c-d454efaaf34a", "14789dac-00a1-700b-8f48-c9c50ae5e5e4"),
                    row(None, "095e2f3d-e100-4329-a704-048f8f8496b3", "14789dac-00a1-700b-8f48-c9c50ae5e5e4"),
                ]
            }
        }


@pytest.fixture
def env(monkeypatch, tmp_path):
    monkeypatch.setenv("ADMIN_EMAILS", "admin@x.com")
    monkeypatch.setenv("SESSION_SIGNING_KEY", "k")
    monkeypatch.setenv("PORTAL_DB_PATH", str(tmp_path / "t.db"))
    monkeypatch.setenv("GATEWAY_BODY_LOG_BUCKET", "llm-gateway-prod-gateway-body-logs-262976740991")
    monkeypatch.setenv("GATEWAY_COGNITO_USER_POOL_ID", "ap-northeast-2_xa33nFlY3")
    monkeypatch.setenv("GATEWAY_COGNITO_REGION", "ap-northeast-2")
    monkeypatch.setattr(auth, "_key", None)
    monkeypatch.setattr(catalog, "start_sync", lambda force=False: False)
    fa = FakeAthena()
    monkeypatch.setattr(gbl, "athena", lambda: fa)
    # Cognito enrich: map sub → email
    cognito = MagicMock()

    def admin_get_user(UserPoolId, Username):
        return {"UserAttributes": [{"Name": "email", "Value": "user@example.com"}, {"Name": "sub", "Value": Username}]}

    def list_users(**kw):
        filt = kw.get("Filter") or ""
        if "nomatch" in filt:
            return {"Users": []}
        return {
            "Users": [{
                "Username": "14789dac-00a1-700b-8f48-c9c50ae5e5e4",
                "Attributes": [
                    {"Name": "email", "Value": "user@example.com"},
                    {"Name": "sub", "Value": "14789dac-00a1-700b-8f48-c9c50ae5e5e4"},
                ],
            }]
        }

    cognito.admin_get_user.side_effect = admin_get_user
    cognito.list_users.side_effect = list_users
    monkeypatch.setattr(gbl, "_cognito", lambda: cognito)

    # prompt_preview: 목록 결과의 s3_path 를 읽어 채운다
    recs = [
        {
            "request_id": "567a75a3-5808-4997-bd1c-d454efaaf34a",
            "request_body": {"messages": [{"role": "user", "content": "서울 날씨는?"}]},
        },
        {
            "request_id": "095e2f3d-e100-4329-a704-048f8f8496b3",
            "request_body": {"messages": [{"role": "user", "content": "서울 날씨는?"}]},
        },
    ]
    payload = gzip.compress(("\n".join(json.dumps(r) for r in recs) + "\n").encode())
    s3 = MagicMock()
    s3.get_object.return_value = {"Body": MagicMock(read=lambda: payload)}
    monkeypatch.setattr(gbl, "_s3", lambda: s3)

    gbl._user_cache.clear()
    return fa


def client(email="admin@x.com"):
    c = TestClient(server.app)
    c.cookies.set(auth.COOKIE_NAME, auth.make_session(email, "N", ""))
    return c


def body(**kw):
    return {"start": str(TODAY - timedelta(days=3)), "end": str(TODAY), **kw}


def test_admin_only(env):
    c = client("user@x.com")
    assert c.get("/api/admin/gateway-body-logs/meta").status_code == 403
    assert c.post("/api/admin/gateway-body-logs/query", json=body()).status_code == 403


def test_meta(env):
    r = client().get("/api/admin/gateway-body-logs/meta").json()
    assert r["retention_days"] == 90
    assert "gateway-body-logs" in r["bucket"]
    assert r["table"].endswith("gateway_body_logs")


def test_query_uses_path_prune_and_parameters(env):
    r = client().post("/api/admin/gateway-body-logs/query", json=body(model="sonnet'; DROP", user=""))
    assert r.status_code == 200 and r.json()["query_id"] == QID
    kw = env.started[0]
    assert kw["WorkGroup"] == gbl.workgroup()
    assert "DROP" not in kw["QueryString"]
    assert '"$path" LIKE' in kw["QueryString"]
    assert kw["ExecutionParameters"] == ["%sonnet'; drop%"]


def test_query_user_filter_resolves_cognito(env):
    r = client().post("/api/admin/gateway-body-logs/query", json=body(user="user@example"))
    assert r.status_code == 200
    kw = env.started[0]
    assert "sso_subject IN" in kw["QueryString"]
    assert "14789dac-00a1-700b-8f48-c9c50ae5e5e4" in kw["ExecutionParameters"]


def test_query_user_no_match_returns_empty_marker(env):
    r = client().post("/api/admin/gateway-body-logs/query", json=body(user="nomatch@x.com"))
    assert r.status_code == 200
    assert r.json() == {"query_id": EMPTY, "empty": True}
    assert env.started == []


@pytest.mark.parametrize("patch,code", [
    ({"end": str(TODAY - timedelta(days=10))}, 422),
    ({"start": str(TODAY - timedelta(days=200))}, 422),
    ({"status": "nope"}, 422),
    ({"streaming": "maybe"}, 422),
])
def test_query_validation(env, patch, code):
    assert client().post("/api/admin/gateway-body-logs/query", json=body(**patch)).status_code == code
    assert env.started == []


def test_status_results_enrich_email(env):
    c = client()
    assert c.get(f"/api/admin/gateway-body-logs/query/{QID}").json()["state"] == "SUCCEEDED"
    r = c.get(f"/api/admin/gateway-body-logs/query/{QID}/results").json()
    assert len(r["rows"]) == 2
    assert r["rows"][0]["user_email"] == "user@example.com"
    assert r["rows"][0]["model_alias"] == "claude-sonnet-5"
    assert r["rows"][0]["is_streaming"] is True
    # 목록은 S3 본문을 읽지 않음(504 방지). prompt 는 /detail 에서만.
    assert r["rows"][0].get("prompt_preview") is None
    assert "prompt_preview" in r["columns"]


def test_results_before_finish_is_conflict(env):
    env.state = "RUNNING"
    assert client().get(f"/api/admin/gateway-body-logs/query/{QID}/results").status_code == 409


def test_download_csv_and_json(env):
    c = client()
    t = c.get(f"/api/admin/gateway-body-logs/query/{QID}/download?format=csv")
    assert t.status_code == 200 and t.text.startswith("\ufeff")
    assert "claude-sonnet-5" in t.text
    j = c.get(f"/api/admin/gateway-body-logs/query/{QID}/download?format=json").json()
    assert len(j) == 2 and j[0]["request_id"].startswith("567a")


def test_empty_query_results(env):
    r = client().get(f"/api/admin/gateway-body-logs/query/{EMPTY}/results").json()
    assert r["rows"] == [] and r["truncated"] is False


def test_build_sql_path_dates():
    q = gbl.QueryIn(start=TODAY - timedelta(days=1), end=TODAY)
    sql, params = gbl.build_sql(q, None)
    assert f"dt={TODAY.isoformat()}" in sql
    assert params == []


def test_detail_from_s3_path(env, monkeypatch):
    rec = {
        "request_id": "567a75a3-5808-4997-bd1c-d454efaaf34a",
        "provider": "BEDROCK", "client": "other", "model_alias": "claude-sonnet-5",
        "status": "success", "is_streaming": True,
        "user_id": "f4b96774-5a10-41b1-9d28-c2ce210ccb66",
        "sso_subject": "14789dac-00a1-700b-8f48-c9c50ae5e5e4",
        "requested_at": "2026-11-25T00:18:06Z", "date": "2026-11-25",
        "request_body": {"messages": [{"role": "user", "content": "서울 날씨는?"}]},
        "response_body": {"sse_text": "event: message_start"},
    }
    payload = gzip_jsonl(rec)
    s3 = MagicMock()
    s3.get_object.return_value = {"Body": MagicMock(read=lambda: payload)}
    monkeypatch.setattr(gbl, "_s3", lambda: s3)
    path = "s3://llm-gateway-prod-gateway-body-logs-262976740991/provider=BEDROCK/client=other/dt=2026-11-25/x.gz"
    r = client().get(
        "/api/admin/gateway-body-logs/detail",
        params={"request_id": rec["request_id"], "dt": "2026-11-25", "s3_path": path},
    )
    assert r.status_code == 200
    body = r.json()
    assert body["prompt_preview"] == "서울 날씨는?"
    assert body["user_email"] == "user@example.com"
    assert body["response_body"]["sse_text"].startswith("event:")


def gzip_jsonl(obj: dict) -> bytes:
    return gzip.compress((json.dumps(obj) + "\n").encode())

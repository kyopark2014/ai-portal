"""HR text-to-SQL helpers: Bedrock으로 SQL 생성, 컨테이너 내부 읽기 전용 SQLite로 실행.

HR 데이터는 이미지에 포함된 CSV(hr_data_sample.csv)를 호출마다 새 인메모리 DB 에 적재해 조회한다.
DB 접속 정보·시크릿이 없고, SQLite authorizer 가 SELECT 외 모든 동작(쓰기·ATTACH·PRAGMA 등)을 거부한다.
"""

from __future__ import annotations

import csv
import json
import logging
import os
import re
import sqlite3
import sys
import time
from typing import Any

import boto3

logging.basicConfig(
    level=logging.INFO,
    format="%(filename)s:%(lineno)d | %(message)s",
    handlers=[logging.StreamHandler(sys.stderr)],
)
logger = logging.getLogger("hr-text2ql")

SCRIPT_DIR = os.path.dirname(os.path.abspath(__file__))
CONFIG_PATH = os.path.join(SCRIPT_DIR, "config.json")
SCHEMA_PATH = os.path.join(SCRIPT_DIR, "hr_schema.json")
CSV_PATH = os.path.join(SCRIPT_DIR, "hr_data_sample.csv")

MAX_ROWS = 500          # 한 번에 돌려주는 최대 행 수
QUERY_TIMEOUT_SECONDS = 5.0

DEFAULT_MODEL_ID = "global.anthropic.claude-sonnet-4-6"


def _load_json(path: str) -> dict:
    try:
        with open(path, "r", encoding="utf-8") as f:
            return json.load(f)
    except FileNotFoundError:
        return {}
    except Exception as e:
        logger.warning("Failed to load %s: %s", path, e)
        return {}


_config = _load_json(CONFIG_PATH)
_schema = _load_json(SCHEMA_PATH)


def _cfg(key: str, *env_keys: str, default: str = "") -> str:
    for ek in env_keys:
        val = os.environ.get(ek)
        if val:
            return val
    return str(_config.get(key) or default)


REGION = (
    os.environ.get("AWS_REGION")
    or os.environ.get("AWS_DEFAULT_REGION")
    or _config.get("region")
    or "us-west-2"
)
MODEL_ID = _cfg(
    "hr_advisor_model_id",
    "BEDROCK_MODEL_ID",
    "MODEL_ID",
    default=DEFAULT_MODEL_ID,
)

logger.info("hr-text2ql config: region=%s model=%s csv=%s", REGION, MODEL_ID, CSV_PATH)


def _bedrock():
    return boto3.client("bedrock-runtime", region_name=REGION)


def load_schema_description() -> dict:
    return _schema or _load_json(SCHEMA_PATH)


def extract_sql_query(content: str) -> str:
    """<result> 또는 응답 본문에서 실행 가능한 SQL만 추출."""
    text = content or ""
    if "<result>" in text and "</result>" in text:
        start = text.find("<result>") + len("<result>")
        end = text.find("</result>", start)
        text = text[start:end].strip()
    else:
        text = text.strip()

    fence = re.search(r"```(?:sql)?\s*(.*?)```", text, re.DOTALL | re.IGNORECASE)
    if fence:
        text = fence.group(1).strip()

    lines = [
        ln
        for ln in text.splitlines()
        if ln.strip() and not ln.strip().startswith("--")
    ]
    text = "\n".join(lines).strip()

    if not text or text.lstrip().startswith("--"):
        flat = re.sub(r"\s+", " ", content or "")
        match = re.search(
            r"\b(SELECT|WITH|INSERT|UPDATE|DELETE)\b", flat, re.IGNORECASE
        )
        if match:
            text = flat[match.start() :].strip()

    return text.rstrip(";").strip()


def generate_query(question: str) -> str:
    """자연어 질문 → SQLite SELECT."""
    schema = load_schema_description()
    samples = schema.get("sample_queries") or []
    dialect = schema.get("dialect") or "sqlite"

    system = (
        "당신은 사용자 질문에 대한 SQLite SQL 쿼리를 작성하는 유능한 데이터베이스 "
        "엔지니어입니다. HR employees 테이블만 사용하세요. "
        "SELECT/WITH 조회만 작성하고 INSERT/UPDATE/DELETE는 금지합니다. "
        "날짜는 'YYYY-MM-DD' 문자열이므로 DATE 리터럴 대신 문자열로 비교하세요. "
        "<result> 태그 안에는 실행 가능한 SQL 문장만 넣으세요. "
        "주석, 설명, 마크다운 코드블록은 <result> 안에 포함하지 마세요."
    )
    human = (
        f"질문: {question}\n"
        f"방언: {dialect}\n"
        f"샘플 쿼리: {json.dumps(samples, ensure_ascii=False)}\n"
        f"스키마: {json.dumps(schema.get('tables') or schema, ensure_ascii=False)}\n\n"
        "응답 형식:\n"
        "- <result> 태그 안: SELECT/WITH 로 시작하는 SQL 한 문장만\n"
        "- <result> 태그 밖: 필요할 때만 짧은 설명"
    )

    response = _bedrock().converse(
        modelId=MODEL_ID,
        system=[{"text": system}],
        messages=[{"role": "user", "content": [{"text": human}]}],
        inferenceConfig={"maxTokens": 1024, "temperature": 0},
    )
    parts = response.get("output", {}).get("message", {}).get("content") or []
    text = "".join(p.get("text", "") for p in parts if isinstance(p, dict))
    sql = extract_sql_query(text)
    logger.info("generated_query: %s", sql)
    return sql


_COLUMNS = (
    "emp_id", "name", "gender", "birth_date", "address", "department",
    "job_title", "job_grade", "hire_date", "email", "phone",
)

_ALLOWED_ACTIONS = {sqlite3.SQLITE_SELECT, sqlite3.SQLITE_READ, sqlite3.SQLITE_FUNCTION}
if hasattr(sqlite3, "SQLITE_RECURSIVE"):          # WITH RECURSIVE
    _ALLOWED_ACTIONS.add(sqlite3.SQLITE_RECURSIVE)

_rows_cache: list[tuple] | None = None


def _load_rows() -> list[tuple]:
    global _rows_cache
    if _rows_cache is None:
        with open(CSV_PATH, newline="", encoding="utf-8-sig") as f:
            _rows_cache = [tuple((r.get(c) or "").strip() for c in _COLUMNS) for r in csv.DictReader(f)]
        logger.info("loaded %s employee rows", len(_rows_cache))
    return _rows_cache


def _authorizer(action: int, arg1, arg2, db_name, source) -> int:
    """SELECT 와 읽기만 허용. INSERT/UPDATE/DELETE/DDL/ATTACH/PRAGMA/확장 로드는 모두 거부한다."""
    return sqlite3.SQLITE_OK if action in _ALLOWED_ACTIONS else sqlite3.SQLITE_DENY


def _connect() -> sqlite3.Connection:
    """호출마다 새 인메모리 DB. 적재가 끝난 뒤 쓰기 금지·authorizer 를 건다."""
    conn = sqlite3.connect(":memory:")
    conn.execute(
        "CREATE TABLE employees (emp_id TEXT PRIMARY KEY, name TEXT NOT NULL, gender TEXT, "
        "birth_date TEXT, address TEXT, department TEXT, job_title TEXT, job_grade TEXT, "
        "hire_date TEXT, email TEXT, phone TEXT)"
    )
    conn.executemany(f"INSERT INTO employees VALUES ({','.join('?' * len(_COLUMNS))})", _load_rows())
    conn.commit()
    conn.execute("PRAGMA query_only = ON")
    conn.set_authorizer(_authorizer)
    return conn


def is_execution_error(result: str) -> bool:
    return isinstance(result, str) and result.startswith(
        "An error occurred while executing the query:"
    )


def _assert_read_only(sql: str) -> None:
    cleaned = re.sub(r"/\*.*?\*/", " ", sql, flags=re.DOTALL)
    cleaned = re.sub(r"--.*?$", " ", cleaned, flags=re.MULTILINE).strip()
    first = cleaned.split(None, 1)[0].upper() if cleaned else ""
    if first not in ("SELECT", "WITH"):
        raise ValueError(f"Only SELECT/WITH queries are allowed (got {first or 'empty'})")
    if ";" in cleaned.rstrip().rstrip(";"):
        raise ValueError("Only a single statement is allowed")


def execute_query(sql: str) -> str:
    """읽기 전용 SQLite 에서 SQL 실행. 오류는 'An error occurred while executing the query: ...' 로 반환."""
    try:
        _assert_read_only(sql)
        conn = _connect()
        try:
            deadline = time.monotonic() + QUERY_TIMEOUT_SECONDS
            conn.set_progress_handler(lambda: 1 if time.monotonic() > deadline else 0, 10000)
            cur = conn.execute(sql.strip().rstrip(";"))
            names = [d[0] for d in cur.description or []]
            fetched = cur.fetchmany(MAX_ROWS + 1)
        finally:
            conn.close()
        truncated = len(fetched) > MAX_ROWS
        rows = [dict(zip(names, r)) for r in fetched[:MAX_ROWS]]
        logger.info("query result rows=%s truncated=%s", len(rows), truncated)
        if truncated:
            return json.dumps({"rows": rows, "truncated": True, "max_rows": MAX_ROWS}, ensure_ascii=False, default=str)
        return json.dumps(rows, ensure_ascii=False, default=str)
    except Exception as e:
        logger.error("execute_query failed: %s", e)
        return f"An error occurred while executing the query: {e}"


def query(question: str) -> dict[str, Any]:
    """자연어 → SQL 생성 + 실행."""
    sql = generate_query(question)
    result = execute_query(sql)
    return {"question": question, "sql": sql, "result": result}

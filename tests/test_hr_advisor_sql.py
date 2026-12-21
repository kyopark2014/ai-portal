"""hr-advisor: 읽기 전용 SQLite 실행 계층 회귀 테스트 (Continuum: SQL 가드 우회·마스터 자격증명 사용)."""
import importlib.util
import json
import sys
from pathlib import Path

import pytest

HR_DIR = Path(__file__).resolve().parents[1] / "runtime" / "hr-advisor"


@pytest.fixture(scope="module")
def hr():
    spec = importlib.util.spec_from_file_location("hr_text2ql_under_test", HR_DIR / "hr_text2ql.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def _rows(hr, sql):
    return json.loads(hr.execute_query(sql))


def test_valid_select_and_cte(hr):
    assert _rows(hr, "SELECT COUNT(*) AS cnt FROM employees")[0]["cnt"] == 200
    assert _rows(hr, "WITH d AS (SELECT department FROM employees) SELECT COUNT(*) AS n FROM d")[0]["n"] == 200
    assert len(_rows(hr, "SELECT department, COUNT(*) c FROM employees GROUP BY department")) > 1


@pytest.mark.parametrize("sql", [
    "WITH x AS (SELECT 1) DELETE FROM employees",                      # 데이터 변경 CTE 우회
    "WITH x AS (SELECT 1) INSERT INTO employees(emp_id,name) VALUES('a','b')",
    "WITH x AS (SELECT 1) UPDATE employees SET name='x'",
    "SELECT 1; DROP TABLE employees",                                   # 다중 문장
    "ATTACH DATABASE '/tmp/x.db' AS x",
    "PRAGMA query_only=OFF",
    "SELECT load_extension('x')",
    "DROP TABLE employees",
])
def test_mutation_and_escape_attempts_are_rejected(hr, sql):
    assert hr.is_execution_error(hr.execute_query(sql))
    assert _rows(hr, "SELECT COUNT(*) AS cnt FROM employees")[0]["cnt"] == 200   # 데이터는 그대로


def test_state_does_not_leak_between_calls(hr):
    hr.execute_query("WITH x AS (SELECT 1) DELETE FROM employees")
    assert _rows(hr, "SELECT COUNT(*) AS cnt FROM employees")[0]["cnt"] == 200


def test_runaway_query_is_interrupted(hr, monkeypatch):
    monkeypatch.setattr(hr, "QUERY_TIMEOUT_SECONDS", 0.2)
    out = hr.execute_query("WITH RECURSIVE r(n) AS (SELECT 1 UNION ALL SELECT n+1 FROM r) SELECT COUNT(*) FROM r")
    assert hr.is_execution_error(out)


def test_row_cap(hr, monkeypatch):
    monkeypatch.setattr(hr, "MAX_ROWS", 10)
    out = json.loads(hr.execute_query("SELECT * FROM employees"))
    assert out["truncated"] is True and len(out["rows"]) == 10


def test_no_database_credentials_in_runtime_config():
    src = (HR_DIR / "hr_text2ql.py").read_text(encoding="utf-8")
    assert "rds-data" not in src and "secretArn" not in src


def test_execute_query_tool_not_exposed():
    src = (HR_DIR / "mcp_server_hr_advisor.py").read_text(encoding="utf-8")
    assert "def execute_query" not in src and "def query_hr" in src


def test_csv_is_in_docker_image():
    assert "!hr_data_sample.csv" in (HR_DIR / ".dockerignore").read_text(encoding="utf-8")

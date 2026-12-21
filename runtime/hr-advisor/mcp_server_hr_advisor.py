"""Streamable-HTTP MCP server: HR 정보를 읽기 전용 SQLite 에서 text-to-SQL로 조회."""

from __future__ import annotations

import json
import logging
import sys

import hr_text2ql
from mcp.server.mcpserver import MCPServer

logging.basicConfig(
    level=logging.INFO,
    format="%(filename)s:%(lineno)d | %(message)s",
    handlers=[logging.StreamHandler(sys.stderr)],
)
logger = logging.getLogger("hr-advisor")

try:
    # mcp>=2.x: host/stateless_http 는 MCPServer() 가 아니라 run() 인자
    mcp = MCPServer(
        name="hr-advisor",
        instructions=(
            "You look up HR employee information (employees table) from a "
            "read-only dataset. Use query_hr for natural-language questions; "
            "generate_query only shows the SQL that would be used."
        ),
    )
    logger.info("MCP server initialized successfully")
except Exception as e:
    logger.info("Error: %s", e)
    raise


@mcp.tool()
def generate_query(question: str) -> str:
    """
    Generate a SQLite SELECT for the HR employees table.

    question: natural-language HR question (Korean or English)
    return: SQL statement only
    """
    logger.info("generate_query --> question=%s", question)
    try:
        sql = hr_text2ql.generate_query(question)
        logger.info("sql: %s", sql)
        return sql
    except Exception as e:
        logger.error("Error in generate_query: %s", e)
        return f"Error generating SQL: {e}"


@mcp.tool()
def query_hr(question: str) -> str:
    """
    Answer an HR question by generating SQL and querying the read-only dataset.

    question: natural-language question about employees
        (department headcount, employee lookup, tenure, etc.)
    return: JSON with question, sql, and result (or error)
    """
    logger.info("query_hr --> question=%s", question)
    try:
        payload = hr_text2ql.query(question)
        text = json.dumps(payload, ensure_ascii=False, indent=2)
        logger.info("query_hr done: sql=%s", payload.get("sql"))
        return text
    except Exception as e:
        logger.error("Error in query_hr: %s", e)
        return json.dumps(
            {"question": question, "error": str(e)},
            ensure_ascii=False,
        )


if __name__ == "__main__":
    mcp.run(transport="streamable-http", host="0.0.0.0", port=8000, stateless_http=True)

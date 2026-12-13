"""
CPLB Compliance SQLite MCP Server (Stdio JSON-RPC 2.0)

cplb_compliance.db(SQLite)에 읽기 전용(Read-Only)으로 연결하여
AI 에이전트가 자연어 요청을 통해 PB 상품 컴플라이언스 검수 결과를
조회·집계·분석할 수 있도록 4개의 MCP Tool을 제공합니다.
"""

from __future__ import annotations

import json
import os
import re
import sqlite3
import sys
from typing import Any, Optional

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
DB_PATH = os.path.join(BASE_DIR, "cplb_compliance.db")

TOOLS = [
    {
        "name": "get_compliance_summary",
        "description": (
            "전체 CPLB PB 상품 컴플라이언스 검수 현황(PASS/REJECT 건수 및 비율)과 "
            "4가지 결함 유형별 상세 분포를 조회합니다."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {},
            "additionalProperties": False,
        },
    },
    {
        "name": "get_brand_defect_stats",
        "description": (
            "브랜드(곰곰, 탐사, 코멧, 비타할로) 및 카테고리별 전체 상품 수, "
            "반려(REJECT) 건수, 반려율(%)을 집계하여 반환합니다."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "group_by": {
                    "type": "string",
                    "enum": ["brand", "category", "both"],
                    "description": "집계 기준 (brand: 브랜드별, category: 카테고리별, both: 브랜드+카테고리별). 기본값은 brand.",
                    "default": "brand",
                }
            },
            "additionalProperties": False,
        },
    },
    {
        "name": "search_rejected_products",
        "description": (
            "반려(REJECT) 판정된 PB 상품의 상세 정보(상품ID, 브랜드, 상품명, "
            "인증번호, 만료일, 광고문구, 결함사유)를 조건별로 검색합니다."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "brand_name": {
                    "type": "string",
                    "description": "필터링할 브랜드명 (예: 곰곰, 탐사, 코멧, 비타할로)",
                },
                "defect_keyword": {
                    "type": "string",
                    "description": "결함 유형에 포함된 키워드 (예: 누락, 포맷, 만료, 금지어)",
                },
                "limit": {
                    "type": "integer",
                    "description": "최대 조회 건수 (기본값 20, 최대 100)",
                    "default": 20,
                    "minimum": 1,
                    "maximum": 100,
                },
            },
            "additionalProperties": False,
        },
    },
    {
        "name": "run_readonly_sql",
        "description": (
            "cplb_compliance.db에 대해 읽기 전용 SELECT SQL 쿼리를 직접 실행합니다. "
            "테이블: pb_products, compliance_audit_log"
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "query": {
                    "type": "string",
                    "description": "실행할 SELECT 또는 WITH SQL 쿼리 (단일 문장만 허용)",
                }
            },
            "required": ["query"],
            "additionalProperties": False,
        },
    },
]


def get_readonly_connection() -> sqlite3.Connection:
    if not os.path.exists(DB_PATH):
        raise FileNotFoundError(
            f"데이터베이스 파일을 찾을 수 없습니다: {DB_PATH}. "
            "먼저 step1_compliance_check.py를 실행해 주세요."
        )
    uri_path = f"file:{DB_PATH}?mode=ro"
    conn = sqlite3.connect(uri_path, uri=True)
    conn.row_factory = sqlite3.Row
    return conn


def rows_to_dicts(rows: list[sqlite3.Row]) -> list[dict[str, Any]]:
    return [dict(row) for row in rows]


def handle_get_compliance_summary() -> dict[str, Any]:
    with get_readonly_connection() as conn:
        status_rows = conn.execute("""
            SELECT
                audit_status,
                COUNT(*) AS count,
                ROUND(COUNT(*) * 100.0 / (SELECT COUNT(*) FROM compliance_audit_log), 2) AS ratio_pct
            FROM compliance_audit_log
            GROUP BY audit_status
            ORDER BY count DESC
        """).fetchall()

        defect_rows = conn.execute("""
            SELECT
                defect_type,
                COUNT(*) AS count,
                ROUND(COUNT(*) * 100.0 / (
                    SELECT COUNT(*) FROM compliance_audit_log WHERE audit_status = 'REJECT'
                ), 2) AS share_of_rejects_pct
            FROM compliance_audit_log
            WHERE audit_status = 'REJECT'
            GROUP BY defect_type
            ORDER BY count DESC
        """).fetchall()

    return {
        "database": os.path.basename(DB_PATH),
        "status_summary": rows_to_dicts(status_rows),
        "defect_breakdown": rows_to_dicts(defect_rows),
    }


def handle_get_brand_defect_stats(group_by: str = "brand") -> dict[str, Any]:
    if group_by == "category":
        select_cols = "category"
        group_cols = "category"
    elif group_by == "both":
        select_cols = "brand_name, category"
        group_cols = "brand_name, category"
    else:
        select_cols = "brand_name"
        group_cols = "brand_name"

    sql = f"""
        SELECT
            {select_cols},
            COUNT(*) AS total_products,
            SUM(CASE WHEN audit_status = 'REJECT' THEN 1 ELSE 0 END) AS reject_count,
            SUM(CASE WHEN audit_status = 'PASS' THEN 1 ELSE 0 END) AS pass_count,
            ROUND(
                SUM(CASE WHEN audit_status = 'REJECT' THEN 1 ELSE 0 END) * 100.0 / COUNT(*),
                2
            ) AS reject_rate_pct
        FROM compliance_audit_log
        GROUP BY {group_cols}
        ORDER BY reject_rate_pct DESC, reject_count DESC
    """
    with get_readonly_connection() as conn:
        rows = conn.execute(sql).fetchall()

    return {"group_by": group_by, "stats": rows_to_dicts(rows)}


def handle_search_rejected_products(
    brand_name: Optional[str] = None,
    defect_keyword: Optional[str] = None,
    limit: int = 20,
) -> dict[str, Any]:
    safe_limit = max(1, min(int(limit), 100))
    conditions = ["a.audit_status = 'REJECT'"]
    params: list[Any] = []

    if brand_name:
        conditions.append("p.brand_name = ?")
        params.append(brand_name.strip())
    if defect_keyword:
        conditions.append("a.defect_type LIKE ?")
        params.append(f"%{defect_keyword.strip()}%")

    where_clause = " AND ".join(conditions)
    sql = f"""
        SELECT
            a.product_id,
            p.brand_name,
            p.category,
            p.product_name,
            p.cert_number,
            p.expiry_date,
            p.ad_copy,
            a.defect_type,
            a.checked_at
        FROM compliance_audit_log a
        JOIN pb_products p ON a.product_id = p.product_id
        WHERE {where_clause}
        ORDER BY a.product_id ASC
        LIMIT ?
    """
    params.append(safe_limit)

    with get_readonly_connection() as conn:
        rows = conn.execute(sql, params).fetchall()

    return {
        "filters": {
            "brand_name": brand_name,
            "defect_keyword": defect_keyword,
            "limit": safe_limit,
        },
        "returned_count": len(rows),
        "items": rows_to_dicts(rows),
    }


def handle_run_readonly_sql(query: str) -> dict[str, Any]:
    cleaned = query.strip().rstrip(";").strip()
    if ";" in cleaned:
        raise ValueError("보안상 한 번에 하나의 SELECT 쿼리만 실행할 수 있습니다.")
    if not re.match(r"^(SELECT|WITH)\b", cleaned, re.IGNORECASE):
        raise ValueError("읽기 전용 서버이므로 SELECT 또는 WITH 쿼리만 허용됩니다.")

    with get_readonly_connection() as conn:
        cursor = conn.execute(cleaned)
        rows = cursor.fetchmany(200)
        columns = [desc[0] for desc in cursor.description] if cursor.description else []

    return {
        "columns": columns,
        "row_count": len(rows),
        "rows": rows_to_dicts(rows),
        "note": "최대 200행까지만 반환됩니다." if len(rows) == 200 else None,
    }


def call_tool(name: str, arguments: dict[str, Any]) -> dict[str, Any]:
    if name == "get_compliance_summary":
        return handle_get_compliance_summary()
    if name == "get_brand_defect_stats":
        return handle_get_brand_defect_stats(
            group_by=arguments.get("group_by", "brand")
        )
    if name == "search_rejected_products":
        return handle_search_rejected_products(
            brand_name=arguments.get("brand_name"),
            defect_keyword=arguments.get("defect_keyword"),
            limit=arguments.get("limit", 20),
        )
    if name == "run_readonly_sql":
        return handle_run_readonly_sql(query=arguments["query"])
    raise ValueError(f"알 수 없는 도구입니다: {name}")


def send_response(payload: dict[str, Any]) -> None:
    sys.stdout.write(json.dumps(payload, ensure_ascii=False) + "\n")
    sys.stdout.flush()


def handle_request(message: dict[str, Any]) -> None:
    method = message.get("method")
    req_id = message.get("id")
    params = message.get("params") or {}

    # 알림(Notification)에는 응답을 보내지 않음
    if req_id is None:
        return

    try:
        if method == "initialize":
            client_version = params.get("protocolVersion", "2024-11-05")
            result = {
                "protocolVersion": client_version,
                "capabilities": {"tools": {}},
                "serverInfo": {
                    "name": "cplb-compliance-mcp",
                    "version": "1.0.0",
                },
            }
        elif method == "ping":
            result = {}
        elif method == "tools/list":
            result = {"tools": TOOLS}
        elif method == "tools/call":
            tool_name = params.get("name", "")
            tool_args = params.get("arguments") or {}
            try:
                data = call_tool(tool_name, tool_args)
                result = {
                    "content": [
                        {
                            "type": "text",
                            "text": json.dumps(data, ensure_ascii=False, indent=2),
                        }
                    ],
                    "isError": False,
                }
            except Exception as tool_err:
                result = {
                    "content": [
                        {"type": "text", "text": f"도구 실행 오류: {tool_err}"}
                    ],
                    "isError": True,
                }
        else:
            send_response({
                "jsonrpc": "2.0",
                "id": req_id,
                "error": {"code": -32601, "message": f"Method not found: {method}"},
            })
            return

        send_response({"jsonrpc": "2.0", "id": req_id, "result": result})

    except Exception as exc:
        send_response({
            "jsonrpc": "2.0",
            "id": req_id,
            "error": {"code": -32603, "message": str(exc)},
        })


def main() -> None:
    if hasattr(sys.stdin, "reconfigure"):
        sys.stdin.reconfigure(encoding="utf-8", errors="replace")
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8")

    for raw_line in sys.stdin:
        line = raw_line.strip().lstrip("\ufeff")
        if not line:
            continue
        try:
            message = json.loads(line)
        except json.JSONDecodeError:
            continue
        if isinstance(message, dict):
            handle_request(message)


if __name__ == "__main__":
    main()

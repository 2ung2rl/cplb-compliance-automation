"""
Step 4: VS Code 스타일 Split-View 실시간 웹 대시보드 (좌: 대시보드 / 우: AI 자연어 채팅)

외부 pip 패키지 설치 없이 Python 표준 라이브러리(http.server, sqlite3, json)만으로 동작합니다.
오른쪽 채팅창에서 한국어로 질문하면 step2_mcp_server.py(MCP) + Gemini API가 데이터를 조회하고,
조회된 조건과 AI 요약 리포트가 왼쪽 대시보드 화면에 실시간으로 반영됩니다.

실행 방법:
  python step4_web_dashboard.py
"""

from __future__ import annotations

import csv
import html as html_lib
import io
import json
import os
import random
import sqlite3
import threading
import urllib.parse
import webbrowser
from datetime import datetime, timedelta
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any

from step2_llm_mcp_client import (
    MCP_SERVER_PATH,
    RETRYABLE_HTTP_CODES,
    GeminiHTTPError,
    StdioMCPClient,
    call_gemini,
    list_available_gemini_models,
    load_env_values,
    load_gemini_api_key,
    mcp_tools_to_gemini_declarations,
)
from step3_compliance_report import (
    DB_PATH,
    EXPIRING_SOON_DAYS,
    REFERENCE_DATE,
    get_readonly_connection,
)

HOST = "127.0.0.1"
PORT = 8500

UI_SYNC_TOOL_DECLARATION = {
    "name": "update_dashboard_view",
    "description": (
        "왼쪽 대시보드 화면의 필터(브랜드, 카테고리, 결함 키워드)와 "
        "발표용 AI 요약 배너를 실시간으로 업데이트합니다. "
        "사용자가 특정 브랜드/카테고리/결함 조건을 조회하거나 대시보드 반영 또는 초기화를 요청하면 반드시 호출하세요."
    ),
    "parameters": {
        "type": "OBJECT",
        "properties": {
            "brand_name": {
                "type": "STRING",
                "description": "필터링할 브랜드명 (곰곰, 탐사, 코멧, 비타할로 중 하나). 전체 보기는 빈 문자열 ''.",
            },
            "category": {
                "type": "STRING",
                "description": "필터링할 카테고리 (신선/가공식품, 반려동물용품, 생활/주방용품, 건강기능식품 중 하나). 전체 보기는 빈 문자열 ''.",
            },
            "defect_keyword": {
                "type": "STRING",
                "description": "반려 상품 목록에 적용할 결함 키워드 (예: 누락, 포맷, 만료, 금지어). 전체 보기는 빈 문자열 ''.",
            },
            "report_title": {
                "type": "STRING",
                "description": "왼쪽 대시보드 상단 요약 배너에 표시할 한 줄 제목",
            },
            "executive_summary": {
                "type": "STRING",
                "description": "발표용으로 바로 활용할 수 있는 2~3문장 핵심 요약 및 권장 조치",
            },
        },
        "required": ["report_title", "executive_summary"],
    },
}


def rows_to_dicts(rows: list[sqlite3.Row]) -> list[dict[str, Any]]:
    return [dict(row) for row in rows]


def normalize_filter(value: str) -> str:
    cleaned = value.strip()
    if cleaned.lower() in {"전체", "전체 브랜드", "all", "none", "null"}:
        return ""
    return cleaned



def evaluate_compliance_rule(
    cert_number: str | None, expiry_date: str, ad_copy: str
) -> tuple[str, str]:
    """step1_compliance_check.py와 동일한 SQL/업무 규칙으로 단일 상품의 컴플라이언스를 판정합니다."""
    cert_clean = (cert_number or "").strip()
    if not cert_clean:
        return "REJECT", "1. 필수 인증번호 누락"
    parts = cert_clean.split("-")
    is_valid_kc = (
        len(parts) == 3
        and parts[0] == "KC"
        and len(parts[1]) == 4
        and parts[1].startswith("20")
        and parts[1].isdigit()
        and len(parts[2]) == 5
        and parts[2].isdigit()
    )
    if not is_valid_kc:
        return "REJECT", "2. 인증번호 표준 포맷 위반"
    if expiry_date < REFERENCE_DATE:
        return "REJECT", "3. 인증 유효기간 만료"
    if any(kw in ad_copy for kw in ("치료", "100%", "의약품")):
        return "REJECT", "4. 법적 금지어(과대광고) 포함"
    return "PASS", "정상"


def get_readwrite_connection() -> sqlite3.Connection:
    conn = sqlite3.connect(DB_PATH)
    conn.row_factory = sqlite3.Row
    return conn


def admin_list_products(
    search: str = "", limit: int = 30, offset: int = 0
) -> dict[str, Any]:
    """관리자 모달에서 기존/추가된 상품 목록을 검색 및 조회합니다."""
    kw = search.strip()
    conds = ["1=1"]
    params: list[Any] = []
    if kw:
        conds.append(
            "(p.product_id LIKE ? OR p.product_name LIKE ? OR p.brand_name LIKE ? OR a.defect_type LIKE ?)"
        )
        like_kw = f"%{kw}%"
        params.extend([like_kw, like_kw, like_kw, like_kw])
    where_sql = " AND ".join(conds)

    with get_readonly_connection() as conn:
        total = conn.execute(
            f"""
            SELECT COUNT(*)
            FROM pb_products p
            LEFT JOIN compliance_audit_log a ON p.product_id = a.product_id
            WHERE {where_sql}
            """,
            params,
        ).fetchone()[0]

        rows = conn.execute(
            f"""
            SELECT
                p.product_id,
                p.brand_name,
                p.category,
                p.product_name,
                COALESCE(p.cert_number, '') AS cert_number,
                p.expiry_date,
                p.ad_copy,
                p.submitted_at,
                COALESCE(a.audit_status, 'PASS') AS audit_status,
                COALESCE(a.defect_type, '정상') AS defect_type
            FROM pb_products p
            LEFT JOIN compliance_audit_log a ON p.product_id = a.product_id
            WHERE {where_sql}
            ORDER BY p.submitted_at DESC, p.product_id DESC
            LIMIT ? OFFSET ?
            """,
            params + [limit, offset],
        ).fetchall()

    return {
        "total": total,
        "items": rows_to_dicts(rows),
    }


def admin_add_product(payload: dict[str, Any]) -> dict[str, Any]:
    """신규 PB 상품 데이터를 pb_products 및 compliance_audit_log에 동시에 적재합니다."""
    brand_name = str(payload.get("brand_name") or "").strip()
    category = str(payload.get("category") or "").strip()
    product_name = str(payload.get("product_name") or "").strip()
    cert_raw = str(payload.get("cert_number") or "").strip()
    cert_number: str | None = cert_raw if cert_raw else None
    expiry_date = str(payload.get("expiry_date") or "").strip()
    ad_copy = str(payload.get("ad_copy") or "").strip()
    product_id = str(payload.get("product_id") or "").strip().upper()

    if not brand_name or not category or not product_name or not expiry_date or not ad_copy:
        raise ValueError("브랜드, 카테고리, 상품명, 인증 유효기간, 광고문구는 필수 입력 항목입니다.")

    audit_status, defect_type = evaluate_compliance_rule(
        cert_number, expiry_date, ad_copy
    )
    now_date = REFERENCE_DATE
    now_ts = datetime.now().strftime("%Y-%m-%d %H:%M:%S")

    with get_readwrite_connection() as conn:
        if not product_id:
            max_row = conn.execute(
                """
                SELECT MAX(CAST(SUBSTR(product_id, 6) AS INTEGER))
                FROM pb_products
                WHERE product_id LIKE 'CPLB-%'
                """
            ).fetchone()
            next_num = (max_row[0] or 1000) + 1
            product_id = f"CPLB-{next_num:04d}"

        exists = conn.execute(
            "SELECT 1 FROM pb_products WHERE product_id = ?", (product_id,)
        ).fetchone()
        if exists:
            raise ValueError(f"이미 존재하는 상품 ID입니다: {product_id}")

        conn.execute(
            """
            INSERT INTO pb_products (
                product_id, brand_name, category, product_name,
                cert_number, expiry_date, ad_copy, submitted_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                product_id,
                brand_name,
                category,
                product_name,
                cert_number,
                expiry_date,
                ad_copy,
                now_date,
            ),
        )
        conn.execute(
            """
            INSERT INTO compliance_audit_log (
                product_id, brand_name, category, audit_status, defect_type, checked_at
            ) VALUES (?, ?, ?, ?, ?, ?)
            """,
            (
                product_id,
                brand_name,
                category,
                audit_status,
                defect_type,
                now_ts,
            ),
        )
        conn.commit()

    return {
        "product_id": product_id,
        "audit_status": audit_status,
        "defect_type": defect_type,
    }


def admin_delete_products(product_ids: list[str]) -> int:
    """선택한 상품 ID들을 pb_products 및 compliance_audit_log에서 삭제합니다."""
    clean_ids = [pid.strip() for pid in product_ids if pid and pid.strip()]
    if not clean_ids:
        raise ValueError("삭제할 상품 ID가 선택되지 않았습니다.")

    placeholders = ",".join("?" for _ in clean_ids)
    with get_readwrite_connection() as conn:
        conn.execute(
            f"DELETE FROM compliance_audit_log WHERE product_id IN ({placeholders})",
            clean_ids,
        )
        cur = conn.execute(
            f"DELETE FROM pb_products WHERE product_id IN ({placeholders})",
            clean_ids,
        )
        deleted_count = cur.rowcount
        conn.commit()
    return deleted_count


def admin_reset_sample_data() -> int:
    """기본 1,000건 샘플 데이터(step1_compliance_check.py 기준)로 DB를 원복합니다."""
    brands = ["곰곰", "탐사", "코멧", "비타할로"]
    categories = ["신선/가공식품", "반려동물용품", "생활/주방용품", "건강기능식품"]
    normal_copies = [
        "엄선된 원재료로 만든 가성비 상품",
        "온 가족이 안심하고 사용하는 생활필수품",
        "매일 챙기는 건강한 습관",
        "꼼꼼한 품질 검사를 거친 제품",
    ]
    banned_copies = [
        "질병 예방 및 치료에 탁월한 효과",
        "100% 다이어트 보장 최고급 원료",
        "의약품 수준의 즉각적 효능",
    ]

    random.seed(42)
    base_date = datetime(2026, 12, 13)
    products_data = []
    for i in range(1, 1001):
        prod_id = f"CPLB-{i:04d}"
        brand = random.choice(brands)
        category = random.choice(categories)
        prod_name = f"{brand} {category.split('/')[0]} 기획상품 {i}호"

        cert_num: str | None = f"KC-2026-{random.randint(10000, 99999)}"
        exp_date = (base_date + timedelta(days=random.randint(30, 730))).strftime(
            "%Y-%m-%d"
        )
        ad_copy = random.choice(normal_copies)
        submitted_at = (base_date - timedelta(days=random.randint(0, 14))).strftime(
            "%Y-%m-%d"
        )

        rand_val = random.random()
        if rand_val < 0.05:
            cert_num = None
        elif rand_val < 0.09:
            cert_num = f"TEMP_{random.randint(100, 999)}"
        elif rand_val < 0.13:
            exp_date = (base_date - timedelta(days=random.randint(1, 180))).strftime(
                "%Y-%m-%d"
            )
        elif rand_val < 0.16:
            ad_copy = random.choice(banned_copies)

        products_data.append(
            (
                prod_id,
                brand,
                category,
                prod_name,
                cert_num,
                exp_date,
                ad_copy,
                submitted_at,
            )
        )

    with get_readwrite_connection() as conn:
        conn.execute("DROP TABLE IF EXISTS pb_products")
        conn.execute("DROP TABLE IF EXISTS compliance_audit_log")
        conn.execute(
            """
            CREATE TABLE pb_products (
                product_id TEXT PRIMARY KEY,
                brand_name TEXT,
                category TEXT,
                product_name TEXT,
                cert_number TEXT,
                expiry_date TEXT,
                ad_copy TEXT,
                submitted_at TEXT
            )
            """
        )
        conn.executemany(
            "INSERT INTO pb_products VALUES (?, ?, ?, ?, ?, ?, ?, ?)", products_data
        )
        conn.execute(
            """
            CREATE TABLE compliance_audit_log (
                log_id INTEGER PRIMARY KEY AUTOINCREMENT,
                product_id TEXT,
                brand_name TEXT,
                category TEXT,
                audit_status TEXT,
                defect_type TEXT,
                checked_at TEXT
            )
            """
        )
        conn.execute(
            """
            INSERT INTO compliance_audit_log (product_id, brand_name, category, audit_status, defect_type, checked_at)
            SELECT
                product_id,
                brand_name,
                category,
                CASE
                    WHEN cert_number IS NULL OR TRIM(cert_number) = '' THEN 'REJECT'
                    WHEN cert_number NOT LIKE 'KC-20__-_____' THEN 'REJECT'
                    WHEN expiry_date < '2026-12-13' THEN 'REJECT'
                    WHEN ad_copy LIKE '%치료%' OR ad_copy LIKE '%100%' OR ad_copy LIKE '%의약품%' THEN 'REJECT'
                    ELSE 'PASS'
                END AS audit_status,
                CASE
                    WHEN cert_number IS NULL OR TRIM(cert_number) = '' THEN '1. 필수 인증번호 누락'
                    WHEN cert_number NOT LIKE 'KC-20__-_____' THEN '2. 인증번호 표준 포맷 위반'
                    WHEN expiry_date < '2026-12-13' THEN '3. 인증 유효기간 만료'
                    WHEN ad_copy LIKE '%치료%' OR ad_copy LIKE '%100%' OR ad_copy LIKE '%의약품%' THEN '4. 법적 금지어(과대광고) 포함'
                    ELSE '정상'
                END AS defect_type,
                '2026-12-13 14:00:00' AS checked_at
            FROM pb_products
            """
        )
        conn.commit()
    return len(products_data)


def query_action_rows(
    conn: sqlite3.Connection,
    reject_where: str,
    reject_params: list[Any],
    limit: int | None = None,
) -> list[sqlite3.Row]:
    limit_clause = f"LIMIT {int(limit)}" if limit is not None else ""
    return conn.execute(
        f"""
        SELECT
            CASE
                WHEN a.defect_type LIKE '4.%' OR a.defect_type LIKE '1.%' THEN 'P1-긴급'
                WHEN a.defect_type LIKE '3.%' THEN 'P2-높음'
                ELSE 'P3-보통'
            END AS priority,
            a.product_id,
            p.brand_name,
            p.category,
            p.product_name,
            COALESCE(p.cert_number, '(미입력)') AS cert_number,
            p.expiry_date,
            p.ad_copy,
            a.defect_type,
            CASE
                WHEN a.defect_type LIKE '1.%' THEN '필수 KC인증번호 보완 요청 및 판매 보류'
                WHEN a.defect_type LIKE '2.%' THEN '표준 규격(KC-YYYY-XXXXX) 데이터 정합성 수정'
                WHEN a.defect_type LIKE '3.%' THEN '인증서 갱신본 제출 요청'
                WHEN a.defect_type LIKE '4.%' THEN '상세페이지 금지어 즉시 삭제 및 법무 재검수'
                ELSE '검토 필요'
            END AS recommended_action
        FROM compliance_audit_log a
        JOIN pb_products p ON a.product_id = p.product_id
        WHERE {reject_where}
        ORDER BY priority ASC, p.brand_name ASC, a.product_id ASC
        {limit_clause}
        """,
        reject_params,
    ).fetchall()


def export_action_rows_csv(
    brand_name: str = "", category: str = "", defect_keyword: str = ""
) -> bytes:
    """현재 필터가 적용된 전체 반려 상품 리스트를 Excel 호환 CSV(UTF-8 BOM) 바이트로 반환합니다."""
    brand = normalize_filter(brand_name)
    cat = normalize_filter(category)
    defect = normalize_filter(defect_keyword)

    conds = ["a.audit_status = 'REJECT'"]
    params: list[Any] = []
    if brand:
        conds.append("a.brand_name = ?")
        params.append(brand)
    if cat:
        conds.append("a.category = ?")
        params.append(cat)
    if defect:
        conds.append("a.defect_type LIKE ?")
        params.append(f"%{defect}%")
    where_sql = " AND ".join(conds)

    with get_readonly_connection() as conn:
        rows = query_action_rows(conn, where_sql, params, limit=None)

    buf = io.StringIO()
    writer = csv.writer(buf)
    writer.writerow(
        [
            "우선순위",
            "상품ID",
            "브랜드",
            "카테고리",
            "상품명",
            "인증번호",
            "인증만료일",
            "상세광고문구",
            "결함유형",
            "권장조치",
        ]
    )
    for r in rows:
        writer.writerow(
            [
                r["priority"],
                r["product_id"],
                r["brand_name"],
                r["category"],
                r["product_name"],
                r["cert_number"],
                r["expiry_date"],
                r["ad_copy"],
                r["defect_type"],
                r["recommended_action"],
            ]
        )
    return buf.getvalue().encode("utf-8-sig")


def query_dashboard_data(
    brand_name: str = "",
    category: str = "",
    defect_keyword: str = "",
) -> dict[str, Any]:
    """현재 필터 조건에 맞춰 왼쪽 대시보드 전체 데이터를 SQLite에서 실시간 조회합니다."""
    brand = normalize_filter(brand_name)
    cat = normalize_filter(category)
    defect = normalize_filter(defect_keyword)

    base_conds = ["1=1"]
    base_params: list[Any] = []
    if brand:
        base_conds.append("a.brand_name = ?")
        base_params.append(brand)
    if cat:
        base_conds.append("a.category = ?")
        base_params.append(cat)

    base_where = " AND ".join(base_conds)

    reject_conds = list(base_conds) + ["a.audit_status = 'REJECT'"]
    reject_params = list(base_params)
    if defect:
        reject_conds.append("a.defect_type LIKE ?")
        reject_params.append(f"%{defect}%")
    reject_where = " AND ".join(reject_conds)

    with get_readonly_connection() as conn:
        kpi_row = conn.execute(
            f"""
            SELECT
                COUNT(*) AS total_count,
                SUM(CASE WHEN a.audit_status = 'PASS' THEN 1 ELSE 0 END) AS pass_count,
                SUM(CASE WHEN a.audit_status = 'REJECT' THEN 1 ELSE 0 END) AS reject_count,
                ROUND(
                    SUM(CASE WHEN a.audit_status = 'REJECT' THEN 1 ELSE 0 END) * 100.0
                    / NULLIF(COUNT(*), 0),
                    2
                ) AS reject_rate_pct
            FROM compliance_audit_log a
            WHERE {base_where}
            """,
            base_params,
        ).fetchone()
        kpis = dict(kpi_row) if kpi_row else {
            "total_count": 0,
            "pass_count": 0,
            "reject_count": 0,
            "reject_rate_pct": 0.0,
        }
        kpis["total_count"] = kpis["total_count"] or 0
        kpis["pass_count"] = kpis["pass_count"] or 0
        kpis["reject_count"] = kpis["reject_count"] or 0
        kpis["reject_rate_pct"] = kpis["reject_rate_pct"] or 0.0
        kpis["pass_rate_pct"] = (
            round(100.0 - float(kpis["reject_rate_pct"]), 2)
            if kpis["total_count"] > 0
            else 0.0
        )

        defect_rows = conn.execute(
            f"""
            SELECT
                a.defect_type,
                COUNT(*) AS cnt,
                ROUND(
                    COUNT(*) * 100.0 / NULLIF(SUM(COUNT(*)) OVER (), 0),
                    2
                ) AS share_pct
            FROM compliance_audit_log a
            WHERE {reject_where}
            GROUP BY a.defect_type
            ORDER BY cnt DESC
            """,
            reject_params,
        ).fetchall()

        brand_cat_rows = conn.execute(
            f"""
            WITH brand_category_agg AS (
                SELECT
                    a.brand_name,
                    a.category,
                    COUNT(*) AS total_count,
                    SUM(CASE WHEN a.audit_status = 'PASS' THEN 1 ELSE 0 END) AS pass_count,
                    SUM(CASE WHEN a.audit_status = 'REJECT' THEN 1 ELSE 0 END) AS reject_count
                FROM compliance_audit_log a
                WHERE {base_where}
                GROUP BY a.brand_name, a.category
            )
            SELECT
                RANK() OVER (
                    ORDER BY (reject_count * 1.0 / total_count) DESC, reject_count DESC
                ) AS risk_rank,
                brand_name,
                category,
                total_count,
                pass_count,
                reject_count,
                ROUND(reject_count * 100.0 / total_count, 2) AS reject_rate_pct,
                COALESCE(
                    ROUND(reject_count * 100.0 / NULLIF(SUM(reject_count) OVER (), 0), 2),
                    0.0
                ) AS share_of_total_rejects_pct
            FROM brand_category_agg
            ORDER BY risk_rank ASC, brand_name ASC, category ASC
            """,
            base_params,
        ).fetchall()

        action_rows = query_action_rows(conn, reject_where, reject_params, limit=None)

        expiring_rows = conn.execute(
            f"""
            SELECT
                p.product_id,
                p.brand_name,
                p.category,
                p.product_name,
                p.cert_number,
                p.expiry_date,
                CAST(julianday(p.expiry_date) - julianday(?) AS INTEGER) AS days_remaining
            FROM compliance_audit_log a
            JOIN pb_products p ON a.product_id = p.product_id
            WHERE {base_where}
              AND a.audit_status = 'PASS'
              AND julianday(p.expiry_date) - julianday(?) BETWEEN 0 AND ?
            ORDER BY days_remaining ASC, p.product_id ASC
            LIMIT 20
            """,
            [REFERENCE_DATE] + base_params + [REFERENCE_DATE, EXPIRING_SOON_DAYS],
        ).fetchall()

    return {
        "reference_date": REFERENCE_DATE,
        "expiring_soon_days": EXPIRING_SOON_DAYS,
        "generated_at": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
        "filters": {
            "brand_name": brand,
            "category": cat,
            "defect_keyword": defect,
        },
        "kpis": kpis,
        "defects": rows_to_dicts(defect_rows),
        "brand_cat_rows": rows_to_dicts(brand_cat_rows),
        "action_rows": rows_to_dicts(action_rows),
        "expiring_rows": rows_to_dicts(expiring_rows),
    }


def _run_chat_single_model(
    question: str,
    current_filters: dict[str, str],
    api_key: str,
    model_name: str,
) -> dict[str, Any]:
    """지정한 단일 모델로 MCP + Gemini 질의를 처리합니다."""
    with StdioMCPClient(MCP_SERVER_PATH) as mcp_client:
        mcp_tools = mcp_client.list_tools()
        declarations = mcp_tools_to_gemini_declarations(mcp_tools)
        declarations.append(UI_SYNC_TOOL_DECLARATION)

        filter_context = json.dumps(current_filters, ensure_ascii=False)
        prompt_text = (
            f"[현재 왼쪽 대시보드 필터 상태: {filter_context}]\n"
            f"사용자 질문: {question}\n\n"
            "지침: 먼저 적절한 MCP 도구로 DB의 실제 데이터를 조회하세요. "
            "그리고 사용자가 특정 브랜드/카테고리/결함 유형 조회나 대시보드 변경·초기화를 원할 경우 "
            "`update_dashboard_view` 도구도 함께 호출해 왼쪽 대시보드를 동기화하세요."
        )

        contents: list[dict[str, Any]] = [
            {"role": "user", "parts": [{"text": prompt_text}]}
        ]

        tool_trace: list[dict[str, Any]] = []
        dashboard_patch: dict[str, str] | None = None
        custom_sql_result: dict[str, Any] | None = None
        answer_text = ""

        for _ in range(6):
            resp = call_gemini(api_key, model_name, contents, declarations)
            candidates = resp.get("candidates") or []
            if not candidates:
                raise RuntimeError(f"Gemini 응답이 비어 있습니다: {resp}")

            model_content = candidates[0].get("content") or {}
            parts = model_content.get("parts") or []
            contents.append(model_content)

            function_calls = [p["functionCall"] for p in parts if "functionCall" in p]
            if not function_calls:
                text_parts = [p["text"] for p in parts if "text" in p]
                answer_text = "\n".join(text_parts).strip()
                break

            response_parts: list[dict[str, Any]] = []
            for fc in function_calls:
                tool_name = fc["name"]
                tool_args = fc.get("args") or {}
                tool_trace.append({"name": tool_name, "args": tool_args})

                if tool_name == "update_dashboard_view":
                    dashboard_patch = {
                        "brand_name": normalize_filter(str(tool_args.get("brand_name") or "")),
                        "category": normalize_filter(str(tool_args.get("category") or "")),
                        "defect_keyword": normalize_filter(str(tool_args.get("defect_keyword") or "")),
                        "report_title": str(tool_args.get("report_title") or "AI 분석 리포트"),
                        "executive_summary": str(tool_args.get("executive_summary") or ""),
                    }
                    tool_output: dict[str, Any] = {
                        "result": {"status": "ok", "applied_filters": dashboard_patch}
                    }
                else:
                    tool_output = mcp_client.call_tool(tool_name, tool_args)
                    if tool_name == "run_readonly_sql" and isinstance(
                        tool_output.get("result"), dict
                    ):
                        res_obj = tool_output["result"]
                        if "columns" in res_obj and "rows" in res_obj:
                            custom_sql_result = {
                                "query": tool_args.get("query", ""),
                                "columns": res_obj["columns"],
                                "rows": res_obj["rows"][:25],
                                "row_count": res_obj.get("row_count", len(res_obj["rows"])),
                            }

                response_parts.append(
                    {
                        "functionResponse": {
                            "name": tool_name,
                            "response": tool_output,
                        }
                    }
                )

            contents.append({"role": "user", "parts": response_parts})

        if not answer_text:
            answer_text = "요청하신 조건으로 데이터 조회 및 대시보드 업데이트를 완료했습니다."

    active_filters = (
        {
            "brand_name": dashboard_patch["brand_name"],
            "category": dashboard_patch["category"],
            "defect_keyword": dashboard_patch["defect_keyword"],
        }
        if dashboard_patch is not None
        else {
            "brand_name": current_filters.get("brand_name", ""),
            "category": current_filters.get("category", ""),
            "defect_keyword": current_filters.get("defect_keyword", ""),
        }
    )

    dashboard_data = query_dashboard_data(
        brand_name=active_filters["brand_name"],
        category=active_filters["category"],
        defect_keyword=active_filters["defect_keyword"],
    )

    return {
        "answer": answer_text,
        "used_model": model_name,
        "tool_trace": tool_trace,
        "dashboard_updated": dashboard_patch is not None or custom_sql_result is not None,
        "report_title": dashboard_patch["report_title"] if dashboard_patch else "",
        "executive_summary": dashboard_patch["executive_summary"] if dashboard_patch else "",
        "custom_sql_result": custom_sql_result,
        "dashboard_data": dashboard_data,
    }


def run_chat_with_mcp(
    question: str,
    current_filters: dict[str, str],
    api_key: str,
    model_candidates: list[str],
    selected_model: str = "auto",
) -> dict[str, Any]:
    """선택된 모델 우선으로 실행하고, 일시 지연(503/429) 시 다른 모델로 자동 전환합니다."""
    ordered = list(model_candidates)
    if selected_model and selected_model != "auto":
        ordered = [selected_model] + [m for m in model_candidates if m != selected_model]

    last_err: Exception | None = None
    for idx, candidate in enumerate(ordered[:5]):
        try:
            return _run_chat_single_model(question, current_filters, api_key, candidate)
        except GeminiHTTPError as err:
            last_err = err
            if err.status_code in RETRYABLE_HTTP_CODES and idx + 1 < len(ordered[:5]):
                continue
            raise
    if last_err is not None:
        raise last_err
    raise RuntimeError("사용 가능한 모델이 없습니다.")


HTML_PAGE = """<!DOCTYPE html>
<html lang="ko">
<head>
<meta charset="UTF-8" />
<meta name="viewport" content="width=device-width, initial-scale=1.0" />
<title>CPLB 컴플라이언스 실시간 AI 대시보드</title>
<style>
  * { box-sizing: border-box; }
  body {
    margin: 0;
    font-family: "Malgun Gothic", "Apple SD Gothic Neo", sans-serif;
    background: #f3f5f9;
    color: #1f2937;
    height: 100vh;
    overflow: hidden;
  }
  .workspace {
    display: grid;
    grid-template-columns: 1fr 420px;
    height: 100vh;
  }
  /* 왼쪽 대시보드 패널 */
  .dashboard-pane {
    overflow-y: auto;
    padding: 24px 28px;
    background: #f3f5f9;
  }
  .dash-header {
    display: flex;
    justify-content: space-between;
    align-items: flex-start;
    gap: 16px;
    margin-bottom: 16px;
    border-bottom: 2px solid #e5e7eb;
    padding-bottom: 14px;
  }
  .dash-header h1 {
    margin: 0 0 6px 0;
    font-size: 21px;
    color: #111827;
  }
  .meta-line {
    font-size: 12px;
    color: #6b7280;
  }
  .header-actions {
    display: flex;
    gap: 8px;
    flex-shrink: 0;
  }
  .btn {
    border: 1px solid #d1d5db;
    background: #ffffff;
    color: #374151;
    padding: 7px 12px;
    border-radius: 8px;
    font-size: 12px;
    font-weight: 600;
    cursor: pointer;
    transition: all 0.15s;
  }
  .btn:hover { background: #f9fafb; border-color: #9ca3af; }
  .btn-primary {
    background: #2563eb;
    color: #ffffff;
    border-color: #2563eb;
  }
  .btn-primary:hover { background: #1d4ed8; }
  .btn-excel {
    background: #059669;
    color: #ffffff;
    border-color: #059669;
  }
  .btn-excel:hover { background: #047857; }
  .btn-admin {
    background: #1f2937;
    color: #ffffff;
    border-color: #1f2937;
  }
  .btn-admin:hover { background: #111827; }
  .btn-danger {
    background: #dc2626;
    color: #ffffff;
    border-color: #dc2626;
  }
  .btn-danger:hover { background: #b91c1c; }
  .card-header-row {
    display: flex;
    justify-content: space-between;
    align-items: center;
    gap: 12px;
    margin-bottom: 14px;
  }
  .card-header-row h2 { margin: 0; }
  .badge-pass { background: #d1fae5; color: #065f46; }
  .badge-reject { background: #fee2e2; color: #b91c1c; }
  .pagination-bar {
    display: flex;
    justify-content: space-between;
    align-items: center;
    flex-wrap: wrap;
    gap: 10px;
    margin-top: 14px;
    padding-top: 12px;
    border-top: 1px solid #f3f4f6;
  }
  .pagination-info { font-size: 12px; color: #6b7280; }
  .pagination-controls { display: flex; align-items: center; gap: 4px; }
  .page-btn {
    min-width: 30px;
    height: 30px;
    padding: 0 8px;
    border: 1px solid #d1d5db;
    background: #ffffff;
    color: #374151;
    border-radius: 6px;
    font-size: 12px;
    font-weight: 600;
    cursor: pointer;
    transition: all 0.15s;
  }
  .page-btn:hover:not(:disabled) {
    border-color: #2563eb;
    color: #2563eb;
    background: #eff6ff;
  }
  .page-btn.active {
    background: #2563eb;
    color: #ffffff;
    border-color: #2563eb;
  }
  .page-btn:disabled { opacity: 0.4; cursor: not-allowed; }
  .page-ellipsis { padding: 0 4px; color: #9ca3af; font-size: 12px; }
  .modal-backdrop {
    display: none;
    position: fixed;
    inset: 0;
    background: rgba(17, 24, 39, 0.55);
    z-index: 1000;
    align-items: center;
    justify-content: center;
    padding: 20px;
  }
  .modal-backdrop.open { display: flex; }
  .modal-box {
    background: #ffffff;
    width: 100%;
    max-width: 860px;
    max-height: 88vh;
    border-radius: 14px;
    box-shadow: 0 20px 45px rgba(0, 0, 0, 0.25);
    display: flex;
    flex-direction: column;
    overflow: hidden;
  }
  .modal-header {
    padding: 16px 22px;
    border-bottom: 1px solid #e5e7eb;
    display: flex;
    justify-content: space-between;
    align-items: center;
    background: #f9fafb;
  }
  .modal-header h3 { margin: 0; font-size: 16px; color: #111827; }
  .modal-close {
    border: none;
    background: transparent;
    font-size: 20px;
    color: #6b7280;
    cursor: pointer;
    line-height: 1;
  }
  .modal-close:hover { color: #111827; }
  .modal-tabs {
    display: flex;
    gap: 8px;
    padding: 12px 22px 0 22px;
    border-bottom: 1px solid #e5e7eb;
    background: #ffffff;
  }
  .modal-tab {
    padding: 9px 14px;
    border: none;
    background: transparent;
    font-size: 13px;
    font-weight: 700;
    color: #6b7280;
    border-bottom: 2px solid transparent;
    cursor: pointer;
  }
  .modal-tab.active { color: #2563eb; border-bottom-color: #2563eb; }
  .modal-body { padding: 20px 22px; overflow-y: auto; flex: 1; }
  .tab-panel { display: none; }
  .tab-panel.active { display: block; }
  .form-grid { display: grid; grid-template-columns: repeat(2, 1fr); gap: 14px; }
  .form-group { display: flex; flex-direction: column; gap: 5px; }
  .form-group.full { grid-column: 1 / -1; }
  .form-group label { font-size: 12px; font-weight: 700; color: #374151; }
  .form-group input, .form-group select {
    padding: 8px 10px;
    border: 1px solid #d1d5db;
    border-radius: 8px;
    font-size: 13px;
    font-family: inherit;
  }
  .form-group input:focus, .form-group select:focus { outline: none; border-color: #2563eb; }
  .form-hint { font-size: 11px; color: #6b7280; }
  .drop-zone {
    border: 1.5px dashed #cbd5e1;
    border-radius: 10px;
    background: #f8fafc;
    padding: 18px 16px;
    text-align: center;
    cursor: pointer;
    transition: all 0.15s ease;
  }
  .drop-zone:hover, .drop-zone.dragover {
    border-color: #2563eb;
    background: #eff6ff;
  }
  .drop-zone-icon {
    font-size: 24px;
    margin-bottom: 4px;
  }
  .drop-zone-text {
    font-size: 13px;
    color: #475569;
    line-height: 1.5;
  }
  .drop-zone-link {
    display: inline-block;
    margin-top: 4px;
    padding: 3px 10px;
    font-size: 12px;
    font-weight: 600;
    color: #2563eb;
    background: #ffffff;
    border: 1px solid #cbd5e1;
    border-radius: 6px;
    text-decoration: underline;
  }
  .drop-zone-preview {
    margin-top: 10px;
    display: none;
    align-items: center;
    justify-content: center;
    gap: 10px;
    font-size: 12px;
    color: #1e293b;
  }
  .drop-zone-preview.active {
    display: flex;
  }
  .drop-zone-preview img {
    max-height: 64px;
    border-radius: 6px;
    border: 1px solid #cbd5e1;
  }
  .drop-zone-clear {
    border: 1px solid #fca5a5;
    background: #fef2f2;
    color: #dc2626;
    border-radius: 6px;
    padding: 2px 8px;
    font-size: 11px;
    font-weight: 600;
    cursor: pointer;
  }
  .admin-toolbar {
    display: flex;
    justify-content: space-between;
    align-items: center;
    gap: 10px;
    margin-bottom: 12px;
    flex-wrap: wrap;
  }
  .admin-search-box { display: flex; gap: 6px; flex: 1; min-width: 240px; }
  .admin-search-box input {
    flex: 1;
    padding: 7px 10px;
    border: 1px solid #d1d5db;
    border-radius: 8px;
    font-size: 12.5px;
  }
  .admin-toast {
    display: none;
    padding: 10px 14px;
    border-radius: 8px;
    font-size: 12.5px;
    font-weight: 600;
    margin-bottom: 14px;
  }
  .admin-toast.ok {
    display: block;
    background: #d1fae5;
    color: #065f46;
    border: 1px solid #6ee7b7;
  }
  .admin-toast.err {
    display: block;
    background: #fee2e2;
    color: #991b1b;
    border: 1px solid #fca5a5;
  }

  .filter-bar {
    display: flex;
    flex-wrap: wrap;
    align-items: center;
    gap: 8px;
    margin-bottom: 18px;
  }
  .pill {
    border: 1px solid #d1d5db;
    background: #ffffff;
    color: #374151;
    padding: 6px 13px;
    border-radius: 999px;
    font-size: 13px;
    font-weight: 600;
    cursor: pointer;
    transition: all 0.15s;
  }
  .pill:hover { border-color: #2563eb; color: #2563eb; }
  .pill.active {
    background: #2563eb;
    color: #ffffff;
    border-color: #2563eb;
  }
  .active-filter-tag {
    margin-left: auto;
    font-size: 12px;
    background: #dbeafe;
    color: #1e40af;
    padding: 5px 11px;
    border-radius: 8px;
    font-weight: 600;
  }

  .ai-banner {
    display: none;
    background: linear-gradient(135deg, #eff6ff 0%, #ffffff 100%);
    border: 1px solid #93c5fd;
    border-left: 5px solid #2563eb;
    border-radius: 12px;
    padding: 16px 18px;
    margin-bottom: 18px;
    box-shadow: 0 2px 8px rgba(37, 99, 235, 0.08);
    animation: flashUpdate 0.6s ease;
  }
  .ai-banner.visible { display: block; }
  .ai-banner-title {
    font-size: 14px;
    font-weight: 700;
    color: #1e3a8a;
    margin-bottom: 6px;
  }
  .ai-banner-body {
    font-size: 13px;
    line-height: 1.55;
    color: #1f2937;
    white-space: pre-wrap;
  }
  @keyframes flashUpdate {
    0% { transform: scale(0.99); box-shadow: 0 0 0 4px rgba(37, 99, 235, 0.25); }
    100% { transform: scale(1); box-shadow: 0 2px 8px rgba(37, 99, 235, 0.08); }
  }

  .kpi-grid {
    display: grid;
    grid-template-columns: repeat(4, 1fr);
    gap: 14px;
    margin-bottom: 18px;
  }
  .kpi-card {
    background: #ffffff;
    border-radius: 12px;
    padding: 16px 18px;
    box-shadow: 0 1px 4px rgba(0, 0, 0, 0.06);
  }
  .kpi-title { font-size: 12px; color: #6b7280; margin-bottom: 6px; }
  .kpi-num { font-size: 25px; font-weight: 700; }
  .kpi-sub { font-size: 11px; color: #6b7280; margin-top: 4px; }
  .ok { color: #059669; }
  .danger { color: #dc2626; }
  .warn { color: #d97706; }

  .card {
    background: #ffffff;
    border-radius: 12px;
    padding: 18px 20px;
    margin-bottom: 16px;
    box-shadow: 0 1px 4px rgba(0, 0, 0, 0.06);
  }
  .card h2 {
    margin: 0 0 14px 0;
    font-size: 15px;
    color: #111827;
  }
  .bar-row {
    display: grid;
    grid-template-columns: 215px 1fr 110px;
    align-items: center;
    gap: 10px;
    margin-bottom: 9px;
    font-size: 13px;
  }
  .bar-track {
    background: #e5e7eb;
    height: 12px;
    border-radius: 999px;
    overflow: hidden;
  }
  .bar-fill {
    background: #2563eb;
    height: 100%;
    border-radius: 999px;
    transition: width 0.35s ease;
  }
  .bar-value { text-align: right; font-weight: 600; font-size: 12px; }

  table {
    width: 100%;
    border-collapse: collapse;
    font-size: 12.5px;
  }
  th, td {
    padding: 9px 10px;
    text-align: left;
    border-bottom: 1px solid #e5e7eb;
  }
  th { background: #f9fafb; color: #374151; font-weight: 600; }
  .danger-text { color: #dc2626; font-weight: 600; }
  .warn-text { color: #d97706; font-weight: 700; }
  .badge {
    display: inline-block;
    padding: 2px 8px;
    border-radius: 999px;
    font-size: 11px;
    font-weight: 600;
  }
  .badge-p1 { background: #fee2e2; color: #b91c1c; }
  .badge-p2 { background: #fef3c7; color: #b45309; }
  .badge-p3 { background: #e0f2fe; color: #0369a1; }
  .empty-state {
    font-size: 13px;
    color: #6b7280;
    padding: 12px 0;
  }

  /* 오른쪽 VS Code / Antigravity 스타일 채팅 패널 */
  .chat-pane {
    display: flex;
    flex-direction: column;
    background: #18181b;
    color: #f4f4f5;
    border-left: 1px solid #27272a;
    height: 100vh;
  }
  .chat-header {
    padding: 14px 16px;
    border-bottom: 1px solid #27272a;
    background: #1f1f23;
  }
  .chat-header-title {
    font-size: 14px;
    font-weight: 700;
    display: flex;
    align-items: center;
    justify-content: space-between;
  }
  .mcp-status {
    font-size: 11px;
    background: rgba(16, 185, 129, 0.15);
    color: #34d399;
    padding: 3px 8px;
    border-radius: 999px;
    font-weight: 600;
  }
  .chat-sub {
    font-size: 11px;
    color: #a1a1aa;
    margin-top: 4px;
  }
  .model-row {
    display: flex;
    align-items: center;
    gap: 8px;
    margin-top: 8px;
  }
  .model-row label {
    font-size: 11px;
    color: #a1a1aa;
    white-space: nowrap;
  }
  .model-select {
    flex: 1;
    background: #27272a;
    color: #f4f4f5;
    border: 1px solid #3f3f46;
    border-radius: 7px;
    padding: 4px 8px;
    font-size: 11.5px;
    outline: none;
    cursor: pointer;
  }
  .model-select:focus { border-color: #3b82f6; }
  .quick-prompts {
    padding: 10px 14px;
    border-bottom: 1px solid #27272a;
    display: flex;
    flex-wrap: wrap;
    gap: 6px;
    background: #1a1a1e;
  }
  .chip {
    background: #27272a;
    color: #e4e4e7;
    border: 1px solid #3f3f46;
    border-radius: 8px;
    padding: 5px 9px;
    font-size: 11px;
    cursor: pointer;
    text-align: left;
  }
  .chip:hover { background: #3f3f46; border-color: #60a5fa; }

  .chat-messages {
    flex: 1;
    overflow-y: auto;
    padding: 14px;
    display: flex;
    flex-direction: column;
    gap: 12px;
  }
  .msg {
    max-width: 94%;
    border-radius: 12px;
    padding: 10px 13px;
    font-size: 13px;
    line-height: 1.5;
    white-space: pre-wrap;
    word-break: break-word;
  }
  .msg-user {
    align-self: flex-end;
    background: #2563eb;
    color: #ffffff;
  }
  .msg-ai {
    align-self: flex-start;
    background: #27272a;
    color: #f4f4f5;
    border: 1px solid #3f3f46;
  }
  .trace-box {
    margin-bottom: 8px;
    padding-bottom: 8px;
    border-bottom: 1px solid #3f3f46;
    font-size: 11px;
    color: #93c5fd;
  }
  .sync-badge {
    display: inline-block;
    margin-top: 8px;
    font-size: 11px;
    background: rgba(37, 99, 235, 0.25);
    color: #93c5fd;
    padding: 3px 8px;
    border-radius: 6px;
  }
  .chat-loading {
    align-self: flex-start;
    background: #27272a;
    border: 1px solid #3f3f46;
    border-radius: 12px;
    padding: 10px 13px;
    font-size: 12px;
    color: #a1a1aa;
  }
  .chat-input-area {
    padding: 12px 14px;
    border-top: 1px solid #27272a;
    background: #1f1f23;
    display: flex;
    gap: 8px;
    align-items: flex-end;
  }
  textarea {
    flex: 1;
    background: #27272a;
    color: #f4f4f5;
    border: 1px solid #3f3f46;
    border-radius: 10px;
    padding: 9px 11px;
    font-family: inherit;
    font-size: 13px;
    resize: none;
    min-height: 42px;
    max-height: 110px;
    outline: none;
  }
  textarea:focus { border-color: #3b82f6; }
  .send-btn {
    background: #2563eb;
    color: #ffffff;
    border: none;
    border-radius: 10px;
    padding: 0 14px;
    height: 42px;
    font-size: 13px;
    font-weight: 700;
    cursor: pointer;
  }
  .send-btn:disabled { opacity: 0.5; cursor: not-allowed; }

  @media print {
    body { height: auto; overflow: visible; background: #ffffff; }
    .workspace { display: block; height: auto; }
    .chat-pane, .header-actions, .filter-bar { display: none !important; }
    .dashboard-pane { overflow: visible; padding: 0; }
  }
</style>
</head>
<body>
<div class="workspace">
  <!-- 왼쪽 대시보드 영역 -->
  <main class="dashboard-pane" id="dashboardPane">
    <div class="dash-header">
      <div>
        <h1>CPLB PB 상품 컴플라이언스 실시간 대시보드</h1>
        <div class="meta-line" id="metaLine">기준일: __REF_DATE__ | SQLite + MCP 실시간 연동</div>
      </div>
      <div class="header-actions">
        <button class="btn" onclick="resetDashboard()">전체 초기화</button>
        <button class="btn btn-primary" onclick="window.print()">발표용 PDF 저장 / 인쇄</button>
        <button class="btn btn-admin" onclick="openAdminModal()">⚙️ 관리자 설정</button>
      </div>
    </div>

    <div class="filter-bar">
      <button class="pill active" data-brand="" onclick="selectBrand('')">전체 브랜드</button>
      <button class="pill" data-brand="곰곰" onclick="selectBrand('곰곰')">곰곰</button>
      <button class="pill" data-brand="탐사" onclick="selectBrand('탐사')">탐사</button>
      <button class="pill" data-brand="코멧" onclick="selectBrand('코멧')">코멧</button>
      <button class="pill" data-brand="비타할로" onclick="selectBrand('비타할로')">비타할로</button>
      <div class="active-filter-tag" id="activeFilterTag">현재 보기: 전체</div>
    </div>

    <div class="ai-banner" id="aiBanner">
      <div class="ai-banner-title" id="aiBannerTitle"></div>
      <div class="ai-banner-body" id="aiBannerBody"></div>
    </div>

    <div class="card" id="customSqlCard" style="display:none; border-left: 5px solid #10b981;">
      <h2 id="customSqlTitle">AI 맞춤 SQL 조회 결과</h2>
      <div id="customSqlContainer"></div>
    </div>

    <div class="kpi-grid">
      <div class="kpi-card">
        <div class="kpi-title">검수 대상 상품</div>
        <div class="kpi-num" id="kpiTotal">-</div>
        <div class="kpi-sub" id="kpiTotalSub">실시간 DB 집계</div>
      </div>
      <div class="kpi-card">
        <div class="kpi-title">정상 통과 (PASS)</div>
        <div class="kpi-num ok" id="kpiPass">-</div>
        <div class="kpi-sub" id="kpiPassSub">-</div>
      </div>
      <div class="kpi-card">
        <div class="kpi-title">컴플라이언스 반려 (REJECT)</div>
        <div class="kpi-num danger" id="kpiReject">-</div>
        <div class="kpi-sub" id="kpiRejectSub">-</div>
      </div>
      <div class="kpi-card">
        <div class="kpi-title">__EXP_DAYS__일 내 만료 임박</div>
        <div class="kpi-num warn" id="kpiExpiring">-</div>
        <div class="kpi-sub">현재 PASS 중 선제 갱신 필요</div>
      </div>
    </div>

    <div class="card">
      <h2>1. 반려(REJECT) 결함 유형 분포</h2>
      <div id="defectBars"></div>
    </div>

    <div class="card">
      <h2>2. 브랜드 × 카테고리 리스크 순위 (SQL Window Function)</h2>
      <div id="brandCatTable"></div>
    </div>

    <div class="card">
      <div class="card-header-row">
        <h2 id="actionCardTitle">3. 조치 필요 반려 상품 리스트</h2>
        <button class="btn btn-excel" onclick="downloadActionExcel()">📥 엑셀 다운로드</button>
      </div>
      <div id="actionTable"></div>
      <div id="actionPagination"></div>
    </div>

    <div class="card">
      <h2>4. 향후 __EXP_DAYS__일 이내 인증 만료 임박 사전 경보</h2>
      <div id="expiringTable"></div>
    </div>
  </main>

  <!-- 오른쪽 채팅 패널 -->
  <aside class="chat-pane">
    <div class="chat-header">
      <div class="chat-header-title">
        <span>🤖 CPLB AI 비서</span>
        <span class="mcp-status">MCP 연결됨 · 자동 전환</span>
      </div>
      <div class="chat-sub">질문하면 MCP로 DB를 조회하고 왼쪽 대시보드에 바로 반영합니다.</div>
      <div class="model-row">
        <label for="modelSelect">모델 선택:</label>
        <select id="modelSelect" class="model-select">
          __MODEL_OPTIONS__
        </select>
      </div>
    </div>

    <div class="quick-prompts">
      <button class="chip" onclick="sendQuickPrompt('곰곰 브랜드 현황으로 대시보드 바꿔주고 핵심 요약해 줘')">곰곰 현황만 보기</button>
      <button class="chip" onclick="sendQuickPrompt('곰곰 브랜드에서 금지어 위반 상품만 대시보드에 보여줘')">곰곰 금지어 위반</button>
      <button class="chip" onclick="sendQuickPrompt('비타할로 브랜드가 왜 반려율이 높은지 분석해서 요약해 줘')">비타할로 원인 분석</button>
      <button class="chip" onclick="sendQuickPrompt('전체 브랜드 대시보드로 초기화하고 전체 핵심 요약해 줘')">전체 보기 초기화</button>
    </div>

    <div class="chat-messages" id="chatMessages">
      <div class="msg msg-ai">안녕하세요! CPLB 컴플라이언스 AI 비서입니다.
오른쪽에서 자연어로 질문하시면 MCP 도구로 DB를 조회한 뒤, 왼쪽 대시보드를 실시간으로 맞춰드립니다.

예) "곰곰 브랜드 금지어 위반 상품만 보여줘"
예) "비타할로 신선/가공식품 현황으로 필터링해 줘"</div>
    </div>

    <div class="chat-input-area">
      <textarea id="chatInput" placeholder="예: 곰곰 브랜드 금지어 위반 상품 요약해 줘" rows="1"></textarea>
      <button class="send-btn" id="sendBtn" onclick="sendMessage()">전송</button>
    </div>
  </aside>
</div>

<!-- 관리자 설정 모달 -->
<div class="modal-backdrop" id="adminModal" onclick="if(event.target===this) closeAdminModal()">
  <div class="modal-box">
    <div class="modal-header">
      <h3>⚙️ CPLB 컴플라이언스 데이터 관리자 설정</h3>
      <button class="modal-close" onclick="closeAdminModal()">✕</button>
    </div>
    <div class="modal-tabs">
      <button class="modal-tab active" data-tab="tabAdd" onclick="switchAdminTab('tabAdd')">➕ 신규 상품 데이터 추가</button>
      <button class="modal-tab" data-tab="tabManage" onclick="switchAdminTab('tabManage')">🗂️ 기존 데이터 조회 / 삭제</button>
    </div>
    <div class="modal-body">
      <div class="admin-toast" id="adminToast"></div>

      <!-- 탭 1: 신규 데이터 추가 -->
      <div class="tab-panel active" id="tabAdd">
        <div class="form-grid">
          <div class="form-group">
            <label>상품 ID (비워두면 자동 채번)</label>
            <input type="text" id="addProdId" placeholder="예: CPLB-1001 (자동 생성 가능)" />
          </div>
          <div class="form-group">
            <label>브랜드 *</label>
            <select id="addBrand">
              <option value="곰곰">곰곰</option>
              <option value="탐사">탐사</option>
              <option value="코멧">코멧</option>
              <option value="비타할로">비타할로</option>
            </select>
          </div>
          <div class="form-group">
            <label>카테고리 *</label>
            <select id="addCategory">
              <option value="신선/가공식품">신선/가공식품</option>
              <option value="반려동물용품">반려동물용품</option>
              <option value="생활/주방용품">생활/주방용품</option>
              <option value="건강기능식품">건강기능식품</option>
            </select>
          </div>
          <div class="form-group">
            <label>상품명 *</label>
            <input type="text" id="addProdName" placeholder="예: 곰곰 유기농 보리차 1001호" />
          </div>
          <div class="form-group">
            <label>KC 인증번호 (미입력 시 누락 반려 처리)</label>
            <input type="text" id="addCertNum" placeholder="정상 규격: KC-2026-12345" />
            <span class="form-hint">규격(KC-20XX-XXXXX) 불일치 또는 공란 시 자동 REJECT 판정</span>
          </div>
          <div class="form-group">
            <label>인증 유효기간 * (기준일: __REF_DATE__)</label>
            <input type="date" id="addExpiryDate" value="2027-06-30" />
            <span class="form-hint">기준일(__REF_DATE__) 이전 날짜 입력 시 만료 반려 판정</span>
          </div>
          <div class="form-group full">
            <label>상세페이지 / 광고문구 *</label>
            <input type="text" id="addAdCopy" value="엄선된 원재료로 만든 가성비 상품" />
            <span class="form-hint">'치료', '100%', '의약품' 단어 포함 시 금지어 위반 자동 반려 판정</span>
          </div>
          <div class="form-group full">
            <label>상품 데이터 파일 첨부</label>
            <div class="drop-zone" id="adminDropZone" onclick="document.getElementById('addFileInput').click()">
              <input type="file" id="addFileInput" style="display:none;" accept=".png,.jpg,.jpeg,.webp,.pdf,.xlsx,.xls,.csv" onchange="handleAdminFileSelect(this.files)" />
              <div id="dropZonePrompt">
                <div class="drop-zone-icon">🖼️</div>
                <div class="drop-zone-text">
                  여기로 이미지를 드래그하거나<br />
                  <span class="drop-zone-link">파일을 업로드하세요</span>
                </div>
                <div class="form-hint" style="margin-top:6px;">지원 형식: PNG, JPG, WEBP, PDF, XLSX, CSV</div>
              </div>
              <div class="drop-zone-preview" id="dropZonePreview" onclick="event.stopPropagation()">
                <img id="dropZoneThumb" src="" alt="미리보기" style="display:none;" />
                <span id="dropZoneFileName"></span>
                <button type="button" class="drop-zone-clear" onclick="clearAdminFile(event)">삭제</button>
              </div>
            </div>
          </div>
        </div>
        <div style="margin-top: 18px; display: flex; justify-content: flex-end; gap: 8px;">
          <button class="btn btn-primary" onclick="submitNewProduct()">DB에 상품 추가 및 자동 검수 실행</button>
        </div>
      </div>

      <!-- 탭 2: 데이터 조회 및 삭제 / 초기화 -->
      <div class="tab-panel" id="tabManage">
        <div class="admin-toolbar">
          <div class="admin-search-box">
            <input type="text" id="adminSearchInput" placeholder="상품ID, 브랜드, 상품명, 결함유형 검색..." onkeydown="if(event.key==='Enter') loadAdminProducts()" />
            <button class="btn" onclick="loadAdminProducts()">검색</button>
          </div>
          <div style="display:flex; gap:6px;">
            <button class="btn btn-danger" onclick="deleteSelectedProducts()">선택 항목 삭제</button>
            <button class="btn" onclick="resetDefaultDatabase()">기본 1,000건 초기화</button>
          </div>
        </div>
        <div id="adminListSummary" style="font-size:12px; color:#6b7280; margin-bottom:8px;"></div>
        <div id="adminProductTable"></div>
      </div>
    </div>
  </div>
</div>

<script>
  let currentFilters = { brand_name: "", category: "", defect_keyword: "" };
  let isBusy = false;
  let allActionRows = [];
  let actionCurrentPage = 1;
  const ACTION_PAGE_SIZE = 10;

  function buildPageNumbers(currentPage, totalPages) {
    if (totalPages <= 7) {
      return Array.from({ length: totalPages }, (_, i) => i + 1);
    }
    const pages = [1];
    if (currentPage > 3) pages.push("...");
    const start = Math.max(2, currentPage - 1);
    const end = Math.min(totalPages - 1, currentPage + 1);
    for (let p = start; p <= end; p++) pages.push(p);
    if (currentPage < totalPages - 2) pages.push("...");
    pages.push(totalPages);
    return pages;
  }

  function goToActionPage(page) {
    const totalPages = Math.max(1, Math.ceil(allActionRows.length / ACTION_PAGE_SIZE));
    actionCurrentPage = Math.min(Math.max(1, page), totalPages);
    renderActionSection();
  }

  function renderActionSection() {
    const titleEl = document.getElementById("actionCardTitle");
    const tableEl = document.getElementById("actionTable");
    const pageEl = document.getElementById("actionPagination");
    const total = allActionRows.length;

    titleEl.textContent = `3. 조치 필요 반려 상품 리스트 (총 ${total}건)`;

    if (!total) {
      tableEl.innerHTML = `<div class="empty-state">해당 조건의 반려 상품이 없습니다.</div>`;
      pageEl.innerHTML = "";
      return;
    }

    const totalPages = Math.ceil(total / ACTION_PAGE_SIZE);
    if (actionCurrentPage > totalPages) actionCurrentPage = totalPages;

    const startIdx = (actionCurrentPage - 1) * ACTION_PAGE_SIZE;
    const endIdx = Math.min(startIdx + ACTION_PAGE_SIZE, total);
    const pageRows = allActionRows.slice(startIdx, endIdx);

    tableEl.innerHTML = `
      <table>
        <thead>
          <tr>
            <th>우선순위</th><th>상품ID</th><th>브랜드</th><th>상품명</th><th>결함 유형</th><th>권장 조치</th>
          </tr>
        </thead>
        <tbody>
          ${pageRows
            .map((r) => {
              const cls = r.priority.startsWith("P1")
                ? "badge-p1"
                : r.priority.startsWith("P2")
                ? "badge-p2"
                : "badge-p3";
              return `
                <tr>
                  <td><span class="badge ${cls}">${esc(r.priority)}</span></td>
                  <td>${esc(r.product_id)}</td>
                  <td>${esc(r.brand_name)}</td>
                  <td>${esc(r.product_name)}</td>
                  <td>${esc(r.defect_type)}</td>
                  <td>${esc(r.recommended_action)}</td>
                </tr>`;
            })
            .join("")}
        </tbody>
      </table>`;

    const pageItems = buildPageNumbers(actionCurrentPage, totalPages);
    const buttonsHtml = pageItems
      .map((item) => {
        if (item === "...") {
          return `<span class="page-ellipsis">...</span>`;
        }
        const activeCls = item === actionCurrentPage ? "active" : "";
        return `<button class="page-btn ${activeCls}" onclick="goToActionPage(${item})">${item}</button>`;
      })
      .join("");

    pageEl.innerHTML = `
      <div class="pagination-bar">
        <div class="pagination-info">전체 ${total}건 중 ${startIdx + 1}–${endIdx}건 표시 (${actionCurrentPage} / ${totalPages} 페이지)</div>
        <div class="pagination-controls">
          <button class="page-btn" onclick="goToActionPage(${actionCurrentPage - 1})" ${actionCurrentPage === 1 ? "disabled" : ""}>이전</button>
          ${buttonsHtml}
          <button class="page-btn" onclick="goToActionPage(${actionCurrentPage + 1})" ${actionCurrentPage === totalPages ? "disabled" : ""}>다음</button>
        </div>
      </div>`;
  }

  function downloadActionExcel() {
    const params = new URLSearchParams();
    if (currentFilters.brand_name) params.set("brand", currentFilters.brand_name);
    if (currentFilters.category) params.set("category", currentFilters.category);
    if (currentFilters.defect_keyword) params.set("defect", currentFilters.defect_keyword);
    window.location.href = "/api/export-excel?" + params.toString();
  }

  function showAdminToast(message, isError = false) {
    const el = document.getElementById("adminToast");
    el.textContent = message;
    el.className = "admin-toast " + (isError ? "err" : "ok");
  }

  function clearAdminToast() {
    const el = document.getElementById("adminToast");
    el.className = "admin-toast";
    el.textContent = "";
  }

  let selectedAdminFile = null;

  function handleAdminFileSelect(files) {
    if (!files || !files.length) return;
    const file = files[0];
    selectedAdminFile = file;

    const promptEl = document.getElementById("dropZonePrompt");
    const previewEl = document.getElementById("dropZonePreview");
    const thumbEl = document.getElementById("dropZoneThumb");
    const nameEl = document.getElementById("dropZoneFileName");

    promptEl.style.display = "none";
    previewEl.classList.add("active");
    nameEl.textContent = `📄 ${file.name} (${(file.size / 1024).toFixed(1)} KB)`;

    if (file.type && file.type.startsWith("image/")) {
      const reader = new FileReader();
      reader.onload = (e) => {
        thumbEl.src = e.target.result;
        thumbEl.style.display = "block";
      };
      reader.readAsDataURL(file);
    } else {
      thumbEl.style.display = "none";
      thumbEl.src = "";
    }
  }

  function clearAdminFile(event) {
    if (event) event.stopPropagation();
    selectedAdminFile = null;
    const inputEl = document.getElementById("addFileInput");
    if (inputEl) inputEl.value = "";
    document.getElementById("dropZonePrompt").style.display = "block";
    document.getElementById("dropZonePreview").classList.remove("active");
    document.getElementById("dropZoneThumb").style.display = "none";
    document.getElementById("dropZoneThumb").src = "";
    document.getElementById("dropZoneFileName").textContent = "";
  }

  (function initAdminDropZone() {
    const dz = document.getElementById("adminDropZone");
    if (!dz) return;
    ["dragenter", "dragover"].forEach((evt) => {
      dz.addEventListener(evt, (e) => {
        e.preventDefault();
        e.stopPropagation();
        dz.classList.add("dragover");
      });
    });
    ["dragleave", "drop"].forEach((evt) => {
      dz.addEventListener(evt, (e) => {
        e.preventDefault();
        e.stopPropagation();
        dz.classList.remove("dragover");
      });
    });
    dz.addEventListener("drop", (e) => {
      if (e.dataTransfer && e.dataTransfer.files && e.dataTransfer.files.length) {
        handleAdminFileSelect(e.dataTransfer.files);
      }
    });
  })();

  function openAdminModal() {
    clearAdminToast();
    clearAdminFile();
    document.getElementById("adminModal").classList.add("open");
    loadAdminProducts();
  }

  function closeAdminModal() {
    document.getElementById("adminModal").classList.remove("open");
  }

  function switchAdminTab(tabId) {
    clearAdminToast();
    document.querySelectorAll(".modal-tab").forEach((t) => {
      t.classList.toggle("active", t.getAttribute("data-tab") === tabId);
    });
    document.querySelectorAll(".tab-panel").forEach((p) => {
      p.classList.toggle("active", p.id === tabId);
    });
    if (tabId === "tabManage") {
      loadAdminProducts();
    }
  }

  async function submitNewProduct() {
    clearAdminToast();
    const payload = {
      product_id: document.getElementById("addProdId").value.trim(),
      brand_name: document.getElementById("addBrand").value,
      category: document.getElementById("addCategory").value,
      product_name: document.getElementById("addProdName").value.trim(),
      cert_number: document.getElementById("addCertNum").value.trim(),
      expiry_date: document.getElementById("addExpiryDate").value,
      ad_copy: document.getElementById("addAdCopy").value.trim(),
    };

    try {
      const res = await fetch("/api/admin/add", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify(payload),
      });
      const data = await res.json();
      if (!res.ok) throw new Error(data.error || "추가 실패");

      showAdminToast(
        `✅ 상품 등록 완료 (${data.product_id}) → 자동 검수 결과: [${data.audit_status}] (${data.defect_type})`
      );
      document.getElementById("addProdId").value = "";
      document.getElementById("addProdName").value = "";
      clearAdminFile();
      await fetchDashboard(
        currentFilters.brand_name,
        currentFilters.category,
        currentFilters.defect_keyword
      );
      loadAdminProducts();
    } catch (err) {
      showAdminToast("❌ " + err.message, true);
    }
  }

  async function loadAdminProducts() {
    const q = document.getElementById("adminSearchInput").value.trim();
    const params = new URLSearchParams({ search: q, limit: "30", offset: "0" });
    const res = await fetch("/api/admin/products?" + params.toString());
    const data = await res.json();
    if (!res.ok) return;

    document.getElementById("adminListSummary").textContent =
      `현재 DB 전체/검색 일치 상품: 총 ${data.total}건 (최신 등록순 상위 ${data.items.length}건 표시)`;

    const container = document.getElementById("adminProductTable");
    if (!data.items.length) {
      container.innerHTML = `<div class="empty-state">조회된 상품이 없습니다.</div>`;
      return;
    }

    container.innerHTML = `
      <table>
        <thead>
          <tr>
            <th style="width:32px;"><input type="checkbox" id="adminCheckAll" onchange="toggleAllAdminChecks(this.checked)" /></th>
            <th>상품ID</th>
            <th>브랜드</th>
            <th>상품명</th>
            <th>인증번호</th>
            <th>만료일</th>
            <th>판정</th>
            <th>결함유형</th>
          </tr>
        </thead>
        <tbody>
          ${data.items
            .map((item) => {
              const badgeCls = item.audit_status === "PASS" ? "badge-pass" : "badge-reject";
              return `
                <tr>
                  <td><input type="checkbox" class="admin-row-chk" value="${esc(item.product_id)}" /></td>
                  <td><strong>${esc(item.product_id)}</strong></td>
                  <td>${esc(item.brand_name)}</td>
                  <td>${esc(item.product_name)}</td>
                  <td>${esc(item.cert_number || "(미입력)")}</td>
                  <td>${esc(item.expiry_date)}</td>
                  <td><span class="badge ${badgeCls}">${esc(item.audit_status)}</span></td>
                  <td>${esc(item.defect_type)}</td>
                </tr>`;
            })
            .join("")}
        </tbody>
      </table>`;
  }

  function toggleAllAdminChecks(checked) {
    document.querySelectorAll(".admin-row-chk").forEach((cb) => {
      cb.checked = checked;
    });
  }

  async function deleteSelectedProducts() {
    clearAdminToast();
    const checked = Array.from(document.querySelectorAll(".admin-row-chk:checked")).map(
      (cb) => cb.value
    );
    if (!checked.length) {
      showAdminToast("❌ 삭제할 상품을 먼저 체크박스로 선택해 주세요.", true);
      return;
    }
    if (!confirm(`선택한 ${checked.length}건의 상품 데이터를 영구 삭제하시겠습니까?`)) {
      return;
    }

    try {
      const res = await fetch("/api/admin/delete", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ product_ids: checked }),
      });
      const data = await res.json();
      if (!res.ok) throw new Error(data.error || "삭제 실패");

      showAdminToast(`🗑️ 선택한 ${data.deleted_count}건의 상품 데이터가 삭제되었습니다.`);
      await fetchDashboard(
        currentFilters.brand_name,
        currentFilters.category,
        currentFilters.defect_keyword
      );
      loadAdminProducts();
    } catch (err) {
      showAdminToast("❌ " + err.message, true);
    }
  }

  async function resetDefaultDatabase() {
    clearAdminToast();
    if (!confirm("모든 추가/삭제 내역을 지우고 초기 1,000건 샘플 데이터로 되돌리시겠습니까?")) {
      return;
    }
    try {
      const res = await fetch("/api/admin/reset", { method: "POST" });
      const data = await res.json();
      if (!res.ok) throw new Error(data.error || "초기화 실패");

      showAdminToast(`🔄 초기 샘플 데이터 ${data.total_count}건으로 복원되었습니다.`);
      await fetchDashboard(
        currentFilters.brand_name,
        currentFilters.category,
        currentFilters.defect_keyword
      );
      loadAdminProducts();
    } catch (err) {
      showAdminToast("❌ " + err.message, true);
    }
  }

  function esc(val) {
    return String(val ?? "")
      .replace(/&/g, "&amp;")
      .replace(/</g, "&lt;")
      .replace(/>/g, "&gt;")
      .replace(/"/g, "&quot;");
  }

  function updateFilterUI(filters) {
    currentFilters = {
      brand_name: filters.brand_name || "",
      category: filters.category || "",
      defect_keyword: filters.defect_keyword || "",
    };

    document.querySelectorAll(".pill").forEach((btn) => {
      const b = btn.getAttribute("data-brand") || "";
      btn.classList.toggle("active", b === currentFilters.brand_name);
    });

    const parts = [];
    if (currentFilters.brand_name) parts.push("브랜드: " + currentFilters.brand_name);
    if (currentFilters.category) parts.push("카테고리: " + currentFilters.category);
    if (currentFilters.defect_keyword) parts.push("결함: " + currentFilters.defect_keyword);
    document.getElementById("activeFilterTag").textContent =
      "현재 보기: " + (parts.length ? parts.join(" · ") : "전체");
  }

  function renderDashboard(data) {
    updateFilterUI(data.filters || {});
    document.getElementById("metaLine").textContent =
      `기준일: ${data.reference_date} | 업데이트: ${data.generated_at}`;

    const kpis = data.kpis;
    document.getElementById("kpiTotal").textContent = `${kpis.total_count}건`;
    document.getElementById("kpiPass").textContent = `${kpis.pass_count}건`;
    document.getElementById("kpiPassSub").textContent = `통과율 ${kpis.pass_rate_pct}%`;
    document.getElementById("kpiReject").textContent = `${kpis.reject_count}건`;
    document.getElementById("kpiRejectSub").textContent = `반려율 ${kpis.reject_rate_pct}%`;
    document.getElementById("kpiExpiring").textContent = `${data.expiring_rows.length}건`;

    // 1. 결함 분포 바 차트
    const barsEl = document.getElementById("defectBars");
    if (!data.defects.length) {
      barsEl.innerHTML = `<div class="empty-state">해당 조건의 반려 결함이 없습니다.</div>`;
    } else {
      barsEl.innerHTML = data.defects
        .map(
          (d) => `
          <div class="bar-row">
            <div>${esc(d.defect_type)}</div>
            <div class="bar-track"><div class="bar-fill" style="width:${d.share_pct}%"></div></div>
            <div class="bar-value">${d.cnt}건 (${d.share_pct}%)</div>
          </div>`
        )
        .join("");
    }

    // 2. 브랜드×카테고리 리스크 표
    const bcEl = document.getElementById("brandCatTable");
    if (!data.brand_cat_rows.length) {
      bcEl.innerHTML = `<div class="empty-state">표시할 데이터가 없습니다.</div>`;
    } else {
      bcEl.innerHTML = `
        <table>
          <thead>
            <tr>
              <th>순위</th><th>브랜드</th><th>카테고리</th>
              <th>전체</th><th>반려</th><th>반려율</th><th>비중</th>
            </tr>
          </thead>
          <tbody>
            ${data.brand_cat_rows
              .slice(0, 10)
              .map(
                (r) => `
                <tr>
                  <td><strong>#${r.risk_rank}</strong></td>
                  <td>${esc(r.brand_name)}</td>
                  <td>${esc(r.category)}</td>
                  <td>${r.total_count}</td>
                  <td class="danger-text">${r.reject_count}</td>
                  <td><strong>${r.reject_rate_pct}%</strong></td>
                  <td>${r.share_of_total_rejects_pct}%</td>
                </tr>`
              )
              .join("")}
          </tbody>
        </table>`;
    }

    // 3. 반려 상품 조치 리스트 (10건씩 페이지네이션)
    allActionRows = data.action_rows || [];
    actionCurrentPage = 1;
    renderActionSection();

    // 4. 만료 임박 사전 경보
    const expEl = document.getElementById("expiringTable");
    if (!data.expiring_rows.length) {
      expEl.innerHTML = `<div class="empty-state">해당 조건의 만료 임박 상품이 없습니다.</div>`;
    } else {
      expEl.innerHTML = `
        <table>
          <thead>
            <tr>
              <th>상품ID</th><th>브랜드</th><th>상품명</th><th>인증번호</th><th>만료예정일</th><th>잔여일</th>
            </tr>
          </thead>
          <tbody>
            ${data.expiring_rows
              .map(
                (r) => `
                <tr>
                  <td>${esc(r.product_id)}</td>
                  <td>${esc(r.brand_name)}</td>
                  <td>${esc(r.product_name)}</td>
                  <td>${esc(r.cert_number)}</td>
                  <td>${esc(r.expiry_date)}</td>
                  <td class="warn-text">D-${r.days_remaining}</td>
                </tr>`
              )
              .join("")}
          </tbody>
        </table>`;
    }
  }

  function renderCustomSql(sqlRes) {
    const card = document.getElementById("customSqlCard");
    if (!sqlRes || !sqlRes.columns || !sqlRes.columns.length) {
      card.style.display = "none";
      return;
    }
    card.style.display = "block";
    document.getElementById("customSqlTitle").textContent =
      `AI 맞춤 SQL 조회 결과 (${sqlRes.row_count}행)`;
    const headers = sqlRes.columns.map((c) => `<th>${esc(c)}</th>`).join("");
    const body = sqlRes.rows
      .map(
        (row) =>
          `<tr>${sqlRes.columns
            .map((c) => `<td>${esc(row[c])}</td>`)
            .join("")}</tr>`
      )
      .join("");
    document.getElementById("customSqlContainer").innerHTML = `
      <table><thead><tr>${headers}</tr></thead><tbody>${body}</tbody></table>`;
  }

  async function fetchDashboard(brand, category, defect) {
    const params = new URLSearchParams();
    if (brand) params.set("brand", brand);
    if (category) params.set("category", category);
    if (defect) params.set("defect", defect);
    const res = await fetch("/api/dashboard?" + params.toString());
    const data = await res.json();
    renderDashboard(data);
  }

  async function selectBrand(brand) {
    document.getElementById("aiBanner").classList.remove("visible");
    document.getElementById("customSqlCard").style.display = "none";
    await fetchDashboard(brand, "", "");
  }

  async function resetDashboard() {
    await selectBrand("");
  }

  function appendMessage(role, text, toolTrace, synced, usedModel) {
    const box = document.getElementById("chatMessages");
    const div = document.createElement("div");
    div.className = "msg " + (role === "user" ? "msg-user" : "msg-ai");

    if (role === "ai" && ((toolTrace && toolTrace.length) || usedModel)) {
      const traceDiv = document.createElement("div");
      traceDiv.className = "trace-box";
      const modelLabel = usedModel ? `🤖 ${usedModel}` : "";
      const toolsLabel =
        toolTrace && toolTrace.length
          ? `🔧 ${toolTrace.map((t) => t.name).join(" → ")}`
          : "";
      traceDiv.textContent = [modelLabel, toolsLabel].filter(Boolean).join("  |  ");
      div.appendChild(traceDiv);
    }

    const bodySpan = document.createElement("div");
    bodySpan.textContent = text;
    div.appendChild(bodySpan);

    if (role === "ai" && synced) {
      const tag = document.createElement("div");
      tag.className = "sync-badge";
      tag.textContent = "📌 왼쪽 대시보드에 실시간 반영됨";
      div.appendChild(tag);
    }

    box.appendChild(div);
    box.scrollTop = box.scrollHeight;
  }

  function sendQuickPrompt(text) {
    document.getElementById("chatInput").value = text;
    sendMessage();
  }

  async function sendMessage() {
    if (isBusy) return;
    const input = document.getElementById("chatInput");
    const question = input.value.trim();
    if (!question) return;

    input.value = "";
    appendMessage("user", question);

    isBusy = true;
    document.getElementById("sendBtn").disabled = true;

    const box = document.getElementById("chatMessages");
    const loading = document.createElement("div");
    loading.className = "chat-loading";
    let sec = 0;
    loading.textContent = "⏳ AI 분석 및 MCP DB 조회 중... (0s)";
    box.appendChild(loading);
    box.scrollTop = box.scrollHeight;

    const timer = setInterval(() => {
      sec += 1;
      loading.textContent = `⏳ AI 분석 및 MCP DB 조회 중... (${sec}s)`;
    }, 1000);

    try {
      const selectedModel = document.getElementById("modelSelect").value;
      const res = await fetch("/api/chat", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({
          question,
          current_filters: currentFilters,
          selected_model: selectedModel,
        }),
      });
      const payload = await res.json();
      if (!res.ok) {
        throw new Error(payload.error || "서버 오류가 발생했습니다.");
      }

      if (payload.dashboard_data) {
        renderDashboard(payload.dashboard_data);
      }
      renderCustomSql(payload.custom_sql_result);

      const banner = document.getElementById("aiBanner");
      if (payload.report_title || payload.executive_summary) {
        document.getElementById("aiBannerTitle").textContent =
          "📌 " + (payload.report_title || "AI 분석 요약");
        document.getElementById("aiBannerBody").textContent =
          payload.executive_summary || "";
        banner.classList.remove("visible");
        void banner.offsetWidth;
        banner.classList.add("visible");
      }

      appendMessage(
        "ai",
        payload.answer,
        payload.tool_trace,
        payload.dashboard_updated,
        payload.used_model
      );
    } catch (err) {
      appendMessage("ai", "❌ 오류: " + err.message);
    } finally {
      clearInterval(timer);
      loading.remove();
      isBusy = false;
      document.getElementById("sendBtn").disabled = false;
      input.focus();
    }
  }

  document.getElementById("chatInput").addEventListener("keydown", (e) => {
    if (e.key === "Enter" && !e.shiftKey) {
      e.preventDefault();
      sendMessage();
    }
  });

  fetchDashboard("", "", "");
</script>
</body>
</html>
"""


def build_model_options_html(model_candidates: list[str]) -> str:
    options = [
        f'<option value="auto">자동 전환 (기본: {html_lib.escape(model_candidates[0])})</option>'
    ]
    for m in model_candidates[:12]:
        safe = html_lib.escape(m)
        options.append(f'<option value="{safe}">{safe}</option>')
    return "\n".join(options)


def make_handler(
    api_key: str, model_candidates: list[str]
) -> type[BaseHTTPRequestHandler]:
    model_options_html = build_model_options_html(model_candidates)

    class DashboardHandler(BaseHTTPRequestHandler):
        def log_message(self, format: str, *args: Any) -> None:
            return

        def _send_json(self, status: int, data: dict[str, Any]) -> None:
            body = json.dumps(data, ensure_ascii=False).encode("utf-8")
            self.send_response(status)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def do_GET(self) -> None:
            parsed = urllib.parse.urlparse(self.path)
            if parsed.path == "/":
                page = (
                    HTML_PAGE.replace("__REF_DATE__", REFERENCE_DATE)
                    .replace("__EXP_DAYS__", str(EXPIRING_SOON_DAYS))
                    .replace("__MODEL_OPTIONS__", model_options_html)
                    .encode("utf-8")
                )
                self.send_response(200)
                self.send_header("Content-Type", "text/html; charset=utf-8")
                self.send_header("Content-Length", str(len(page)))
                self.end_headers()
                self.wfile.write(page)
                return

            if parsed.path == "/api/dashboard":
                qs = urllib.parse.parse_qs(parsed.query)
                brand = qs.get("brand", [""])[0]
                category = qs.get("category", [""])[0]
                defect = qs.get("defect", [""])[0]
                try:
                    data = query_dashboard_data(brand, category, defect)
                    self._send_json(200, data)
                except Exception as exc:
                    self._send_json(500, {"error": str(exc)})
                return

            if parsed.path == "/api/export-excel":
                qs = urllib.parse.parse_qs(parsed.query)
                brand = qs.get("brand", [""])[0]
                category = qs.get("category", [""])[0]
                defect = qs.get("defect", [""])[0]
                try:
                    csv_bytes = export_action_rows_csv(brand, category, defect)
                    tag = brand if brand else "전체"
                    filename = f"CPLB_반려상품_조치리스트_{tag}_{REFERENCE_DATE}.csv"
                    encoded_name = urllib.parse.quote(filename)
                    self.send_response(200)
                    self.send_header("Content-Type", "text/csv; charset=utf-8")
                    self.send_header(
                        "Content-Disposition",
                        f"attachment; filename*=UTF-8''{encoded_name}",
                    )
                    self.send_header("Content-Length", str(len(csv_bytes)))
                    self.end_headers()
                    self.wfile.write(csv_bytes)
                except Exception as exc:
                    self._send_json(500, {"error": str(exc)})
                return

            if parsed.path == "/api/admin/products":
                qs = urllib.parse.parse_qs(parsed.query)
                search = qs.get("search", [""])[0]
                limit = int(qs.get("limit", ["30"])[0])
                offset = int(qs.get("offset", ["0"])[0])
                try:
                    data = admin_list_products(search=search, limit=limit, offset=offset)
                    self._send_json(200, data)
                except Exception as exc:
                    self._send_json(500, {"error": str(exc)})
                return

            self._send_json(404, {"error": "Not found"})

        def do_POST(self) -> None:
            parsed = urllib.parse.urlparse(self.path)
            if parsed.path == "/api/admin/add":
                try:
                    length = int(self.headers.get("Content-Length", "0"))
                    raw = self.rfile.read(length).decode("utf-8") if length > 0 else "{}"
                    added = admin_add_product(json.loads(raw))
                    self._send_json(200, added)
                except ValueError as ve:
                    self._send_json(400, {"error": str(ve)})
                except Exception as exc:
                    self._send_json(500, {"error": str(exc)})
                return

            if parsed.path == "/api/admin/delete":
                try:
                    length = int(self.headers.get("Content-Length", "0"))
                    raw = self.rfile.read(length).decode("utf-8") if length > 0 else "{}"
                    ids = (json.loads(raw)).get("product_ids") or []
                    deleted = admin_delete_products(ids)
                    self._send_json(200, {"deleted_count": deleted})
                except ValueError as ve:
                    self._send_json(400, {"error": str(ve)})
                except Exception as exc:
                    self._send_json(500, {"error": str(exc)})
                return

            if parsed.path == "/api/admin/reset":
                try:
                    total = admin_reset_sample_data()
                    self._send_json(200, {"total_count": total})
                except Exception as exc:
                    self._send_json(500, {"error": str(exc)})
                return

            if parsed.path != "/api/chat":
                self._send_json(404, {"error": "Not found"})
                return

            try:
                length = int(self.headers.get("Content-Length", "0"))
                raw = self.rfile.read(length).decode("utf-8")
                req_json = json.loads(raw)
                question = str(req_json.get("question", "")).strip()
                current_filters = req_json.get("current_filters") or {}
                selected_model = str(req_json.get("selected_model") or "auto").strip()
                if not question:
                    self._send_json(400, {"error": "질문을 입력해 주세요."})
                    return

                result = run_chat_with_mcp(
                    question,
                    current_filters,
                    api_key,
                    model_candidates,
                    selected_model=selected_model,
                )
                self._send_json(200, result)
            except Exception as exc:
                self._send_json(500, {"error": str(exc)})

    return DashboardHandler


def main() -> None:
    env_values = load_env_values()
    api_key = load_gemini_api_key(env_values)
    print("⏳ Gemini API 사용 가능한 모델 목록 조회 중...")
    model_candidates = list_available_gemini_models(api_key, env_values)

    server = ThreadingHTTPServer((HOST, PORT), make_handler(api_key, model_candidates))
    url = f"http://{HOST}:{PORT}"

    print("=" * 64)
    print("🚀 CPLB 실시간 AI 대시보드 서버가 실행되었습니다!")
    print(f"🌐 접속 주소: {url}")
    print(f"🤖 기본 모델: {model_candidates[0]} (대체 후보: {', '.join(model_candidates[1:4])})")
    print("💡 브라우저가 자동으로 열리지 않으면 위 주소를 Ctrl+클릭하세요.")
    print("🛑 종료하려면 터미널에서 Ctrl + C 를 누르세요.")
    print("=" * 64)

    threading.Timer(0.8, lambda: webbrowser.open(url)).start()
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("\n대시보드 서버를 종료합니다.")
        server.server_close()


if __name__ == "__main__":
    main()

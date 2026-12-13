"""
Step 3: CPLB 컴플라이언스 자동화 리포트 생성 및 SQL 고도화 스크립트

step1_compliance_check.py가 생성한 cplb_compliance.db를 읽어
SQLite CTE / 윈도우 함수 기반 심화 분석을 수행하고,
실무 활용 가능한 4가지 산출물을 reports/ 폴더에 자동 생성합니다.

생성 파일:
  1. reports/brand_category_summary.csv     (브랜드×카테고리별 반려율 및 리스크 순위)
  2. reports/rejected_products_action_list.csv (반려 상품 우선순위별 조치 리스트)
  3. reports/expiring_soon_watchlist.csv    (현재 PASS 상품 중 60일 이내 인증 만료 임박 경보)
  4. reports/cplb_compliance_dashboard.html (브라우저에서 바로 보는 요약 대시보드)
"""

from __future__ import annotations

import csv
import html
import os
import sqlite3
from datetime import datetime

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
DB_PATH = os.path.join(BASE_DIR, "cplb_compliance.db")
REPORT_DIR = os.path.join(BASE_DIR, "reports")

# step1_compliance_check.py의 기준일과 동일하게 설정
REFERENCE_DATE = "2026-12-13"
EXPIRING_SOON_DAYS = 60


def get_readonly_connection() -> sqlite3.Connection:
    if not os.path.exists(DB_PATH):
        raise FileNotFoundError(
            f"DB 파일을 찾을 수 없습니다: {DB_PATH}\n"
            "먼저 step1_compliance_check.py를 실행해 주세요."
        )
    conn = sqlite3.connect(f"file:{DB_PATH}?mode=ro", uri=True)
    conn.row_factory = sqlite3.Row
    return conn


def export_csv(filepath: str, headers: list[str], rows: list[sqlite3.Row]) -> None:
    """Windows Excel에서 한글이 깨지지 않도록 utf-8-sig(BOM 포함)로 저장합니다."""
    with open(filepath, mode="w", newline="", encoding="utf-8-sig") as f:
        writer = csv.writer(f)
        writer.writerow(headers)
        for row in rows:
            writer.writerow([row[col] for col in headers])


def fetch_overview_kpis(conn: sqlite3.Connection) -> dict[str, object]:
    row = conn.execute("""
        SELECT
            COUNT(*) AS total_count,
            SUM(CASE WHEN audit_status = 'PASS' THEN 1 ELSE 0 END) AS pass_count,
            SUM(CASE WHEN audit_status = 'REJECT' THEN 1 ELSE 0 END) AS reject_count,
            ROUND(
                SUM(CASE WHEN audit_status = 'REJECT' THEN 1 ELSE 0 END) * 100.0
                / NULLIF(COUNT(*), 0),
                2
            ) AS reject_rate_pct
        FROM compliance_audit_log
    """).fetchone()
    return dict(row)


def fetch_defect_distribution(conn: sqlite3.Connection) -> list[sqlite3.Row]:
    return conn.execute("""
        SELECT
            defect_type,
            COUNT(*) AS cnt,
            ROUND(
                COUNT(*) * 100.0 / NULLIF(SUM(COUNT(*)) OVER (), 0),
                2
            ) AS share_pct
        FROM compliance_audit_log
        WHERE audit_status = 'REJECT'
        GROUP BY defect_type
        ORDER BY cnt DESC
    """).fetchall()


def fetch_brand_category_summary(conn: sqlite3.Connection) -> list[sqlite3.Row]:
    """CTE + 윈도우 함수(SUM OVER, RANK OVER)를 활용한 브랜드×카테고리 리스크 분석"""
    return conn.execute("""
        WITH brand_category_agg AS (
            SELECT
                brand_name,
                category,
                COUNT(*) AS total_count,
                SUM(CASE WHEN audit_status = 'PASS' THEN 1 ELSE 0 END) AS pass_count,
                SUM(CASE WHEN audit_status = 'REJECT' THEN 1 ELSE 0 END) AS reject_count
            FROM compliance_audit_log
            GROUP BY brand_name, category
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
    """).fetchall()


def fetch_rejected_action_list(conn: sqlite3.Connection) -> list[sqlite3.Row]:
    """반려 사유에 따라 실무 대응 우선순위(P1/P2/P3)와 권장 조치를 매핑합니다."""
    return conn.execute("""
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
            END AS recommended_action,
            a.checked_at
        FROM compliance_audit_log a
        JOIN pb_products p ON a.product_id = p.product_id
        WHERE a.audit_status = 'REJECT'
        ORDER BY priority ASC, p.brand_name ASC, a.product_id ASC
    """).fetchall()


def fetch_expiring_soon_watchlist(
    conn: sqlite3.Connection, ref_date: str, within_days: int
) -> list[sqlite3.Row]:
    """현재 PASS 상태이지만 곧 인증이 만료될 상품을 사전에 탐지합니다."""
    return conn.execute(
        """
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
        WHERE a.audit_status = 'PASS'
          AND julianday(p.expiry_date) - julianday(?) BETWEEN 0 AND ?
        ORDER BY days_remaining ASC, p.product_id ASC
        """,
        (ref_date, ref_date, within_days),
    ).fetchall()


def build_html_dashboard(
    kpis: dict[str, object],
    defects: list[sqlite3.Row],
    brand_cat_rows: list[sqlite3.Row],
    action_rows: list[sqlite3.Row],
    expiring_rows: list[sqlite3.Row],
) -> str:
    generated_at = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    total_count = kpis["total_count"]
    pass_count = kpis["pass_count"]
    reject_count = kpis["reject_count"]
    reject_rate_pct = kpis["reject_rate_pct"]
    pass_rate_pct = round(100.0 - float(reject_rate_pct or 0.0), 2)

    defect_bars_html = ""
    for row in defects:
        label = html.escape(str(row["defect_type"]))
        cnt = row["cnt"]
        pct = row["share_pct"]
        defect_bars_html += f"""
        <div class="bar-row">
            <div class="bar-label">{label}</div>
            <div class="bar-track">
                <div class="bar-fill" style="width: {pct}%;"></div>
            </div>
            <div class="bar-value">{cnt}건 ({pct}%)</div>
        </div>
        """

    top_risk_rows_html = ""
    for row in brand_cat_rows[:8]:
        top_risk_rows_html += f"""
        <tr>
            <td><strong>#{row['risk_rank']}</strong></td>
            <td>{html.escape(str(row['brand_name']))}</td>
            <td>{html.escape(str(row['category']))}</td>
            <td>{row['total_count']}</td>
            <td class="danger-text">{row['reject_count']}</td>
            <td><strong>{row['reject_rate_pct']}%</strong></td>
            <td>{row['share_of_total_rejects_pct']}%</td>
        </tr>
        """

    p1_rows_html = ""
    for row in action_rows[:10]:
        badge_cls = "badge-p1" if str(row["priority"]).startswith("P1") else "badge-p2"
        p1_rows_html += f"""
        <tr>
            <td><span class="badge {badge_cls}">{html.escape(str(row['priority']))}</span></td>
            <td>{html.escape(str(row['product_id']))}</td>
            <td>{html.escape(str(row['brand_name']))}</td>
            <td>{html.escape(str(row['product_name']))}</td>
            <td>{html.escape(str(row['defect_type']))}</td>
            <td>{html.escape(str(row['recommended_action']))}</td>
        </tr>
        """

    expiring_preview_html = ""
    for row in expiring_rows[:8]:
        expiring_preview_html += f"""
        <tr>
            <td>{html.escape(str(row['product_id']))}</td>
            <td>{html.escape(str(row['brand_name']))}</td>
            <td>{html.escape(str(row['product_name']))}</td>
            <td>{html.escape(str(row['cert_number']))}</td>
            <td>{html.escape(str(row['expiry_date']))}</td>
            <td class="warn-text"><strong>D-{row['days_remaining']}</strong></td>
        </tr>
        """

    return f"""<!DOCTYPE html>
<html lang="ko">
<head>
<meta charset="UTF-8" />
<meta name="viewport" content="width=device-width, initial-scale=1.0" />
<title>CPLB 컴플라이언스 자동화 리포트</title>
<style>
  body {{
    font-family: "Malgun Gothic", "Apple SD Gothic Neo", sans-serif;
    background: #f5f7fb;
    color: #1f2937;
    margin: 0;
    padding: 32px;
  }}
  .container {{
    max-width: 1120px;
    margin: 0 auto;
  }}
  .header {{
    display: flex;
    justify-content: space-between;
    align-items: flex-end;
    margin-bottom: 24px;
    border-bottom: 2px solid #e5e7eb;
    padding-bottom: 16px;
  }}
  .header h1 {{
    margin: 0;
    font-size: 24px;
    color: #111827;
  }}
  .meta {{
    font-size: 13px;
    color: #6b7280;
  }}
  .kpi-grid {{
    display: grid;
    grid-template-columns: repeat(4, 1fr);
    gap: 16px;
    margin-bottom: 24px;
  }}
  .kpi-card {{
    background: #ffffff;
    border-radius: 12px;
    padding: 20px;
    box-shadow: 0 1px 4px rgba(0, 0, 0, 0.06);
  }}
  .kpi-title {{
    font-size: 13px;
    color: #6b7280;
    margin-bottom: 8px;
  }}
  .kpi-num {{
    font-size: 28px;
    font-weight: 700;
  }}
  .kpi-sub {{
    font-size: 12px;
    color: #6b7280;
    margin-top: 4px;
  }}
  .ok {{ color: #059669; }}
  .danger {{ color: #dc2626; }}
  .warn {{ color: #d97706; }}
  .card {{
    background: #ffffff;
    border-radius: 12px;
    padding: 22px;
    margin-bottom: 20px;
    box-shadow: 0 1px 4px rgba(0, 0, 0, 0.06);
  }}
  .card h2 {{
    margin-top: 0;
    font-size: 17px;
    margin-bottom: 16px;
    color: #111827;
  }}
  .bar-row {{
    display: grid;
    grid-template-columns: 230px 1fr 110px;
    align-items: center;
    gap: 12px;
    margin-bottom: 10px;
    font-size: 14px;
  }}
  .bar-track {{
    background: #e5e7eb;
    height: 14px;
    border-radius: 999px;
    overflow: hidden;
  }}
  .bar-fill {{
    background: #2563eb;
    height: 100%;
    border-radius: 999px;
  }}
  .bar-value {{
    text-align: right;
    font-weight: 600;
  }}
  table {{
    width: 100%;
    border-collapse: collapse;
    font-size: 13px;
  }}
  th, td {{
    padding: 10px 12px;
    text-align: left;
    border-bottom: 1px solid #e5e7eb;
  }}
  th {{
    background: #f9fafb;
    color: #374151;
    font-weight: 600;
  }}
  .danger-text {{ color: #dc2626; font-weight: 600; }}
  .warn-text {{ color: #d97706; }}
  .badge {{
    display: inline-block;
    padding: 2px 8px;
    border-radius: 999px;
    font-size: 12px;
    font-weight: 600;
  }}
  .badge-p1 {{ background: #fee2e2; color: #b91c1c; }}
  .badge-p2 {{ background: #fef3c7; color: #b45309; }}
</style>
</head>
<body>
<div class="container">
  <div class="header">
    <div>
      <h1>CPLB PB 상품 컴플라이언스 자동화 리포트</h1>
      <div class="meta">기준일: {REFERENCE_DATE} | SQLite + SQL Window Function 분석</div>
    </div>
    <div class="meta">생성 시각: {generated_at}</div>
  </div>

  <div class="kpi-grid">
    <div class="kpi-card">
      <div class="kpi-title">전체 검수 대상 상품</div>
      <div class="kpi-num">{total_count}건</div>
      <div class="kpi-sub">PB 4개 브랜드 / 4개 카테고리</div>
    </div>
    <div class="kpi-card">
      <div class="kpi-title">정상 통과 (PASS)</div>
      <div class="kpi-num ok">{pass_count}건</div>
      <div class="kpi-sub">통과율 {pass_rate_pct}%</div>
    </div>
    <div class="kpi-card">
      <div class="kpi-title">컴플라이언스 반려 (REJECT)</div>
      <div class="kpi-num danger">{reject_count}건</div>
      <div class="kpi-sub">반려율 {reject_rate_pct}%</div>
    </div>
    <div class="kpi-card">
      <div class="kpi-title">{EXPIRING_SOON_DAYS}일 내 만료 임박 (사전경보)</div>
      <div class="kpi-num warn">{len(expiring_rows)}건</div>
      <div class="kpi-sub">현재 PASS 중 선제 갱신 필요</div>
    </div>
  </div>

  <div class="card">
    <h2>1. 반려(REJECT) 결함 유형 분포</h2>
    {defect_bars_html}
  </div>

  <div class="card">
    <h2>2. 브랜드 × 카테고리 리스크 상위 TOP 8 (SQL Window Function 분석)</h2>
    <table>
      <thead>
        <tr>
          <th>리스크 순위</th>
          <th>브랜드</th>
          <th>카테고리</th>
          <th>전체 상품</th>
          <th>반려 건수</th>
          <th>반려율</th>
          <th>전체 반려 중 비중</th>
        </tr>
      </thead>
      <tbody>
        {top_risk_rows_html}
      </tbody>
    </table>
  </div>

  <div class="card">
    <h2>3. 우선 조치 필요 반려 상품 샘플 (상위 10건)</h2>
    <table>
      <thead>
        <tr>
          <th>우선순위</th>
          <th>상품ID</th>
          <th>브랜드</th>
          <th>상품명</th>
          <th>결함 유형</th>
          <th>권장 조치</th>
        </tr>
      </thead>
      <tbody>
        {p1_rows_html}
      </tbody>
    </table>
  </div>

  <div class="card">
    <h2>4. 향후 {EXPIRING_SOON_DAYS}일 이내 인증 만료 임박 사전 경보 (상위 8건)</h2>
    <table>
      <thead>
        <tr>
          <th>상품ID</th>
          <th>브랜드</th>
          <th>상품명</th>
          <th>인증번호</th>
          <th>만료예정일</th>
          <th>잔여일</th>
        </tr>
      </thead>
      <tbody>
        {expiring_preview_html}
      </tbody>
    </table>
  </div>
</div>
</body>
</html>
"""


def main() -> None:
    os.makedirs(REPORT_DIR, exist_ok=True)

    with get_readonly_connection() as conn:
        kpis = fetch_overview_kpis(conn)
        defects = fetch_defect_distribution(conn)
        brand_cat_rows = fetch_brand_category_summary(conn)
        action_rows = fetch_rejected_action_list(conn)
        expiring_rows = fetch_expiring_soon_watchlist(
            conn, REFERENCE_DATE, EXPIRING_SOON_DAYS
        )

    summary_csv = os.path.join(REPORT_DIR, "brand_category_summary.csv")
    export_csv(
        summary_csv,
        [
            "risk_rank",
            "brand_name",
            "category",
            "total_count",
            "pass_count",
            "reject_count",
            "reject_rate_pct",
            "share_of_total_rejects_pct",
        ],
        brand_cat_rows,
    )

    action_csv = os.path.join(REPORT_DIR, "rejected_products_action_list.csv")
    export_csv(
        action_csv,
        [
            "priority",
            "product_id",
            "brand_name",
            "category",
            "product_name",
            "cert_number",
            "expiry_date",
            "ad_copy",
            "defect_type",
            "recommended_action",
            "checked_at",
        ],
        action_rows,
    )

    expiring_csv = os.path.join(REPORT_DIR, "expiring_soon_watchlist.csv")
    export_csv(
        expiring_csv,
        [
            "product_id",
            "brand_name",
            "category",
            "product_name",
            "cert_number",
            "expiry_date",
            "days_remaining",
        ],
        expiring_rows,
    )

    dashboard_html_path = os.path.join(REPORT_DIR, "cplb_compliance_dashboard.html")
    dashboard_html = build_html_dashboard(
        kpis, defects, brand_cat_rows, action_rows, expiring_rows
    )
    with open(dashboard_html_path, mode="w", encoding="utf-8") as f:
        f.write(dashboard_html)

    print("=" * 60)
    print("✅ Step 3: 자동화 리포트 생성 완료!")
    print("=" * 60)
    print(f"- 전체 검수: {kpis['total_count']}건 | PASS: {kpis['pass_count']}건 | REJECT: {kpis['reject_count']}건 ({kpis['reject_rate_pct']}%)")
    print(f"- 향후 {EXPIRING_SOON_DAYS}일 내 만료 임박(사전 경보): {len(expiring_rows)}건")
    print("\n📁 생성된 리포트 파일 (reports/ 폴더):")
    print(f"  1) {summary_csv}")
    print(f"  2) {action_csv}")
    print(f"  3) {expiring_csv}")
    print(f"  4) {dashboard_html_path}")


if __name__ == "__main__":
    main()

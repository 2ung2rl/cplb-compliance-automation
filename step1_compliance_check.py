import random
import sqlite3
from datetime import datetime, timedelta

# 1. SQLite 데이터베이스 생성 및 연결 (파일이 자동으로 생성됩니다)
conn = sqlite3.connect("cplb_compliance.db")
cursor = conn.cursor()

# 기존 테이블이 있다면 초기화
cursor.execute("DROP TABLE IF EXISTS pb_products")
cursor.execute("DROP TABLE IF EXISTS compliance_audit_log")

# 2. PB 상품 원천 테이블(pb_products) 생성
cursor.execute("""
CREATE TABLE pb_products (
    product_id TEXT PRIMARY KEY,
    brand_name TEXT,
    category TEXT,
    product_name TEXT,
    cert_number TEXT,       -- 법적 인허가/KC인증번호
    expiry_date TEXT,       -- 인증 유효기간 (YYYY-MM-DD)
    ad_copy TEXT,           -- 상품 상세설명/광고문구
    submitted_at TEXT
)
""")

# 3. 가상 데이터 1,000건 생성 (정상 데이터 + 4가지 의도적 결함 패턴 포함)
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

random.seed(42)  # 실행할 때마다 동일한 결과가 나오도록 고정
base_date = datetime(2026, 12, 13)

products_data = []
for i in range(1, 1001):
  prod_id = f"CPLB-{i:04d}"
  brand = random.choice(brands)
  category = random.choice(categories)
  prod_name = f"{brand} {category.split('/')[0]} 기획상품 {i}호"

  # 기본 정상값 세팅
  cert_num = f"KC-2026-{random.randint(10000, 99999)}"
  exp_date = (base_date + timedelta(days=random.randint(30, 730))).strftime(
      "%Y-%m-%d"
  )
  ad_copy = random.choice(normal_copies)
  submitted_at = (base_date - timedelta(days=random.randint(0, 14))).strftime(
      "%Y-%m-%d"
  )

  # 의도적 결함 데이터 주입 (약 15% 비율로 오류 패턴 생성)
  rand_val = random.random()
  if rand_val < 0.05:
    # 오류 1: 필수 인증번호 누락 (NULL 또는 공백)
    cert_num = None
  elif rand_val < 0.09:
    # 오류 2: 인증번호 포맷 불일치 (표준 규격 'KC-YYYY-XXXXX' 위반)
    cert_num = f"TEMP_{random.randint(100, 999)}"
  elif rand_val < 0.13:
    # 오류 3: 인증 유효기간 만료 (기준일 2026-12-13 이전 날짜)
    exp_date = (base_date - timedelta(days=random.randint(1, 180))).strftime(
        "%Y-%m-%d"
    )
  elif rand_val < 0.16:
    # 오류 4: 과대광고/금지어 포함 (치료, 100% 보장, 의약품 등)
    ad_copy = random.choice(banned_copies)

  products_data.append((
      prod_id,
      brand,
      category,
      prod_name,
      cert_num,
      exp_date,
      ad_copy,
      submitted_at,
  ))

cursor.executemany(
    "INSERT INTO pb_products VALUES (?, ?, ?, ?, ?, ?, ?, ?)", products_data
)
conn.commit()
print("✅ 1단계 완료: 가상의 CPLB PB 상품 데이터 1,000건 적재 완료!\n")

# 4. SQL 기반 컴플라이언스 자동 검수 및 로그 테이블(compliance_audit_log) 적재
audit_sql = """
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
FROM pb_products;
"""

cursor.execute("""
CREATE TABLE compliance_audit_log (
    log_id INTEGER PRIMARY KEY AUTOINCREMENT,
    product_id TEXT,
    brand_name TEXT,
    category TEXT,
    audit_status TEXT,
    defect_type TEXT,
    checked_at TEXT
)
""")
cursor.execute(audit_sql)
conn.commit()

# 5. 검수 결과 요약 리포트 출력 (SQL 집계)
print("=" * 60)
print("📊 [CPLB 컴플라이언스 자동 검수 결과 요약 리포트]")
print("=" * 60)

cursor.execute("""
SELECT
    audit_status,
    COUNT(*) AS cnt,
    ROUND(COUNT(*) * 100.0 / (SELECT COUNT(*) FROM compliance_audit_log), 1) AS ratio
FROM compliance_audit_log
GROUP BY audit_status
""")
for row in cursor.fetchall():
  print(f"- 판정 상태 [{row[0]}]: {row[1]}건 ({row[2]}%)")

print("\n📌 [결함 유형별 상세 분포 (병목 및 오류 패턴 규명)]")
cursor.execute("""
SELECT
    defect_type,
    COUNT(*) AS cnt
FROM compliance_audit_log
WHERE audit_status = 'REJECT'
GROUP BY defect_type
ORDER BY cnt DESC
""")
for row in cursor.fetchall():
  print(f"  · {row[0]}: {row[1]}건")

print("\n🚨 [반려(REJECT) 상품 샘플 5건 미리보기]")
cursor.execute("""
SELECT a.product_id, p.brand_name, p.product_name, a.defect_type
FROM compliance_audit_log a
JOIN pb_products p ON a.product_id = p.product_id
WHERE a.audit_status = 'REJECT'
LIMIT 5
""")
for row in cursor.fetchall():
  print(f"  · {row[0]} | {row[1]} | {row[2]} -> 사유: {row[3]}")

conn.close()
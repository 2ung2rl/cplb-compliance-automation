# 🛡️ CPLB PB 상품 컴플라이언스 자동 검수 및 MCP 리포팅 파이프라인

> **Python · SQL(SQLite) · MCP(Model Context Protocol)** 를 결합하여, 대량의 PB 상품 인허가/광고문구 데이터를 **자동 검수(Step 1) → AI 자연어 DB 조회 연동(Step 2) → 사전 경보 및 시각화 리포트 생성(Step 3)** 까지 End-to-End로 자동화한 미니 프로젝트입니다.

---

## 1. 프로젝트 배경 및 목적

PB(Private Brand) 상품 운영 현장에서는 수백~수천 개 SKU의 **KC 인증번호 누락·포맷 오류, 유효기간 만료, 상세페이지 법적 금지어(과대광고)** 를 수작업으로 대조할 때 누락 리스크와 병목이 발생합니다.

본 프로젝트는 **Compliance Ops - Insight Systems** 관점에서 아래 3가지를 구현하는 데 초점을 맞췄습니다.

1. **규칙 기반 SQL 자동 검수 파이프라인:** 1,000건의 가상 PB 상품 데이터를 SQLite에 적재하고 SQL `CASE` 로직으로 4대 결함 유형을 자동 판정
2. **표준 MCP 서버 직접 구현:** Python 표준 라이브러리만으로 Read-Only SQLite MCP 서버(`Stdio JSON-RPC 2.0`)를 구축해, VS Code / AI 에이전트에서 자연어로 위반 현황을 실시간 조회·집계
3. **사후 적발 + 사전 예방(Early Warning) 리포팅:** SQL CTE 및 윈도우 함수(`RANK() OVER`, `SUM() OVER`)로 리스크 순위를 산출하고, **현재 정상(`PASS`) 상품 중 60일 내 만료 예정 건**을 사전 탐지하여 엑셀 호환 CSV 및 HTML 대시보드로 자동 출력

---

## 2. 전체 아키텍처

```mermaid
flowchart LR
    A["step1_compliance_check.py<br/>가상 PB 데이터 1,000건 생성<br/>+ SQL 자동 검수"] --> B[("cplb_compliance.db<br/>pb_products<br/>compliance_audit_log")]
    B --> C["step2_mcp_server.py<br/>Read-Only SQLite MCP Server<br/>(4개 Tool 제공)"]
    C --> D["VS Code / AI Agent<br/>자연어 질의 & 실시간 리포팅"]
    B --> E["step3_compliance_report.py<br/>SQL CTE / Window Function 분석"]
    E --> F["reports/<br/>CSV 3종 + HTML 대시보드"]
```

---

## 3. 프로젝트 구조

```text
cplb-compliance-automation/
├── .vscode/
│   └── mcp.json                           # VS Code용 MCP 서버 설정
├── reports/
│   ├── brand_category_summary.csv         # 브랜드×카테고리 리스크 순위 요약
│   ├── rejected_products_action_list.csv  # 반려 상품 우선순위(P1~P3) 및 조치 리스트
│   ├── expiring_soon_watchlist.csv        # 60일 이내 인증 만료 임박 사전 경보 리스트
│   └── cplb_compliance_dashboard.html     # 오프라인 시각화 요약 대시보드
├── cplb_compliance.db                     # SQLite 데이터베이스 (1,000건)
├── step1_compliance_check.py              # [Step 1] 데이터 생성 + SQLite 적재 + SQL 검수
├── step2_mcp_server.py                    # [Step 2] Python 기반 SQLite MCP 서버
├── step3_compliance_report.py             # [Step 3] SQL 심화 분석 + CSV/HTML 자동 리포트
├── .gitignore
└── README.md
```

---

## 4. 핵심 기능 및 검증 결과 (기준일: `2026-12-13`, 총 1,000건)

### 🔹 Step 1: SQL 기반 자동 컴플라이언스 검수 (`step1_compliance_check.py`)
- **검수 대상:** 4개 PB 브랜드(`곰곰`, `탐사`, `코멧`, `비타할로`) × 4개 카테고리(`신선/가공식품`, `반려동물용품`, `생활/주방용품`, `건강기능식품`), 총 **1,000건**
- **판정 결과:** `PASS` **843건 (84.3%)** / `REJECT` **157건 (15.7%)**
- **4대 결함 유형 분포 (반려 157건 중):**
  | 순위 | 결함 유형 | 건수 | 반려 내 비중 |
  | :---: | :--- | :---: | :---: |
  | 1 | 2. 인증번호 표준 포맷 위반 (`KC-20__-_____` 미준수) | 46건 | 29.30% |
  | 2 | 1. 필수 인증번호 누락 (`NULL` 또는 공백) | 44건 | 28.03% |
  | 3 | 3. 인증 유효기간 만료 (`expiry_date < '2026-12-13'`) | 37건 | 23.57% |
  | 4 | 4. 법적 금지어(과대광고) 포함 (`치료`, `100%`, `의약품`) | 30건 | 19.11% |

### 🔹 Step 2: Python SQLite MCP 서버 연동 (`step2_mcp_server.py`)
- 외부 패키지 의존성 없이 Python 표준 라이브러리(`sqlite3`, `json`, `sys`)로 **MCP Stdio JSON-RPC 2.0 서버** 직접 구현
- SQLite URI Read-Only 모드(`?mode=ro`) 및 단일 `SELECT`/`WITH` 쿼리 검증 적용으로 DB 변경 원천 차단
- Windows 환경 한글 깨짐/BOM 방지를 위해 `utf-8` 재설정 및 `\ufeff` 제거 처리
- **제공 MCP Tools (4종):**
  - `get_compliance_summary`: 전체 `PASS`/`REJECT` 비율 및 결함 유형별 통계 조회
  - `get_brand_defect_stats`: 브랜드/카테고리별 반려 건수 및 반려율 집계
  - `search_rejected_products`: 브랜드명·결함 키워드 조건별 반려 상품 상세 검색
  - `run_readonly_sql`: 자연어 질의에 맞춘 Read-Only SQL 직접 실행

### 🔹 Step 3: SQL 고도화 및 자동화 리포트 (`step3_compliance_report.py`)
- **활용 SQL 기법:** `WITH` (CTE), `RANK() OVER`, `SUM(...) OVER ()`, `CASE` 기반 우선순위(`P1-긴급` / `P2-높음` / `P3-보통`) 매핑, `julianday()` 날짜 잔여일 계산
- **주요 인사이트:**
  - **브랜드별 반려율:** `비타할로` 17.2% (43/250) > `코멧` 16.08% (41/255) > `탐사` 15.06% (36/239) > `곰곰` 14.45% (37/256)
  - **최고 리스크 조합:** `비타할로 × 신선/가공식품` (57건 중 14건 반려, **24.56%**)
  - **만료 임박 사전 경보:** 현재 `PASS` 상품 중 기준일로부터 60일 이내 인증 만료 예정 **28건** 선제 탐지

---

## 5. 실행 방법 (Quick Start)

> **요구 환경:** Python 3.8 이상 (외부 `pip` 패키지 설치 불필요)

```powershell
# 1. 가상 PB 상품 데이터 생성 및 SQL 자동 검수 실행 (cplb_compliance.db 생성)
python step1_compliance_check.py

# 2. MCP 서버 동작 확인 (Windows PowerShell UTF-8 BOM 미포함 테스트)
$OutputEncoding = New-Object System.Text.UTF8Encoding $false
'{"jsonrpc":"2.0","id":3,"method":"tools/call","params":{"name":"search_rejected_products","arguments":{"brand_name":"곰곰","defect_keyword":"금지어","limit":5}}}' | python step2_mcp_server.py

# 3. 자동화 CSV(엑셀 호환) 및 HTML 대시보드 생성 (reports/ 폴더 생성)
python step3_compliance_report.py
```

### VS Code / AI 에이전트 MCP 연결 예시
- **VS Code:** `.vscode/mcp.json` 파일에서 `Start` 클릭 후 Agent 모드에서 자연어 질의
- **MCP 설정 (`mcp_config.json`):**
  ```json
  {
    "mcpServers": {
      "cplb-compliance": {
        "command": "python",
        "args": [
          "<프로젝트_절대경로>/step2_mcp_server.py"
        ]
      }
    }
  }
  ```

---

## 6. 시연 및 리포트 화면 (예시)

- **대시보드 리포트:** `reports/cplb_compliance_dashboard.html` 파일을 웹 브라우저로 열어 KPI, 결함 분포 차트, 리스크 상위 조합, 60일 내 만료 임박 목록을 확인할 수 있습니다.
- *(Tip: GitHub 업로드 시 여기에 HTML 대시보드 캡처 이미지와 MCP 자연어 질의 결과 캡처 이미지를 추가하면 더욱 완성도가 높아집니다.)*

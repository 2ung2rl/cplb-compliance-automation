"""
Step 2-B: Google Gemini API + Python SQLite MCP 서버 연동 자연어 질의 클라이언트

외부 pip 패키지 설치 없이 Python 표준 라이브러리만으로 동작합니다.
사용자의 한국어 질문을 Gemini API(Function Calling)로 전달하고,
AI가 선택한 도구를 step2_mcp_server.py(Stdio MCP)로 실행해
cplb_compliance.db의 실제 데이터 기반 리포트를 출력합니다.

사전 준비:
  프로젝트 최상위 폴더(.env)에 GEMINI_API_KEY=AIza... 저장
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.request
from typing import Any

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
ENV_PATH = os.path.join(BASE_DIR, ".env")
MCP_SERVER_PATH = os.path.join(BASE_DIR, "step2_mcp_server.py")
MODELS_LIST_URL = "https://generativelanguage.googleapis.com/v1beta/models"
PREFERRED_MODELS = [
    "gemini-4-hydrogen",
    "gemini-3.8-flash",
    "gemini-3.5-flash",
    "gemini-2.5-flash",
    "gemini-2.0-flash",
    "gemini-flash-latest",
]
EXCLUDED_KEYWORDS = (
    "embedding",
    "imagen",
    "veo",
    "tts",
    "audio",
    "robotics",
    "computer-use",
    "aqa",
    "image",
)

ALLOWED_SCHEMA_KEYS = {"type", "description", "properties", "required", "enum", "items"}


def load_env_values() -> dict[str, str]:
    """최상위 폴더의 .env 파일에서 키-값 쌍을 읽어옵니다."""
    values: dict[str, str] = {}
    if os.path.exists(ENV_PATH):
        with open(ENV_PATH, mode="r", encoding="utf-8-sig") as f:
            for raw_line in f:
                line = raw_line.strip()
                if not line or line.startswith("#") or "=" not in line:
                    continue
                key, value = line.split("=", 1)
                values[key.strip()] = value.strip().strip('"').strip("'")
    return values


def load_gemini_api_key(env_values: dict[str, str]) -> str:
    """GEMINI_API_KEY를 .env 또는 환경변수에서 읽어옵니다."""
    cleaned = env_values.get("GEMINI_API_KEY", "").strip()
    if cleaned and not cleaned.startswith("여기에_"):
        return cleaned

    env_val = os.environ.get("GEMINI_API_KEY", "").strip()
    if env_val:
        return env_val

    raise RuntimeError(
        f".env 파일에서 GEMINI_API_KEY를 찾을 수 없습니다.\n"
        f"확인 경로: {ENV_PATH}\n"
        "프로젝트 최상위 폴더의 .env 파일에 GEMINI_API_KEY=발급받은키 형식으로 저장해 주세요."
    )


RETRYABLE_HTTP_CODES = {404, 429, 500, 503}


class GeminiHTTPError(RuntimeError):
    def __init__(self, status_code: int, model_name: str, detail: str) -> None:
        super().__init__(f"Gemini API 오류 (HTTP {status_code}, 모델: {model_name}): {detail}")
        self.status_code = status_code
        self.model_name = model_name


def list_available_gemini_models(
    api_key: str, env_values: dict[str, str]
) -> list[str]:
    """현재 API 키에서 사용 가능한 Gemini 모델 목록을 우선순위대로 반환합니다."""
    req = urllib.request.Request(
        MODELS_LIST_URL,
        headers={"x-goog-api-key": api_key},
        method="GET",
    )
    try:
        with urllib.request.urlopen(req, timeout=20) as resp:
            data = json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as err:
        detail = err.read().decode("utf-8", errors="replace")
        raise RuntimeError(f"사용 가능한 모델 목록 조회 실패 (HTTP {err.code}): {detail}") from err

    raw_candidates: list[str] = []
    for m in data.get("models", []):
        methods = m.get("supportedGenerationMethods") or []
        if "generateContent" not in methods:
            continue
        short_name = str(m.get("name", "")).replace("models/", "", 1)
        lower_name = short_name.lower()
        if not short_name or any(bad in lower_name for bad in EXCLUDED_KEYWORDS):
            continue
        raw_candidates.append(short_name)

    if not raw_candidates:
        raise RuntimeError("현재 API 키로 generateContent를 지원하는 Gemini 모델을 찾지 못했습니다.")

    ordered: list[str] = []
    override = (env_values.get("GEMINI_MODEL") or os.environ.get("GEMINI_MODEL", "")).strip()
    if override:
        ordered.append(override)

    for preferred in PREFERRED_MODELS:
        if preferred in raw_candidates and preferred not in ordered:
            ordered.append(preferred)

    for name in raw_candidates:
        if ("flash" in name.lower() or "hydrogen" in name.lower()) and name not in ordered:
            ordered.append(name)

    for name in raw_candidates:
        if name not in ordered:
            ordered.append(name)

    return ordered


def resolve_gemini_model(api_key: str, env_values: dict[str, str]) -> str:
    """현재 API 키에서 가장 우선순위가 높은 Gemini 모델을 선택합니다."""
    return list_available_gemini_models(api_key, env_values)[0]


def to_gemini_schema(schema: dict[str, Any]) -> dict[str, Any]:
    """MCP JSON Schema를 Gemini functionDeclarations 규격으로 변환합니다."""
    converted: dict[str, Any] = {}
    for key, val in schema.items():
        if key not in ALLOWED_SCHEMA_KEYS:
            continue
        if key == "type" and isinstance(val, str):
            converted["type"] = val.upper()
        elif key == "properties" and isinstance(val, dict):
            converted["properties"] = {
                prop_name: to_gemini_schema(prop_schema)
                for prop_name, prop_schema in val.items()
            }
        elif key == "items" and isinstance(val, dict):
            converted["items"] = to_gemini_schema(val)
        else:
            converted[key] = val
    return converted


def mcp_tools_to_gemini_declarations(
    mcp_tools: list[dict[str, Any]],
) -> list[dict[str, Any]]:
    declarations: list[dict[str, Any]] = []
    for tool in mcp_tools:
        decl: dict[str, Any] = {
            "name": tool["name"],
            "description": tool.get("description", ""),
        }
        input_schema = tool.get("inputSchema") or {}
        if input_schema.get("properties"):
            decl["parameters"] = to_gemini_schema(input_schema)
        declarations.append(decl)
    return declarations


class StdioMCPClient:
    """step2_mcp_server.py를 자식 프로세스로 실행해 JSON-RPC 2.0 통신을 수행합니다."""

    def __init__(self, server_script: str) -> None:
        self.server_script = server_script
        self.proc: subprocess.Popen[str] | None = None
        self._next_id = 1

    def __enter__(self) -> StdioMCPClient:
        self.proc = subprocess.Popen(
            [sys.executable, self.server_script],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            encoding="utf-8",
            errors="replace",
            cwd=BASE_DIR,
        )
        self._request(
            "initialize",
            {
                "protocolVersion": "2024-11-05",
                "capabilities": {},
                "clientInfo": {"name": "cplb-gemini-cli", "version": "1.0.0"},
            },
        )
        self._notify("notifications/initialized")
        return self

    def __exit__(self, exc_type: Any, exc_val: Any, exc_tb: Any) -> None:
        if self.proc is None:
            return
        try:
            if self.proc.stdin:
                self.proc.stdin.close()
            self.proc.wait(timeout=3)
        except Exception:
            self.proc.kill()

    def _notify(self, method: str, params: dict[str, Any] | None = None) -> None:
        assert self.proc is not None and self.proc.stdin is not None
        payload: dict[str, Any] = {"jsonrpc": "2.0", "method": method}
        if params is not None:
            payload["params"] = params
        self.proc.stdin.write(json.dumps(payload, ensure_ascii=False) + "\n")
        self.proc.stdin.flush()

    def _request(self, method: str, params: dict[str, Any] | None = None) -> Any:
        assert self.proc is not None
        assert self.proc.stdin is not None and self.proc.stdout is not None

        req_id = self._next_id
        self._next_id += 1
        payload: dict[str, Any] = {"jsonrpc": "2.0", "id": req_id, "method": method}
        if params is not None:
            payload["params"] = params

        self.proc.stdin.write(json.dumps(payload, ensure_ascii=False) + "\n")
        self.proc.stdin.flush()

        raw_line = self.proc.stdout.readline()
        if not raw_line:
            err_output = self.proc.stderr.read() if self.proc.stderr else ""
            raise RuntimeError(f"MCP 서버 응답이 비어 있습니다. {err_output}")

        response = json.loads(raw_line)
        if "error" in response:
            raise RuntimeError(f"MCP 오류: {response['error']}")
        return response.get("result", {})

    def list_tools(self) -> list[dict[str, Any]]:
        result = self._request("tools/list")
        return result.get("tools", [])

    def call_tool(self, name: str, arguments: dict[str, Any]) -> dict[str, Any]:
        result = self._request("tools/call", {"name": name, "arguments": arguments})
        content_items = result.get("content", [])
        text_out = "\n".join(
            item.get("text", "") for item in content_items if item.get("type") == "text"
        )
        if result.get("isError"):
            return {"error": text_out}
        try:
            return {"result": json.loads(text_out)}
        except json.JSONDecodeError:
            return {"result": text_out}


def call_gemini(
    api_key: str,
    model_name: str,
    contents: list[dict[str, Any]],
    function_declarations: list[dict[str, Any]],
) -> dict[str, Any]:
    endpoint = (
        f"https://generativelanguage.googleapis.com/v1beta/models/"
        f"{model_name}:generateContent"
    )
    body = {
        "systemInstruction": {
            "parts": [
                {
                    "text": (
                        "당신은 쿠팡 CPLB 컴플라이언스 운영 분석 어시스턴트입니다. "
                        "반드시 제공된 MCP 도구를 호출해 SQLite DB의 실제 데이터만 근거로 "
                        "한국어로 간결하고 명확하게 리포팅하세요. 숫자를 추측하지 마세요."
                    )
                }
            ]
        },
        "contents": contents,
        "tools": [{"functionDeclarations": function_declarations}],
    }
    req = urllib.request.Request(
        endpoint,
        data=json.dumps(body, ensure_ascii=False).encode("utf-8"),
        headers={
            "Content-Type": "application/json",
            "x-goog-api-key": api_key,
        },
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=45) as resp:
            return json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as err:
        detail = err.read().decode("utf-8", errors="replace")
        raise GeminiHTTPError(err.code, model_name, detail) from err


class ProgressSpinner:
    """API 대기 중 터미널에 진행 상태와 경과 시간을 실시간 표시합니다."""

    FRAMES = ("|", "/", "-", "\\")

    def __init__(self, message: str) -> None:
        self.message = message
        self._stop_event = threading.Event()
        self._thread: threading.Thread | None = None

    def __enter__(self) -> ProgressSpinner:
        if not sys.stdout.isatty():
            print(f"  ⏳ {self.message}")
            return self

        def _spin() -> None:
            start = time.time()
            idx = 0
            while not self._stop_event.is_set():
                elapsed = time.time() - start
                frame = self.FRAMES[idx % len(self.FRAMES)]
                sys.stdout.write(f"\r  ⏳ {self.message} {frame} ({elapsed:.1f}s)  ")
                sys.stdout.flush()
                idx += 1
                self._stop_event.wait(0.15)

        self._thread = threading.Thread(target=_spin, daemon=True)
        self._thread.start()
        return self

    def __exit__(self, exc_type: Any, exc_val: Any, exc_tb: Any) -> None:
        self._stop_event.set()
        if self._thread is not None:
            self._thread.join(timeout=1)
        if sys.stdout.isatty():
            sys.stdout.write("\r" + " " * 56 + "\r")
            sys.stdout.flush()


def _ask_with_single_model(
    question: str,
    api_key: str,
    model_name: str,
    mcp_client: StdioMCPClient,
    declarations: list[dict[str, Any]],
) -> str:
    contents: list[dict[str, Any]] = [
        {"role": "user", "parts": [{"text": question}]}
    ]

    for step_idx in range(5):
        wait_msg = (
            "1단계: AI가 질문 분석 중..."
            if step_idx == 0
            else "3단계: DB 결과로 리포트 작성 중..."
        )
        with ProgressSpinner(wait_msg):
            resp = call_gemini(api_key, model_name, contents, declarations)

        candidates = resp.get("candidates") or []
        if not candidates:
            raise RuntimeError(f"Gemini 응답에 candidates가 없습니다: {resp}")

        model_content = candidates[0].get("content") or {}
        parts = model_content.get("parts") or []
        contents.append(model_content)

        function_calls = [p["functionCall"] for p in parts if "functionCall" in p]
        if not function_calls:
            print("  ✅ [완료] 최종 리포트 생성 완료!")
            text_parts = [p["text"] for p in parts if "text" in p]
            return "\n".join(text_parts).strip()

        response_parts: list[dict[str, Any]] = []
        for fc in function_calls:
            tool_name = fc["name"]
            tool_args = fc.get("args") or {}
            print(
                f"  🔧 [2단계: MCP 도구 실행] {tool_name} | 인자: {json.dumps(tool_args, ensure_ascii=False)}"
            )
            tool_output = mcp_client.call_tool(tool_name, tool_args)
            print(f"  ✅ [DB 조회 완료] {tool_name} 응답 수신")
            response_parts.append(
                {
                    "functionResponse": {
                        "name": tool_name,
                        "response": tool_output,
                    }
                }
            )

        contents.append({"role": "user", "parts": response_parts})

    return "도구 호출 횟수 상한(5회)을 초과해 답변을 중단했습니다."


def ask_question(
    question: str,
    api_key: str,
    model_candidates: str | list[str],
    mcp_client: StdioMCPClient,
    declarations: list[dict[str, Any]],
) -> str:
    models = [model_candidates] if isinstance(model_candidates, str) else model_candidates
    last_err: Exception | None = None
    for idx, candidate in enumerate(models[:4]):
        try:
            return _ask_with_single_model(question, api_key, candidate, mcp_client, declarations)
        except GeminiHTTPError as err:
            last_err = err
            if err.status_code in RETRYABLE_HTTP_CODES and idx + 1 < len(models[:4]):
                next_model = models[idx + 1]
                print(f"  🔄 [{candidate}] 일시 지연(HTTP {err.status_code}) → [{next_model}] 모델로 자동 전환합니다...")
                continue
            raise
    if last_err is not None:
        raise last_err
    raise RuntimeError("사용 가능한 모델이 없습니다.")


def main() -> None:
    if hasattr(sys.stdin, "reconfigure"):
        sys.stdin.reconfigure(encoding="utf-8", errors="replace")
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8")

    env_values = load_env_values()
    api_key = load_gemini_api_key(env_values)
    with ProgressSpinner("Gemini API 모델 확인 중..."):
        model_candidates = list_available_gemini_models(api_key, env_values)
    model_name = model_candidates[0]

    with StdioMCPClient(MCP_SERVER_PATH) as mcp_client:
        mcp_tools = mcp_client.list_tools()
        declarations = mcp_tools_to_gemini_declarations(mcp_tools)
        print("=" * 64)
        print(f"🤖 CPLB 자연어 컴플라이언스 비서 ({model_name} + MCP)")
        print(f"🔌 연결된 MCP 도구 ({len(mcp_tools)}개): {', '.join(t['name'] for t in mcp_tools)}")
        print("=" * 64)

        if len(sys.argv) > 1:
            q = " ".join(sys.argv[1:]).strip()
            print(f"\n🙋 질문: {q}\n")
            answer = ask_question(q, api_key, model_candidates, mcp_client, declarations)
            print(f"\n📊 [리포트 결과]\n{answer}\n")
            return

        print("한국어로 편하게 질문해 보세요! (종료하려면 q 입력)\n")
        print("예시) 비타할로 브랜드가 왜 반려율이 높은지 분석해 줘")
        print("예시) 곰곰 브랜드 금지어 위반 상품 목록 알려줘\n")

        while True:
            try:
                q = input("🙋 질문 > ").strip()
            except (EOFError, KeyboardInterrupt):
                print("\n종료합니다.")
                break

            if not q:
                continue
            if q.lower() in {"q", "quit", "exit", "종료"}:
                print("종료합니다.")
                break

            print()
            try:
                answer = ask_question(q, api_key, model_candidates, mcp_client, declarations)
                print(f"\n📊 [리포트 결과]\n{answer}\n")
            except Exception as exc:
                print(f"\n❌ 오류 발생: {exc}\n")


if __name__ == "__main__":
    main()

# ── Judge 실행 방식 ────────────────────────────────────────────────────────────
# Judge는 Claude Code 워크플로우(workflows/judge_parallel.js 또는 judge_seq.js)를
# 통해 실행합니다. ANTHROPIC_API_KEY 설정 불필요 — 워크플로우가 인증을 처리합니다.
# run_judge_only.py를 터미널에서 직접 실행하지 마세요.

import os

# 실제 토큰은 절대 코드에 하드코딩하지 않습니다 (public repo).
# .env 파일(.gitignore 처리됨)에 ZF_AGENT_TOKEN=... 형태로 저장하고 로드합니다.
def _load_dotenv(path=".env"):
    if not os.path.exists(path):
        return
    with open(path, encoding="utf-8") as f:
        for line in f:
            line = line.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            k, _, v = line.partition("=")
            os.environ.setdefault(k.strip(), v.strip())


_load_dotenv(os.path.join(os.path.dirname(os.path.abspath(__file__)), ".env"))

BASE_URL = "https://foundation.zent.kr"
BASE_URL_DEV = "https://dev-foundation.zent.kr"
# 웹앱 "평가 설정" 페이지에서 실행마다 선택하는 환경. 라벨 그대로 두고
# webapp/runner.py가 agent_id를 뽑아 이 딕셔너리의 호스트로 URL을 재구성한다.
ENVIRONMENTS = {"prod": BASE_URL, "dev": BASE_URL_DEV}
_TOKEN = os.environ.get("ZF_AGENT_TOKEN", "")
if not _TOKEN:
    raise RuntimeError(
        "ZF_AGENT_TOKEN이 설정되지 않았습니다. 프로젝트 루트에 .env 파일을 만들고\n"
        "ZF_AGENT_TOKEN=<실제 토큰> 을 입력하세요 (.env.example 참고)."
    )

# ── 에이전트 목록 ──────────────────────────────────────────────────────────────
#
# key       : CSV 헤더·세션 이름·속도체크 케이스 파일에 쓰이는 레이블 (공백 없이, 영문/숫자/_)
# url       : API 엔드포인트
# token     : Bearer 인증 토큰
# prompt    : 에이전트에 배포된 프롬프트 그룹명 (직접 입력)
# version   : 해당 프롬프트의 버전 (직접 입력)
# judge_set : 이 에이전트 평가에 쓸 기본 judge-set (make_for_judge.py --judge-set 참고용)
#
# 이 딕셔너리는 run.py(judge 평가)와 perf/perf_check.py(속도체크) 양쪽에서
# 공용으로 사용합니다. 속도체크에서는 여기 없는 agent_id도 숫자로 바로 지정할 수
# 있습니다 (perf/perf_cases.txt 참고) — 이 경우 BASE_URL + _TOKEN으로 자동 구성됩니다.
#
# 새 에이전트/버전 추가 예시:
#   "a146_v2": {
#       "url": f"{BASE_URL}/api/agents/152/chat",
#       "token": _TOKEN,
#       "prompt": "기본세무",
#       "version": "v2",
#       "judge_set": "종소세_v2",
#   },
#
# A/B 테스트 실행:
#   python3 run.py --agents a146_v1 a146_v2
# ─────────────────────────────────────────────────────────────────────────────

AGENTS = {
    "a146": {
        "url":       f"{BASE_URL}/api/agents/146/chat",
        "token":     _TOKEN,
        "prompt":    "",   # ← 실제 프롬프트 그룹명 입력 (예: "기본세무")
        "version":   "v1",
        "judge_set": "종소세_v2",
    },
    "a9": {
        "url":       f"{BASE_URL}/api/agents/9/chat",
        "token":     _TOKEN,
        "prompt":    "",
        "version":   "v1",
        "judge_set": "종소세_v2",
    },
    "a120": {
        "url":       f"{BASE_URL}/api/agents/120/chat",
        "token":     _TOKEN,
        "prompt":    "",
        "version":   "v1",
        "judge_set": "종소세_v2",
    },
    "a151": {
        "url":       f"{BASE_URL}/api/agents/151/chat",
        "token":     _TOKEN,
        "prompt":    "",
        "version":   "v1",
        "judge_set": "사업지원_v2.2",  # 사업지원전문가 오케스트레이터 (세나)
    },
    "a36": {
        "url":       f"{BASE_URL}/api/agents/36/chat",
        "token":     _TOKEN,
        "prompt":    "",
        "version":   "v1",
        "judge_set": "사업지원_v2.2",
    },
    "a150": {
        "url":       f"{BASE_URL}/api/agents/150/chat",
        "token":     _TOKEN,
        "prompt":    "",
        "version":   "v1",
        "judge_set": "급여노무_v1",  # 급여/노무 오케스트레이터 (세나)
    },
    "a55": {
        "url":       f"{BASE_URL}/api/agents/55/chat",
        "token":     _TOKEN,
        "prompt":    "",
        "version":   "v1",
        "judge_set": "급여노무_v1",
    },
    "a149": {
        "url":       f"{BASE_URL}/api/agents/149/chat",
        "token":     _TOKEN,
        "prompt":    "",
        "version":   "v1",
        "judge_set": "",  # 속도체크 전용 (judge 대상 아님)
    },
}

# ── Judge 설정 ────────────────────────────────────────────────────────────────
JUDGE_MODEL = "claude-haiku-4-5-20251001"

# ── 파일 경로 (judge 평가) ─────────────────────────────────────────────────────
INPUT_FILE   = "questions/questions.csv"
OUTPUT_DIR   = "outputs"
QUERY_COLUMN = "query"

# ── 속도체크 설정 (perf/perf_check.py) ────────────────────────────────────────
PERF_CASES_FILE     = "perf/perf_cases.txt"
PERF_RESULTS_DIR    = "perf/results"
PERF_REPEAT         = 10
PERF_FAST_THRESHOLD = 30   # 초 — 이하면 "양호"
PERF_SLOW_THRESHOLD = 60   # 초 — 이상이면 "느림"

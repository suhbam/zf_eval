# Agent Evaluation & Speed Check Tool

Agent 응답을 **LLM-as-judge**로 평가하고, 동일한 에이전트 설정으로 **응답 속도(성능) 체크**까지 한 프로젝트에서 수행합니다.
`config.py`의 `AGENTS` 하나만 관리하면 judge 평가와 속도체크 양쪽에서 그대로 재사용됩니다.

---

## 폴더 구조

```
ZF_evaluation/
├── config.py                ← 공용 설정: AGENTS(url/token/prompt/judge_set), JUDGE_MODEL, PERF_* 등
├── judge_prompts/            ← 평가 기준 정의 (도메인별 파일: 종소세.py, 사업지원.py, 급여노무.py)
├── questions/                ← judge 평가용 질문 CSV 모음
├── workflows/                ← Judge 워크플로우 템플릿 (Claude Code에서 실행)
│   ├── judge_seq.js
│   └── judge_parallel.js
├── run.py                    ← 에이전트 병렬 호출 (judge 평가 1단계)
├── make_for_judge.py         ← responses.csv → for_judge.json 변환 (judge 평가 2단계)
├── save_batch.py             ← 워크플로우 내부에서 rows/ → combined_judged.csv 저장
│
├── perf/                     ← 속도체크 (신규 통합)
│   ├── perf_check.py          ← 케이스별 REPEAT회 반복 호출 → 응답시간/툴일관성 통계
│   ├── perf_cases.txt          ← 테스트 케이스 (agent_id\tinput, agent_id는 AGENTS 라벨 또는 숫자)
│   └── results/                ← perf_{timestamp}/runs.csv, summary.csv
│
└── outputs/                  ← judge 평가 세션별 결과 (run.py가 자동 생성)
    └── {session_id}/
        ├── questions.csv / judge_prompts.json  (스냅샷)
        ├── responses.csv → for_judge.json → combined_judged.csv
```

> 기존 `check/` (속도체크 원본), `ZF_TEST/` (judge 평가 원본) 프로젝트는 그대로 백업으로 남아 있습니다.
> 이 프로젝트가 두 기능을 통합한 최신 버전입니다.

---

## config.py — 공용 에이전트 설정

```python
AGENTS = {
    "a146": {"url": f"{BASE_URL}/api/agents/146/chat", "token": _TOKEN,
              "prompt": "기본세무", "version": "v1", "judge_set": "종소세_v2"},
    ...
}
JUDGE_MODEL = "claude-haiku-4-5-20251001"

PERF_CASES_FILE     = "perf/perf_cases.txt"
PERF_RESULTS_DIR    = "perf/results"
PERF_REPEAT         = 10
PERF_FAST_THRESHOLD = 30   # 초
PERF_SLOW_THRESHOLD = 60   # 초
```

- 에이전트를 새로 추가/변경할 때는 **여기 한 곳만** 수정하면 judge 평가(`run.py`)와 속도체크(`perf/perf_check.py`) 모두에 반영됩니다.
- 속도체크는 `AGENTS`에 등록되지 않은 숫자 `agent_id`도 그대로 받아 `BASE_URL` + 공용 토큰으로 자동 구성합니다 (`perf/perf_cases.txt`에 라벨 대신 숫자를 써도 됨).

---

## 1. Judge 평가 (LLM-as-judge)

3단계 파이프라인은 기존과 동일합니다.

```bash
# 1) 에이전트 호출
python3 run.py --agents a146 a9

# 2) judge 입력 변환
python3 make_for_judge.py

# 3) Claude Code에서 워크플로우 실행
#    workflows/judge_seq.js (권장) 또는 workflows/judge_parallel.js
```

> **judge는 API 키가 필요 없습니다.** Claude Code 워크플로우(`judge_seq.js`/`judge_parallel.js`)가
> 이 Claude Code 세션 내에서 `claude-haiku-4-5-20251001` 모델을 직접 사용해 평가를 수행합니다.
> `run_judge_only.py`처럼 터미널에서 `ANTHROPIC_API_KEY`로 직접 호출하는 방식은 사용하지 않습니다.

자세한 옵션은 `run.py`, `make_for_judge.py` 상단 docstring 참고. 평가 기준/가중치는
`judge_prompts/{도메인}.py` 편집으로 조정합니다.

---

## 2. 속도체크 (perf)

```bash
# config.py의 PERF_CASES_FILE(perf/perf_cases.txt) 사용
python3 perf/perf_check.py

# 케이스 파일 / 반복 횟수 직접 지정
python3 perf/perf_check.py --cases perf/perf_cases.txt --repeat 5
```

`perf/perf_cases.txt` 형식 (tab-separated):

```
agent_id	input
a151	최근 정부지원사업 알려주세요
149	간이과세자가 일반과세자로...   ← AGENTS에 없는 숫자 agent_id도 가능
```

결과: `perf/results/perf_{YYYYMMDD_HHMMSS}/`
- `runs.csv`    : 개별 실행 전체 기록
- `summary.csv` : 케이스별 응답시간 통계(평균/중위값/표준편차), 속도 판정(양호/보통/느림), 툴 일관성, 느린 툴 랭킹

판정 기준(`PERF_FAST_THRESHOLD`/`PERF_SLOW_THRESHOLD`)은 `config.py`에서 조정합니다.

---

## 알려진 주의사항

- Judge 워크플로우가 `cat > file << 'EOF'` 형태를 쓰면 보안 스캐너 경고가 뜰 수 있어, save 에이전트는
  Write 도구만 사용하도록 프롬프트가 구성되어 있습니다 (`workflows/*.js` 참고).
- 세션 폴더(`outputs/{session_id}/`)는 질문·judge 프롬프트 스냅샷을 함께 저장해 자립적으로 재현 가능합니다.

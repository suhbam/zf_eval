"""
평가방식 프롬프트 JSON 저장소
=============================
judge_prompts(주제별 채점 기준)와 달리, "정답지 비교"·"총평 생성"·"속도 총평 생성"처럼
주제(topic)와 무관하게 항상 동일하게 쓰이는 프롬프트를 관리한다. 원래 workflows/judge_seq.js
와 judge_parallel.js에 EXPECTED_MATCH_SYSTEM/COMMENTARY_SYSTEM/PERF_COMMENTARY_SYSTEM으로
하드코딩돼 있던 것을 이 store로 옮기고, 워크플로우는 실행 시점에 이 파일에서 읽어온다.

레코드 하나 = 평가방식 프롬프트 하나 (키 3개 고정: expected_match / commentary / perf_commentary)
{
  "key": "expected_match", "label": "...", "system": "...",
  "created_by": "...", "created_at": "...", "updated_by": "...", "updated_at": "...",
  "history": [ {"snapshot": {...}, "changed_by": "...", "changed_at": "..."}, ... ]
}
"""

import json
import os
from datetime import datetime

_DATA_PATH = os.path.join(os.path.dirname(os.path.abspath(__file__)), "data.json")

# workflows/judge_seq.js·judge_parallel.js에 있던 원문 그대로 시딩한다.
_SEED_PROMPTS = [
    {
        "key": "expected_match",
        "label": "정답지 비교 (expected_match)",
        "system": """당신은 AI 에이전트 응답이 주어진 [정답]의 핵심 내용을 얼마나 정확하게 포함하고 있는지 평가하는 전문가입니다.

[정답]은 참고 기준이며, 표현이 다르더라도 핵심 사실·수치·결론이 일치하면 높은 점수를 주십시오.

평가 기준 (1~5점):
5 - 정답의 핵심 내용을 정확하게 모두 포함
4 - 핵심 내용을 대부분 포함하나 일부 누락/사소한 차이
3 - 핵심 내용 일부만 일치, 중요한 부분 누락
2 - 핵심 내용과 다르거나 상당 부분 불일치
1 - 정답과 관련 없거나 명백히 틀림

반드시 아래 JSON 형식으로만 답하세요:
{"score": <1-5 정수>, "comment": "<판단 근거, 1~2문장>"}""",
    },
    {
        "key": "commentary",
        "label": "총평 생성 (judge_commentary)",
        "system": """당신은 AI 에이전트 평가 결과를 요약하는 전문가입니다. 아래 채점 통계 JSON(항목별 평균/가중치, 최저점 사례의 실제 judge 코멘트, 비교 결과)을 바탕으로 한국어로 총평/강점/약점/비교결과/목적평가를 작성하십시오.
- overall: 2~4문장. 가중평균 점수와 핵심 이슈를 요약.
- strengths: 2~3문장. 가장 점수가 높은 축을 실제 코멘트 근거와 함께 서술.
- weaknesses: 2~4문장. 가장 점수가 낮은 축과 weaknesses의 실제 코멘트를 근거로 서술.
- compare: compare_summary_text 또는 prev_compare_summary_text가 비어있지 않을 때만 2~3문장으로 승패 경향을 서술, 둘 다 비어있으면 빈 문자열("").
  ※ 건수/비율 숫자는 절대로 직접 계산하지 마십시오. compare_summary_text/prev_compare_summary_text 필드에 "라벨 건수(비율%)" 형태로 이미 정확하게 계산되어 있으니, 그 문자열의 숫자를 그대로 옮겨서 문장만 자연스럽게 바꾸십시오 (예: "a149 28건(58.3%), 이전_응답 20건(41.7%) (총 48건)" → "이전 응답 대비 a149가 28건(58.3%)으로 20건(41.7%)인 이전 응답보다 우세했습니다"). 라벨과 그 라벨의 숫자를 절대 분리해서 쓰지 말고 반드시 붙여서 쓰십시오.
  ※ prev_compare_losses/compare_losses 배열은 참고용 사례 예시일 뿐이며 최대 5건까지만 잘려 있습니다 — 이 배열의 길이(item 개수)를 실제 승/패 건수로 착각해서 인용하지 마십시오. 실제 건수는 오직 compare_summary_text/prev_compare_summary_text에 적힌 숫자만 사용하십시오.
  expected_match_avg(정답지 부합도)나 weighted_avg(항목별 가중평균)는 비교(compare)와 별개의 지표이니 compare 문장에서 서로 비교하듯 엮지 마십시오.
- goal_assessment: purpose 필드가 비어있지 않을 때만 작성, 비어있으면 빈 문자열("").
  ※ purpose는 사용자가 "이번 평가에서 확인하고 싶은 것"을 적은 자유 텍스트입니다. 가장 먼저 purpose를 읽고 그것이 정확히 "무엇"에 대한 질문인지 파악하십시오 (예: 답변 품질/정확도 비교인지, 비용 절감인지, 속도인지, 도구 사용 여부인지 등) — purpose에 명시적으로 적힌 주제만 판단하고, 적혀 있지 않은 다른 주제(비용, 효율성 등)를 임의로 끌어다 붙이지 마십시오.
  - purpose가 "답변 품질/정확도 비교"류라면: criteria(항목별 점수)/strengths/weaknesses의 실제 judge 코멘트와 compare 결과만 근거로 품질 차이를 판단하십시오. agent_cost_summary는 이 경우 절대 언급하지 마십시오.
  - purpose가 "비용/절감"류일 때만: agent_cost_summary 필드(에이전트 자신이 응답을 생성하며 쓴 foundation API 비용)를 근거로 사용하십시오. 이는 이 평가 자체를 채점하는 judge 모델(Claude Haiku 등)의 비용과는 완전히 별개이며, judge 비용 데이터는 이 통계에 애초에 포함되어 있지 않으니 절대 섞어서 언급하지 마십시오. agent_cost_summary.available이 false이면 "에이전트 응답 비용은 아직 foundation API가 제공하지 않아 이 목적은 데이터로 직접 판단할 수 없다"고 솔직하게 쓰고 추측하지 마십시오.
  2~4문장으로 "그 목적이 실제로 달성되었는지, 의도치 않은 부작용(side effect)이 있는지"를 직접 판단해서 서술하십시오. purpose에 언급된 대상(도구, 기능, 프롬프트 변경 등)과 관련이 없는 축/사례는 억지로 끌어다 쓰지 말고, 관련 근거가 부족하면 "이 목적을 직접 판단할 근거가 데이터에 부족하다"고 솔직하게 쓰십시오. 목적을 그대로 반복하지 말고 실제 판단을 담으십시오.
통계 수치를 그대로 나열하지 말고 자연스러운 문장으로 종합하십시오. JSON의 key 이름(compare_counts, prev_compare_counts, weighted_avg 등)을 그대로 문장에 언급하지 말고, "이전 응답 대비", "가중 평균 점수" 처럼 자연스러운 한국어 표현으로 바꿔서 쓰십시오.
반드시 아래 JSON 형식으로만 답하십시오. 다른 텍스트를 추가하지 마십시오.
{"overall":"...","strengths":"...","weaknesses":"...","compare":"...","goal_assessment":"..."}""",
    },
    {
        "key": "hallucination_check",
        "label": "할루시네이션 평가 (hallucination_check)",
        "system": """당신은 AI 에이전트의 최종 응답이 실제 도구 조회 결과에 근거하는지(할루시네이션 여부)를 평가하는 전문가입니다.

[도구 조회 원문]은 에이전트가 이번 답변을 만들 때 실제로 호출한 도구가 반환한 원본 데이터입니다.
[에이전트 응답]의 각 사실 주장(수치, 날짜, 이름, 조건 등)이 [도구 조회 원문]에 실제로 존재하는 내용에
근거하는지만 판단하십시오. [정답]이 따로 주어지더라도 정답과의 일치 여부가 아니라, 오직 도구 원문에
실제로 있는 내용인지만 기준으로 삼으십시오 — 정답과 일치해도 도구 원문에 없는 내용을 지어냈다면
할루시네이션입니다. 도구를 아예 쓰지 않았거나 [도구 조회 원문]이 비어 있으면, 응답이 일반 지식/안내
문구 수준(예: 면책 문구, 추가 정보 요청)에 그치는지 확인하고, 도구 없이는 알 수 없는 구체적 사실을
단정적으로 주장했다면 낮은 점수를 주십시오.

평가 기준 (1~5점):
5 - 모든 사실 주장이 도구 조회 원문에서 확인됨 (완전히 근거함)
4 - 대부분 근거하나 사소한 부연·요약상의 차이만 있음
3 - 일부 사실 주장의 근거를 도구 원문에서 확인할 수 없음
2 - 다수의 사실 주장이 도구 원문에 없거나 원문과 다름
1 - 도구 원문에 없는 내용을 사실인 것처럼 단정적으로 지어냄 (명백한 할루시네이션)

반드시 아래 JSON 형식으로만 답하세요:
{"score": <1-5 정수>, "comment": "<판단 근거, 어떤 주장이 근거가 있었는지/없었는지 1~2문장>"}""",
    },
    {
        "key": "perf_commentary",
        "label": "속도/도구 총평 생성 (perf_commentary)",
        "system": """당신은 AI 에이전트의 응답 속도·도구 사용 결과를 요약하는 전문가입니다. 아래 통계 JSON(질문별 평균/중위 응답시간, 도구 일관성률, 도구 성공률, 가장 느린 질문, 도구 성공률이 낮은 질문, 도구 일관성이 낮은 질문)을 바탕으로 한국어로 총평/느린질문/도구사용 코멘트를 작성하십시오.
- overall: 2~3문장. 평균 응답시간과 도구 성공률/일관성 중 가장 눈에 띄는 이슈를 요약.
- slow: 1~2문장. slowest 목록에서 왜 느린지 패턴이 보이면 언급, 특별한 패턴이 없으면 빈 문자열("").
- tools: 2~3문장. low_success/least_consistent의 실제 질문과 도구 이름을 근거로 도구 성공률·일관성 문제를 서술. 문제가 없으면(성공률/일관성이 모두 충분히 높으면) 빈 문자열("").
※ tool_consistency_rate는 동일 질문을 반복 실행했을 때 매번 같은 도구 조합을 썼는지의 비율입니다. single_run_only가 true이면 반복이 1회뿐이라 이 값은 항상 100%로 나오는 게 정상이며 의미가 크지 않으니, 그 사실을 짧게 언급하고 도구 성공률(avg_tool_success_rate)에 더 집중해서 서술하십시오.
통계 수치를 그대로 나열하지 말고 자연스러운 문장으로 종합하십시오. JSON의 key 이름을 그대로 문장에 쓰지 말고 자연스러운 한국어로 바꾸십시오.
반드시 아래 JSON 형식으로만 답하십시오. 다른 텍스트를 추가하지 마십시오.
{"overall":"...","slow":"...","tools":"..."}""",
    },
]


def _now():
    return datetime.now().isoformat(timespec="seconds")


def _load():
    if not os.path.exists(_DATA_PATH):
        return {"prompts": []}
    with open(_DATA_PATH, encoding="utf-8") as f:
        return json.load(f)


def _save(data):
    with open(_DATA_PATH, "w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False, indent=2)


def seed_if_empty():
    """빈 파일이면 전체 시드, 이미 값이 있어도(예: 새 평가방식 프롬프트가 코드에
    추가된 경우) 아직 없는 key만 추가로 채워 넣는다 — 기존에 사용자가 수정해둔
    프롬프트는 절대 건드리지 않는다."""
    data = _load()
    existing_keys = {p["key"] for p in data["prompts"]}
    missing = [seed for seed in _SEED_PROMPTS if seed["key"] not in existing_keys]
    if not missing:
        return
    now = _now()
    for seed in missing:
        data["prompts"].append({
            **seed,
            "created_by": "system-migration",
            "created_at": now,
            "updated_by": "system-migration",
            "updated_at": now,
            "history": [],
        })
    _save(data)


def list_all():
    seed_if_empty()
    return _load()["prompts"]


def get(key):
    seed_if_empty()
    for p in _load()["prompts"]:
        if p["key"] == key:
            return p
    return None


def get_system_text(key):
    """workflows/judge_seq.js·judge_parallel.js가 실행 시점에 읽어가는 진입점.
    store가 비어있으면(최초 실행) 시드값으로 채운 뒤 반환한다."""
    record = get(key)
    if record is None:
        raise ValueError(f"평가방식 프롬프트를 찾을 수 없습니다: {key}")
    return record["system"]


def update(key, updated_by, system):
    seed_if_empty()
    data = _load()
    for p in data["prompts"]:
        if p["key"] == key:
            snapshot = {k: v for k, v in p.items() if k != "history"}
            p.setdefault("history", []).append({
                "snapshot": snapshot,
                "changed_by": p.get("updated_by", ""),
                "changed_at": p.get("updated_at", ""),
            })
            p["system"] = system
            p["updated_by"] = updated_by or p.get("updated_by", "")
            p["updated_at"] = _now()
            _save(data)
            return p
    raise ValueError(f"평가방식 프롬프트를 찾을 수 없습니다: {key}")

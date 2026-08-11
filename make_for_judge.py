"""
for_judge.json 생성기
=====================
사용법:
    python3 make_for_judge.py                                   # combined.csv → for_judge.json (같은 폴더)
    python3 make_for_judge.py --input outputs/세션/combined.csv  # 경로 직접 지정
    python3 make_for_judge.py --input combined.csv --output result.json

입력 (combined.csv) 필수 컬럼:
    query                     - 질문
선택 컬럼:
    sort                      - 정렬 번호 (없으면 행 번호 1-based로 자동 생성)
    expected_answer           - 기대 정답
    {label}_response          - 에이전트 응답 (예: a146_response, a9_response)
    {label}_tools             - 에이전트 사용 도구 (예: a146_tools, a9_tools)
    그 외 컬럼               - 모두 보존 (run_judge_only.py 출력까지 유지됨)

출력 (for_judge.json):
    {
        "agents": ["a146", "a9"],          ← 감지된 에이전트 라벨
        "extra_cols": ["industry", ...],   ← 보존된 추가 컬럼 목록
        "items": [
            {
                "sort": 1,
                "query": "...",
                "expected": "...",
                "a146": "...",
                "a146_tools": "...",
                "a9": "...",
                "a9_tools": "...",
                "industry": "..."          ← 추가 컬럼 보존
            },
            ...
        ]
    }
"""

import argparse
import csv
import json
import os
import sys
from datetime import date

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from judge_prompts import get_individual_judges, get_compare_judges, list_sets

# CSV 필드 하나가 매우 클 수 있다(예: 도구 조회 원문 tool_results — 도구 호출이 많으면
# 수십KB에 달함). Python csv 모듈의 기본 필드 크기 제한(약 128KB)에 걸리면
# "_csv.Error: field larger than field limit"로 읽기 자체가 실패하므로 최대한 늘려둔다.
_CSV_MAX_INT = sys.maxsize
while True:
    try:
        csv.field_size_limit(_CSV_MAX_INT)
        break
    except OverflowError:
        _CSV_MAX_INT = int(_CSV_MAX_INT / 10)


def save_judge_prompts_snapshot(session_dir: str, judge_set: str = "종소세_v2", expected_match: bool = False,
                                 regression_compare: bool = False, hallucination_check: bool = False,
                                 judge_model: str = "haiku", individual_enabled: bool = False):
    # judge_set은 individual/compare/regression_compare 중 하나라도 선택했을 때만 요구된다
    # (webapp/runner.py의 create_run에서 검증) — 그 외(정답지 비교/할루시네이션/속도 등만
    # 선택한 실행)는 judge_set이 비어 있을 수 있으므로, 그런 경우 individual/compare
    # 기준을 불러오려 하지 않고 빈 값으로 둔다(get_individual_judges는 존재하지 않는
    # judge-set에 대해 예외를 던지므로, 빈 judge_set으로 호출하면 안 된다).
    judges = get_individual_judges(judge_set) if judge_set else []
    cmp    = get_compare_judges(judge_set) if judge_set else []
    today  = date.today().strftime("%Y-%m-%d")

    def _ind_entry(j):
        entry = {"key": j["key"]}
        if "weight" in j:    # v1: 단일 숫자
            entry["weight"] = j["weight"]
        if "weights" in j:   # v2+: 기준별 가중치 딕셔너리
            entry["weights"] = j["weights"]
        entry["system"] = j["system"].replace("{평가일자}", today)
        return entry

    snapshot = {
        "set": judge_set,
        "individual": [_ind_entry(j) for j in judges],
        "compare":    [{"key": j["key"], "system": j["system"]} for j in cmp],
        # 업로드한 데이터셋의 expected_answer와 응답 부합도를 별도로 채점할지 여부
        # (workflows/judge_seq.js, judge_parallel.js가 이 플래그를 읽어서 동작)
        "expected_match": expected_match,
        # 업로드한 데이터셋의 previous_response(이전 응답)와 새 응답 중 승자를 판정할지 여부
        "regression_compare": regression_compare,
        # 최종 응답이 실제 도구 조회 원문({label}_tool_results)에 근거하는지(할루시네이션
        # 여부)를 채점할지 — expected_match(데이터셋 정답과 비교)와 달리 이번 실행에서
        # 에이전트가 실제로 받은 도구 결과와 비교한다.
        "hallucination_check": hallucination_check,
        # "답변 품질 평가(individual)"를 실제로 선택했는지 — 이 값이 False면 judge_set이
        # 있어도(예: compare/regression_compare 때문에 선택된 경우) judge_seq.js/
        # judge_parallel.js가 JUDGES 기준의 통합/개별 채점(weighted_total 등)을 건너뛴다.
        "individual_enabled": individual_enabled,
        # 실제 채점에 쓸 Claude Code 모델 별칭 ("haiku"|"sonnet"|"opus"|"fable")
        # — workflows/judge_seq.js, judge_parallel.js가 agent() 호출 시 이 값을 사용한다.
        "judge_model": judge_model,
    }
    path = os.path.join(session_dir, "judge_prompts.json")
    with open(path, "w", encoding="utf-8") as f:
        json.dump(snapshot, f, ensure_ascii=False, indent=2)
    print(f"✅ judge_prompts.json 저장: {path}")


def make_for_judge(input_path: str, output_path: str, judge_set: str = "v1", expected_match: bool = False,
                    regression_compare: bool = False, hallucination_check: bool = False,
                    judge_model: str = "haiku", individual_enabled: bool = False):
    try:
        with open(input_path, newline="", encoding="utf-8-sig") as f:
            rows = list(csv.DictReader(f))
    except FileNotFoundError:
        print(f"❌ 파일 없음: {input_path}")
        sys.exit(1)

    if not rows:
        print("⚠️  입력 파일이 비어 있습니다.")
        return

    headers = list(rows[0].keys())

    # 에이전트 라벨 자동 감지: {label}_response 컬럼에서 추출
    agent_labels = [
        col[: -len("_response")]
        for col in headers
        if col.endswith("_response")
    ]

    # 표준 컬럼 (에이전트/질문/정답 관련)
    standard_cols = {"sort", "query", "expected_answer"}
    for label in agent_labels:
        standard_cols.add(f"{label}_response")
        standard_cols.add(f"{label}_tools")
        standard_cols.add(f"{label}_tool_results")
        standard_cols.add(f"{label}_subagent_responses")

    # judge 출력 컬럼 제외 (combined.csv에 이미 judge 결과가 포함된 경우 재포함 방지)
    judge_output_cols = {"compare_winner", "compare_analysis", "weighted_total"}
    for col in headers:
        if col.endswith("_score") or col.endswith("_comment"):
            judge_output_cols.add(col)

    # 보존할 추가 컬럼
    extra_cols = [col for col in headers if col not in standard_cols and col not in judge_output_cols]

    items = []
    for i, row in enumerate(rows, start=1):
        raw_sort = row.get("sort", "").strip()
        if raw_sort:
            try:
                sort_val = int(raw_sort)
            except ValueError:
                sort_val = raw_sort  # 문자열 그대로 유지 (예: "종합소득세")
        else:
            sort_val = i

        item = {
            "idx": i,
            "sort": sort_val,
            "query": row.get("query", "").strip(),
            "expected": row.get("expected_answer", "").strip(),
        }

        for label in agent_labels:
            item[label] = row.get(f"{label}_response", "").strip()
            item[f"{label}_tools"] = row.get(f"{label}_tools", "").strip()
            item[f"{label}_tool_results"] = row.get(f"{label}_tool_results", "").strip()
            item[f"{label}_subagent_responses"] = row.get(f"{label}_subagent_responses", "").strip()

        # 나머지 컬럼 그대로 보존
        for col in extra_cols:
            item[col] = row.get(col, "").strip()

        items.append(item)

    output = {
        "agents": agent_labels,
        "extra_cols": extra_cols,
        "items": items,
    }

    with open(output_path, "w", encoding="utf-8") as f:
        json.dump(output, f, ensure_ascii=False, indent=2)

    print(f"✅ {len(items)}건 → {output_path}")
    print(f"   에이전트: {', '.join(agent_labels)}")
    print(f"   sort 출처: {'CSV sort 컬럼' if 'sort' in headers else '행 번호(자동)'}")
    if extra_cols:
        print(f"   보존된 추가 컬럼: {', '.join(extra_cols)}")

    # judge_prompts.json 스냅샷 저장 (workflow 자동 로드용)
    session_dir = os.path.dirname(output_path)
    save_judge_prompts_snapshot(session_dir, judge_set, expected_match, regression_compare,
                                 hallucination_check, judge_model, individual_enabled)

    # 최신 세션 포인터 업데이트 (workflow 자동 감지용)
    outputs_dir = os.path.dirname(session_dir)
    with open(os.path.join(outputs_dir, "latest_session.txt"), "w", encoding="utf-8") as f:
        f.write(session_dir)
    print(f"   📌 latest_session.txt → {session_dir}")


def main():
    parser = argparse.ArgumentParser(description="combined.csv → for_judge.json 변환")
    parser.add_argument("--input", default=None, help="입력 combined.csv (또는 responses.csv) 경로")
    parser.add_argument("--output", default=None, help="출력 for_judge.json 경로")
    parser.add_argument("--judge-set", default="종소세_v2",
                        help=f"judge 프롬프트 버전 (스냅샷용). 사용 가능: {', '.join(list_sets())}")
    parser.add_argument("--expected-match", action="store_true",
                        help="expected_answer(정답)와 응답 부합도를 별도 채점 (질문 CSV에 expected_answer 컬럼 필요)")
    parser.add_argument("--regression-compare", action="store_true",
                        help="previous_response(이전 응답)와 새 응답 중 승자를 판정 (질문 CSV에 previous_response 컬럼 필요)")
    parser.add_argument("--hallucination-check", action="store_true",
                        help="최종 응답이 실제 도구 조회 원문({label}_tool_results)에 근거하는지 채점")
    args = parser.parse_args()

    if args.input is None:
        output_dir = "outputs"
        sessions = (
            sorted(
                [d for d in os.listdir(output_dir) if os.path.isdir(os.path.join(output_dir, d))],
                reverse=True,
            )
            if os.path.isdir(output_dir)
            else []
        )
        for session in sessions:
            for fname in ("responses.csv", "combined.csv"):
                candidate = os.path.join(output_dir, session, fname)
                if os.path.exists(candidate):
                    args.input = candidate
                    print(f"📂 입력 자동 선택: {args.input}")
                    break
            if args.input:
                break

        if args.input is None:
            print("❌ responses.csv / combined.csv를 찾을 수 없습니다. --input 옵션으로 경로를 지정해주세요.")
            sys.exit(1)

    if args.output is None:
        args.output = os.path.join(os.path.dirname(args.input), "for_judge.json")

    make_for_judge(args.input, args.output, args.judge_set, args.expected_match, args.regression_compare,
                   args.hallucination_check)


if __name__ == "__main__":
    main()

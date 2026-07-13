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


def save_judge_prompts_snapshot(session_dir: str, judge_set: str = "종소세_v2"):
    judges = get_individual_judges(judge_set)
    cmp    = get_compare_judges(judge_set)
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
    }
    path = os.path.join(session_dir, "judge_prompts.json")
    with open(path, "w", encoding="utf-8") as f:
        json.dump(snapshot, f, ensure_ascii=False, indent=2)
    print(f"✅ judge_prompts.json 저장: {path}")


def make_for_judge(input_path: str, output_path: str, judge_set: str = "v1"):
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
    save_judge_prompts_snapshot(session_dir, judge_set)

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

    make_for_judge(args.input, args.output, args.judge_set)


if __name__ == "__main__":
    main()

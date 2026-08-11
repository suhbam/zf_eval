"""
judge 채점 1건을 combined_judged.csv에 즉시 이어붙이는 헬퍼.
====================================================================
judge_seq.js/judge_parallel.js가 매 항목(또는 매 N항목)마다 호출한다.

기존 방식(각 행을 rows/row_NNN.json에 JSON으로 통째로 Write한 뒤, 전체 완료 후
save_batch.py로 한 번에 병합)은 두 가지 문제가 있었다:
  1. 응답 원문까지 포함한 큰 JSON을 에이전트가 매번 다시 타이핑해서 저장하다보니
     내용이 간혹 손상/유실됨 (긴 텍스트를 그대로 옮기는 과정에서 발생하는 문제).
  2. 세션 사용량 한도 등으로 중간에 끊기면, 이미 끝난 항목까지 전부 다시 처리해야 함
     (마지막에 한 번에만 합쳐지는 구조라 중간 결과가 파일로 남지 않았음).

이 스크립트는 그 두 문제를 함께 해결한다:
  - 에이전트가 "다시 타이핑"해야 하는 내용은 judge가 새로 만들어낸 값(점수/코멘트 등,
    --judge-json-file)뿐이다. query/응답 원문/이전 응답 등은 모두 for_judge.json에서
    직접 읽어오므로 에이전트가 손댈 필요가 없다 — 손상 위험이 있는 대상 자체가 작아진다.
  - 매 항목 처리 직후 combined_judged.csv에 바로 append하므로, 중간에 끊겨도
    이미 처리된 행은 파일에 그대로 남아있고, 재실행 시 그 항목들을 건너뛴다
    (judge_seq.js/judge_parallel.js의 재개(resume) 로직이 이 파일의 sort 값을 읽어 판단).

judge_parallel.js는 여러 항목을 동시에 처리하므로 이 스크립트도 동시에 여러 번
실행될 수 있다 — combined_judged.csv에 대한 파일 잠금(flock)으로 헤더 중복 작성이나
행 뒤섞임을 방지한다 (judge_seq.js는 순차 처리라 잠금이 실질적으로 항상 즉시 풀리므로
안전하게 공유해서 쓴다).

사용법:
    python3 append_judge_row.py \
        --session-dir SESSION_DIR \
        --idx 0 \
        --agent-label a149 \
        --fieldnames sort,query,expected,...  \
        --judge-json-file /tmp/judge_fields.json
"""
import argparse
import csv
import fcntl
import json
import os
import sys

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


def main():
    parser = argparse.ArgumentParser(description="judge 채점 1건을 combined_judged.csv에 append")
    parser.add_argument("--session-dir", required=True)
    parser.add_argument("--idx", type=int, required=True, help="for_judge.json items의 0-based 인덱스")
    parser.add_argument("--agent-label", required=True)
    parser.add_argument("--fieldnames", required=True, help="CSV 컬럼 순서 (쉼표 구분)")
    parser.add_argument("--judge-json-file", required=True, help="judge가 새로 계산한 필드만 담은 JSON 파일 경로")
    parser.add_argument("--keep-judge-json", action="store_true", help="처리 후 judge-json-file을 삭제하지 않음(디버그용)")
    args = parser.parse_args()

    fieldnames = [f.strip() for f in args.fieldnames.split(",") if f.strip()]

    with open(os.path.join(args.session_dir, "for_judge.json"), encoding="utf-8") as f:
        data = json.load(f)
    item = data["items"][args.idx]
    extra_cols = data.get("extra_cols", [])
    label = args.agent_label

    with open(args.judge_json_file, encoding="utf-8") as f:
        judge_fields = json.load(f)

    row = {
        "sort": item.get("sort", ""),
        "query": item.get("query", ""),
        "expected": item.get("expected", ""),
        label: item.get(label, ""),
        f"{label}_tools": item.get(f"{label}_tools", ""),
    }
    if "previous_answer" in item:
        row["previous_answer"] = item.get("previous_answer", "")
    for col in extra_cols:
        row[col] = item.get(col, "")
    # 할루시네이션 평가(hallucination_check) 선택 시, 채점 근거가 된 도구 조회 원문과
    # 각 서브에이전트의 요약을 최종 결과 파일에도 남긴다 — for_judge.json에서 직접
    # 읽으므로(에이전트를 거치지 않음) 손상 위험 없이 그대로 적재된다. fieldnames에
    # 없으면 CSV writer가 extrasaction="ignore"로 알아서 무시하므로, 여기서는 조건
    # 없이 있으면 채운다.
    for agent_label in data.get("agents", []):
        for suffix in ("_tool_results", "_subagent_responses"):
            key = f"{agent_label}{suffix}"
            if key in item:
                row[key] = item.get(key, "")
    row.update(judge_fields)

    csv_path = os.path.join(args.session_dir, "combined_judged.csv")
    lock_path = csv_path + ".lock"
    # judge_parallel.js에서는 여러 항목이 동시에 이 스크립트를 실행할 수 있어
    # flock으로 "헤더 존재 확인 + append"를 하나의 임계구역으로 묶는다. 그 안에서
    # sort 중복 여부도 함께 확인한다 — judge_seq.js/judge_parallel.js의 재개 로직은
    # 실행 "시작 시점"에 한 번만 combined_judged.csv를 읽어 완료된 sort를 스냅샷으로
    # 기억하므로, 같은 세션에 대해 워크플로우가 실수로 두 번 동시에 시작되면 둘 다
    # 같은 스냅샷을 보고 같은 항목을 채점해 같은 sort가 두 번 append될 수 있다.
    # 이 잠금 안에서 최신 상태를 다시 확인해 그 경우를 막는 게 진짜 안전장치다.
    skipped = False
    with open(lock_path, "w") as lockf:
        fcntl.flock(lockf, fcntl.LOCK_EX)
        try:
            write_header = not os.path.exists(csv_path)
            if not write_header:
                with open(csv_path, encoding="utf-8-sig") as f:
                    existing_sorts = {r.get("sort", "") for r in csv.DictReader(f)}
                skipped = str(row.get("sort", "")) in existing_sorts
            if not skipped:
                with open(csv_path, "a", newline="", encoding="utf-8-sig") as f:
                    writer = csv.DictWriter(f, fieldnames=fieldnames, quoting=csv.QUOTE_ALL, extrasaction="ignore", restval="")
                    if write_header:
                        writer.writeheader()
                    writer.writerow(row)
        finally:
            fcntl.flock(lockf, fcntl.LOCK_UN)

    if not args.keep_judge_json:
        try:
            os.remove(args.judge_json_file)
        except OSError:
            pass

    print(f"SKIP sort={row.get('sort')} (이미 기록됨 — 중복 채점 방지)" if skipped else f"OK sort={row.get('sort')}")


if __name__ == "__main__":
    main()

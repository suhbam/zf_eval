"""
에이전트 성능 반복 체크 스크립트
- perf_cases.txt 의 각 (agent_id, question)을 REPEAT회 반복 실행
- 응답시간 평균/중위값, 툴 일관성 등을 측정
- 에이전트 정보(URL/토큰)는 ../config.py의 AGENTS를 공용으로 사용
  (라벨: "a151" 또는 등록되지 않은 숫자 agent_id 모두 가능 — 숫자는 BASE_URL로 자동 구성)

사용법:
    python3 perf/perf_check.py                       # config.PERF_CASES_FILE 사용
    python3 perf/perf_check.py --cases other.txt
    python3 perf/perf_check.py --repeat 5

결과: {PERF_RESULTS_DIR}/perf_{YYYYMMDD_HHMMSS}/
    runs.csv    : 전체 개별 실행 기록
    summary.csv : agent_id:question별 통계 + 대시보드
"""

import argparse
import csv
import json
import os
import statistics
import sys
import time
from collections import Counter
from datetime import datetime
from pathlib import Path

import requests

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from config import AGENTS, BASE_URL, _TOKEN, PERF_CASES_FILE, PERF_RESULTS_DIR, PERF_REPEAT, \
    PERF_FAST_THRESHOLD, PERF_SLOW_THRESHOLD


# ─────────────────────────────────────────────────────────────
# 에이전트 해석: config.AGENTS 라벨 우선, 없으면 숫자 agent_id로 폴백
# ─────────────────────────────────────────────────────────────
def resolve_agent(agent_ref: str) -> dict:
    if agent_ref in AGENTS:
        cfg = AGENTS[agent_ref]
        return {"label": agent_ref, "url": cfg["url"], "token": cfg["token"]}
    if agent_ref.isdigit():
        return {
            "label": agent_ref,
            "url": f"{BASE_URL}/api/agents/{agent_ref}/chat",
            "token": _TOKEN,
        }
    raise ValueError(
        f"등록되지 않은 에이전트 참조: {agent_ref!r} "
        f"(config.py AGENTS 라벨이거나 숫자 agent_id여야 함)"
    )


def load_cases(filepath: str) -> list:
    cases = []
    with open(filepath, encoding="utf-8") as f:
        reader = csv.DictReader(f, delimiter="\t")
        for row in reader:
            aid = row["agent_id"].strip()
            inp = row["input"].strip()
            if aid and inp:
                cases.append((aid, inp))
    return cases


# ─────────────────────────────────────────────────────────────
# SSE 요청
# ─────────────────────────────────────────────────────────────
def parse_sse(line: str):
    if line.startswith("data: "):
        try:
            return json.loads(line[6:])
        except Exception:
            return None
    return None


def send_question(agent_ref: str, question: str) -> dict:
    agent = resolve_agent(agent_ref)
    headers = {"Content-Type": "application/json", "Accept": "text/event-stream"}
    if agent["token"]:
        headers["Authorization"] = f"Bearer {agent['token']}"

    payload = {"messages": [{"role": "user", "content": question}]}

    subagent_runs, tool_calls, response_chunks = {}, [], []
    wall_start = time.perf_counter()
    first_token_at = complete_at = None

    with requests.post(agent["url"], json=payload, headers=headers,
                       stream=True, timeout=180) as resp:
        resp.raise_for_status()
        for raw in resp.iter_lines(decode_unicode=True):
            if not raw:
                continue
            evt = parse_sse(raw)
            if not evt:
                continue
            now = round(time.perf_counter() - wall_start, 3)
            t = evt.get("type")

            if t == "subagent_start":
                for task in evt.get("tasks", []):
                    tid = task.get("task_id")
                    subagent_runs[tid] = {
                        "task_id": tid,
                        "agent": task.get("agent"),
                        "display_name": task.get("display_name"),
                        "duration_ms": None,
                        "tool_calls": [],
                    }

            elif t == "subagent_tool_call":
                tid = evt.get("task_id")
                call = {
                    "elapsed": now,
                    "task_id": tid,
                    "tool_name": evt.get("tool_name"),
                    "success": None,
                    "error": None,
                    "result_elapsed": None,
                }
                tool_calls.append(call)
                if tid in subagent_runs:
                    subagent_runs[tid]["tool_calls"].append(call)

            elif t == "subagent_tool_result":
                tid, tname = evt.get("task_id"), evt.get("tool_name")
                for call in reversed(tool_calls):
                    if call["task_id"] == tid and call["tool_name"] == tname and call["result_elapsed"] is None:
                        call["success"] = evt.get("success")
                        call["error"] = evt.get("error")
                        call["result_elapsed"] = now
                        break

            elif t == "subagent_complete":
                tid = evt.get("task_id")
                if tid in subagent_runs:
                    subagent_runs[tid]["duration_ms"] = evt.get("duration_ms")

            elif t == "response":
                chunk = evt.get("content", "")
                if chunk:
                    if first_token_at is None:
                        first_token_at = now
                    response_chunks.append(chunk)

            elif t == "complete":
                complete_at = now

    total = round(time.perf_counter() - wall_start, 3)
    subagents = list(subagent_runs.values())
    real_tools = [tc for tc in tool_calls if tc.get("tool_name") != "_complete"]

    return {
        "agent_id": agent_ref,
        "question": question,
        "status": "success",
        "total_elapsed_sec": total,
        "first_token_sec": first_token_at,
        "subagent_count": len(subagents),
        "subagents_used": " | ".join(dict.fromkeys(sa["agent"] for sa in subagents if sa["agent"])),
        "tool_call_count": len(real_tools),
        "tools_used": " | ".join(dict.fromkeys(
            tc["tool_name"] for tc in real_tools if tc["tool_name"]
        )),
        "tool_success_count": sum(1 for tc in real_tools if tc.get("success")),
        "tool_fail_count": sum(1 for tc in real_tools if tc.get("success") is False),
        "answer_preview": "".join(response_chunks)[:200].replace("\n", " "),
        "subagents": subagents,
        "tool_calls": real_tools,
    }


# ─────────────────────────────────────────────────────────────
# 일관성 분석
# ─────────────────────────────────────────────────────────────
def analyze_consistency(group_runs: list) -> dict:
    """동일 agent_id:question 의 반복 실행 결과 분석"""
    success = [r for r in group_runs if r["status"] == "success"]
    if not success:
        return {}

    elapsed = [r["total_elapsed_sec"] for r in success]
    sa_counts = [r["subagent_count"] for r in success]
    tool_counts = [r["tool_call_count"] for r in success]

    tool_sets = [frozenset(r["tools_used"].split(" | ")) if r["tools_used"] else frozenset()
                 for r in success]
    all_tools = frozenset().union(*tool_sets)
    always_tools = frozenset.intersection(*tool_sets) if tool_sets else frozenset()
    sometimes_tools = all_tools - always_tools

    tool_set_counter = Counter(tool_sets)
    most_common_set, most_common_cnt = tool_set_counter.most_common(1)[0]
    consistency_rate = round(most_common_cnt / len(success) * 100, 1)

    return {
        "run_count": len(group_runs),
        "success_count": len(success),
        "fail_count": len(group_runs) - len(success),
        "elapsed_avg": round(statistics.mean(elapsed), 2),
        "elapsed_median": round(statistics.median(elapsed), 2),
        "elapsed_min": round(min(elapsed), 2),
        "elapsed_max": round(max(elapsed), 2),
        "elapsed_stdev": round(statistics.stdev(elapsed), 2) if len(elapsed) > 1 else 0,
        "sa_avg": round(statistics.mean(sa_counts), 2),
        "sa_median": statistics.median(sa_counts),
        "tool_avg": round(statistics.mean(tool_counts), 2),
        "tool_median": statistics.median(tool_counts),
        "tool_consistency_rate": consistency_rate,
        "tools_always": " | ".join(sorted(always_tools)) if always_tools else "(없음)",
        "tools_sometimes": " | ".join(sorted(sometimes_tools)) if sometimes_tools else "(없음)",
    }


# ─────────────────────────────────────────────────────────────
# 저장
# ─────────────────────────────────────────────────────────────
def save_results(all_runs: list, out_dir: Path):
    out_dir.mkdir(parents=True, exist_ok=True)

    run_fields = [
        "agent_id", "question", "run_no", "status",
        "total_elapsed_sec", "first_token_sec",
        "subagent_count", "subagents_used",
        "tool_call_count", "tools_used",
        "tool_success_count", "tool_fail_count",
        "answer_preview",
    ]
    with open(out_dir / "runs.csv", "w", newline="", encoding="utf-8-sig") as f:
        w = csv.DictWriter(f, fieldnames=run_fields, extrasaction="ignore")
        w.writeheader()
        w.writerows(all_runs)

    groups = {}
    for r in all_runs:
        key = (r["agent_id"], r["question"])
        groups.setdefault(key, []).append(r)

    with open(out_dir / "summary.csv", "w", newline="", encoding="utf-8-sig") as f:
        w = csv.writer(f)

        total_runs = len(all_runs)
        total_success = sum(1 for r in all_runs if r["status"] == "success")
        all_elapsed = [r["total_elapsed_sec"] for r in all_runs if r["status"] == "success"]

        w.writerow(["[ 전체 통계 ]"])
        w.writerow(["항목", "값"])
        w.writerow(["테스트 케이스 수", len(groups)])
        w.writerow(["총 실행 횟수", total_runs])
        w.writerow(["성공", total_success])
        w.writerow(["실패", total_runs - total_success])
        if all_elapsed:
            w.writerow(["전체 평균 응답시간(초)", round(statistics.mean(all_elapsed), 2)])
            w.writerow(["전체 중위값 응답시간(초)", round(statistics.median(all_elapsed), 2)])
        w.writerow([])

        w.writerow(["[ agent_id : 질문별 성능 통계 ]"])
        w.writerow([
            "agent_id", "질문",
            "실행수", "성공", "실패",
            "평균(초)", "중위값(초)", "최소(초)", "최대(초)", "표준편차(초)",
            "SA 평균", "SA 중위값",
            "툴 평균", "툴 중위값",
            "툴 일관성(%)", "항상 사용 툴", "가끔 사용 툴",
        ])
        for (aid, question), runs in groups.items():
            c = analyze_consistency(runs)
            if not c:
                continue
            w.writerow([
                aid, question,
                c["run_count"], c["success_count"], c["fail_count"],
                c["elapsed_avg"], c["elapsed_median"], c["elapsed_min"], c["elapsed_max"], c["elapsed_stdev"],
                c["sa_avg"], c["sa_median"],
                c["tool_avg"], c["tool_median"],
                c["tool_consistency_rate"], c["tools_always"], c["tools_sometimes"],
            ])
        w.writerow([])

        w.writerow(["[ 속도 판정 (중위값 기준) ]"])
        w.writerow(["agent_id", "질문", "중위값(초)", "평균(초)", "최소(초)", "최대(초)", "판정", "비고"])
        for (aid, question), runs in groups.items():
            c = analyze_consistency(runs)
            if not c:
                continue
            med = c["elapsed_median"]
            if med <= PERF_FAST_THRESHOLD:
                verdict, note = "✓ 양호", ""
            elif med <= PERF_SLOW_THRESHOLD:
                verdict, note = "△ 보통", "캐시 검토 권고"
            else:
                verdict, note = "✗ 느림", "캐시/저장 응답 필요"
            w.writerow([aid, question, med, c["elapsed_avg"], c["elapsed_min"], c["elapsed_max"], verdict, note])
        w.writerow([])

        agent_tool_times = {}
        for r in all_runs:
            if r["status"] != "success":
                continue
            aid = r["agent_id"]
            for sa in r.get("subagents", []):
                for tc in sa.get("tool_calls", []):
                    tname = tc.get("tool_name", "")
                    if not tname or tname == "_complete":
                        continue
                    if tc.get("elapsed") is not None and tc.get("result_elapsed") is not None:
                        dur = round(tc["result_elapsed"] - tc["elapsed"], 3)
                        key = (aid, tname)
                        agent_tool_times.setdefault(key, []).append(dur)

        w.writerow(["[ 에이전트별 느린 툴 (평균 소요시간 기준) ]"])
        w.writerow(["agent_id", "tool_name", "호출수", "평균(초)", "중위값(초)", "최소(초)", "최대(초)"])
        tool_rows = []
        for (aid, tname), durations in agent_tool_times.items():
            tool_rows.append({
                "aid": aid, "tname": tname,
                "count": len(durations),
                "avg": round(statistics.mean(durations), 3),
                "median": round(statistics.median(durations), 3),
                "min": round(min(durations), 3),
                "max": round(max(durations), 3),
            })
        for row in sorted(tool_rows, key=lambda x: (x["aid"], -x["avg"])):
            w.writerow([row["aid"], row["tname"], row["count"],
                        row["avg"], row["median"], row["min"], row["max"]])
        w.writerow([])

        w.writerow(["[ 툴 일관성 낮은 케이스 (80% 미만) ]"])
        w.writerow(["agent_id", "질문", "일관성(%)", "항상 사용 툴", "가끔 사용 툴"])
        for (aid, question), runs in groups.items():
            c = analyze_consistency(runs)
            if not c:
                continue
            if c["tool_consistency_rate"] < 80:
                w.writerow([aid, question, c["tool_consistency_rate"],
                             c["tools_always"], c["tools_sometimes"]])


# ─────────────────────────────────────────────────────────────
# 메인
# ─────────────────────────────────────────────────────────────
def main():
    parser = argparse.ArgumentParser(description="에이전트 성능 반복 체크")
    parser.add_argument("--cases", default=PERF_CASES_FILE, help="테스트 케이스 파일 (tab-separated: agent_id, input)")
    parser.add_argument("--repeat", type=int, default=PERF_REPEAT, help="케이스당 반복 횟수")
    parser.add_argument("--results-dir", default=PERF_RESULTS_DIR, help="결과 저장 폴더")
    args = parser.parse_args()

    project_root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    cases_path = args.cases if os.path.isabs(args.cases) else os.path.join(project_root, args.cases)
    results_base = args.results_dir if os.path.isabs(args.results_dir) else os.path.join(project_root, args.results_dir)

    if not Path(cases_path).exists():
        print(f"[오류] {cases_path} 없음"); sys.exit(1)

    cases = load_cases(cases_path)
    total_runs = len(cases) * args.repeat

    ts = datetime.now().strftime("%Y%m%d_%H%M%S")
    out_dir = Path(results_base) / f"perf_{ts}"

    print(f"테스트 케이스 : {len(cases)}개 × {args.repeat}회 = 총 {total_runs}회 실행")
    print(f"출력 폴더     : {out_dir}")
    print("=" * 65)

    all_runs = []
    for aid, question in cases:
        group_key = f"[{aid}] {question[:45]}"
        print(f"\n{group_key}")
        run_no = 0
        for attempt in range(args.repeat):
            run_no += 1
            try:
                result = send_question(aid, question)
                result["run_no"] = run_no
                all_runs.append(result)
                print(f"  #{run_no:02d} ✓ {result['total_elapsed_sec']}초 | "
                      f"SA:{result['subagent_count']} | Tool:{result['tool_call_count']} | "
                      f"{result['tools_used'][:50]}")
            except Exception as e:
                print(f"  #{run_no:02d} ✗ {e}")
                all_runs.append({
                    "agent_id": aid, "question": question, "run_no": run_no,
                    "status": f"error: {e}",
                    "total_elapsed_sec": None, "first_token_sec": None,
                    "subagent_count": 0, "subagents_used": "",
                    "tool_call_count": 0, "tools_used": "",
                    "tool_success_count": 0, "tool_fail_count": 0,
                    "answer_preview": "",
                    "subagents": [], "tool_calls": [],
                })

    save_results(all_runs, out_dir)

    print(f"\n{'='*65}")
    print(f"완료! 저장: {out_dir}/")
    print(f"  runs.csv    : 개별 실행 {total_runs}건")
    print(f"  summary.csv : 케이스별 통계 + 속도 판정 + 일관성")
    print(f"{'='*65}\n")


if __name__ == "__main__":
    main()

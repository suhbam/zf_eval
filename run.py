"""
통합 Agent 실행기
=================
사용법:
    python3 run.py --agents a146 a9               # 에이전트 지정 (N개 동시 호출)
    python3 run.py --agents a146 a9 --limit 5     # 처리 건수 제한 (테스트용)
    python3 run.py --agents a146 a9 --resume       # 이전 세션 이어서 실행
    python3 run.py --agents a146_v1 a146_v2        # A/B 프롬프트 비교
    python3 run.py --questions myfile.csv --query-col input
    python3 run.py --list-agents                   # 등록된 에이전트 목록 확인

출력 (outputs/{session_id}/):
    responses.csv              - 에이전트 응답 (row별 즉시 저장)
"""

import argparse
import csv
import json
import os
import shutil
import sys
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime

import requests

from config import AGENTS, JUDGE_MODEL, INPUT_FILE, OUTPUT_DIR, QUERY_COLUMN
from judge_prompts import get_individual_judges, get_compare_judges, list_sets


# ── Agent 호출 ────────────────────────────────────────────────────────────────
def call_agent(label: str, query: str) -> dict:
    cfg = AGENTS[label]
    headers = {"Authorization": f"Bearer {cfg['token']}", "Content-Type": "application/json"}
    body = {"messages": [{"role": "user", "content": query}]}

    response_text = ""
    tools_detail = []
    pending = {}

    try:
        resp = requests.post(cfg["url"], headers=headers, json=body, stream=True, timeout=120)
        resp.raise_for_status()

        for raw_line in resp.iter_lines():
            if not raw_line:
                continue
            line = raw_line.decode("utf-8") if isinstance(raw_line, bytes) else raw_line
            if not line.startswith("data: "):
                continue
            try:
                d = json.loads(line[6:])
                t = d.get("type")
                if t == "response":
                    response_text += d.get("content", "")
                elif t == "subagent_tool_call":
                    k = d.get("task_id", "") + d.get("tool_name", "")
                    pending[k] = d.get("tool_name", "")
                elif t == "subagent_tool_result":
                    tid = d.get("task_id", "")
                    tname = d.get("tool_name", "")
                    success = d.get("success", False)
                    actual = tname
                    if not actual:
                        for k, v in list(pending.items()):
                            if k.startswith(tid):
                                actual = v
                                del pending[k]
                                break
                    if actual:
                        tools_detail.append({"name": actual, "success": success})
            except Exception:
                pass

    except Exception as e:
        return {"label": label, "response": f"[API 오류] {e}", "tools_detail": []}

    return {
        "label": label,
        "response": response_text.strip(),
        "tools_detail": tools_detail,
    }


def format_tools(tools_detail: list) -> str:
    if not tools_detail:
        return ""
    return ", ".join(f"{t['name']}({'성공' if t['success'] else '실패'})" for t in tools_detail)


def call_agents_parallel(labels: list, query: str) -> list:
    with ThreadPoolExecutor(max_workers=len(labels)) as executor:
        futures = {executor.submit(call_agent, label, query): label for label in labels}
        results = {}
        for f in futures:
            r = f.result()
            results[r["label"]] = r
    return [results[label] for label in labels]


# ── Judge 호출 ────────────────────────────────────────────────────────────────
def _call_judge_api(system_prompt: str, user_content: str) -> dict:
    try:
        import anthropic
        client = anthropic.Anthropic()
        msg = client.messages.create(
            model=JUDGE_MODEL,
            max_tokens=1024,
            system=system_prompt,
            messages=[{"role": "user", "content": user_content}],
        )
        raw = msg.content[0].text.strip()
        s = raw.find("{"); e = raw.rfind("}") + 1
        return json.loads(raw[s:e])
    except Exception as ex:
        return {"score": 0, "reasoning": f"[오류] {ex}"}


def run_individual_judge(judge_set: str, query: str, agent_response: str, row: dict) -> dict:
    judges = get_individual_judges(judge_set)
    total_weight = sum(j.get("weight", 0) for j in judges)

    user_parts = [f"[사용자 질의]\n{query}", f"[에이전트 응답]\n{agent_response}"]
    if row.get("expected_answer", "").strip():
        user_parts.append(f"[기대 정답 (참고용)]\n{row['expected_answer'].strip()}")
    user_content = "\n\n".join(user_parts)

    scores = {}
    ws = 0
    for judge in judges:
        result = _call_judge_api(judge["system"], user_content)
        score = int(result.get("score", 0))
        ws += score * judge.get("weight", 0)
        scores[judge["key"]] = {
            "score": score,
            "reasoning": result.get("reasoning", ""),
        }
        time.sleep(0.3)

    scores["weighted_total"] = round(ws / total_weight, 2) if total_weight else 0
    return scores


def run_compare_judge(judge_set: str, query: str, agent_results: list) -> dict:
    judges = get_compare_judges(judge_set)

    agent_blocks = "\n\n".join(
        f"[에이전트: {r['label']}]\n"
        f"응답:\n{r['response']}\n"
        f"사용 도구: {format_tools(r['tools_detail']) or '없음'}"
        for r in agent_results
    )
    user_content = f"[사용자 질의]\n{query}\n\n{agent_blocks}"

    results = {}
    for judge in judges:
        result = _call_judge_api(judge["system"], user_content)
        results[judge["key"]] = result
        time.sleep(0.3)
    return results


# ── CSV 유틸 ───────────────────────────────────────────────────────────────────
def append_csv(path: str, row: dict, fieldnames: list):
    if os.path.exists(path):
        with open(path, newline="", encoding="utf-8-sig") as f:
            existing = next(csv.reader(f), [])
        if existing and existing != fieldnames:
            raise ValueError(
                f"CSV 스키마 불일치 — 기존: {existing}\n신규: {fieldnames}\n"
                f"→ 기존 파일을 삭제하거나 --resume 없이 새 세션을 시작하세요."
            )
        write_header = False
    else:
        write_header = True
    with open(path, "a", newline="", encoding="utf-8-sig") as f:
        writer = csv.DictWriter(f, fieldnames=fieldnames, quoting=csv.QUOTE_ALL, extrasaction="ignore")
        if write_header:
            writer.writeheader()
        writer.writerow(row)


def load_done_queries(path: str, key_col: str = "query") -> set:
    if not os.path.exists(path):
        return set()
    try:
        with open(path, newline="", encoding="utf-8-sig") as f:
            return {r.get(key_col, "") for r in csv.DictReader(f)}
    except Exception:
        return set()


# ── 스냅샷 저장 ───────────────────────────────────────────────────────────────
def save_session_snapshot(session_dir: str, questions_path: str, judge_set: str):
    shutil.copy2(questions_path, os.path.join(session_dir, "questions.csv"))

    judges = get_individual_judges(judge_set)
    cmp    = get_compare_judges(judge_set)

    def _ind_entry(j):
        entry = {"key": j["key"]}
        if "weight" in j:
            entry["weight"] = j["weight"]
        if "weights" in j:
            entry["weights"] = j["weights"]
        entry["system"] = j["system"]
        return entry

    snapshot = {
        "set": judge_set,
        "individual": [_ind_entry(j) for j in judges],
        "compare":    [{"key": j["key"], "system": j["system"]} for j in cmp],
    }
    with open(os.path.join(session_dir, "judge_prompts.json"), "w", encoding="utf-8") as f:
        json.dump(snapshot, f, ensure_ascii=False, indent=2)

    with open(os.path.join(OUTPUT_DIR, "latest_session.txt"), "w", encoding="utf-8") as f:
        f.write(session_dir)


# ── 세션 관리 ──────────────────────────────────────────────────────────────────
def make_session_id(labels: list) -> str:
    ts = datetime.now().strftime("%Y%m%d_%H%M")
    return f"{ts}_{'_'.join(labels)}"


def find_latest_session(labels: list):
    if not os.path.exists(OUTPUT_DIR):
        return None
    suffix = "_".join(labels)
    sessions = sorted(
        [d for d in os.listdir(OUTPUT_DIR) if d.endswith(suffix)],
        reverse=True,
    )
    return sessions[0] if sessions else None


# ── 메인 ──────────────────────────────────────────────────────────────────────
def main():
    parser = argparse.ArgumentParser(description="통합 Agent 실행기")
    parser.add_argument("--agents", nargs="+", help="에이전트 레이블 (예: a146 a9  또는  a146_v1 a146_v2)")
    parser.add_argument("--questions", default=INPUT_FILE, help="입력 CSV 파일 경로")
    parser.add_argument("--query-col", default=QUERY_COLUMN, help="질문 컬럼명")
    parser.add_argument("--extra-cols", nargs="*", default=[], help="출력에 포함할 추가 입력 컬럼 (예: sort expected_answer)")
    parser.add_argument("--judge", choices=["individual", "compare", "both", "none"], default="none")
    parser.add_argument("--judge-agent", default=None, help="individual judge 대상 에이전트 레이블 (미지정 시 첫 번째)")
    parser.add_argument("--judge-set", default="종소세_v2",
                        help=f"judge 프롬프트 버전. 사용 가능: {', '.join(list_sets())}")
    parser.add_argument("--combined", action="store_true", help="모든 결과를 하나의 CSV로 출력")
    parser.add_argument("--limit", type=int, default=None, help="처리할 최대 질문 수")
    parser.add_argument("--resume", action="store_true", help="최근 세션 이어서 실행")
    parser.add_argument("--session", default=None, help="이어서 실행할 세션 ID 직접 지정")
    parser.add_argument("--list-agents", action="store_true", help="등록된 에이전트 목록 출력")
    args = parser.parse_args()

    if args.list_agents:
        print(f"{'레이블':<18} {'프롬프트':<16} {'버전':<6} {'judge-set':<16} URL")
        print("-" * 90)
        for label, cfg in AGENTS.items():
            prompt    = cfg.get("prompt", "") or "-"
            version   = cfg.get("version", "") or "-"
            judge_set = cfg.get("judge_set", "") or "-"
            print(f"  {label:<16} {prompt:<16} {version:<6} {judge_set:<16} {cfg['url']}")
        return

    if not args.agents:
        parser.error("--agents 옵션으로 에이전트 레이블을 지정해주세요. (--list-agents 로 목록 확인)")

    for label in args.agents:
        if label not in AGENTS:
            print(f"❌ 등록되지 않은 에이전트: {label}  (--list-agents 로 목록 확인)")
            sys.exit(1)

    judge_label = args.judge_agent if args.judge_agent else args.agents[0]
    if args.judge_agent and args.judge_agent not in AGENTS:
        print(f"❌ --judge-agent '{args.judge_agent}' 는 등록된 에이전트가 아닙니다.")
        sys.exit(1)

    # 세션 결정
    if args.session:
        session_id = args.session
    elif args.resume:
        session_id = find_latest_session(args.agents) or make_session_id(args.agents)
        print(f"⏩ 세션 이어서: {session_id}")
    else:
        session_id = make_session_id(args.agents)

    session_dir = os.path.join(OUTPUT_DIR, session_id)
    os.makedirs(session_dir, exist_ok=True)
    save_session_snapshot(session_dir, args.questions, args.judge_set)

    responses_path        = os.path.join(session_dir, "responses.csv")
    combined_path         = os.path.join(session_dir, "combined.csv")
    judge_individual_path = os.path.join(session_dir, "judge_individual.csv")
    judge_compare_path    = os.path.join(session_dir, "judge_compare.csv")

    try:
        with open(args.questions, newline="", encoding="utf-8-sig") as f:
            rows = list(csv.DictReader(f))
    except FileNotFoundError:
        print(f"❌ {args.questions} 파일을 찾을 수 없습니다.")
        sys.exit(1)

    if args.limit:
        rows = rows[:args.limit]
    total = len(rows)

    judges_list = get_individual_judges(args.judge_set)
    cmp_judges  = get_compare_judges(args.judge_set)

    # 에이전트 정보 출력
    agent_info = "  ".join(
        f"{l}({AGENTS[l].get('prompt','')} {AGENTS[l].get('version','')}".rstrip() + ")"
        for l in args.agents
    )
    print(f"📋 질문 {total}개 | {agent_info} | judge: {args.judge} (set: {args.judge_set})")
    if args.judge in ("individual", "both"):
        print(f"   individual judge 대상: {judge_label}")
    print(f"📁 출력: {session_dir}\n")

    # ── 컬럼 구성 ──
    # sort / expected_answer가 입력 CSV에 있으면 자동 포함 (--extra-cols 생략 가능)
    auto_cols  = [c for c in ("sort", "expected_answer") if c in (rows[0].keys() if rows else [])]
    extra_cols = list(dict.fromkeys(auto_cols + [c for c in args.extra_cols if c != args.query_col]))
    base_cols  = extra_cols + ["query"]
    resp_cols  = []
    for label in args.agents:
        resp_cols += [f"{label}_response", f"{label}_tools"]

    ind_cols = []
    if args.judge in ("individual", "both"):
        for j in judges_list:
            ind_cols += [f"{j['key']}_score", f"{j['key']}_comment"]
        ind_cols.append("weighted_total")

    cmp_cols = []
    if args.judge in ("compare", "both"):
        cmp_cols = ["compare_winner", "compare_analysis"]

    if args.combined:
        all_cols    = base_cols + resp_cols + cmp_cols + ind_cols
        output_path = combined_path
        done_queries = load_done_queries(output_path, key_col="query")
    else:
        all_cols     = None
        done_queries = load_done_queries(responses_path, key_col="query")

    pending = [r for r in rows if (r.get(args.query_col) or r.get("query", "")).strip() not in done_queries]
    if done_queries:
        print(f"⏩ 완료: {len(done_queries)}개 → 남은: {len(pending)}개")

    completed = len(done_queries)

    for row in pending:
        query = (row.get(args.query_col) or row.get("query", "")).strip()
        completed += 1
        print(f"[{completed:03d}/{total}] {query[:60]}...")

        agent_results = call_agents_parallel(args.agents, query)

        base_row = {c: row.get(c, "") for c in extra_cols}
        base_row["query"] = query

        resp_row = {}
        for r in agent_results:
            label = r["label"]
            resp_row[f"{label}_response"] = r["response"]
            resp_row[f"{label}_tools"]    = format_tools(r["tools_detail"])
            print(f"       {label}: {len(r['response'])}자 | 도구: {resp_row[f'{label}_tools'] or '없음'}")

        cmp_row = {}
        if args.judge in ("compare", "both"):
            cmp_results = run_compare_judge(args.judge_set, query, agent_results)
            for j in cmp_judges:
                res = cmp_results.get(j["key"], {})
                cmp_row["compare_winner"]   = res.get("winner", "")
                analysis = res.get("reasoning", "")
                if res.get("key_differences"):
                    analysis += f" | {res['key_differences']}"
                cmp_row["compare_analysis"] = analysis
            print(f"       compare: winner={cmp_row.get('compare_winner', '-')}")

        ind_row = {}
        if args.judge in ("individual", "both"):
            judge_resp = next((r["response"] for r in agent_results if r["label"] == judge_label), "")
            scores = run_individual_judge(args.judge_set, query, judge_resp, row)
            for j in judges_list:
                ind_row[f"{j['key']}_score"]   = scores.get(j["key"], {}).get("score", "")
                ind_row[f"{j['key']}_comment"]  = scores.get(j["key"], {}).get("reasoning", "")
            ind_row["weighted_total"] = scores.get("weighted_total", "")
            print(f"       judge [{judge_label}]: {ind_row.get('weighted_total', '-')}/5")

        if args.combined:
            full_row = {**base_row, **resp_row, **cmp_row, **ind_row}
            append_csv(combined_path, full_row, all_cols)
        else:
            append_csv(responses_path, {**base_row, **resp_row}, base_cols + resp_cols)
            if cmp_row:
                append_csv(judge_compare_path, {**base_row, **cmp_row}, base_cols + cmp_cols)
            if ind_row:
                append_csv(judge_individual_path, {**base_row, **ind_row}, base_cols + ind_cols)

        if completed < total:
            time.sleep(1)

    print(f"\n✅ 완료! ({completed}개) → {session_dir}")


if __name__ == "__main__":
    main()

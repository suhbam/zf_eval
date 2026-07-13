"""
웹앱 실행 엔진
==============
config.py의 AGENTS/JUDGE_MODEL을 그대로 재사용하고, run.py(에이전트 호출) /
perf/perf_check.py(속도체크) / make_for_judge.py(judge 입력 변환)의 기존 함수를
그대로 import해서 씁니다 — 로직 중복 없이 웹앱은 오케스트레이션만 담당합니다.

judge(개별 평가/비교 평가)는 API 키 없이 Claude Code 워크플로우
(workflows/judge_seq.js)로 실행합니다. 이 프로세스는 그 워크플로우를 대신
실행해줄 수 없으므로, for_judge.json까지 준비한 뒤 "awaiting_judge" 상태로
멈추고 사용자가 Claude Code에서 워크플로우를 실행하기를 기다립니다.
"""

import csv
import json
import os
import sys
import threading
from datetime import datetime
from pathlib import Path

PROJECT_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if PROJECT_ROOT not in sys.path:
    sys.path.insert(0, PROJECT_ROOT)
if os.path.join(PROJECT_ROOT, "perf") not in sys.path:
    sys.path.insert(0, os.path.join(PROJECT_ROOT, "perf"))

from config import AGENTS, OUTPUT_DIR, QUERY_COLUMN  # noqa: E402
from judge_prompts import list_sets  # noqa: E402
import run as run_mod  # noqa: E402
import perf_check as perf_mod  # noqa: E402
import make_for_judge as mfj_mod  # noqa: E402

EVAL_CHOICES = ("speed", "individual", "compare", "tool_consistency")

_LOCK = threading.Lock()


# ── 목록 조회 ──────────────────────────────────────────────────────────────────
def list_agents():
    return [
        {
            "label": label,
            "prompt": cfg.get("prompt", ""),
            "version": cfg.get("version", ""),
            "judge_set": cfg.get("judge_set", ""),
        }
        for label, cfg in AGENTS.items()
    ]


def list_judge_sets():
    return list_sets()


def list_question_sets():
    qdir = os.path.join(PROJECT_ROOT, "questions")
    sets = []
    if not os.path.isdir(qdir):
        return sets
    for fname in sorted(os.listdir(qdir)):
        if not fname.endswith(".csv"):
            continue
        path = os.path.join(qdir, fname)
        try:
            with open(path, newline="", encoding="utf-8-sig") as f:
                rows = list(csv.DictReader(f))
        except Exception:
            continue
        sets.append({
            "file": f"questions/{fname}",
            "rows": len(rows),
            "columns": list(rows[0].keys()) if rows else [],
        })
    return sets


def list_runs():
    out_dir = os.path.join(PROJECT_ROOT, OUTPUT_DIR)
    if not os.path.isdir(out_dir):
        return []
    runs = []
    for name in sorted(os.listdir(out_dir), reverse=True):
        session_dir = os.path.join(out_dir, name)
        status_path = os.path.join(session_dir, "status.json")
        if os.path.isdir(session_dir) and os.path.exists(status_path):
            with open(status_path, encoding="utf-8") as f:
                runs.append(json.load(f))
    return runs


# ── 세션/상태 헬퍼 ─────────────────────────────────────────────────────────────
def _session_dir(session_id):
    return os.path.join(PROJECT_ROOT, OUTPUT_DIR, session_id)


def _write_status(session_dir, status):
    with _LOCK:
        with open(os.path.join(session_dir, "status.json"), "w", encoding="utf-8") as f:
            json.dump(status, f, ensure_ascii=False, indent=2)


def _read_status(session_dir):
    path = os.path.join(session_dir, "status.json")
    if not os.path.exists(path):
        return None
    with open(path, encoding="utf-8") as f:
        return json.load(f)


def _load_questions(question_set, limit):
    path = os.path.join(PROJECT_ROOT, question_set)
    with open(path, newline="", encoding="utf-8-sig") as f:
        rows = list(csv.DictReader(f))
    if limit:
        rows = rows[:limit]
    return rows


# ── run 생성 ───────────────────────────────────────────────────────────────────
def create_run(agents, question_set, limit, evaluations, repeat, judge_set, judge_agent):
    for label in agents:
        if label not in AGENTS:
            raise ValueError(f"등록되지 않은 에이전트: {label}")
    evaluations = [e for e in evaluations if e in EVAL_CHOICES]
    if not evaluations:
        raise ValueError("평가 항목을 하나 이상 선택하세요.")
    if "compare" in evaluations and len(agents) < 2:
        raise ValueError("답변 비교(compare)는 에이전트를 2개 이상 선택해야 합니다.")

    ts = datetime.now().strftime("%Y%m%d_%H%M%S")
    session_id = f"{ts}_{'_'.join(agents)}"
    session_dir = _session_dir(session_id)
    os.makedirs(session_dir, exist_ok=True)

    status = {
        "run_id": session_id,
        "state": "running",
        "agents": agents,
        "question_set": question_set,
        "evaluations": evaluations,
        "judge_set": judge_set,
        "judge_agent": judge_agent or agents[0],
        "repeat": repeat,
        "created_at": ts,
        "message": "실행 중...",
        "progress": {"done": 0, "total": 0},
    }
    _write_status(session_dir, status)

    t = threading.Thread(
        target=_run_worker,
        args=(session_id, session_dir, agents, question_set, limit, evaluations, repeat, judge_set),
        daemon=True,
    )
    t.start()
    return session_id


def _run_worker(session_id, session_dir, agents, question_set, limit, evaluations, repeat, judge_set):
    try:
        rows = _load_questions(question_set, limit)
        queries = [(r.get(QUERY_COLUMN) or r.get("query", "")).strip() for r in rows]
        queries = [q for q in queries if q]
        total = len(queries)

        need_judge = ("individual" in evaluations) or ("compare" in evaluations)
        need_speed = ("speed" in evaluations) or ("tool_consistency" in evaluations)

        responses_path = os.path.join(session_dir, "responses.csv")
        resp_cols = []
        for label in agents:
            resp_cols += [f"{label}_response", f"{label}_tools"]
        base_cols = ["query"]

        all_perf_runs = []

        for i, query in enumerate(queries, start=1):
            if need_judge:
                agent_results = run_mod.call_agents_parallel(agents, query)
                resp_row = {"query": query}
                for r in agent_results:
                    resp_row[f"{r['label']}_response"] = r["response"]
                    resp_row[f"{r['label']}_tools"] = run_mod.format_tools(r["tools_detail"])
                run_mod.append_csv(responses_path, resp_row, base_cols + resp_cols)

            if need_speed:
                for label in agents:
                    for run_no in range(1, repeat + 1):
                        try:
                            r = perf_mod.send_question(label, query)
                            r["run_no"] = run_no
                        except Exception as e:
                            r = {
                                "agent_id": label, "question": query, "run_no": run_no,
                                "status": f"error: {e}",
                                "total_elapsed_sec": None, "first_token_sec": None,
                                "subagent_count": 0, "subagents_used": "",
                                "tool_call_count": 0, "tools_used": "",
                                "tool_success_count": 0, "tool_fail_count": 0,
                                "answer_preview": "", "subagents": [], "tool_calls": [],
                            }
                        all_perf_runs.append(r)

            status = _read_status(session_dir)
            status["progress"] = {"done": i, "total": total}
            _write_status(session_dir, status)

        if need_speed and all_perf_runs:
            perf_dir = Path(session_dir) / "perf"
            perf_mod.save_results(all_perf_runs, perf_dir)

        if need_judge:
            mfj_mod.make_for_judge(
                responses_path,
                os.path.join(session_dir, "for_judge.json"),
                judge_set,
            )
            status = _read_status(session_dir)
            status["state"] = "awaiting_judge"
            status["message"] = (
                "에이전트 응답 수집 완료. Claude Code에서 workflows/judge_seq.js "
                f"실행 필요 (세션: {session_id})"
            )
            _write_status(session_dir, status)
        else:
            status = _read_status(session_dir)
            status["state"] = "done"
            status["message"] = "완료"
            _write_status(session_dir, status)

    except Exception as e:
        status = _read_status(session_dir) or {"run_id": session_id}
        status["state"] = "error"
        status["message"] = f"오류: {e}"
        _write_status(session_dir, status)


# ── 결과 조회 ──────────────────────────────────────────────────────────────────
def _read_csv(path):
    if not os.path.exists(path):
        return None
    with open(path, newline="", encoding="utf-8-sig") as f:
        return list(csv.DictReader(f))


def get_run_result(session_id):
    session_dir = _session_dir(session_id)
    status = _read_status(session_dir)
    if status is None:
        return None

    # awaiting_judge 상태였다면 combined_judged.csv가 생겼는지 재확인
    if status.get("state") == "awaiting_judge":
        combined_path = os.path.join(session_dir, "combined_judged.csv")
        if os.path.exists(combined_path):
            status["state"] = "done"
            status["message"] = "완료 (judge 결과 반영됨)"
            _write_status(session_dir, status)

    result = {"status": status}

    responses = _read_csv(os.path.join(session_dir, "responses.csv"))
    if responses is not None:
        result["responses"] = responses

    combined = _read_csv(os.path.join(session_dir, "combined_judged.csv"))
    if combined is not None:
        result["judged"] = combined

    perf_summary_dir = os.path.join(session_dir, "perf")
    if os.path.isdir(perf_summary_dir):
        summary_path = os.path.join(perf_summary_dir, "summary.csv")
        runs_path = os.path.join(perf_summary_dir, "runs.csv")
        runs = _read_csv(runs_path)
        if runs is not None:
            result["perf_runs"] = runs
            result["perf_groups"] = _summarize_perf(runs)

    return result


def _coerce_perf_row(r):
    """runs.csv는 DictReader로 읽으면 전부 문자열이므로, analyze_consistency가
    기대하는 숫자 타입으로 되돌린다."""
    row = dict(r)
    row["status"] = r.get("status", "")
    for key in ("total_elapsed_sec", "first_token_sec"):
        val = r.get(key)
        row[key] = float(val) if val not in (None, "") else None
    for key in ("subagent_count", "tool_call_count", "tool_success_count", "tool_fail_count"):
        val = r.get(key)
        row[key] = int(val) if val not in (None, "") else 0
    return row


def _summarize_perf(runs):
    """agent_id:question 그룹별 응답시간/툴일관성/성공률 요약 (repeat 반복 실행 기준)."""
    groups = {}
    for raw in runs:
        r = _coerce_perf_row(raw)
        key = (r.get("agent_id", ""), r.get("question", ""))
        groups.setdefault(key, []).append(r)

    out = []
    for (aid, question), group in groups.items():
        c = perf_mod.analyze_consistency(group)
        if not c:
            continue
        success_calls = sum(int(r.get("tool_success_count") or 0) for r in group)
        fail_calls = sum(int(r.get("tool_fail_count") or 0) for r in group)
        total_calls = success_calls + fail_calls
        tool_success_rate = round(success_calls / total_calls * 100, 1) if total_calls else None
        out.append({
            "agent_id": aid,
            "question": question,
            **c,
            "tool_success_rate": tool_success_rate,
        })
    return out

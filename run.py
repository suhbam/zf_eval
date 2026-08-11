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


# ── Agent 호출 ────────────────────────────────────────────────────────────────
MAX_TOOL_RESULT_CHARS = 4000  # 도구 원문을 judge 프롬프트에 넘길 때 항목당 길이 제한


def _get_path_value(obj, path):
    """점(.) 경로로 중첩 dict 값을 찾는다 (JSON 모드 연동 필드 매핑용). 배열 인덱싱은
    지원하지 않는다 — tool_calls_path는 리스트를 담은 키 자체를 가리키면 되고, 각
    항목의 필드는 리스트를 순회하며 별도로 읽는다."""
    if not path:
        return obj
    cur = obj
    for part in path.split("."):
        if not isinstance(cur, dict) or part not in cur:
            return None
        cur = cur[part]
    return cur


def _build_connector_request(cfg, query):
    """연동 설정(cfg)과 질문으로 실제 HTTP 요청에 쓸 headers/body를 만든다. 실제 호출
    (call_agent_via_connector)과 저장 전 미리보기용 테스트 호출(test_call_connector)이
    똑같은 요청을 만들어야 하므로 공용 함수로 뺐다."""
    headers = {"Content-Type": "application/json"}
    if cfg.get("token"):
        auth_header = cfg.get("auth_header") or "Authorization"
        auth_template = cfg.get("auth_value_template") or "Bearer {token}"
        headers[auth_header] = auth_template.format(token=cfg["token"])

    # {query} 자리에 그대로 문자열을 끼워 넣으면 따옴표/개행 등으로 JSON 자체가 깨질 수
    # 있어, json.dumps로 이스케이프한 뒤 바깥 따옴표만 벗겨 템플릿의 문자열 리터럴
    # 자리에 넣는다.
    escaped_query = json.dumps(query, ensure_ascii=False)[1:-1]
    body_str = cfg["request_body_template"].replace("{query}", escaped_query)
    body = json.loads(body_str)
    return headers, body


def _parse_connector_sse_lines(cfg, lines):
    """이미 받아온 SSE 원시 줄 목록을 현재 필드 매핑(cfg)으로 파싱한다 — 실제 호출과
    테스트 호출(test_call_connector)이 이 순수 함수를 공유해서, 같은 원문을 두고
    매핑을 바꿔가며 재파싱해볼 수도 있다."""
    type_field = cfg["sse_type_field"]
    response_type = cfg["sse_response_type_value"]
    content_field = cfg["sse_response_content_field"]
    tool_result_type = cfg["sse_tool_result_type_value"]
    tool_result_name_field = cfg["sse_tool_result_name_field"]
    tool_result_success_field = cfg["sse_tool_result_success_field"]
    tool_result_content_field = cfg["sse_tool_result_content_field"]

    response_text = ""
    tools_detail = []

    for raw_line in lines:
        line = raw_line
        if line.startswith("data:"):
            line = line[len("data:"):].strip()
        try:
            d = json.loads(line)
        except (json.JSONDecodeError, TypeError):
            continue
        if not isinstance(d, dict):
            continue
        t = d.get(type_field)
        if t == response_type:
            response_text += d.get(content_field, "") or ""
        elif t == tool_result_type:
            name = d.get(tool_result_name_field, "")
            success = d.get(tool_result_success_field, False)
            result_text = d.get(tool_result_content_field)
            if result_text is not None and not isinstance(result_text, str):
                result_text = json.dumps(result_text, ensure_ascii=False)
            if name:
                tools_detail.append({"name": name, "success": success, "result": (result_text or "")[:MAX_TOOL_RESULT_CHARS]})

    return {"response": response_text.strip(), "tools_detail": tools_detail}


def _parse_connector_json_obj(cfg, d):
    """이미 받아온 JSON 응답 객체를 현재 필드 매핑(cfg)으로 파싱한다 (SSE 쪽과 동일한
    이유로 순수 함수로 분리)."""
    response_text = _get_path_value(d, cfg.get("json_response_text_path", "")) or ""
    if not isinstance(response_text, str):
        response_text = json.dumps(response_text, ensure_ascii=False)

    tools_detail = []
    tool_calls_path = cfg.get("json_tool_calls_path", "")
    if tool_calls_path:
        calls = _get_path_value(d, tool_calls_path)
        if isinstance(calls, list):
            name_field = cfg.get("json_tool_call_name_field", "name")
            success_field = cfg.get("json_tool_call_success_field", "success")
            result_field = cfg.get("json_tool_call_result_field", "result")
            for call in calls:
                if not isinstance(call, dict):
                    continue
                name = call.get(name_field, "")
                success = call.get(success_field, True)
                result = call.get(result_field)
                if result is not None and not isinstance(result, str):
                    result = json.dumps(result, ensure_ascii=False)
                if name:
                    tools_detail.append({"name": name, "success": success, "result": (result or "")[:MAX_TOOL_RESULT_CHARS]})

    return {"response": response_text.strip(), "tools_detail": tools_detail}


def call_agent_via_connector(connector_id: str, query: str) -> dict:
    """webapp/agent_connectors_store.py에 등록된, foundation.zent.kr이 아닌 다른 API
    규격의 에이전트를 호출한다. 등록된 필드 매핑(SSE 이벤트 타입/필드 이름, 또는 JSON
    경로)을 그대로 따라 파싱하며, 반환 형태는 call_agent()과 동일하게 맞춘다 — 그래야
    호출하는 쪽(webapp/runner.py, judge_seq.js 등) 코드를 건드릴 필요가 없다."""
    from webapp import agent_connectors_store as connectors_store

    cfg = connectors_store.get_raw(connector_id)
    if cfg is None:
        return {"label": connector_id, "response": f"[연동 오류] 등록되지 않은 연동입니다: {connector_id}",
                "tools_detail": [], "usage": None}

    try:
        headers, body = _build_connector_request(cfg, query)
    except (json.JSONDecodeError, KeyError, TypeError) as e:
        return {"label": connector_id, "response": f"[연동 오류] request_body_template 파싱 실패: {e}",
                "tools_detail": [], "usage": None}

    try:
        if cfg.get("response_mode") == "json":
            resp = requests.post(cfg["url"], headers=headers, json=body, timeout=120)
            resp.raise_for_status()
            parsed = _parse_connector_json_obj(cfg, resp.json())
        else:
            resp = requests.post(cfg["url"], headers=headers, json=body, stream=True, timeout=120)
            resp.raise_for_status()
            lines = [raw_line.decode("utf-8") if isinstance(raw_line, bytes) else raw_line
                     for raw_line in resp.iter_lines() if raw_line]
            parsed = _parse_connector_sse_lines(cfg, lines)
        return {"label": connector_id, "usage": None, **parsed}
    except Exception as e:
        return {"label": connector_id, "response": f"[API 오류] {e}", "tools_detail": [], "usage": None}


def test_call_connector(cfg: dict, query: str) -> dict:
    """에이전트 연동 관리 화면의 "테스트 호출"용 — 저장 여부와 무관하게(등록 전 draft
    포함) 실제 API를 한 번 호출해, 지금 입력된 필드 매핑으로 파싱한 결과와 원시 응답
    (raw_sample)을 함께 돌려준다. raw_sample은 화면에서 필드 후보를 다시 추출하는
    용도로 쓴다 — 매핑이 틀렸어도 원문 자체는 그대로 보여줄 수 있어야 하기 때문."""
    headers, body = _build_connector_request(cfg, query)

    if cfg.get("response_mode") == "json":
        resp = requests.post(cfg["url"], headers=headers, json=body, timeout=120)
        resp.raise_for_status()
        raw_sample = resp.text
        parsed = _parse_connector_json_obj(cfg, resp.json())
    else:
        resp = requests.post(cfg["url"], headers=headers, json=body, stream=True, timeout=120)
        resp.raise_for_status()
        lines = [raw_line.decode("utf-8") if isinstance(raw_line, bytes) else raw_line
                 for raw_line in resp.iter_lines() if raw_line]
        raw_sample = "\n".join(lines)
        parsed = _parse_connector_sse_lines(cfg, lines)

    return {**parsed, "raw_sample": raw_sample}


def call_agent(label: str, query: str) -> dict:
    if label.startswith("conn:"):
        return call_agent_via_connector(label, query)
    cfg = AGENTS[label]
    headers = {"Authorization": f"Bearer {cfg['token']}", "Content-Type": "application/json"}
    body = {"messages": [{"role": "user", "content": query}]}

    response_text = ""
    tools_detail = []
    subagent_details = []
    pending = {}
    usage = None  # foundation API가 아직 비용/토큰 사용량을 내려주지 않음 (추후 지원 예정) —
    # 지금은 항상 None이지만, 아래에서 "usage"/"cost" 타입 이벤트나 "usage" 키를 담은
    # 이벤트가 오면 그대로 저장해둔다. API가 지원을 시작하면 코드 변경 없이 자동으로
    # 채워지고, webapp/runner.py의 에이전트 응답 비용 집계에 바로 반영된다.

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
                        # result(도구가 실제로 반환한 원문)는 할루시네이션 평가의 근거
                        # 데이터로 쓰인다 — 최종 응답 텍스트가 이 원문에 실제로 있는
                        # 내용에 기반했는지 judge가 대조할 수 있어야 하기 때문. 너무 길면
                        # CSV/judge 프롬프트가 비대해지므로 항목당 길이를 제한한다.
                        result_text = d.get("result")
                        if result_text is not None and not isinstance(result_text, str):
                            result_text = json.dumps(result_text, ensure_ascii=False)
                        tools_detail.append({
                            "name": actual,
                            "success": success,
                            "result": (result_text or "")[:MAX_TOOL_RESULT_CHARS],
                        })
                elif t == "subagent_complete":
                    # 서브에이전트(팀리더 등)가 자신의 작업을 마치며 낸 요약문 —
                    # 오케스트레이터의 최종 응답(response)과는 별개로, "각 서브에이전트가
                    # 실제로 무엇을 결론 냈는지"를 그대로 남긴다. 최종 응답이 서브에이전트
                    # 요약과 다른 결론을 냈는지 대조하는 데 쓸 수 있다.
                    summary = d.get("summary", "")
                    if summary:
                        subagent_details.append({
                            "agent": d.get("agent", ""),
                            "task_id": d.get("task_id", ""),
                            "summary": summary[:MAX_TOOL_RESULT_CHARS],
                        })
                elif t in ("usage", "cost") or "usage" in d:
                    # 아직 실제로 오는 이벤트는 없지만, 나중에 foundation API가 토큰/비용
                    # 정보를 내려주기 시작하면 이 분기가 그대로 캡처한다.
                    usage = d.get("usage", d)
            except Exception:
                pass

    except Exception as e:
        return {"label": label, "response": f"[API 오류] {e}", "tools_detail": [], "subagent_details": [], "usage": None}

    return {
        "label": label,
        "response": response_text.strip(),
        "tools_detail": tools_detail,
        "subagent_details": subagent_details,
        "usage": usage,
    }


def format_tools(tools_detail: list) -> str:
    if not tools_detail:
        return ""
    return ", ".join(f"{t['name']}({'성공' if t['success'] else '실패'})" for t in tools_detail)


def format_tool_results(tools_detail: list) -> str:
    """할루시네이션 평가용 — 실제 도구 조회 원문(성공한 호출만)을 judge가 대조할 수
    있는 텍스트로 모은다. 실패한 호출은 근거 데이터가 아니므로 제외한다."""
    if not tools_detail:
        return ""
    blocks = [
        f"[도구: {t['name']}]\n{t['result']}"
        for t in tools_detail
        if t.get("success") and t.get("result")
    ]
    return "\n\n".join(blocks)


def format_subagent_responses(subagent_details: list) -> str:
    """각 서브에이전트(팀리더 등)가 자신의 작업을 마치며 낸 요약문을 모은다 — 도구
    원문(tool_results)과 달리, 서브에이전트 자신이 이미 한 차례 해석/종합한 결과다."""
    if not subagent_details:
        return ""
    blocks = [
        f"[서브에이전트: {s['agent']}]\n{s['summary']}"
        for s in subagent_details
        if s.get("summary")
    ]
    return "\n\n".join(blocks)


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
        resp_cols += [f"{label}_response", f"{label}_tools", f"{label}_tool_results"]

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
            resp_row[f"{label}_tool_results"] = format_tool_results(r["tools_detail"])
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

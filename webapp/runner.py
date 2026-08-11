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
import re
import shutil
import sys
import threading
import time
from collections import Counter
from datetime import datetime
from pathlib import Path

import requests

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

PROJECT_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if PROJECT_ROOT not in sys.path:
    sys.path.insert(0, PROJECT_ROOT)
if os.path.join(PROJECT_ROOT, "perf") not in sys.path:
    sys.path.insert(0, os.path.join(PROJECT_ROOT, "perf"))

from config import AGENTS, BASE_URL, ENVIRONMENTS, _TOKEN, OUTPUT_DIR, QUERY_COLUMN  # noqa: E402
from config import PERF_FAST_THRESHOLD, PERF_SLOW_THRESHOLD  # noqa: E402
from judge_prompts import list_sets, get_individual_judges, get_compare_judges  # noqa: E402
from judge_prompts import store as judge_prompts_store  # noqa: E402
from eval_method_prompts import store as eval_prompts_store  # noqa: E402
import run as run_mod  # noqa: E402
import perf_check as perf_mod  # noqa: E402
import make_for_judge as mfj_mod  # noqa: E402
from webapp import datasets_store  # noqa: E402
from webapp import agent_connectors_store  # noqa: E402
from webapp import judge_models_store  # noqa: E402

EVAL_CHOICES = (
    "speed", "individual", "compare", "tool_consistency",
    "expected_match", "regression_compare", "hallucination_check",
)
MAX_AGENTS = 3

_LOCK = threading.Lock()

# run_id -> Thread — 이 프로세스가 실제로 띄운 백그라운드 워커를 추적한다.
# status.json의 state="running"만으로는 "서버 재시작으로 워커가 죽었지만
# 파일에는 running으로 남아있는" 상황을 구분할 수 없어서, 실제로 살아있는
# 스레드인지 별도로 확인해야 한다 (is_run_stalled 참고).
_ACTIVE_THREADS = {}


# ── 에이전트 참조 해석 (등록된 라벨 또는 숫자 agent_id) ───────────────────────────
def resolve_agent_ref(ref, environment="prod"):
    """config.AGENTS에 등록된 라벨이면 그대로 사용. 숫자면 BASE_URL/공용 토큰으로
    즉석 등록해서 run.py/perf_check.py가 그대로 재사용할 수 있게 한다.

    environment="dev"인 경우, 같은 agent_id를 dev-foundation.zent.kr 호스트로
    호출하는 그림자 레이블("{ref}@dev")을 별도로 등록한다 — 원본 prod 레이블은
    건드리지 않는다."""
    ref = str(ref).strip()
    if ref.startswith("conn:"):
        # foundation.zent.kr이 아닌 다른 API 규격의 에이전트 연동 — prod/dev 구분이
        # 없고(연동 등록 시점의 URL을 그대로 씀) config.AGENTS에도 등록하지 않는다.
        if agent_connectors_store.get(ref) is None:
            raise ValueError(f"등록되지 않은 에이전트 연동입니다: {ref!r}")
        return ref
    if environment not in ENVIRONMENTS:
        raise ValueError(f"알 수 없는 환경: {environment!r} (사용 가능: {', '.join(ENVIRONMENTS)})")

    if environment == "prod":
        if ref in AGENTS:
            return ref
        if re.fullmatch(r"\d+", ref):
            AGENTS[ref] = {
                "url": f"{BASE_URL}/api/agents/{ref}/chat",
                "token": _TOKEN,
                "prompt": "",
                "version": "",
                "judge_set": "",
            }
            return ref
        raise ValueError(f"등록되지 않은 에이전트 참조: {ref!r} (config.py 라벨이거나 숫자 agent_id여야 함)")

    # environment != "prod" (예: dev) — agent_id를 뽑아 그림자 레이블로 등록
    shadow_key = f"{ref}@{environment}"
    if shadow_key in AGENTS:
        return shadow_key
    if ref in AGENTS:
        m = re.search(r"/agents/(\d+)/chat", AGENTS[ref]["url"])
        if not m:
            raise ValueError(f"'{ref}'의 agent_id를 URL에서 추출할 수 없습니다: {AGENTS[ref]['url']}")
        agent_id = m.group(1)
        base_cfg = AGENTS[ref]
    elif re.fullmatch(r"\d+", ref):
        agent_id = ref
        base_cfg = {"token": _TOKEN, "prompt": "", "version": "", "judge_set": ""}
    else:
        raise ValueError(f"등록되지 않은 에이전트 참조: {ref!r} (config.py 라벨이거나 숫자 agent_id여야 함)")

    AGENTS[shadow_key] = {
        "url": f"{ENVIRONMENTS[environment]}/api/agents/{agent_id}/chat",
        "token": base_cfg.get("token", _TOKEN),
        "prompt": base_cfg.get("prompt", ""),
        "version": base_cfg.get("version", ""),
        "judge_set": base_cfg.get("judge_set", ""),
    }
    return shadow_key


# ── 목록 조회 ──────────────────────────────────────────────────────────────────
def list_agents():
    # "@dev" 등 환경별 그림자 레이블(resolve_agent_ref가 즉석 등록)은 선택 목록에서 숨긴다.
    return [
        {
            "label": label,
            "prompt": cfg.get("prompt", ""),
            "version": cfg.get("version", ""),
            "judge_set": cfg.get("judge_set", ""),
        }
        for label, cfg in AGENTS.items()
        if "@" not in label
    ]


# foundation API GET /api/agents 응답을 environment별로 잠깐 캐싱한다 (설정 페이지를
# 오갈 때마다 매번 호출하지 않도록) — 에이전트 구성은 자주 바뀌지 않는다.
_AGENT_DIRECTORY_CACHE = {}  # environment -> (fetched_at, raw agents list)
_AGENT_DIRECTORY_CACHE_TTL = 120  # 초


def _fetch_agents_raw(environment="prod", force_refresh=False):
    if environment not in ENVIRONMENTS:
        raise ValueError(f"알 수 없는 환경: {environment!r} (사용 가능: {', '.join(ENVIRONMENTS)})")

    cached = _AGENT_DIRECTORY_CACHE.get(environment)
    if not force_refresh and cached and (time.time() - cached[0]) < _AGENT_DIRECTORY_CACHE_TTL:
        return cached[1]

    base_url = ENVIRONMENTS[environment]
    resp = requests.get(
        f"{base_url}/api/agents",
        headers={"Authorization": f"Bearer {_TOKEN}"},
        timeout=15,
    )
    resp.raise_for_status()
    agents = resp.json().get("agents", [])
    _AGENT_DIRECTORY_CACHE[environment] = (time.time(), agents)
    return agents


def list_orchestrators(environment="prod", force_refresh=False):
    """foundation API에서 활성 상태인 orchestrator 목록을 가져온다.

    (참고: https://zenterprise.atlassian.net/wiki/spaces/BN2022/pages/5303402522
     — GET {base_url}/api/agents 는 concierge/orchestrator/sub_agent 전체를
     agent_type 필드와 함께 반환하며, is_active로 현재 활성 여부를 알 수 있다.)"""
    agents = _fetch_agents_raw(environment, force_refresh)
    return sorted(
        (
            {
                "id": a["id"],
                "name": a.get("name", ""),
                "display_name": a.get("display_name", "") or a.get("name", ""),
                "category": a.get("category", ""),
            }
            for a in agents
            if a.get("agent_type") == "orchestrator" and a.get("is_active")
        ),
        key=lambda a: (a["category"], a["display_name"]),
    )


def agent_directory(environment="prod", force_refresh=False):
    """숫자 agent_id → {name, display_name, agent_type} 전체 사전(활성/비활성, 모든
    agent_type 포함) — 평가결과 화면에서 "a146" 같은 과거 실행의 raw 라벨을 사람이
    읽을 수 있는 이름으로 바꿔 보여주는 데 쓴다. list_orchestrators와 달리
    비활성/sub_agent도 전부 포함해야, 지금은 비활성화됐거나 orchestrator가 아닌
    과거 실행의 에이전트도 이름을 찾을 수 있다."""
    agents = _fetch_agents_raw(environment, force_refresh)
    return {
        str(a["id"]): {
            "name": a.get("name", ""),
            "display_name": a.get("display_name", "") or a.get("name", ""),
            "agent_type": a.get("agent_type", ""),
        }
        for a in agents
    }


def list_environments():
    return list(ENVIRONMENTS.keys())


def list_judge_sets():
    return list_sets()


# ── Judge 프롬프트 관리 ─────────────────────────────────────────────────────────
def list_judge_prompt_sets(include_inactive=True):
    return judge_prompts_store.list_all(include_inactive=include_inactive)


def get_judge_prompt_set(set_id):
    rec = judge_prompts_store.get(set_id)
    if rec is None:
        raise ValueError(f"judge-set을 찾을 수 없습니다: {set_id}")
    return rec


def get_judge_prompt_editable(set_id):
    """웹 UI 편집 화면용 — individual[0]의 통짜 system 프롬프트를 서두/항목별
    가중치·라벨·상세기준/출력안내로 쪼개서 반환한다. 이전에 이 구조화 편집으로
    저장된 적이 있으면(criteria 캐시 존재) 다시 파싱하지 않고 그 값을 그대로 쓴다
    — 사용자가 직접 쓴 rubric 텍스트가 우연히 "### N." 패턴을 포함해도 안전하게 유지된다."""
    rec = get_judge_prompt_set(set_id)
    individual = rec.get("individual") or []
    if len(individual) != 1 or "weights" not in individual[0]:
        # v1(개별 judge 여러 개, 단일 weight) 형식은 구조화 편집 대상이 아니다 — 폴백.
        return {"editable": False, "record": rec}

    entry = individual[0]
    if "criteria" in entry and "intro" in entry and "footer_instructions" in entry:
        parsed = {
            "parse_ok": True,
            "intro": entry["intro"],
            "criteria": entry["criteria"],
            "footer_instructions": entry["footer_instructions"],
        }
    else:
        parsed = judge_prompts_store.parse_individual_system(entry.get("weights", {}), entry.get("system", ""))

    return {
        "editable": True,
        "record": rec,
        "key": entry.get("key", "통합평가"),
        "intro": parsed["intro"],
        "criteria": parsed["criteria"],
        "footer_instructions": parsed["footer_instructions"],
        "parse_ok": parsed["parse_ok"],
        "compare_system": (rec.get("compare") or [{}])[0].get("system", ""),
        "compare_key": (rec.get("compare") or [{}])[0].get("key", "종합_비교"),
    }


def create_judge_prompt_set(topic, version, individual, compare, created_by):
    return judge_prompts_store.create(topic, version, individual, compare, created_by)


def create_judge_prompt_structured(topic, version, key, intro, criteria, footer_instructions,
                                    compare_system, compare_key, created_by):
    """구조화 편집 화면(사람이 항목별 가중치/판단기준을 직접 입력)으로 신규 judge-set을
    등록한다. update_judge_prompt_structured와 동일한 방식으로 system 프롬프트를
    합성하지만, 아직 존재하지 않는 judge-set이므로 update 대신 create를 호출한다."""
    weights = {c["key"]: c["weight"] for c in criteria}
    system = judge_prompts_store.build_individual_system(intro, criteria, footer_instructions)
    individual_entry = {
        "key": key,
        "weights": weights,
        "system": system,
        "intro": intro,
        "criteria": criteria,
        "footer_instructions": footer_instructions,
    }
    compare = [{"key": compare_key or "종합_비교", "system": compare_system or ""}]
    return judge_prompts_store.create(topic, version, [individual_entry], compare, created_by)


def update_judge_prompt_set(set_id, updated_by, **fields):
    return judge_prompts_store.update(set_id, updated_by, **fields)


def update_judge_prompt_structured(set_id, updated_by, key, intro, criteria, footer_instructions,
                                    compare_system=None, compare_key=None, active=None):
    """가중치/항목별 상세기준을 사람이 편집한 결과를 받아 system 프롬프트를 새로 합성하고 저장한다.
    criteria: [{"key":..., "weight":..., "label":..., "rubric":...}, ...] (표시 순서 그대로)."""
    rec = get_judge_prompt_set(set_id)
    weights = {c["key"]: c["weight"] for c in criteria}
    system = judge_prompts_store.build_individual_system(intro, criteria, footer_instructions)

    individual_entry = {
        "key": key,
        "weights": weights,
        "system": system,
        # 다음 편집 때 재파싱 없이 그대로 쓰도록 구조화 필드도 함께 저장해둔다.
        "intro": intro,
        "criteria": criteria,
        "footer_instructions": footer_instructions,
    }

    fields = {"individual": [individual_entry]}
    if active is not None:
        fields["active"] = active
    if compare_system is not None:
        existing_compare = (rec.get("compare") or [{}])[0]
        fields["compare"] = [{
            "key": compare_key or existing_compare.get("key", "종합_비교"),
            "system": compare_system,
        }]

    return judge_prompts_store.update(set_id, updated_by, **fields)


def delete_judge_prompt_set(set_id):
    judge_prompts_store.delete(set_id)


# ── 평가방식 프롬프트 관리 (주제 무관 — expected_match/commentary/perf_commentary) ──────
def list_eval_prompts():
    return eval_prompts_store.list_all()


def get_eval_prompt(key):
    return eval_prompts_store.get(key)


def update_eval_prompt(key, updated_by, system):
    return eval_prompts_store.update(key, updated_by, system)


# ── Judge 모델 관리 ─────────────────────────────────────────────────────────────
def list_judge_models():
    return judge_models_store.list_all()


def create_judge_model(provider, model, api_key, display_name, created_by):
    return judge_models_store.create(provider, model, api_key, display_name, created_by)


def activate_judge_model(model_id, updated_by):
    return judge_models_store.set_active(model_id, updated_by)


def deactivate_judge_model(model_id, updated_by):
    return judge_models_store.deactivate(model_id, updated_by)


def set_judge_model_expiration(model_id, expires_at, updated_by):
    return judge_models_store.set_expiration(model_id, expires_at, updated_by)


def delete_judge_model(model_id):
    judge_models_store.delete(model_id)


# ── 에이전트 연동(커넥터) 관리 ───────────────────────────────────────────────────
def list_agent_connectors():
    return agent_connectors_store.list_all()


def create_agent_connector(display_name, url, response_mode, token="", auth_header="Authorization",
                            auth_value_template="Bearer {token}", request_body_template=None,
                            field_mapping=None, created_by=""):
    return agent_connectors_store.create(
        display_name, url, response_mode, token=token, auth_header=auth_header,
        auth_value_template=auth_value_template, request_body_template=request_body_template,
        field_mapping=field_mapping, created_by=created_by,
    )


def update_agent_connector(connector_id, updated_by="", **fields):
    return agent_connectors_store.update(connector_id, updated_by=updated_by, **fields)


def delete_agent_connector(connector_id):
    agent_connectors_store.delete(connector_id)


def discover_agent_connector_fields(response_mode, sample_text):
    return agent_connectors_store.discover_fields(response_mode, sample_text)


def test_agent_connector(url, response_mode, token="", auth_header="Authorization",
                          auth_value_template="Bearer {token}", request_body_template=None,
                          field_mapping=None, query="테스트 질문입니다."):
    """에이전트 연동 관리 화면의 "테스트 호출" — 저장 여부와 무관하게 지금 입력된
    설정(draft 포함)으로 실제 API를 한 번 호출해본다."""
    if not url:
        raise ValueError("URL을 입력하세요.")
    cfg = {
        "url": url,
        "auth_header": auth_header or "Authorization",
        "auth_value_template": auth_value_template or "Bearer {token}",
        "token": token or "",
        "request_body_template": request_body_template or agent_connectors_store.DEFAULT_REQUEST_BODY_TEMPLATE,
        "response_mode": response_mode,
    }
    defaults = agent_connectors_store.field_defaults(response_mode)
    cfg.update(defaults)
    if field_mapping:
        cfg.update({k: v for k, v in field_mapping.items() if k in defaults})
    return run_mod.test_call_connector(cfg, query)


def list_question_sets(active_only=False):
    sets = datasets_store.list_all()
    if active_only:
        sets = [s for s in sets if s.get("active")]
    return sets


def get_dataset_detail(filename):
    d = datasets_store.get(filename)
    if d is None:
        raise ValueError(f"데이터셋을 찾을 수 없습니다: {filename}")
    return d


def update_dataset_meta(filename, updated_by, **fields):
    return datasets_store.update_meta(filename, updated_by, **fields)


def update_dataset_row(filename, row_index, new_values, updated_by):
    return datasets_store.update_row(filename, row_index, new_values, updated_by)


def delete_dataset_row(filename, row_index, updated_by):
    return datasets_store.delete_row(filename, row_index, updated_by)


def delete_dataset(filename):
    datasets_store.delete(filename)


def resolve_dataset_path(filename):
    safe_name = os.path.basename(filename)
    path = os.path.join(PROJECT_ROOT, "questions", safe_name)
    if not os.path.isfile(path):
        raise ValueError(f"데이터셋을 찾을 수 없습니다: {filename}")
    return path


def preview_question_set(file_rel_path, n=10):
    path = os.path.join(PROJECT_ROOT, file_rel_path)
    if not os.path.isfile(path):
        raise ValueError(f"파일을 찾을 수 없습니다: {file_rel_path}")
    with open(path, newline="", encoding="utf-8-sig") as f:
        rows = list(csv.DictReader(f))
    return {
        "file": file_rel_path,
        "columns": list(rows[0].keys()) if rows else [],
        "rows": rows[:n],
        "total": len(rows),
    }


def save_uploaded_question_set(filename, content_bytes, created_by="", name=None, description=""):
    if not filename.lower().endswith(".csv"):
        raise ValueError("CSV 파일만 업로드할 수 있습니다.")
    qdir = os.path.join(PROJECT_ROOT, "questions")
    os.makedirs(qdir, exist_ok=True)
    safe_name = os.path.basename(filename).replace(os.sep, "_")
    dest = os.path.join(qdir, safe_name)
    if os.path.exists(dest):
        stem, ext = os.path.splitext(safe_name)
        ts = datetime.now().strftime("%Y%m%d_%H%M%S")
        safe_name = f"{stem}_{ts}{ext}"
        dest = os.path.join(qdir, safe_name)
    with open(dest, "wb") as f:
        f.write(content_bytes)
    datasets_store.register(safe_name, created_by, name=name, description=description)
    return f"questions/{safe_name}"


def stop_run(run_id):
    """평가결과 목록/상세의 "중단" 버튼 — delete_run과 달리 세션 디렉터리를 지우지
    않고 status.json의 state만 "stopped"로 바꿔 목록에 그대로 남긴다(재실행 중
    이력을 남기고 싶다는 요청). 진짜로 살아있는 스레드면(is_run_stalled이 False)
    막는다 — delete_run과 동일한 보호."""
    session_dir = _session_dir(run_id)
    if not os.path.isdir(session_dir):
        raise ValueError(f"실행을 찾을 수 없습니다: {run_id}")
    status = _read_status(session_dir)
    if status and status.get("state") == "running" and not is_run_stalled(run_id):
        raise ValueError("실제로 실행 중인 평가는 중단할 수 없습니다 — 멈춘 상태일 때만 중단할 수 있습니다.")
    _ACTIVE_THREADS.pop(run_id, None)
    if status:
        status["state"] = "stopped"
        status["message"] = "사용자가 중단함"
        _write_status(session_dir, status)


def delete_run(run_id):
    """평가결과 목록에서 실행을 완전히 제거한다 — 주로 서버 재시작 등으로 스레드가
    죽었는데도 status.json에는 "running"으로 영구히 남아 목록을 어지럽히는 실행을
    치우는 용도. 삭제 전 진행 중이던 스레드가 실제로 살아있으면(is_run_stalled이
    False) 막는다 — 진짜 실행 중인 걸 실수로 지우지 않도록."""
    session_dir = _session_dir(run_id)
    if not os.path.isdir(session_dir):
        raise ValueError(f"실행을 찾을 수 없습니다: {run_id}")
    status = _read_status(session_dir)
    if status and status.get("state") == "running" and not is_run_stalled(run_id):
        raise ValueError("실제로 실행 중인 평가는 삭제할 수 없습니다 — 멈춘 상태일 때만 삭제 가능합니다.")
    _ACTIVE_THREADS.pop(run_id, None)
    shutil.rmtree(session_dir)


def _score5_status(v):
    return "good" if v >= 4 else "warn" if v >= 3 else "bad"


def _rate_status(v, good=90, warn=70):
    return "good" if v >= good else "warn" if v >= warn else "bad"


def _run_result_summary(session_dir, status):
    """평가결과 목록 화면에 한눈에 보여줄 핵심 점수만 뽑는다 — 상세 페이지의 배포게이트
    표(renderGateSummary)와 같은 항목·같은 pass/warn/fail 기준(status: good/warn/bad)을
    함께 돌려줘서, 목록에서도 그 기준에 따른 색상 점(●)을 라벨 앞에 표시할 수 있게 한다.
    채점/속도 데이터가 아직 없으면(실행 중이거나 채점 전) 빈 리스트."""
    combined = _read_csv(os.path.join(session_dir, "combined_judged.csv"))
    sm = _summarize_judged(combined, status.get("judge_set", ""), status.get("agents", [])) if combined else None
    perf_runs = _read_csv(os.path.join(session_dir, "perf", "runs.csv"))
    ps = _summarize_perf_overall(_summarize_perf(perf_runs)) if perf_runs else None
    if not sm and not ps:
        return []

    agents = status.get("agents", [])
    primary = agents[0] if agents else None
    items = []

    if sm and sm.get("weighted_avg") is not None:
        v = sm["weighted_avg"]
        items.append({"label": "답변 품질", "value": f"{v}/5", "status": _score5_status(v)})
    if sm and sm.get("hallucination_avg") is not None:
        v = sm["hallucination_avg"]
        items.append({"label": "할루시네이션", "value": f"{v}/5", "status": _score5_status(v)})
    if sm and sm.get("expected_match_avg") is not None:
        v = sm["expected_match_avg"]
        items.append({"label": "정답지 부합도", "value": f"{v}/5", "status": _score5_status(v)})
    if sm and sm.get("compare_counts") and len(sm["compare_counts"]) > 1 and primary:
        total = sum(sm["compare_counts"].values())
        if total:
            rate = round(sm["compare_counts"].get(primary, 0) / total * 1000) / 10
            items.append({"label": "비교 승률", "value": f"{rate}%", "status": _rate_status(rate, good=60, warn=40)})
    if sm and sm.get("prev_compare_counts") and primary:
        total = sum(sm["prev_compare_counts"].values())
        if total:
            rate = round(sm["prev_compare_counts"].get(primary, 0) / total * 1000) / 10
            items.append({"label": "회귀 테스트", "value": f"{'PASS' if rate >= 50 else 'FAIL'} ({rate}%)", "status": "good" if rate >= 50 else "bad"})
    if ps and ps.get("avg_tool_success_rate") is not None:
        v = ps["avg_tool_success_rate"]
        items.append({"label": "도구 성공률", "value": f"{v}%", "status": _rate_status(v)})
    if ps and ps.get("avg_tool_consistency_rate") is not None:
        v = ps["avg_tool_consistency_rate"]
        items.append({"label": "도구 일관성", "value": f"{v}%", "status": _rate_status(v)})
    if ps and ps.get("avg_elapsed") is not None:
        v = ps["avg_elapsed"]
        st = "good" if v <= PERF_FAST_THRESHOLD else "warn" if v <= PERF_SLOW_THRESHOLD else "bad"
        items.append({"label": "응답 속도", "value": f"{v}초", "status": st})

    return items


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
                status = json.load(f)
            try:
                status = _refresh_awaiting_judge_state(session_dir, status)
            except Exception:
                pass
            try:
                status["result_summary"] = _run_result_summary(session_dir, status)
            except Exception:
                status["result_summary"] = []
            runs.append(status)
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


def _load_baseline_answers(baseline_run_id):
    """회귀 테스트용 "이전 실행" 기준선 — 질문 CSV에 previous_answer 컬럼을 직접
    준비하는 대신, 과거에 완료된 run을 골라 그 run의 응답을 질의(query) 텍스트로
    매칭해 자동으로 previous_answer를 채운다. 반환값은 {query.strip(): response}."""
    session_dir = _session_dir(baseline_run_id)
    status = _read_status(session_dir)
    if status is None:
        raise ValueError(f"기준 run을 찾을 수 없습니다: {baseline_run_id}")
    baseline_agents = status.get("agents") or []
    if not baseline_agents:
        raise ValueError(f"기준 run에 에이전트 정보가 없습니다: {baseline_run_id}")
    baseline_label = baseline_agents[0]
    responses = _read_csv(os.path.join(session_dir, "responses.csv")) or []
    resp_col = f"{baseline_label}_response"
    lookup = {}
    for r in responses:
        q = (r.get("query") or "").strip()
        if q and resp_col in r:
            lookup[q] = r.get(resp_col, "")
    return lookup


# ── run 생성 ───────────────────────────────────────────────────────────────────
def create_run(agents, question_set, limit, evaluations, repeat, judge_set, judge_agent, created_by="",
                environment="prod", baseline_run_id=None, purpose="", judge_model=None,
                query_column=None, expected_answer_column=None, previous_answer_column=None,
                group_by_columns=None):
    if not agents:
        raise ValueError("에이전트를 1개 이상 선택하세요.")
    if len(agents) > MAX_AGENTS:
        raise ValueError(f"에이전트는 최대 {MAX_AGENTS}개까지 선택할 수 있습니다.")
    agents = [resolve_agent_ref(a, environment) for a in agents]
    judge_agent = resolve_agent_ref(judge_agent, environment) if judge_agent else None
    evaluations = [e for e in evaluations if e in EVAL_CHOICES]
    if not evaluations:
        raise ValueError("평가 항목을 하나 이상 선택하세요.")
    if "compare" in evaluations and len(agents) < 2:
        raise ValueError("답변 비교(compare)는 에이전트를 2개 이상 선택해야 합니다.")

    # Judge 프롬프트(judge_set)는 그 내용을 실제로 쓰는 평가방식을 선택했을 때만 필요하다 —
    # individual(통합/개별 채점 기준), compare(다른 agent 비교 기준), regression_compare
    # (이전 응답 비교도 compare와 같은 기준을 재사용)가 여기 해당한다. 정답지 비교/할루시
    # 네이션/속도/도구일관성은 judge_set 내용을 전혀 참조하지 않으므로 강제하지 않는다.
    needs_judge_set = any(e in evaluations for e in ("individual", "compare", "regression_compare"))
    judge_set = (judge_set or "").strip()
    if needs_judge_set and not judge_set:
        raise ValueError(
            "답변 품질 평가/다른 agent와 비교/이전 응답과 비교는 Judge 프롬프트를 선택해야 합니다."
        )

    query_column = (query_column or "").strip() or None
    expected_answer_column = (expected_answer_column or "").strip() or None
    previous_answer_column = (previous_answer_column or "").strip() or None

    # query/expected_answer/previous_answer는 내부적으로는 항상 이 고정 이름으로
    # 취급된다(하위 파이프라인 전체가 이 이름을 전제로 함) — 데이터셋의 실제 컬럼명이
    # 다르면 여기서 매핑값을 확인만 하고, 실제 리네이밍은 _run_worker가 담당한다.
    if query_column:
        preview = preview_question_set(question_set, n=1)
        if query_column not in preview["columns"]:
            raise ValueError(f"선택한 질문 컬럼이 데이터셋에 없습니다: {query_column}")
    if "expected_match" in evaluations:
        preview = preview_question_set(question_set, n=1)
        col = expected_answer_column or "expected_answer"
        if col not in preview["columns"]:
            raise ValueError(
                f"정답지 비교는 질문 CSV에 정답지로 쓸 컬럼이 있어야 합니다 (지정한 컬럼: {col})."
            )
    if "regression_compare" in evaluations and not baseline_run_id:
        preview = preview_question_set(question_set, n=1)
        col = previous_answer_column or "previous_answer"
        if col not in preview["columns"]:
            raise ValueError(
                f"이전 응답과 비교는 질문 CSV에 이전 응답으로 쓸 컬럼이 있거나(지정한 컬럼: {col}), "
                "기준으로 삼을 이전 실행을 선택해야 합니다."
            )
    if baseline_run_id:
        # 존재 여부와 응답 매칭 가능 여부를 미리 확인 — 잘못된 run_id로 조용히
        # 빈 previous_answer가 되는 것을 방지.
        baseline_lookup = _load_baseline_answers(baseline_run_id)
        if not baseline_lookup:
            raise ValueError(f"선택한 이전 실행({baseline_run_id})에서 재사용할 응답을 찾을 수 없습니다.")

    # 카테고리별 결과(runner.summarize_judged_grouped)에서 그룹핑 기준으로 쓸 수 있는
    # 컬럼을 평가 설정 시점에 최대 3개까지 미리 골라둔다 — 지정하지 않으면(구버전 run
    # 포함) list_groupable_columns()가 데이터셋에서 자동 인식한 전체 후보를 그대로 쓴다.
    group_by_columns = [c.strip() for c in (group_by_columns or []) if c and c.strip()]
    if len(group_by_columns) > 3:
        raise ValueError("카테고리별 결과 필드는 최대 3개까지 선택할 수 있습니다.")
    if group_by_columns:
        preview = preview_question_set(question_set, n=1)
        unknown = [c for c in group_by_columns if c not in preview["columns"]]
        if unknown:
            raise ValueError(f"선택한 카테고리 필드가 데이터셋에 없습니다: {', '.join(unknown)}")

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
        "judge_model": judge_model or "",
        "environment": environment,
        "repeat": repeat,
        "baseline_run_id": baseline_run_id or "",
        "purpose": purpose or "",
        "query_column": query_column or "",
        "expected_answer_column": expected_answer_column or "",
        "previous_answer_column": previous_answer_column or "",
        "group_by_columns": group_by_columns,
        "created_at": ts,
        "created_by": created_by or "",
        "message": "실행 중...",
        "progress": {"done": 0, "total": 0},
    }
    _write_status(session_dir, status)

    t = threading.Thread(
        target=_run_worker,
        args=(session_id, session_dir, agents, question_set, limit, evaluations, repeat, judge_set),
        kwargs={
            "baseline_run_id": baseline_run_id, "judge_model": judge_model or None,
            "query_column": query_column, "expected_answer_column": expected_answer_column,
            "previous_answer_column": previous_answer_column,
        },
        daemon=True,
    )
    _ACTIVE_THREADS[session_id] = t
    t.start()
    return session_id


# ── 샘플 실행 이어서 전체 실행 ───────────────────────────────────────────────────
# "샘플 N건" 실행이 done 상태로 끝난 뒤 "전체로 이어서 실행"을 누르면, 새 평가결과를
# 만들지 않고 같은 run_id/세션 폴더에 그대로 이어서 처리한다 — 이미 처리된 질문은
# 에이전트를 다시 호출하지 않고, 아직 처리되지 않은 나머지 질문만 새로 호출해서
# 같은 responses.csv/perf 결과에 덧붙인다. 결과는 하나의 평가결과로 유지된다.
def continue_run(run_id, limit=None, created_by=""):
    session_dir = _session_dir(run_id)
    status = _read_status(session_dir)
    if status is None:
        raise ValueError(f"run을 찾을 수 없습니다: {run_id}")
    # "running" 상태도 이어서 실행 대상으로 허용한다 — 이 앱은 백그라운드 스레드를
    # 프로세스 메모리에만 들고 있어서, 서버가 재시작되면 진행 중이던 run은 상태만
    # "running"으로 영구히 멈춘 채 남는다(스레드 자체는 이미 죽음). 그 경우에도
    # 지금까지 모은 responses.csv/perf 결과는 그대로 재사용할 수 있어야 한다.
    # 단, 진짜로 살아있는 스레드가 있다면(is_run_stalled이 False) 거부한다 — 그렇지
    # 않으면 이미 실행 중인 스레드와 별개로 두 번째 스레드가 같은 skip_queries
    # 스냅샷을 기준으로 동일한 미처리 질문을 다시 처리해, 그 질문들만 응답이
    # 중복 저장되는 문제가 생긴다(실제로 한 번 발생했던 버그).
    if status.get("state") == "running" and not is_run_stalled(run_id):
        raise ValueError("이미 실행 중입니다 — 중복 실행을 막기 위해 다시 시작할 수 없습니다.")
    if status.get("state") not in ("done", "running", "awaiting_judge", "error"):
        raise ValueError(f"이어서 실행할 수 없는 상태입니다: {status.get('state')}")

    evaluations = status["evaluations"]
    judge_set = status["judge_set"]
    repeat = status.get("repeat", 1)
    question_set = status["question_set"]
    environment = status.get("environment", "prod")
    created_by = created_by or status.get("created_by", "")

    # dev 등 prod 이외 환경의 "{label}@{env}" 그림자 레이블은 AGENTS 딕셔너리에만
    # 존재하는 메모리 상태라, 서버가 재시작되면 사라진다. 원본 레이블로 되돌려
    # resolve_agent_ref로 다시 등록(이미 있으면 그대로 재사용)한다.
    def _base_label(label):
        return label.split("@", 1)[0]

    agents = [resolve_agent_ref(_base_label(a), environment) for a in status["agents"]]
    orig_judge_agent = status.get("judge_agent")
    judge_agent = resolve_agent_ref(_base_label(orig_judge_agent), environment) if orig_judge_agent else agents[0]
    baseline_run_id = status.get("baseline_run_id") or None
    judge_model = status.get("judge_model") or None
    query_column = status.get("query_column") or None
    expected_answer_column = status.get("expected_answer_column") or None
    previous_answer_column = status.get("previous_answer_column") or None

    skip_queries = set()
    preloaded_perf_runs = []

    responses_path = os.path.join(session_dir, "responses.csv")
    if os.path.exists(responses_path):
        skip_queries |= run_mod.load_done_queries(responses_path, key_col="query")

    perf_runs_path = os.path.join(session_dir, "perf", "runs.csv")
    if os.path.exists(perf_runs_path):
        with open(perf_runs_path, newline="", encoding="utf-8-sig") as f:
            # CSV에서 다시 읽으면 전부 문자열이라 save_results()의 statistics 계산이
            # 깨진다 (예: "can't convert type 'str' to numerator/denominator") — 숫자 타입 복원.
            preloaded_perf_runs = [_coerce_perf_row(r) for r in csv.DictReader(f)]
        skip_queries |= {r.get("question", "").strip() for r in preloaded_perf_runs if r.get("question")}

    # 이전(샘플) 실행의 combined_judged.csv는 지우지 않는다 — judge_seq.js/
    # judge_parallel.js가 이 파일에 있는 sort 값을 보고 이미 채점된 항목을
    # 건너뛰는 재개(resume) 로직을 쓰므로, 남겨둬야 새 항목만 이어서 채점된다.
    # (완료 여부 판단은 get_run_result()에서 "행 수 vs 전체 항목 수"로 하므로
    # 이 부분(partial) 파일이 남아있어도 done으로 잘못 표시되지 않는다.)
    rows_dir = os.path.join(session_dir, "rows")
    if os.path.isdir(rows_dir):
        shutil.rmtree(rows_dir)

    status["state"] = "running"
    status["agents"] = agents
    status["judge_agent"] = judge_agent
    status["created_by"] = created_by
    status["message"] = f"이어서 실행 중... (기존 {len(skip_queries)}건 재사용)"
    status["progress"] = {"done": 0, "total": 0, "reused": len(skip_queries)}
    _write_status(session_dir, status)

    t = threading.Thread(
        target=_run_worker,
        args=(run_id, session_dir, agents, question_set, limit, evaluations, repeat, judge_set),
        kwargs={
            "skip_queries": skip_queries,
            "preloaded_perf_runs": preloaded_perf_runs,
            "baseline_run_id": baseline_run_id,
            "judge_model": judge_model,
            "query_column": query_column,
            "expected_answer_column": expected_answer_column,
            "previous_answer_column": previous_answer_column,
        },
        daemon=True,
    )
    _ACTIVE_THREADS[run_id] = t
    t.start()
    return run_id


def _run_worker(session_id, session_dir, agents, question_set, limit, evaluations, repeat, judge_set,
                 skip_queries=None, preloaded_perf_runs=None, baseline_run_id=None, judge_model=None,
                 query_column=None, expected_answer_column=None, previous_answer_column=None):
    skip_queries = skip_queries or set()
    try:
        rows = _load_questions(question_set, limit)

        # 데이터셋의 실제 컬럼명이 query/expected_answer/previous_answer와 다를 수
        # 있어(평가 설정에서 매핑) 하위 파이프라인(make_for_judge.py, judge_seq.js 등)이
        # 전제하는 고정 이름으로 여기서 한 번만 리네이밍한다 — 이후 코드는 전부 그대로.
        if query_column and rows and query_column in rows[0]:
            for row in rows:
                row["query"] = row.get(query_column, "")
        if expected_answer_column and rows and expected_answer_column in rows[0]:
            for row in rows:
                row["expected_answer"] = row.get(expected_answer_column, "")
        if previous_answer_column and rows and previous_answer_column in rows[0]:
            for row in rows:
                row["previous_answer"] = row.get(previous_answer_column, "")

        # 회귀 테스트: 질문 CSV에 previous_answer 컬럼을 직접 준비하는 대신, 이전에
        # 완료된 run을 기준선으로 선택한 경우 그 run의 응답을 질의(query) 텍스트로
        # 매칭해 자동으로 채운다. 매칭 안 되는 질문은 빈 값(해당 항목만 회귀비교 생략).
        if baseline_run_id:
            baseline_lookup = _load_baseline_answers(baseline_run_id)
            query_col = QUERY_COLUMN if QUERY_COLUMN in (rows[0].keys() if rows else []) else "query"
            for row in rows:
                q = (row.get(query_col) or row.get("query", "")).strip()
                row["previous_answer"] = baseline_lookup.get(q, "")

        # 데이터셋의 query 컬럼을 제외한 나머지는 전부 보존한다 — sort/expected_answer/
        # previous_answer뿐 아니라 법령/유형/category처럼 채점과 무관한 분류용 컬럼도
        # make_for_judge.py의 extra_cols 메커니즘을 타고 combined_judged.csv까지 흘러가야
        # "카테고리별 결과" breakdown(runner.summarize_judged_grouped)이 그 값을 쓸 수 있다.
        # 원본 컬럼명이 표준 이름과 실제로 다를 때만 제외한다 — 그렇지 않으면(예: 이미
        # expected_answer라는 이름을 그대로 선택한 경우) 표준 컬럼 자체가 extra_cols에서
        # 빠져 responses.csv에서 사라지는 문제가 생긴다.
        mapped_originals = {
            col for col, canonical in (
                (query_column, "query"),
                (expected_answer_column, "expected_answer"),
                (previous_answer_column, "previous_answer"),
            ) if col and col != canonical
        }
        query_cols = {QUERY_COLUMN, "query"} | mapped_originals
        extra_cols = [c for c in (rows[0].keys() if rows else []) if c not in query_cols]
        pairs = [(row, (row.get(QUERY_COLUMN) or row.get("query", "")).strip()) for row in rows]
        pairs = [(row, q) for row, q in pairs if q]
        pairs = [(row, q) for row, q in pairs if q not in skip_queries]
        total = len(pairs)

        need_judge = (
            ("individual" in evaluations) or ("compare" in evaluations)
            or ("expected_match" in evaluations) or ("regression_compare" in evaluations)
            or ("hallucination_check" in evaluations)
        )
        need_speed = ("speed" in evaluations) or ("tool_consistency" in evaluations)

        responses_path = os.path.join(session_dir, "responses.csv")
        resp_cols = []
        for label in agents:
            resp_cols += [f"{label}_response", f"{label}_tools", f"{label}_tool_results", f"{label}_usage_token", f"{label}_subagent_responses"]
        base_cols = extra_cols + ["query"]

        all_perf_runs = list(preloaded_perf_runs or [])

        for i, (row, query) in enumerate(pairs, start=1):
            if need_judge:
                agent_results = run_mod.call_agents_parallel(agents, query)
                resp_row = {c: row.get(c, "") for c in extra_cols}
                resp_row["query"] = query
                for r in agent_results:
                    resp_row[f"{r['label']}_response"] = r["response"]
                    resp_row[f"{r['label']}_tools"] = run_mod.format_tools(r["tools_detail"])
                    # 할루시네이션 평가(hallucination_check)가 응답 텍스트와 대조할
                    # 실제 도구 조회 원문 — expected_match와 달리 데이터셋이 아니라
                    # 이번 실행에서 에이전트가 실제로 받은 도구 결과에서 나온다.
                    resp_row[f"{r['label']}_tool_results"] = run_mod.format_tool_results(r["tools_detail"])
                    # 각 서브에이전트(팀리더 등)가 자신의 작업을 마치며 낸 요약문 — 도구
                    # 원문과 달리 서브에이전트 자신이 이미 한 차례 해석/종합한 결과라,
                    # 오케스트레이터의 최종 응답과 다른 결론을 냈는지 대조하는 데 쓸 수 있다.
                    resp_row[f"{r['label']}_subagent_responses"] = run_mod.format_subagent_responses(r.get("subagent_details"))
                    # foundation API가 아직 비용/토큰 사용량을 제공하지 않아 항상 빈 값이다 —
                    # 지원이 시작되면 run.py의 usage 캡처만으로 여기 자동 반영된다 (에이전트
                    # 응답 비용은 judge 채점에 쓰인 Claude 모델 비용과는 별개로 이 컬럼에 쌓인다).
                    resp_row[f"{r['label']}_usage_token"] = json.dumps(r.get("usage")) if r.get("usage") else ""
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
            status["progress"] = {"done": i, "total": total, "reused": len(skip_queries)}
            _write_status(session_dir, status)

        if need_speed and all_perf_runs:
            perf_dir = Path(session_dir) / "perf"
            perf_mod.save_results(all_perf_runs, perf_dir)

        if need_judge:
            if not judge_model:
                active_model = judge_models_store.get_active()
                judge_model = active_model["model"] if active_model else "haiku"
            mfj_mod.make_for_judge(
                responses_path,
                os.path.join(session_dir, "for_judge.json"),
                judge_set,
                expected_match=("expected_match" in evaluations),
                regression_compare=("regression_compare" in evaluations),
                hallucination_check=("hallucination_check" in evaluations),
                judge_model=judge_model,
                individual_enabled=("individual" in evaluations),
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
DOWNLOADABLE_FILES = ("responses.csv", "combined_judged.csv", "for_judge.json", "perf/runs.csv", "perf/summary.csv")


def resolve_download_path(session_id, filename):
    if filename not in DOWNLOADABLE_FILES:
        raise ValueError(f"다운로드할 수 없는 파일입니다: {filename}")
    session_dir = _session_dir(session_id)
    path = os.path.join(session_dir, filename)
    if not os.path.isfile(path):
        raise ValueError(f"파일을 찾을 수 없습니다: {filename}")
    return path


def _read_csv(path):
    if not os.path.exists(path):
        return None
    with open(path, newline="", encoding="utf-8-sig") as f:
        return list(csv.DictReader(f))


def is_run_stalled(run_id):
    """status.json이 "running"이라고 해도, 이 프로세스가 실제로 그 워커 스레드를
    띄운 적이 없거나(다른 프로세스에서 시작됨) 이미 죽었으면(서버 재시작 등) 실제로는
    멈춰 있는 것이다. status.json만으로는 이걸 구분할 수 없어서 _ACTIVE_THREADS로
    실제 스레드 생존 여부를 확인한다."""
    t = _ACTIVE_THREADS.get(run_id)
    return t is None or not t.is_alive()


# ── Judge 응답 비용 (이 평가를 채점한 Claude judge 모델 자체의 비용 — 에이전트 응답
# 비용(_summarize_agent_cost)과는 완전히 별개) ──────────────────────────────────────
# judge_seq.js/judge_parallel.js는 Claude Code 워크플로우로 실행되므로, 총 토큰
# 사용량은 그 워크플로우를 실행한 오케스트레이터(Claude Code 세션)만 완료 시점에
# 알 수 있다 — 워크플로우 스크립트 자신은 자기 실행의 누적 토큰량을 조회할 방법이
# 없다. 그래서 judge 실행이 끝난 뒤, 그 실행을 수행한 세션이 이 함수를 호출해
# 사용량을 기록하는 방식으로 동작한다 (judge 실행 자체가 웹앱 밖 워크플로우이듯,
# 비용 기록도 웹앱이 자동으로 계측할 수 없는 부분).
JUDGE_MODEL_PRICE_PER_1M = {
    # (input, output) 달러/1M 토큰 — Claude API 스킬 참고 (모델 변경 시 갱신)
    "haiku": (1.00, 5.00),
    "sonnet": (3.00, 15.00),
    "opus": (5.00, 25.00),
    "fable": (10.00, 50.00),
}
# 프롬프트 캐싱 배율(Anthropic 표준) — 5분 캐시 기준. base_input 단가에 곱해서 사용.
CACHE_WRITE_MULTIPLIER = 1.25
CACHE_READ_MULTIPLIER = 0.10


def save_judge_cost(run_id, tokens=None, usage=None, model="haiku", duration_ms=None,
                     agent_count=None, updated_by="", note=""):
    """judge_cost.json에 기록. 두 가지 입력 방식을 지원한다:
    - usage={"input_tokens":.., "cache_creation_input_tokens":.., "cache_read_input_tokens":..,
      "output_tokens":..}: 서브에이전트 트랜스크립트 합산치 — 캐시 단가까지 반영한 정확한
      단일 금액(estimate_usd)을 계산한다. 가능하면 이 방식을 쓴다.
    - tokens=<정수>: 워크플로우 완료 알림의 뭉뚱그린 합산 토큰량만 있을 때의 fallback —
      입력/출력 단가 사이의 범위(estimate_low_usd~estimate_high_usd)로만 추정한다.
    """
    session_dir = _session_dir(run_id)
    if not os.path.isdir(session_dir):
        raise ValueError(f"실행을 찾을 수 없습니다: {run_id}")
    in_price, out_price = JUDGE_MODEL_PRICE_PER_1M.get(model, JUDGE_MODEL_PRICE_PER_1M["haiku"])

    record = {
        "model": model,
        "duration_ms": duration_ms,
        "agent_count": agent_count,
        "updated_by": updated_by or "",
        "updated_at": datetime.now().isoformat(timespec="seconds"),
    }

    if usage:
        cache_write_price = in_price * CACHE_WRITE_MULTIPLIER
        cache_read_price = in_price * CACHE_READ_MULTIPLIER
        in_tok = usage.get("input_tokens", 0)
        cw_tok = usage.get("cache_creation_input_tokens", 0)
        cr_tok = usage.get("cache_read_input_tokens", 0)
        out_tok = usage.get("output_tokens", 0)
        cost = (
            in_tok / 1_000_000 * in_price
            + cw_tok / 1_000_000 * cache_write_price
            + cr_tok / 1_000_000 * cache_read_price
            + out_tok / 1_000_000 * out_price
        )
        record.update({
            "tokens": in_tok + cw_tok + cr_tok + out_tok,
            "usage": {
                "input_tokens": in_tok,
                "cache_creation_input_tokens": cw_tok,
                "cache_read_input_tokens": cr_tok,
                "output_tokens": out_tok,
            },
            "estimate_usd": round(cost, 4),
            "note": note or (
                f"서브에이전트 트랜스크립트({agent_count or '?'}개 에이전트) 실제 usage 합산 기준 정확한 값 — "
                f"입력/캐시라이트({CACHE_WRITE_MULTIPLIER}x)/캐시리드({CACHE_READ_MULTIPLIER}x)/출력 단가를 각각 반영."
            ),
        })
    else:
        record.update({
            "tokens": tokens,
            # 워크플로우 완료 알림에는 입력/출력 토큰 구분 없이 합산된 토큰량만 제공되므로,
            # 실제 비용은 이 두 극단(전부 입력 vs 전부 출력) 사이 어딘가다 — 정확한 값이
            # 아니라 범위임을 명확히 밝힌다.
            "estimate_low_usd": round(tokens / 1_000_000 * in_price, 2),
            "estimate_high_usd": round(tokens / 1_000_000 * out_price, 2),
            "note": note or "워크플로우 완료 알림의 합산 토큰량 기준 추정치 — 입력/출력 토큰 구분이 없어 범위로 표시합니다.",
        })

    with open(os.path.join(session_dir, "judge_cost.json"), "w", encoding="utf-8") as f:
        json.dump(record, f, ensure_ascii=False, indent=2)
    return record


# ── 평가자 총평 (사람이 직접 입력하는 코멘트 — LLM 총평과 별개) ────────────────────────
def save_reviewer_comment(run_id, text, updated_by=""):
    session_dir = _session_dir(run_id)
    if not os.path.isdir(session_dir):
        raise ValueError(f"실행을 찾을 수 없습니다: {run_id}")
    record = {"text": text, "updated_by": updated_by or "", "updated_at": datetime.now().isoformat(timespec="seconds")}
    with open(os.path.join(session_dir, "reviewer_comment.json"), "w", encoding="utf-8") as f:
        json.dump(record, f, ensure_ascii=False, indent=2)
    return record


def _refresh_awaiting_judge_state(session_dir, status):
    """awaiting_judge 상태였다면 combined_judged.csv 진행 상황을 재확인한다.
    judge_seq.js/judge_parallel.js가 매 항목 즉시 append하는 방식이라, 파일이
    "존재"하는 것만으로는 완료를 의미하지 않는다 — 중간에 끊기면(한도 등) 일부
    행만 있는 상태로 남을 수 있으므로, 실제 행 수를 for_judge.json의 전체 항목
    수와 비교해서 전부 채점됐을 때만 done으로 전환한다. get_run_result()(상세
    화면)뿐 아니라 list_runs()(목록 화면)에서도 호출해야, judge가 있는 실행은
    목록에서도 judge까지 끝난 뒤에야 "완료"로 보인다."""
    if status.get("state") != "awaiting_judge":
        return status
    combined_path = os.path.join(session_dir, "combined_judged.csv")
    for_judge_path = os.path.join(session_dir, "for_judge.json")
    if os.path.exists(combined_path):
        judged_rows = _read_csv(combined_path) or []
        expected_total = None
        if os.path.exists(for_judge_path):
            with open(for_judge_path, encoding="utf-8") as f:
                expected_total = len(json.load(f).get("items", []))
        if expected_total is None or len(judged_rows) >= expected_total:
            status["state"] = "done"
            status["message"] = "완료 (judge 결과 반영됨)"
        else:
            status["message"] = f"judge 채점 중... ({len(judged_rows)}/{expected_total}건 — 세션 한도 등으로 중단되면 재실행 시 이어서 처리됨)"
            status["judge_progress"] = {"done": len(judged_rows), "total": expected_total}
        _write_status(session_dir, status)
    return status


def get_run_result(session_id):
    session_dir = _session_dir(session_id)
    status = _read_status(session_dir)
    if status is None:
        return None

    if status.get("state") == "running" and is_run_stalled(session_id):
        status["stalled"] = True

    status = _refresh_awaiting_judge_state(session_dir, status)

    result = {"status": status}

    # 평가 정보 표에서 데이터셋 링크 앞에 "전체 질문 몇 건"인지 보여주기 위함 —
    # limit을 적용하지 않은 데이터셋 원본 행 수(이번 실행에서 실제 처리한 건수와는
    # 다를 수 있음: limit/샘플/이어서 실행으로 일부만 처리했을 수 있으므로).
    question_set = status.get("question_set")
    if question_set:
        try:
            result["question_total"] = len(_load_questions(question_set, None))
        except Exception:
            pass

    reviewer_comment_path = os.path.join(session_dir, "reviewer_comment.json")
    if os.path.exists(reviewer_comment_path):
        with open(reviewer_comment_path, encoding="utf-8") as f:
            result["reviewer_comment"] = json.load(f)

    judge_cost_path = os.path.join(session_dir, "judge_cost.json")
    if os.path.exists(judge_cost_path):
        with open(judge_cost_path, encoding="utf-8") as f:
            result["judge_cost_summary"] = json.load(f)

    responses = _read_csv(os.path.join(session_dir, "responses.csv"))
    if responses is not None:
        result["responses"] = responses
        result["agent_cost_summary"] = _summarize_agent_cost(responses, status.get("agents", []))

    combined = _read_csv(os.path.join(session_dir, "combined_judged.csv"))
    if combined is not None:
        result["judged"] = combined
        summary = _summarize_judged(combined, status.get("judge_set", ""), status.get("agents", []))
        if summary is not None:
            commentary_path = os.path.join(session_dir, "judge_commentary.json")
            if os.path.exists(commentary_path):
                with open(commentary_path, encoding="utf-8") as f:
                    summary["llm_commentary"] = json.load(f)
        result["judged_summary"] = summary

    perf_summary_dir = os.path.join(session_dir, "perf")
    if os.path.isdir(perf_summary_dir):
        summary_path = os.path.join(perf_summary_dir, "summary.csv")
        runs_path = os.path.join(perf_summary_dir, "runs.csv")
        runs = _read_csv(runs_path)
        if runs is not None:
            result["perf_runs"] = runs
            perf_groups = _summarize_perf(runs)
            result["perf_groups"] = perf_groups
            perf_summary = _summarize_perf_overall(perf_groups)
            if perf_summary is not None:
                perf_commentary_path = os.path.join(session_dir, "perf_commentary.json")
                if os.path.exists(perf_commentary_path):
                    with open(perf_commentary_path, encoding="utf-8") as f:
                        perf_summary["llm_commentary"] = json.load(f)
            result["perf_summary"] = perf_summary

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


def _summarize_agent_cost(responses_rows, agents):
    """평가 대상 에이전트 자신이 질문에 답하는 데 든 비용(토큰/원화) — judge 채점 비용과는
    완전히 별개의 지표다. judge 비용은 이 평가를 수행하는 Claude Code judge 모델(Haiku 등)의
    비용이고, 여기서 다루는 건 foundation.zent.kr의 에이전트가 답변을 생성하며 쓴 비용이다.

    foundation API가 아직 사용량/비용 정보를 내려주지 않아(run.py의 call_agent 참고),
    현재는 항상 "측정 불가" 상태를 반환한다 — API 지원이 시작되면 {label}_usage_token 컬럼에
    실제 값이 쌓이고, 이 함수가 자동으로 합산해 반영한다 (코드 추가 변경 불필요)."""
    if not responses_rows or not agents:
        return {"available": False, "note": "에이전트 응답이 없습니다.", "per_agent": {}}

    usage_cols = [f"{label}_usage_token" for label in agents if f"{label}_usage_token" in responses_rows[0]]
    if not usage_cols:
        return {
            "available": False,
            "note": "foundation API가 아직 토큰/비용 사용량을 제공하지 않습니다 — 지원이 시작되면 이 섹션에 자동으로 표시됩니다.",
            "per_agent": {},
        }

    per_agent = {}
    any_data = False
    for label in agents:
        col = f"{label}_usage_token"
        if col not in responses_rows[0]:
            continue
        total_calls = 0
        priced_calls = 0
        usage_sum = {}
        for r in responses_rows:
            raw = (r.get(col) or "").strip()
            if not raw:
                continue
            total_calls += 1
            try:
                u = json.loads(raw)
            except (TypeError, ValueError):
                continue
            if not isinstance(u, dict) or not u:
                continue
            priced_calls += 1
            any_data = True
            for k, v in u.items():
                if isinstance(v, (int, float)):
                    usage_sum[k] = usage_sum.get(k, 0) + v
        per_agent[label] = {"priced_calls": priced_calls, "total_calls": total_calls, "usage_sum": usage_sum}

    if not any_data:
        return {
            "available": False,
            "note": "foundation API가 아직 토큰/비용 사용량을 제공하지 않습니다 — 지원이 시작되면 이 섹션에 자동으로 표시됩니다.",
            "per_agent": {},
        }
    return {"available": True, "note": "", "per_agent": per_agent}


def _summarize_perf_overall(perf_groups):
    """질문별 속도/도구 일관성 결과(perf_groups)를 전체 집계 + 저성능 사례 목록으로 요약한다.
    추가 LLM 호출 없이 이미 계산된 값만 재사용한다."""
    if not perf_groups:
        return None

    n = len(perf_groups)
    avg_elapsed = round(sum(g["elapsed_avg"] for g in perf_groups) / n, 2)
    avg_median_elapsed = round(sum(g["elapsed_median"] for g in perf_groups) / n, 2)
    consistency_vals = [g["tool_consistency_rate"] for g in perf_groups if g.get("tool_consistency_rate") is not None]
    avg_consistency = round(sum(consistency_vals) / len(consistency_vals), 1) if consistency_vals else None
    success_vals = [g["tool_success_rate"] for g in perf_groups if g.get("tool_success_rate") is not None]
    avg_success = round(sum(success_vals) / len(success_vals), 1) if success_vals else None
    run_counts = {g.get("run_count") for g in perf_groups if g.get("run_count") is not None}
    single_run_only = run_counts == {1}

    slowest = sorted(perf_groups, key=lambda g: -g["elapsed_avg"])[:5]
    least_consistent = sorted(
        [g for g in perf_groups if g.get("tool_consistency_rate") is not None],
        key=lambda g: g["tool_consistency_rate"],
    )[:5]
    low_success = sorted(
        [g for g in perf_groups if g.get("tool_success_rate") is not None and g["tool_success_rate"] < 100],
        key=lambda g: g["tool_success_rate"],
    )[:5]

    summary_lines = [
        f"평균 응답시간 {avg_elapsed}초 (중위값 평균 {avg_median_elapsed}초), 질문 {n}건 기준.",
    ]
    if avg_consistency is not None:
        note = " (반복 1회뿐이라 정의상 항상 100% — 참고용)" if single_run_only and avg_consistency == 100 else ""
        summary_lines.append(f"도구 사용 일관성 평균 {avg_consistency}%{note} (반복 실행 시 매번 동일한 도구 조합을 사용한 비율).")
    if avg_success is not None:
        summary_lines.append(f"도구 호출 성공률 평균 {avg_success}%.")

    return {
        "total_questions": n,
        "avg_elapsed": avg_elapsed,
        "avg_median_elapsed": avg_median_elapsed,
        "single_run_only": single_run_only,
        "avg_tool_consistency_rate": avg_consistency,
        "avg_tool_success_rate": avg_success,
        "summary_lines": summary_lines,
        "slowest": [
            {"question": (g["question"] or "")[:80], "elapsed_avg": g["elapsed_avg"], "elapsed_median": g["elapsed_median"]}
            for g in slowest
        ],
        "least_consistent": [
            {
                "question": (g["question"] or "")[:80],
                "tool_consistency_rate": g["tool_consistency_rate"],
                "tools_always": g.get("tools_always", ""),
                "tools_sometimes": g.get("tools_sometimes", ""),
            }
            for g in least_consistent
        ],
        "low_success": [
            {"question": (g["question"] or "")[:80], "tool_success_rate": g["tool_success_rate"]}
            for g in low_success
        ],
    }


def _num(v):
    try:
        if v in (None, ""):
            return None
        return float(v)
    except (TypeError, ValueError):
        return None


# 저점 comment들에서 반복되는 문구를 뽑아내기 위한 불용어(추가 LLM 호출 없이 키워드
# 빈도만으로 "가장 많이 지적된 문제"를 근사한다 — 통계/형태소 분석기 없이도 comment가
# 격식체 명사구 위주라 공백 분리만으로 꽤 쓸만한 신호를 얻을 수 있다).
_ISSUE_STOPWORDS = {
    "있습니다", "합니다", "했습니다", "됩니다", "습니다", "것으로", "경우", "위해", "대해",
    "않았", "않아", "하지", "하는", "했으며", "되어", "되며", "부분", "내용", "질의", "응답",
    "답변", "등을", "등의", "등이", "전혀", "다소", "일부", "해당", "정보", "제공", "포함",
    "반영", "설명", "명시", "언급", "확인", "판단", "근거", "기준", "관련", "때문", "그러나",
    "하여", "하고", "에서", "으로", "에게", "에는", "에도", "것이", "것은", "것을", "것과",
}


def _tokenize_ko(text):
    tokens = re.findall(r"[가-힣A-Za-z0-9]+", text or "")
    return [t for t in tokens if len(t) >= 2 and t not in _ISSUE_STOPWORDS]


def _common_issue_phrases(rows, score_cols, low_threshold=2, top_n=6):
    """저점(score <= low_threshold) comment들에서 반복되는 2단어 문구(부족하면 단어)를
    빈도순으로 뽑아 "가장 많이 지적된 문제"의 근사치로 제공한다."""
    bigram_counts = Counter()
    bigram_example = {}
    word_counts = Counter()

    for r in rows:
        for key in score_cols:
            score = _num(r.get(f"{key}_score"))
            comment = (r.get(f"{key}_comment") or "").strip()
            if score is None or score > low_threshold or not comment:
                continue
            tokens = _tokenize_ko(comment)
            word_counts.update(tokens)
            for a, b in zip(tokens, tokens[1:]):
                phrase = f"{a} {b}"
                bigram_counts[phrase] += 1
                bigram_example.setdefault(phrase, {"query": (r.get("query") or "")[:60], "criterion": key})

    top_bigrams = [(p, c) for p, c in bigram_counts.most_common(20) if c >= 2][:top_n]
    if top_bigrams:
        return [
            {"phrase": p, "count": c, **bigram_example.get(p, {"query": "", "criterion": ""})}
            for p, c in top_bigrams
        ]

    # 반복되는 2단어 문구가 없으면(표본이 적을 때) 단어 단위로 대체
    top_words = [(w, c) for w, c in word_counts.most_common(20) if c >= 2][:top_n]
    return [{"phrase": w, "count": c, "query": "", "criterion": ""} for w, c in top_words]


def _summarize_expected_match(rows, expected_vals, expected_avg):
    """정답지(expected_answer) 비교 평가(expected_match) 결과를 요약한다. 추가 LLM 호출 없이
    expected_match_score/expected_match_comment 값만으로 분포·최저점 사례·총평 문장을 만든다."""
    if not expected_vals:
        return None

    distribution = {str(s): 0 for s in range(1, 6)}
    for v in expected_vals:
        bucket = str(max(1, min(5, round(v))))
        distribution[bucket] += 1
    total = len(expected_vals)
    full_match = distribution.get("5", 0)
    low_match = distribution.get("1", 0) + distribution.get("2", 0)

    lines = [
        f"정답지 부합도 평균 {expected_avg} / 5 ({total}건 채점).",
        f"완전 일치(5점) {full_match}건 ({round(full_match / total * 100)}%), "
        f"낮은 부합(1~2점) {low_match}건 ({round(low_match / total * 100)}%).",
    ]

    candidates = []
    for r in rows:
        v = _num(r.get("expected_match_score"))
        if v is None:
            continue
        candidates.append((v, r))
    candidates.sort(key=lambda t: t[0])

    lowest = []
    for v, r in candidates[:5]:
        lowest.append({
            "query": (r.get("query") or "")[:60],
            "score": v,
            "expected": (r.get("expected") or "")[:150],
            "comment": (r.get("expected_match_comment") or "")[:200],
        })

    return {
        "avg": expected_avg,
        "total": total,
        "distribution": distribution,
        "full_match_count": full_match,
        "low_match_count": low_match,
        "summary_lines": lines,
        "lowest": lowest,
    }


def _summarize_hallucination_check(rows, hall_vals, hall_avg):
    """할루시네이션 평가(hallucination_check) 결과를 요약한다. expected_match와 달리
    "정답"이 아니라 실제 도구 조회 원문에 근거했는지를 채점한 값이다 — hallucination_score
    가 낮을수록(근거 없는 진술이 많을수록) 문제가 크다는 뜻이므로 저점 사례를 우선 노출한다."""
    if not hall_vals:
        return None

    distribution = {str(s): 0 for s in range(1, 6)}
    for v in hall_vals:
        bucket = str(max(1, min(5, round(v))))
        distribution[bucket] += 1
    total = len(hall_vals)
    grounded = distribution.get("5", 0)
    suspect = distribution.get("1", 0) + distribution.get("2", 0)

    lines = [
        f"도구 근거 부합도 평균 {hall_avg} / 5 ({total}건 채점).",
        f"완전 근거함(5점) {grounded}건 ({round(grounded / total * 100)}%), "
        f"할루시네이션 의심(1~2점) {suspect}건 ({round(suspect / total * 100)}%).",
    ]

    candidates = []
    for r in rows:
        v = _num(r.get("hallucination_score"))
        if v is None:
            continue
        candidates.append((v, r))
    candidates.sort(key=lambda t: t[0])

    lowest = []
    for v, r in candidates[:5]:
        lowest.append({
            "query": (r.get("query") or "")[:60],
            "score": v,
            "comment": (r.get("hallucination_comment") or "")[:200],
            "reference": (r.get("hallucination_reference") or "")[:200],
        })

    return {
        "avg": hall_avg,
        "total": total,
        "distribution": distribution,
        "grounded_count": grounded,
        "suspect_count": suspect,
        "summary_lines": lines,
        "lowest": lowest,
    }


def _summarize_judged(rows, judge_set, agents):
    """LLM-judge 채점 결과(combined_judged.csv)를 항목별 평균/가중치, 비교 승패,
    약점 항목(최저 점수 근거 comment 재사용) 등으로 요약한다. 추가 LLM 호출 없이
    이미 채점된 값만으로 즉시 계산한다."""
    if not rows:
        return None

    # judge_set의 가중치 정의(있으면) 가져오기 — 없으면 균등 가중치로 대체
    weights = {}
    try:
        rec = judge_prompts_store.get(judge_set)
        if rec and rec.get("individual"):
            first = rec["individual"][0]
            weights = first.get("weights") or {}
            if not weights and "weight" in first:
                weights = {j["key"]: j.get("weight", 0) for j in rec["individual"]}
    except Exception:
        weights = {}

    score_cols = [
        c[:-len("_score")] for c in rows[0].keys()
        if c.endswith("_score") and c not in ("expected_match_score", "hallucination_score")
    ]

    criteria = []
    for key in score_cols:
        vals = [v for v in (_num(r.get(f"{key}_score")) for r in rows) if v is not None]
        if not vals:
            continue
        avg = round(sum(vals) / len(vals), 2)
        weight = weights.get(key, 0)
        criteria.append({"key": key, "avg": avg, "weight": weight, "n": len(vals)})
    criteria.sort(key=lambda c: -c["weight"])

    weighted_vals = [v for v in (_num(r.get("weighted_total")) for r in rows) if v is not None]
    weighted_avg = round(sum(weighted_vals) / len(weighted_vals), 2) if weighted_vals else None

    # judge가 승자 라벨을 "에이전트: a146"처럼 접두어를 붙여 돌려주는 경우가 간혹 있다
    # (compare 프롬프트가 정확한 라벨만 답하라고 해도 100% 지켜지지 않음) — 알려진
    # 라벨(에이전트들 + "이전_응답") 중 하나가 문자열에 포함되어 있으면 그 라벨로 정규화해서
    # 승패 집계가 엉뚱하게 쪼개지지 않도록 한다.
    known_labels = list(agents) + ["이전_응답"]

    def _normalize_winner(w):
        w = w.strip()
        if w in known_labels:
            return w
        for label in known_labels:
            if label and label in w:
                return label
        return w

    def _winner_counts(col):
        counts = {}
        for r in rows:
            w = (r.get(col) or "").strip()
            if w:
                w = _normalize_winner(w)
                counts[w] = counts.get(w, 0) + 1
        return counts

    compare_counts = _winner_counts("compare_winner") if "compare_winner" in rows[0] else {}
    prev_counts = _winner_counts("prev_compare_winner") if "prev_compare_winner" in rows[0] else {}

    def _win_rate_text(counts):
        """{label: count} 승수 딕셔너리를 "label 건수(비율%)" 형태의 확정 문장으로 미리
        만들어둔다 — LLM이 직접 비율을 계산/서술하다 라벨과 숫자를 뒤바꾸는 오류를 방지."""
        total = sum(counts.values())
        if not total:
            return ""
        parts = [f"{label} {n}건({round(n / total * 100, 1)}%)" for label, n in sorted(counts.items(), key=lambda kv: -kv[1])]
        return ", ".join(parts) + f" (총 {total}건)"

    compare_summary_text = _win_rate_text(compare_counts)
    prev_compare_summary_text = _win_rate_text(prev_counts)

    def _loss_examples(winner_col, analysis_col, loser_label, top_n=5):
        """winner_col 값이 loser_label인 행(= 그쪽이 더 낫다고 판정된 사례)을 실제
        judge 비교분석 코멘트와 함께 뽑는다 — "이전 응답/다른 agent가 더 나은 사례"용."""
        out = []
        for r in rows:
            raw_w = (r.get(winner_col) or "").strip()
            if raw_w and _normalize_winner(raw_w) == loser_label:
                out.append({
                    "query": (r.get("query") or "")[:80],
                    "winner": loser_label,
                    "analysis": (r.get(analysis_col) or "")[:300],
                })
                if len(out) >= top_n:
                    break
        return out

    primary_label = agents[0] if agents else None
    prev_losses = _loss_examples("prev_compare_winner", "prev_compare_analysis", "이전_응답") \
        if "prev_compare_winner" in rows[0] else []
    compare_losses = []
    if "compare_winner" in rows[0] and primary_label:
        other_winners = {w for w in compare_counts if w and w != primary_label}
        for label in other_winners:
            compare_losses.extend(_loss_examples("compare_winner", "compare_analysis", label))

    expected_vals = [v for v in (_num(r.get("expected_match_score")) for r in rows) if v is not None]
    expected_avg = round(sum(expected_vals) / len(expected_vals), 2) if expected_vals else None
    expected_summary = _summarize_expected_match(rows, expected_vals, expected_avg)

    hallucination_vals = [v for v in (_num(r.get("hallucination_score")) for r in rows) if v is not None]
    hallucination_avg = round(sum(hallucination_vals) / len(hallucination_vals), 2) if hallucination_vals else None
    hallucination_summary = _summarize_hallucination_check(rows, hallucination_vals, hallucination_avg)

    # 도구 미사용 건수 (대표 에이전트 기준)
    primary = agents[0] if agents else None
    tools_col = f"{primary}_tools" if primary else None
    no_tool_count = None
    if tools_col and tools_col in rows[0]:
        no_tool_count = sum(1 for r in rows if not (r.get(tools_col) or "").strip())

    # 강점: 가중치가 가장 큰 축 중 평균이 가장 높은 것 / 약점: 평균이 가장 낮은 축
    strengths = []
    weaknesses_items = []
    if criteria:
        best = max(criteria, key=lambda c: c["avg"])
        worst = min(criteria, key=lambda c: c["avg"])
        strengths.append(f"{best['key']} 항목이 평균 {best['avg']}점으로 가장 우수합니다.")
        if worst["key"] != best["key"]:
            strengths.append(f"{worst['key']} 항목은 평균 {worst['avg']}점으로 상대적으로 개선 여지가 있습니다.")

        # 약점 상세: worst 축의 점수가 낮은 상위 5건을 실제 judge comment와 함께 제시
        worst_key = worst["key"]
        candidates = []
        for r in rows:
            v = _num(r.get(f"{worst_key}_score"))
            if v is None:
                continue
            candidates.append((v, r))
        candidates.sort(key=lambda t: t[0])
        for v, r in candidates[:5]:
            weaknesses_items.append({
                "query": (r.get("query") or "")[:60],
                "criterion": worst_key,
                "score": v,
                "comment": (r.get(f"{worst_key}_comment") or "")[:200],
            })

    common_issues = _common_issue_phrases(rows, score_cols)

    return {
        "total": len(rows),
        "criteria": criteria,
        "weighted_avg": weighted_avg,
        "compare_counts": compare_counts,
        "prev_compare_counts": prev_counts,
        "compare_summary_text": compare_summary_text,
        "prev_compare_summary_text": prev_compare_summary_text,
        "prev_compare_losses": prev_losses,
        "prev_compare_losses_note": (
            f"위 {len(prev_losses)}건은 예시일 뿐입니다 — 실제 이전_응답 승수는 "
            f"prev_compare_counts.이전_응답 값을 따르십시오." if prev_losses else ""
        ),
        "compare_losses": compare_losses,
        "expected_match_avg": expected_avg,
        "expected_match_summary": expected_summary,
        "hallucination_avg": hallucination_avg,
        "hallucination_summary": hallucination_summary,
        "no_tool_count": no_tool_count,
        "strengths": strengths,
        "weaknesses": weaknesses_items,
        "common_issues": common_issues,
    }


# ── 카테고리별(데이터셋 컬럼 기준) 채점 결과 breakdown ─────────────────────────────
# 데이터셋에 법령/유형처럼 채점과 무관한 분류용 컬럼이 있으면, make_for_judge.py가
# extra_cols로 보존해 combined_judged.csv까지 그대로 흘러온다. 그 컬럼값별로 행을
# 나눠 _summarize_judged를 그대로 재사용하면(추가 LLM 호출 없이) 그룹별 요약이 나온다.
_JUDGED_NON_GROUP_COLS = {
    "sort", "query", "expected", "weighted_total",
    "compare_winner", "compare_analysis",
    "expected_match_score", "expected_match_comment",
    "prev_compare_winner", "prev_compare_analysis",
    "hallucination_score", "hallucination_comment",
}


def list_groupable_columns(run_id):
    """카테고리별 결과의 그룹핑 기준 컬럼 후보를 돌려준다. 평가 설정 시점에
    group_by_columns를 미리 골라뒀다면(최대 3개) 그 목록만 그대로 돌려주고 — 그래야
    "결과서에 그 필드로만 선택하게" 한 의도대로 다른 컬럼은 아예 선택지에 나타나지
    않는다 — 지정하지 않은 구버전 run은 combined_judged.csv에서 전부 자동 인식한다."""
    session_dir = _session_dir(run_id)
    status = _read_status(session_dir) or {}
    configured = status.get("group_by_columns")
    if configured:
        return list(configured)

    rows = _read_csv(os.path.join(session_dir, "combined_judged.csv"))
    if not rows:
        return []
    agent_cols = set()
    for label in status.get("agents", []):
        agent_cols.update({label, f"{label}_tools", f"{label}_usage_token", f"{label}_tool_results"})
    cols = []
    for c in rows[0].keys():
        if c in _JUDGED_NON_GROUP_COLS or c in agent_cols:
            continue
        if c.endswith("_score") or c.endswith("_comment"):
            continue
        cols.append(c)
    return cols


def summarize_judged_grouped(run_id, group_col):
    """group_col 값별로 combined_judged.csv 행을 나눠, 각 그룹에 대해
    _summarize_judged를 그대로 재사용한 요약(가중평균/criteria/compare 승률/
    expected_match·hallucination 평균/regression 승률)을 반환한다."""
    session_dir = _session_dir(run_id)
    rows = _read_csv(os.path.join(session_dir, "combined_judged.csv"))
    if not rows or group_col not in rows[0]:
        return None
    status = _read_status(session_dir) or {}
    agents = status.get("agents", [])
    judge_set = status.get("judge_set", "")

    buckets = {}
    for r in rows:
        key = (r.get(group_col) or "").strip() or "(미지정)"
        buckets.setdefault(key, []).append(r)

    groups = {}
    for key, grp_rows in sorted(buckets.items(), key=lambda kv: -len(kv[1])):
        sm = _summarize_judged(grp_rows, judge_set, agents)
        if sm is None:
            continue
        groups[key] = {
            "total": sm["total"],
            "weighted_avg": sm["weighted_avg"],
            "criteria": sm["criteria"],
            "compare_counts": sm["compare_counts"],
            "prev_compare_counts": sm["prev_compare_counts"],
            "expected_match_avg": sm["expected_match_avg"],
            "hallucination_avg": sm["hallucination_avg"],
        }

    return {"column": group_col, "groups": groups}

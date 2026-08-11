"""
에이전트 연동(커넥터) 레지스트리
================================
foundation.zent.kr 소속이 아닌, 다른 API 규격을 쓰는 에이전트를 평가 대상으로 등록할 때
쓴다. config.AGENTS는 foundation.zent.kr의 SSE 이벤트 규격(type/tool_name/result 등)이
고정이라는 전제로 짜여 있어(run.py의 call_agent 참고), 다른 API를 그대로 붙일 수 없다.
이 store는 그 대신 "이 커넥터의 응답에서 무엇이 최종 답변 텍스트이고 무엇이 도구
호출/결과인지"를 사람이 매핑해서 저장해두는 곳이다 — 실제 파싱은 run.py의
call_agent_via_connector()가 이 매핑을 읽어 수행한다.

응답 방식(response_mode)은 두 가지를 지원한다:
  - "sse": foundation.zent.kr처럼 `data: {...}` 줄이 여러 번 오는 스트림. 각 이벤트의
    "타입 필드 이름"과 "타입별 필드 이름"을 매핑한다.
  - "json": 스트리밍 없이 한 번의 JSON 응답으로 끝나는 방식. 점(.) 경로로 값 위치를
    지정한다 (예: "response.text", 배열 안의 항목은 "tool_calls[].name").

API 키/토큰은 judge_models_store.py와 동일한 패턴으로 평문 저장하되(로컬 전용 도구),
목록/조회 응답에는 마스킹된 값만 노출한다.
"""

import json
import os
import re
from datetime import datetime

_DATA_PATH = os.path.join(os.path.dirname(os.path.abspath(__file__)), "agent_connectors.json")

RESPONSE_MODES = ("sse", "json")

_SSE_DEFAULTS = {
    "sse_type_field": "type",
    "sse_response_type_value": "response",
    "sse_response_content_field": "content",
    "sse_complete_type_value": "complete",
    # 도구 호출(tool_call) 이벤트 자체는 파싱하지 않는다 — run.py의 _call_connector_sse는
    # tool_result 이벤트에 도구 이름이 직접 실려온다고 전제한다(foundation.zent.kr도
    # 실제로 그렇다). tool_result에 이름이 없고 tool_call 이벤트와 상관관계로만 알 수
    # 있는 API가 실제로 나오면 그때 이 매핑과 파서를 함께 확장한다.
    "sse_tool_result_type_value": "subagent_tool_result",
    "sse_tool_result_name_field": "tool_name",
    "sse_tool_result_success_field": "success",
    "sse_tool_result_content_field": "result",
}
_JSON_DEFAULTS = {
    "json_response_text_path": "response",
    "json_tool_calls_path": "",
    "json_tool_call_name_field": "name",
    "json_tool_call_success_field": "success",
    "json_tool_call_result_field": "result",
}

DEFAULT_REQUEST_BODY_TEMPLATE = '{"messages":[{"role":"user","content":"{query}"}]}'


def field_defaults(response_mode):
    """response_mode에 맞는 필드 매핑 기본값 사전을 돌려준다 — 저장 전 테스트 호출
    (test_agent_connector)이 아직 store에 없는 draft 설정을 조립할 때도 재사용한다."""
    if response_mode not in RESPONSE_MODES:
        raise ValueError(f"알 수 없는 응답 방식: {response_mode!r} (사용 가능: {', '.join(RESPONSE_MODES)})")
    return dict(_SSE_DEFAULTS if response_mode == "sse" else _JSON_DEFAULTS)


def _now():
    return datetime.now().isoformat(timespec="seconds")


def _load():
    if not os.path.exists(_DATA_PATH):
        return {"connectors": []}
    with open(_DATA_PATH, encoding="utf-8") as f:
        return json.load(f)


def _save(data):
    with open(_DATA_PATH, "w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False, indent=2)


def _slugify(name):
    s = re.sub(r"[^a-zA-Z0-9_-]+", "-", (name or "").strip().lower()).strip("-")
    return s or "connector"


def _mask_token(token):
    if not token:
        return None
    if len(token) <= 4:
        return "*" * len(token)
    return "*" * (len(token) - 4) + token[-4:]


def _redact(c):
    r = {k: v for k, v in c.items() if k != "token"}
    r["token_masked"] = _mask_token(c.get("token"))
    r["has_token"] = bool(c.get("token"))
    return r


def list_all():
    return [_redact(c) for c in _load()["connectors"]]


def get(connector_id):
    for c in _load()["connectors"]:
        if c["id"] == connector_id:
            return _redact(c)
    return None


def get_raw(connector_id):
    """토큰 원문을 포함한 내부용 조회 — 실제로 API를 호출하는 run.py에서만 쓴다."""
    for c in _load()["connectors"]:
        if c["id"] == connector_id:
            return c
    return None


def create(display_name, url, response_mode, token="", auth_header="Authorization",
           auth_value_template="Bearer {token}", request_body_template=None,
           field_mapping=None, created_by=""):
    display_name = (display_name or "").strip()
    url = (url or "").strip()
    if not display_name or not url:
        raise ValueError("이름과 URL을 모두 입력하세요.")
    if response_mode not in RESPONSE_MODES:
        raise ValueError(f"알 수 없는 응답 방식: {response_mode!r} (사용 가능: {', '.join(RESPONSE_MODES)})")

    data = _load()
    base_slug = _slugify(display_name)
    slug = base_slug
    n = 2
    existing_ids = {c["id"] for c in data["connectors"]}
    while f"conn:{slug}" in existing_ids:
        slug = f"{base_slug}-{n}"
        n += 1
    connector_id = f"conn:{slug}"

    now = _now()
    record = {
        "id": connector_id,
        "display_name": display_name,
        "url": url,
        "auth_header": auth_header or "Authorization",
        "auth_value_template": auth_value_template or "Bearer {token}",
        "token": token or "",
        "request_body_template": request_body_template or DEFAULT_REQUEST_BODY_TEMPLATE,
        "response_mode": response_mode,
        "created_by": created_by or "",
        "created_at": now,
        "updated_by": created_by or "",
        "updated_at": now,
    }
    defaults = field_defaults(response_mode)
    record.update(defaults)
    if field_mapping:
        record.update({k: v for k, v in field_mapping.items() if k in defaults})

    data["connectors"].append(record)
    _save(data)
    return _redact(record)


def update(connector_id, updated_by="", **fields):
    data = _load()
    for c in data["connectors"]:
        if c["id"] == connector_id:
            allowed = {
                "display_name", "url", "auth_header", "auth_value_template", "token",
                "request_body_template", *_SSE_DEFAULTS.keys(), *_JSON_DEFAULTS.keys(),
            }
            for k, v in fields.items():
                if k in allowed and v is not None:
                    c[k] = v
            c["updated_by"] = updated_by or c.get("updated_by", "")
            c["updated_at"] = _now()
            _save(data)
            return _redact(c)
    raise ValueError(f"연동을 찾을 수 없습니다: {connector_id}")


def delete(connector_id):
    data = _load()
    before = len(data["connectors"])
    data["connectors"] = [c for c in data["connectors"] if c["id"] != connector_id]
    if len(data["connectors"]) == before:
        raise ValueError(f"연동을 찾을 수 없습니다: {connector_id}")
    _save(data)


# ── 샘플 응답에서 필드 후보 추출 (등록 화면에서 "보고 선택"할 수 있게) ────────────────
def _get_path(obj, path):
    cur = obj
    for part in path.split("."):
        if isinstance(cur, list):
            if not cur:
                return None
            cur = cur[0]
        if not isinstance(cur, dict) or part not in cur:
            return None
        cur = cur[part]
    return cur


def _flatten_json(obj, prefix="", depth=0, max_depth=3, out=None):
    if out is None:
        out = {}
    if depth > max_depth:
        return out
    if isinstance(obj, dict):
        for k, v in obj.items():
            path = f"{prefix}.{k}" if prefix else k
            if isinstance(v, (dict, list)):
                _flatten_json(v, path, depth + 1, max_depth, out)
            else:
                out.setdefault(path, v)
    elif isinstance(obj, list) and obj:
        path = f"{prefix}[]" if prefix else "[]"
        _flatten_json(obj[0], path, depth + 1, max_depth, out)
    return out


def discover_fields(response_mode, sample_text):
    """등록 화면에서 사용자가 붙여넣은 샘플 응답(SSE 이벤트 여러 줄 또는 JSON 객체
    하나)에서 필드 후보 목록을 추출한다. {"path": "...", "example": "..."} 목록 반환 —
    example은 화면에 미리보기로만 쓰고 매핑값 자체로 저장하지 않는다."""
    sample_text = (sample_text or "").strip()
    if not sample_text:
        return []

    fields = {}
    if response_mode == "sse":
        for raw_line in sample_text.splitlines():
            line = raw_line.strip()
            if not line:
                continue
            if line.startswith("data:"):
                line = line[len("data:"):].strip()
            try:
                evt = json.loads(line)
            except (json.JSONDecodeError, TypeError):
                continue
            if not isinstance(evt, dict):
                continue
            for k, v in evt.items():
                if isinstance(v, (dict, list)):
                    continue
                fields.setdefault(k, v)
    else:
        try:
            obj = json.loads(sample_text)
        except (json.JSONDecodeError, TypeError) as e:
            raise ValueError(f"JSON으로 해석할 수 없습니다: {e}")
        fields = _flatten_json(obj)

    return [
        {"path": k, "example": (str(v)[:120] if v is not None else "")}
        for k, v in fields.items()
    ]

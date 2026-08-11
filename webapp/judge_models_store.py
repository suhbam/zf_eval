"""
Judge 모델 레지스트리
====================
judge 채점에 사용할 모델을 등록/활성화 관리한다.

지금 실제로 judge_seq.js/judge_parallel.js가 agent() 호출 시 쓰는 model 값은 Claude Code
Workflow의 짧은 별칭("haiku" | "sonnet" | "opus" | "fable")뿐이지만, 앞으로 다른 제공사의
API(자체 API 키로 직접 호출)를 등록할 수도 있어서 제공사(provider)/모델이름(model)/API 키를
사람이 직접 입력하는 범용 등록 화면으로 관리한다. API 키를 실제로 사용해 호출하는 부분은
아직 구현되어 있지 않다 — 지금은 등록/관리 UI만 제공하는 상태다 (에이전트 응답 비용 기능과
동일한 패턴: 아직 동작하지 않아도 될 때를 대비해 미리 화면과 저장 구조만 만들어둔다).

"active"는 서로 배타적이지 않다 — 여러 모델을 동시에 활성 상태로 둘 수 있다. 평가 설정
화면은 활성 상태인 모델만 선택지로 보여주므로, 활성화 = "이번 평가에서 고를 수 있게
노출할지"의 의미다. get_active()는 judge_model이 명시적으로 지정되지 않은 예전 실행을
이어서 돌릴 때 등 fallback 용도로만 쓰이며, 여러 개가 활성이면 그중 하나(목록 순서상
처음 것)를 임의로 고른다 — 이 fallback 경로가 실제로 여러 활성 모델 중 어떤 걸 골라야
하는지는 중요하지 않다(평가 설정에서 매번 명시적으로 선택하는 게 기본 경로이므로).

API 키는 파일에는 평문으로 저장하지만(로컬 전용 도구이므로), 목록/조회 API 응답에는 절대
그대로 내려주지 않는다 — 끝 4자리만 보여주는 마스킹된 값과 "설정 여부"만 노출한다. 키를
바꾸려면 새로 입력해서 저장해야 하며(기존 값을 불러와 보여주지 않음), 이는 값을 다시
노출하지 않기 위한 의도된 단순화다.
"""

import json
import os
from datetime import datetime

_DATA_PATH = os.path.join(os.path.dirname(os.path.abspath(__file__)), "judge_models.json")


def _now():
    return datetime.now().isoformat(timespec="seconds")


def _load():
    if not os.path.exists(_DATA_PATH):
        return {"models": []}
    with open(_DATA_PATH, encoding="utf-8") as f:
        return json.load(f)


def _save(data):
    with open(_DATA_PATH, "w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False, indent=2)


def _mask_key(key):
    if not key:
        return None
    if len(key) <= 4:
        return "*" * len(key)
    return "*" * (len(key) - 4) + key[-4:]


def _redact(m):
    """API 키 원문을 API 응답에서 제거하고, 마스킹된 값 + 설정 여부만 남긴다."""
    r = {k: v for k, v in m.items() if k != "api_key"}
    r["api_key_masked"] = _mask_key(m.get("api_key"))
    r["has_api_key"] = bool(m.get("api_key"))
    return r


def seed_if_empty():
    data = _load()
    if data["models"]:
        return
    now = _now()
    data["models"].append({
        "id": "anthropic:haiku",
        "provider": "anthropic",
        "model": "haiku",
        "display_name": "Claude Haiku 4.5",
        "api_key": "",
        "active": True,
        "created_by": "system-migration",
        "created_at": now,
        "updated_by": "system-migration",
        "updated_at": now,
    })
    _save(data)


def list_all():
    seed_if_empty()
    return [_redact(m) for m in _load()["models"]]


def get_active():
    for m in _load()["models"]:
        if m.get("active"):
            return _redact(m)
    return None


def get(model_id):
    for m in _load()["models"]:
        if m["id"] == model_id:
            return _redact(m)
    return None


def create(provider, model, api_key, display_name, created_by):
    seed_if_empty()
    provider = (provider or "").strip()
    model = (model or "").strip()
    if not provider or not model:
        raise ValueError("제공사와 모델 이름을 모두 입력하세요.")
    model_id = f"{provider}:{model}"
    data = _load()
    if any(m["id"] == model_id for m in data["models"]):
        raise ValueError(f"이미 등록된 모델입니다: {model_id}")
    now = _now()
    record = {
        "id": model_id,
        "provider": provider,
        "model": model,
        "display_name": display_name or f"{model} ({provider})",
        "api_key": api_key or "",
        # 등록 시점엔 발급처(제공사) 콘솔에서 설정한 만료일을 알 방법이 없다 — 키 문자열
        # 자체에 만료일이 들어있지 않고, 조회하려면 제공사별 관리자 API(별도 인증)가
        # 필요해 범용적으로 자동 조회할 수 없다. 그래서 등록 후 목록에서 사람이 직접
        # 확인하고 입력하는 방식으로 관리한다.
        "expires_at": None,
        "active": False,
        "created_by": created_by or "",
        "created_at": now,
        "updated_by": created_by or "",
        "updated_at": now,
    }
    data["models"].append(record)
    _save(data)
    return _redact(record)


def set_active(model_id, updated_by):
    """활성화는 서로 배타적이지 않다 — 동시에 여러 모델을 활성 상태로 둘 수 있다.
    평가 설정 화면은 활성 상태인 모델만 선택지로 보여준다 (즉 "활성" = 이번 평가에서
    고를 수 있는 대상으로 노출할지 여부). 활성화한다고 다른 모델이 자동으로
    비활성화되지 않는다."""
    seed_if_empty()
    data = _load()
    for m in data["models"]:
        if m["id"] == model_id:
            m["active"] = True
            m["updated_by"] = updated_by or m.get("updated_by", "")
            m["updated_at"] = _now()
            _save(data)
            return get(model_id)
    raise ValueError(f"모델을 찾을 수 없습니다: {model_id}")


def deactivate(model_id, updated_by):
    seed_if_empty()
    data = _load()
    for m in data["models"]:
        if m["id"] == model_id:
            m["active"] = False
            m["updated_by"] = updated_by or m.get("updated_by", "")
            m["updated_at"] = _now()
            _save(data)
            return _redact(m)
    raise ValueError(f"모델을 찾을 수 없습니다: {model_id}")


def set_expiration(model_id, expires_at, updated_by):
    """API 키 만료일을 사람이 직접 입력/수정한다 (신규 등록 시점엔 알 수 없어 등록 후
    목록에서 관리). expires_at은 "YYYY-MM-DD" 형태의 문자열 또는 None(미설정으로 되돌림)."""
    seed_if_empty()
    data = _load()
    for m in data["models"]:
        if m["id"] == model_id:
            m["expires_at"] = expires_at or None
            m["updated_by"] = updated_by or m.get("updated_by", "")
            m["updated_at"] = _now()
            _save(data)
            return _redact(m)
    raise ValueError(f"모델을 찾을 수 없습니다: {model_id}")


def delete(model_id):
    data = _load()
    before = len(data["models"])
    data["models"] = [m for m in data["models"] if m["id"] != model_id]
    if len(data["models"]) == before:
        raise ValueError(f"모델을 찾을 수 없습니다: {model_id}")
    _save(data)

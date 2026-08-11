"""
Judge 프롬프트 JSON 저장소
=========================
기존에는 judge_prompts/{도메인}.py에 하드코딩돼 있던 평가 기준을,
웹 UI에서 등록/수정/활성화·비활성화/히스토리 관리가 가능하도록
judge_prompts/data.json 파일 기반 CRUD로 옮긴다.

레코드 하나 = judge-set 하나 ("{주제}_{버전}", 예: 종소세_v2)
{
  "id": "종소세_v2", "topic": "종소세", "version": "v2", "active": true,
  "individual": [...], "compare": [...],
  "created_by": "...", "created_at": "...", "updated_by": "...", "updated_at": "...",
  "history": [ {"snapshot": {...}, "changed_by": "...", "changed_at": "..."}, ... ]
}
"""

import json
import os
import re
from datetime import datetime

_DATA_PATH = os.path.join(os.path.dirname(os.path.abspath(__file__)), "data.json")

_SECTION_RE = re.compile(r"^###\s*\d+\.\s*(\S+?)(?:\s*\(([^)]*)\))?\s*$", re.MULTILINE)


def parse_individual_system(weights, system):
    """개별(unified) judge system 프롬프트 한 덩어리를 사람이 편집하기 쉬운 구조로 쪼갠다:
    (서두 설명) --- (항목별 "### N. 키 (라벨)" + 상세 기준) --- (출력 형식 안내 + JSON 템플릿).
    구조를 못 찾으면 parse_ok=False와 함께 원문 전체를 intro에 담아 폴백한다 — 이 경우 웹 UI는
    항목별 편집 대신 통짜 텍스트 편집으로 대체 표시해야 한다."""
    parts = system.split("\n---\n")
    if len(parts) < 3:
        return {"parse_ok": False, "intro": system, "criteria": [], "footer_instructions": ""}

    intro = parts[0].strip()
    middle = "\n---\n".join(parts[1:-1]).strip()
    footer = parts[-1].strip()

    matches = list(_SECTION_RE.finditer(middle))
    by_key = {}
    for i, m in enumerate(matches):
        key = m.group(1)
        label = m.group(2) or ""
        start = m.end()
        end = matches[i + 1].start() if i + 1 < len(matches) else len(middle)
        by_key[key] = {"label": label, "rubric": middle[start:end].strip()}

    # weights의 키 순서를 기준으로 정렬 — 편집 UI에 항상 같은 순서로 보이게 한다.
    criteria = []
    for key in weights:
        meta = by_key.get(key, {"label": "", "rubric": ""})
        criteria.append({"key": key, "weight": weights[key], "label": meta["label"], "rubric": meta["rubric"]})
    # weights에 없지만 텍스트에서 발견된 키(비정상 상황)도 뒤에 덧붙여 누락되지 않게 한다.
    for key, meta in by_key.items():
        if key not in weights:
            criteria.append({"key": key, "weight": 0, "label": meta["label"], "rubric": meta["rubric"]})

    # footer에서 자동 생성 가능한 JSON 템플릿 부분은 잘라내고, 사람이 쓴 안내문만 남긴다.
    brace_idx = footer.find("{")
    footer_instructions = footer[:brace_idx].strip() if brace_idx >= 0 else footer

    return {
        "parse_ok": bool(matches),
        "intro": intro,
        "criteria": criteria,
        "footer_instructions": footer_instructions,
    }


def build_individual_system(intro, criteria, footer_instructions):
    """구조화된 필드(서두/항목별 가중치·라벨·기준/안내문)를 다시 하나의 system 프롬프트로 합성한다.
    JSON 출력 템플릿은 criteria의 key 목록에서 항상 새로 만들어 안내문과 실제 채점 키가
    어긋나지 않게 한다."""
    lines = [intro.strip(), "", "---", ""]
    for i, c in enumerate(criteria, start=1):
        header = f"### {i}. {c['key']}" + (f" ({c['label']})" if c.get("label") else "")
        lines.append(header)
        lines.append((c.get("rubric") or "").strip())
        lines.append("")
    lines.append("---")
    lines.append("")
    lines.append(footer_instructions.strip())
    lines.append("")
    json_template = "{" + ",".join(
        f'"{c["key"]}":{{"score":1,"comment":"..."}}' for c in criteria
    ) + "}"
    lines.append(json_template)
    return "\n".join(lines).strip()


def _now():
    return datetime.now().isoformat(timespec="seconds")


def _load():
    if not os.path.exists(_DATA_PATH):
        return {"sets": []}
    with open(_DATA_PATH, encoding="utf-8") as f:
        return json.load(f)


def _save(data):
    with open(_DATA_PATH, "w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False, indent=2)


def seed_if_empty():
    """최초 1회: 기존 하드코딩된 종소세/사업지원/급여노무 판단 기준을 JSON store로 이관."""
    data = _load()
    if data["sets"]:
        return
    from . import 종소세 as _종소세, 사업지원 as _사업지원, 급여노무 as _급여노무

    seeds = [
        ("종소세", _종소세.INDIVIDUAL_JUDGES, _종소세.COMPARE_JUDGES),
        ("사업지원", _사업지원.INDIVIDUAL_JUDGES, _사업지원.COMPARE_JUDGES),
        ("급여노무", _급여노무.INDIVIDUAL_JUDGES, _급여노무.COMPARE_JUDGES),
    ]
    now = _now()
    for topic, ind_by_ver, cmp_by_ver in seeds:
        for version, judges in ind_by_ver.items():
            cmp = cmp_by_ver.get(version) or cmp_by_ver.get("v1") or []
            data["sets"].append({
                "id": f"{topic}_{version}",
                "topic": topic,
                "version": version,
                "active": True,
                "individual": judges,
                "compare": cmp,
                "created_by": "system-migration",
                "created_at": now,
                "updated_by": "system-migration",
                "updated_at": now,
                "history": [],
            })
    _save(data)


def list_all(include_inactive=True):
    seed_if_empty()
    sets = _load()["sets"]
    if not include_inactive:
        sets = [s for s in sets if s.get("active")]
    return sets


def get(set_id):
    seed_if_empty()
    for s in _load()["sets"]:
        if s["id"] == set_id:
            return s
    return None


def create(topic, version, individual, compare, created_by):
    seed_if_empty()
    data = _load()
    set_id = f"{topic}_{version}"
    if any(s["id"] == set_id for s in data["sets"]):
        raise ValueError(f"이미 존재하는 judge-set입니다: {set_id}")
    now = _now()
    record = {
        "id": set_id, "topic": topic, "version": version, "active": True,
        "individual": individual, "compare": compare or [],
        "created_by": created_by or "", "created_at": now,
        "updated_by": created_by or "", "updated_at": now,
        "history": [],
    }
    data["sets"].append(record)
    _save(data)
    return record


def update(set_id, updated_by, **fields):
    """fields로 넘어온 것 중 None이 아닌 값만 갱신. 갱신 전 상태를 history에 스냅샷으로 남긴다."""
    seed_if_empty()
    data = _load()
    for s in data["sets"]:
        if s["id"] == set_id:
            snapshot = {k: v for k, v in s.items() if k != "history"}
            s.setdefault("history", []).append({
                "snapshot": snapshot,
                "changed_by": s.get("updated_by", ""),
                "changed_at": s.get("updated_at", ""),
            })
            for k, v in fields.items():
                if v is not None:
                    s[k] = v
            s["updated_by"] = updated_by or s.get("updated_by", "")
            s["updated_at"] = _now()
            _save(data)
            return s
    raise ValueError(f"judge-set을 찾을 수 없습니다: {set_id}")


def delete(set_id):
    seed_if_empty()
    data = _load()
    before = len(data["sets"])
    data["sets"] = [s for s in data["sets"] if s["id"] != set_id]
    if len(data["sets"]) == before:
        raise ValueError(f"judge-set을 찾을 수 없습니다: {set_id}")
    _save(data)

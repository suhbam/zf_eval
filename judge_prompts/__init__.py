"""
Judge 프롬프트 패키지
====================

judge_set 형식: "{주제}_{버전}"  (예: 종소세_v2, 사업지원_v2)
  "v1" / "v2" (구버전 단독) → 종소세_v1 / 종소세_v2 로 자동 처리

실제 평가 기준 데이터는 judge_prompts/data.json에 저장되며(store.py),
웹 UI("Judge 프롬프트 관리" 페이지)에서 등록/수정/활성화·비활성화/히스토리 관리가 가능하다.
종소세.py/사업지원.py/급여노무.py는 최초 1회 시딩(seed)에만 쓰이는 원본 자료이며,
그 이후로는 data.json이 단일 진실 공급원(source of truth)이다.

사용 예:
    from judge_prompts import get_individual_judges, get_compare_judges, list_sets
    judges = get_individual_judges("사업지원_v2")
    cmp    = get_compare_judges("사업지원_v2")
    print(list_sets())   # ["사업지원_v1", "사업지원_v2", "종소세_v1", "종소세_v2"]
"""

import re as _re

from . import store as _store

_VERSION_RE = _re.compile(r'^v\d+(\.\d+)*$')


def _resolve_id(judge_set: str) -> str:
    """judge_set 문자열을 store의 레코드 id로 변환. "v2" 단독 → "종소세_v2" (구버전 호환)."""
    if _VERSION_RE.match(judge_set):
        return f"종소세_{judge_set}"
    return judge_set


def get_individual_judges(judge_set: str) -> list:
    set_id = _resolve_id(judge_set)
    rec = _store.get(set_id)
    if not rec:
        raise ValueError(
            f"등록되지 않은 judge-set: {judge_set!r}\n"
            f"사용 가능: {', '.join(list_sets(include_inactive=True))}"
        )
    return rec["individual"]


def get_compare_judges(judge_set: str) -> list:
    set_id = _resolve_id(judge_set)
    rec = _store.get(set_id)
    if not rec:
        raise ValueError(f"등록되지 않은 judge-set: {judge_set!r}")
    return rec.get("compare") or []


def list_sets(include_inactive: bool = False) -> list:
    """사용 가능한 judge-set id 목록 (정렬). 기본은 활성(active)인 것만."""
    return sorted(s["id"] for s in _store.list_all(include_inactive=include_inactive))

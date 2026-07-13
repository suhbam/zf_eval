"""
Judge 프롬프트 패키지
====================

judge_set 형식: "{주제}_{버전}"  (예: 종소세_v2, 사업지원_v2)
  "v1" / "v2" (구버전 단독) → 종소세_v1 / 종소세_v2 로 자동 처리

사용 예:
    from judge_prompts import get_individual_judges, get_compare_judges, list_sets
    judges = get_individual_judges("사업지원_v2")
    cmp    = get_compare_judges("사업지원_v2")
    print(list_sets())   # ["사업지원_v1", "사업지원_v2", "종소세_v1", "종소세_v2"]

새 도메인 추가:
    1. judge_prompts/새도메인.py 파일 생성 (INDIVIDUAL_JUDGES, COMPARE_JUDGES 정의)
    2. 이 파일 하단 _INDIVIDUAL / _COMPARE 딕셔너리에 한 줄 추가
"""

import re as _re

_VERSION_RE = _re.compile(r'^v\d+(\.\d+)*$')

from .종소세   import INDIVIDUAL_JUDGES as _IJ_종소세,   COMPARE_JUDGES as _CJ_종소세
from .사업지원  import INDIVIDUAL_JUDGES as _IJ_사업지원,  COMPARE_JUDGES as _CJ_사업지원
from .급여노무  import INDIVIDUAL_JUDGES as _IJ_급여노무,  COMPARE_JUDGES as _CJ_급여노무

# 도메인 등록 — 새 도메인 추가 시 여기에만 한 줄 추가
_INDIVIDUAL = {
    "종소세":  _IJ_종소세,
    "사업지원": _IJ_사업지원,
    "급여노무": _IJ_급여노무,
}
_COMPARE = {
    "종소세":  _CJ_종소세,
    "사업지원": _CJ_사업지원,
    "급여노무": _CJ_급여노무,
}


def _parse(judge_set: str) -> tuple:
    """judge_set 문자열을 (topic, version) 튜플로 파싱.

    "종소세_v2"  → ("종소세", "v2")
    "v2"         → ("종소세", "v2")   # 구버전 호환
    """
    # 구버전 호환: "v1", "v2" 단독 → 종소세
    if _VERSION_RE.match(judge_set):
        return "종소세", judge_set

    # "{주제}_{버전}" 형식 파싱 (마지막 _ 기준 분리)
    parts = judge_set.rsplit("_", 1)
    if len(parts) == 2 and _VERSION_RE.match(parts[1]):
        topic, version = parts
        if topic not in _INDIVIDUAL:
            raise ValueError(
                f"등록되지 않은 주제: {topic!r}\n"
                f"사용 가능 주제: {list(_INDIVIDUAL)}"
            )
        if version not in _INDIVIDUAL[topic]:
            raise ValueError(
                f"{topic}에 없는 버전: {version!r}\n"
                f"사용 가능 버전: {list(_INDIVIDUAL[topic])}"
            )
        return topic, version

    raise ValueError(
        f"잘못된 judge-set 형식: {judge_set!r}\n"
        f"형식: {{주제}}_{{버전}}  예: 종소세_v2, 사업지원_v2\n"
        f"사용 가능: {', '.join(list_sets())}"
    )


def get_individual_judges(judge_set: str) -> list:
    topic, version = _parse(judge_set)
    return _INDIVIDUAL[topic][version]


def get_compare_judges(judge_set: str) -> list:
    topic, version = _parse(judge_set)
    cj = _COMPARE[topic]
    return cj.get(version) or cj.get("v1") or []


def list_sets() -> list:
    """사용 가능한 judge-set 목록 (정렬)."""
    result = []
    for topic, versions in _INDIVIDUAL.items():
        for version in versions:
            result.append(f"{topic}_{version}")
    return sorted(result)


# ── 하위 호환: 기존 코드가 INDIVIDUAL_JUDGES["v2"] 등으로 직접 접근하는 경우 ──
INDIVIDUAL_JUDGES = {
    f"{t}_{v}": judges
    for t, vs in _INDIVIDUAL.items()
    for v, judges in vs.items()
} | {"v1": _IJ_종소세["v1"], "v2": _IJ_종소세["v2"]}

COMPARE_JUDGES = {
    f"{t}_{v}": judges
    for t, vs in _COMPARE.items()
    for v, judges in vs.items()
} | {"v1": _CJ_종소세["v1"], "v2": _CJ_종소세.get("v2", _CJ_종소세["v1"])}

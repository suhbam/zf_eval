"""
데이터셋(질문 CSV) 메타데이터 저장소
===================================
questions/ 폴더의 CSV 파일들 자체는 그대로 두고, 등록자/일정/활성화 여부 같은
메타데이터만 questions/_datasets_meta.json에 별도 관리한다.
"""

import csv
import json
import os
import sys
from datetime import datetime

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
QUESTIONS_DIR = os.path.join(PROJECT_ROOT, "questions")
_META_PATH = os.path.join(QUESTIONS_DIR, "_datasets_meta.json")


def _now():
    return datetime.now().isoformat(timespec="seconds")


def _load_meta():
    if not os.path.exists(_META_PATH):
        return {}
    with open(_META_PATH, encoding="utf-8") as f:
        return json.load(f)


def _save_meta(meta):
    os.makedirs(QUESTIONS_DIR, exist_ok=True)
    with open(_META_PATH, "w", encoding="utf-8") as f:
        json.dump(meta, f, ensure_ascii=False, indent=2)


def _ensure_entry(meta, filename):
    """meta.json에 없는 기존 CSV(과거에 업로드된 것 등)를 위한 기본값 채우기."""
    if filename not in meta:
        meta[filename] = {
            "name": filename,
            "description": "",
            "active": True,
            "created_by": "",
            "created_at": "",
            "updated_by": "",
            "updated_at": "",
        }
    return meta[filename]


def _read_csv_info(filename):
    path = os.path.join(QUESTIONS_DIR, filename)
    if not os.path.isfile(path):
        return None
    with open(path, newline="", encoding="utf-8-sig") as f:
        rows = list(csv.DictReader(f))
    return {
        "columns": list(rows[0].keys()) if rows else [],
        "rows": rows,
        "total": len(rows),
    }


def list_all():
    if not os.path.isdir(QUESTIONS_DIR):
        return []
    meta = _load_meta()
    out = []
    changed = False
    for fname in sorted(os.listdir(QUESTIONS_DIR)):
        if not fname.endswith(".csv"):
            continue
        entry = meta.get(fname)
        if entry is None:
            _ensure_entry(meta, fname)
            entry = meta[fname]
            changed = True
        info = _read_csv_info(fname)
        out.append({
            "file": f"questions/{fname}",
            "filename": fname,
            "rows": info["total"] if info else 0,
            "columns": info["columns"] if info else [],
            **entry,
        })
    if changed:
        _save_meta(meta)
    return out


def get(filename):
    meta = _load_meta()
    entry = meta.get(filename)
    info = _read_csv_info(filename)
    if info is None:
        return None
    if entry is None:
        entry = _ensure_entry(meta, filename)
        _save_meta(meta)
    return {
        "file": f"questions/{filename}",
        "filename": filename,
        **entry,
        **info,
    }


def register(filename, created_by, name=None, description=""):
    """업로드 직후 호출 — 메타데이터 신규 등록."""
    meta = _load_meta()
    now = _now()
    meta[filename] = {
        "name": name or filename,
        "description": description or "",
        "active": True,
        "created_by": created_by or "",
        "created_at": now,
        "updated_by": created_by or "",
        "updated_at": now,
    }
    _save_meta(meta)
    return meta[filename]


def update_meta(filename, updated_by, **fields):
    meta = _load_meta()
    entry = _ensure_entry(meta, filename)
    for k, v in fields.items():
        if v is not None:
            entry[k] = v
    entry["updated_by"] = updated_by or entry.get("updated_by", "")
    entry["updated_at"] = _now()
    _save_meta(meta)
    return entry


def update_row(filename, row_index, new_values, updated_by):
    path = os.path.join(QUESTIONS_DIR, filename)
    if not os.path.isfile(path):
        raise ValueError(f"데이터셋을 찾을 수 없습니다: {filename}")
    with open(path, newline="", encoding="utf-8-sig") as f:
        reader = csv.DictReader(f)
        fieldnames = reader.fieldnames
        rows = list(reader)
    if row_index < 0 or row_index >= len(rows):
        raise ValueError(f"행 인덱스 범위를 벗어났습니다: {row_index}")
    for k, v in new_values.items():
        if k in fieldnames:
            rows[row_index][k] = v
    with open(path, "w", newline="", encoding="utf-8-sig") as f:
        writer = csv.DictWriter(f, fieldnames=fieldnames, quoting=csv.QUOTE_ALL)
        writer.writeheader()
        writer.writerows(rows)
    update_meta(filename, updated_by)
    return rows[row_index]


def delete_row(filename, row_index, updated_by):
    path = os.path.join(QUESTIONS_DIR, filename)
    if not os.path.isfile(path):
        raise ValueError(f"데이터셋을 찾을 수 없습니다: {filename}")
    with open(path, newline="", encoding="utf-8-sig") as f:
        reader = csv.DictReader(f)
        fieldnames = reader.fieldnames
        rows = list(reader)
    if row_index < 0 or row_index >= len(rows):
        raise ValueError(f"행 인덱스 범위를 벗어났습니다: {row_index}")
    rows.pop(row_index)
    with open(path, "w", newline="", encoding="utf-8-sig") as f:
        writer = csv.DictWriter(f, fieldnames=fieldnames, quoting=csv.QUOTE_ALL)
        writer.writeheader()
        writer.writerows(rows)
    update_meta(filename, updated_by)
    return len(rows)


def delete(filename):
    meta = _load_meta()
    path = os.path.join(QUESTIONS_DIR, filename)
    if os.path.exists(path):
        os.remove(path)
    if filename in meta:
        del meta[filename]
        _save_meta(meta)

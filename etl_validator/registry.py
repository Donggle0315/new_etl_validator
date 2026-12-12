"""대시보드에서 등록·수정한 테이블 설정을 YAML 파일(tables.ui.yaml)에 저장한다."""
from __future__ import annotations

import os
import tempfile
from datetime import datetime
from pathlib import Path

import yaml
from sqlalchemy import inspect

from .config import AppConfig, ConfigError, parse_table
from .db import get_engine

HEADER = (
    "# 대시보드의 '테이블 관리' 화면에서 저장한 테이블 설정입니다.\n"
    "# 직접 고쳐도 되며, config.yaml에 같은 이름의 테이블이 있으면 이 파일의 설정이 우선합니다.\n"
)


def _read(path: Path) -> list[dict]:
    if not path.exists():
        return []
    data = yaml.safe_load(path.read_text(encoding="utf-8")) or []
    return list(data.get("tables", []) if isinstance(data, dict) else data)


def _write(path: Path, tables: list[dict]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    body = yaml.safe_dump({"tables": tables}, allow_unicode=True, sort_keys=False, width=120)
    fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=".tables.", suffix=".tmp")
    with os.fdopen(fd, "w", encoding="utf-8") as f:
        f.write(HEADER + f"# 마지막 저장: {datetime.now():%Y-%m-%d %H:%M:%S}\n" + body)
    os.replace(tmp, path)  # 저장 도중 스케줄러가 반쯤 쓴 파일을 읽지 않도록


def clean(raw: dict) -> dict:
    """빈 값 제거 (YAML을 짧고 읽기 쉽게)."""
    out = {}
    for k, v in raw.items():
        if isinstance(v, dict):
            v = clean(v)
        if v in (None, "", [], {}):
            continue
        out[k] = v
    return out


def save_table(cfg: AppConfig, raw: dict, old_name: str | None = None) -> str:
    """검증 후 저장. 이름을 바꿨으면 old_name 항목을 대체한다. 저장한 이름을 돌려준다."""
    raw = clean(raw)
    tc = parse_table(cfg, raw)  # 잘못된 설정이면 ConfigError
    name = tc.name
    existing = _find(cfg, name)
    if existing and existing.upper() != (old_name or "").upper():
        raise ConfigError(f"'{name}' 이름의 테이블이 이미 있습니다. 목록에서 그 테이블을 골라 수정하거나 이름을 바꾸세요.")
    if old_name and cfg.table_origin.get(_find(cfg, old_name) or "") == "config" and \
            old_name.upper() != name.upper():
        raise ConfigError("config.yaml에 있는 테이블은 화면에서 이름을 바꿀 수 없습니다 (config.yaml에서 바꾸세요).")

    path = cfg.ui_tables_file
    items = _read(path)
    keep = [r for r in items
            if str(r.get("name") or r.get("table")).upper() not in {name.upper(), (old_name or "").upper()}]
    pos = next((i for i, r in enumerate(items)
                if str(r.get("name") or r.get("table")).upper() in {name.upper(), (old_name or "").upper()}), None)
    if pos is None:
        keep.append(raw)
    else:
        keep.insert(min(pos, len(keep)), raw)
    _write(path, keep)
    return name


def delete_table(cfg: AppConfig, name: str) -> str:
    """화면에서 등록한 테이블 삭제. config.yaml 테이블을 고친 것이면 원래 설정으로 되돌린다."""
    items = _read(cfg.ui_tables_file)
    left = [r for r in items if str(r.get("name") or r.get("table")).upper() != name.upper()]
    if len(left) == len(items):
        raise ConfigError(f"'{name}'은 화면에서 등록한 테이블이 아니라 삭제할 수 없습니다 (config.yaml에서 지우세요).")
    _write(cfg.ui_tables_file, left)
    return "restored" if cfg.table_origin.get(_find(cfg, name)) == "ui-override" else "deleted"


def _find(cfg: AppConfig, name: str) -> str | None:
    return next((t.name for t in cfg.tables if t.name.upper() == name.upper()), None)


# ------------------------------------------------------------------ DB 카탈로그
def list_tables(cfg: AppConfig, db: str, schema: str | None = None, like: str = "") -> list[str]:
    eng = get_engine(cfg, db)
    insp = inspect(eng)
    sch = schema.lower() if (schema and eng.dialect.name == "oracle") else (schema or None)
    names = insp.get_table_names(schema=sch)
    try:
        names += insp.get_view_names(schema=sch)
    except Exception:  # noqa: BLE001
        pass
    names = sorted({n.upper() for n in names})
    if like:
        names = [n for n in names if like.upper() in n]
    return [f"{schema.upper()}.{n}" if schema else n for n in names]


DATE_TYPES = ("DATE", "TIMESTAMP", "DATETIME")


def guess_date_columns(columns: dict[str, str]) -> list[str]:
    """적재 시각으로 쓸 만한 컬럼 (날짜 타입, 이름에 IF/INTERFACE/LOAD 등)."""
    dates = [c for c, t in columns.items() if any(d in t for d in DATE_TYPES)]
    pri = ("INTERFACE_DATE", "IF_DATE", "IF_DT", "LOAD_DATE", "LOAD_DT", "ETL_DATE", "UPD_DT", "REG_DT")
    known = [c for c in pri if c in columns]
    return list(dict.fromkeys(known + dates))

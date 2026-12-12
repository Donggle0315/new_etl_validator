"""검증 결과 저장소 (SQLite)."""
from __future__ import annotations

import json
import sqlite3
from contextlib import contextmanager
from datetime import datetime
from pathlib import Path
from typing import Any, Iterable

import pandas as pd

SCHEMA = """
CREATE TABLE IF NOT EXISTS runs (
    id            INTEGER PRIMARY KEY AUTOINCREMENT,
    table_name    TEXT NOT NULL,
    slot_time     TEXT,            -- 인터페이스 수행 시각 (수동 기간 검증이면 NULL)
    win_start     TEXT NOT NULL,
    win_end       TEXT NOT NULL,
    run_type      TEXT NOT NULL,   -- auto / catchup / manual
    started_at    TEXT NOT NULL,
    duration_sec  REAL,
    status        TEXT NOT NULL,   -- OK / WARN / FAIL / ERROR
    row_count     INTEGER,
    min_rows      INTEGER,
    max_rows      INTEGER,
    source_count  INTEGER,
    summary       TEXT,
    sql_text      TEXT,
    detail_purged INTEGER DEFAULT 0
);
CREATE INDEX IF NOT EXISTS ix_runs_tbl_slot ON runs(table_name, slot_time);
CREATE INDEX IF NOT EXISTS ix_runs_started ON runs(started_at);

CREATE TABLE IF NOT EXISTS checks (
    run_id     INTEGER NOT NULL,
    category   TEXT NOT NULL,      -- 건수 / 스키마 / 컬럼 / 원천비교
    item       TEXT NOT NULL,      -- 컬럼명 또는 항목
    rule       TEXT NOT NULL,
    status     TEXT NOT NULL,
    expected   TEXT,
    actual     TEXT,
    message    TEXT
);
CREATE INDEX IF NOT EXISTS ix_checks_run ON checks(run_id);

CREATE TABLE IF NOT EXISTS diffs (
    run_id       INTEGER NOT NULL,
    kind         TEXT NOT NULL,    -- 대상누락 / 대상초과 / 값불일치
    key_text     TEXT NOT NULL,
    column_name  TEXT,
    source_value TEXT,
    target_value TEXT
);
CREATE INDEX IF NOT EXISTS ix_diffs_run ON diffs(run_id);

CREATE TABLE IF NOT EXISTS state (
    table_name TEXT PRIMARY KEY,
    last_slot  TEXT NOT NULL      -- 자동 검증이 끝난 마지막 수행 시각
);

CREATE TABLE IF NOT EXISTS settings (
    k TEXT PRIMARY KEY,
    v TEXT
);
"""

TS = "%Y-%m-%d %H:%M:%S"


def ts(d: datetime | None) -> str | None:
    return d.strftime(TS) if d else None


def parse_ts(s: str | None) -> datetime | None:
    return datetime.strptime(s, TS) if s else None


class Store:
    def __init__(self, path: Path):
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with self.conn() as c:
            c.executescript(SCHEMA)

    @contextmanager
    def conn(self):
        c = sqlite3.connect(self.path, timeout=30)
        c.row_factory = sqlite3.Row
        c.execute("PRAGMA journal_mode=WAL")
        try:
            yield c
            c.commit()
        finally:
            c.close()

    # ---------------------------------------------------------- 결과 저장
    def save_run(self, run: dict, checks: Iterable[dict], diffs: Iterable[dict]) -> int:
        cols = ["table_name", "slot_time", "win_start", "win_end", "run_type", "started_at",
                "duration_sec", "status", "row_count", "min_rows", "max_rows", "source_count",
                "summary", "sql_text"]
        vals = [ts(v) if isinstance(v, datetime) else v for v in (run.get(c) for c in cols)]
        with self.conn() as c:
            cur = c.execute(f"INSERT INTO runs({','.join(cols)}) VALUES ({','.join('?' * len(cols))})", vals)
            rid = cur.lastrowid
            c.executemany(
                "INSERT INTO checks VALUES (?,?,?,?,?,?,?,?)",
                [(rid, k["category"], k["item"], k["rule"], k["status"],
                  _s(k.get("expected")), _s(k.get("actual")), k.get("message")) for k in checks],
            )
            c.executemany(
                "INSERT INTO diffs VALUES (?,?,?,?,?,?)",
                [(rid, d["kind"], d["key_text"], d.get("column_name"),
                  _s(d.get("source_value")), _s(d.get("target_value"))) for d in diffs],
            )
        return rid

    # ---------------------------------------------------------- 조회
    def runs_df(self, start: datetime | None = None, end: datetime | None = None,
                tables: list[str] | None = None, limit: int | None = None) -> pd.DataFrame:
        sql = "SELECT * FROM runs WHERE 1=1"
        p: list[Any] = []
        if start:
            sql += " AND COALESCE(slot_time, win_start) >= ?"
            p.append(ts(start))
        if end:
            sql += " AND COALESCE(slot_time, win_start) < ?"
            p.append(ts(end))
        if tables:
            sql += f" AND table_name IN ({','.join('?' * len(tables))})"
            p.extend(tables)
        sql += " ORDER BY id DESC"
        if limit:
            sql += f" LIMIT {int(limit)}"
        with self.conn() as c:
            return pd.read_sql_query(sql, c, params=p)

    def run(self, rid: int) -> dict | None:
        with self.conn() as c:
            r = c.execute("SELECT * FROM runs WHERE id=?", (rid,)).fetchone()
        return dict(r) if r else None

    def checks_df(self, rid: int) -> pd.DataFrame:
        with self.conn() as c:
            return pd.read_sql_query("SELECT category, item, rule, status, expected, actual, message "
                                     "FROM checks WHERE run_id=? ORDER BY rowid", c, params=[rid])

    def diffs_df(self, rid: int) -> pd.DataFrame:
        with self.conn() as c:
            return pd.read_sql_query("SELECT kind, key_text, column_name, source_value, target_value "
                                     "FROM diffs WHERE run_id=? ORDER BY rowid", c, params=[rid])

    def latest_per_slot(self, start: datetime, end: datetime) -> pd.DataFrame:
        """테이블·수행시각별 가장 최근 검증 결과."""
        sql = """
        SELECT r.* FROM runs r
        JOIN (SELECT table_name, slot_time, MAX(id) AS mid FROM runs
              WHERE slot_time >= ? AND slot_time < ? GROUP BY table_name, slot_time) m
          ON r.id = m.mid
        """
        with self.conn() as c:
            return pd.read_sql_query(sql, c, params=[ts(start), ts(end)])

    # ---------------------------------------------------------- 상태
    def last_slot(self, table: str) -> datetime | None:
        with self.conn() as c:
            r = c.execute("SELECT last_slot FROM state WHERE table_name=?", (table,)).fetchone()
        return parse_ts(r[0]) if r else None

    def set_last_slot(self, table: str, slot: datetime) -> None:
        with self.conn() as c:
            c.execute("INSERT INTO state VALUES (?,?) ON CONFLICT(table_name) DO UPDATE SET last_slot=excluded.last_slot",
                      (table, ts(slot)))

    def get(self, k: str, default: Any = None) -> Any:
        with self.conn() as c:
            r = c.execute("SELECT v FROM settings WHERE k=?", (k,)).fetchone()
        return json.loads(r[0]) if r else default

    def put(self, k: str, v: Any) -> None:
        with self.conn() as c:
            c.execute("INSERT INTO settings VALUES (?,?) ON CONFLICT(k) DO UPDATE SET v=excluded.v",
                      (k, json.dumps(v, ensure_ascii=False)))

    def table_enabled(self, table: str) -> bool:
        return bool(self.get(f"table_enabled:{table}", True))

    # ---------------------------------------------------------- 정리
    def purge(self, before: datetime, details_only: bool = False, tables: list[str] | None = None) -> int:
        cond = "started_at < ?"
        p: list[Any] = [ts(before)]
        if tables:
            cond += f" AND table_name IN ({','.join('?' * len(tables))})"
            p += tables
        with self.conn() as c:
            ids = [r[0] for r in c.execute(f"SELECT id FROM runs WHERE {cond}", p)]
            if not ids:
                return 0
            q = ",".join("?" * len(ids))
            c.execute(f"DELETE FROM diffs WHERE run_id IN ({q})", ids)
            if details_only:
                c.execute(f"DELETE FROM checks WHERE run_id IN ({q})", ids)
                c.execute(f"UPDATE runs SET detail_purged=1, sql_text=NULL WHERE id IN ({q})", ids)
            else:
                c.execute(f"DELETE FROM checks WHERE run_id IN ({q})", ids)
                c.execute(f"DELETE FROM runs WHERE id IN ({q})", ids)
        with sqlite3.connect(self.path) as c:
            c.execute("VACUUM")
        return len(ids)


def _s(v: Any) -> str | None:
    if v is None:
        return None
    if isinstance(v, datetime):
        return ts(v)
    return str(v)

"""검증 로직: 수신 건수, 스키마, 컬럼 매핑(NULL·허용값), 원천 대비 비교."""
from __future__ import annotations

import logging
import time as _time
from datetime import date, datetime
from decimal import Decimal
from typing import Any

from .config import AppConfig, ColumnRule, TableConfig
from .db import get_columns, get_engine, render_sql, run_query, scalar
from .store import Store

log = logging.getLogger(__name__)

SEVERITY = {"OK": 0, "WARN": 1, "FAIL": 2, "ERROR": 3}


def worst(statuses) -> str:
    return max(statuses, key=lambda s: SEVERITY[s], default="OK")


def _qi(engine, name: str) -> str:
    """컬럼명 인용. 설정에 적힌 이름 그대로 쓰되, 공백/특수문자가 있으면 따옴표로 감싼다."""
    if name.replace("_", "").replace("$", "").replace("#", "").isalnum():
        return name
    return engine.dialect.identifier_preparer.quote(name)


def norm(v: Any) -> str | None:
    """원천·대상 값 비교용 정규화."""
    if v is None:
        return None
    if isinstance(v, bool):
        return str(int(v))
    if isinstance(v, (int, Decimal, float)):
        d = Decimal(str(v)) if not isinstance(v, Decimal) else v
        if d == d.to_integral_value():
            return str(int(d))
        return format(d.normalize(), "f")
    if isinstance(v, datetime):
        return v.strftime("%Y-%m-%d %H:%M:%S")
    if isinstance(v, date):
        return v.strftime("%Y-%m-%d 00:00:00")
    if isinstance(v, (bytes, bytearray, memoryview)):
        return bytes(v).hex()
    s = str(v).rstrip()
    if s == "":
        return None  # Oracle은 빈 문자열을 NULL로 저장
    # 숫자로 읽히는 문자열은 숫자로 맞춘다 (원천 VARCHAR → 대상 NUMBER 등)
    try:
        d = Decimal(s)
        if d.is_finite():
            return str(int(d)) if d == d.to_integral_value() else format(d.normalize(), "f")
    except Exception:  # noqa: BLE001
        pass
    # 'YYYY-MM-DD' / 'YYYY-MM-DD HH:MM:SS' 형식 문자열은 날짜로 맞춘다
    for fmt in ("%Y-%m-%d %H:%M:%S", "%Y-%m-%d", "%Y%m%d%H%M%S", "%Y-%m-%dT%H:%M:%S"):
        try:
            return datetime.strptime(s[:19], fmt).strftime("%Y-%m-%d %H:%M:%S")
        except ValueError:
            continue
    return s


_TYPE_FAMILY = {
    "NUMBER": ("NUMBER", "NUMERIC", "DECIMAL", "INTEGER", "INT", "BIGINT", "SMALLINT", "FLOAT",
               "DOUBLE", "REAL", "BINARY_DOUBLE", "BINARY_FLOAT"),
    "CHAR": ("CHAR", "VARCHAR", "VARCHAR2", "NVARCHAR", "NVARCHAR2", "NCHAR", "TEXT", "CLOB", "NCLOB", "STRING"),
    "DATE": ("DATE", "DATETIME", "TIMESTAMP"),
}


def type_matches(expected: str, actual: str) -> bool:
    """기대 타입이 실제 타입과 같은 계열인지. 'NUMBER(10)'처럼 길이까지 쓰면 정확히 비교한다."""
    e, a = expected.upper().replace(" ", ""), actual.upper().replace(" ", "")
    if "(" in e:
        return a.startswith(e) or e == a
    if a.split("(")[0] == e:
        return True
    base = a.split("(")[0]
    for members in _TYPE_FAMILY.values():
        if e in members and base in members:
            return True
    return False


class CheckResult:
    def __init__(self):
        self.checks: list[dict] = []
        self.diffs: list[dict] = []

    def add(self, category, item, rule, status, expected=None, actual=None, message=None):
        self.checks.append(dict(category=category, item=item, rule=rule, status=status,
                                expected=expected, actual=actual, message=message))

    @property
    def status(self) -> str:
        return worst(c["status"] for c in self.checks)


def validate(cfg: AppConfig, tc: TableConfig, win_start: datetime, win_end: datetime,
             slot: datetime | None = None, run_type: str = "manual",
             store: Store | None = None) -> dict:
    """검증 1회 실행. store가 있으면 결과를 저장하고 run id를 포함해 반환한다."""
    t0 = _time.time()
    started = datetime.now().replace(microsecond=0)
    params = {"win_start": win_start, "win_end": win_end, "slot": slot or win_start}
    res = CheckResult()
    row_count = source_count = None
    count_sql = f"SELECT COUNT(*) FROM {tc.table} WHERE {tc.condition}"
    sqls = [("수신 건수", count_sql, params)]

    try:
        eng = get_engine(cfg, tc.db)
        timeout = cfg.query_timeout_seconds

        # 1) 수신 건수 -------------------------------------------------------
        row_count = int(scalar(eng, count_sql, params, timeout) or 0)
        exp = f">= {tc.min_rows}" + (f", <= {tc.max_rows}" if tc.max_rows is not None else "")
        if row_count == 0 and tc.min_rows > 0:
            res.add("건수", tc.table, "수신 여부", "FAIL", exp, 0, "조건에 맞는 행이 없습니다 (데이터 미수신)")
        elif row_count < tc.min_rows:
            res.add("건수", tc.table, "최소 건수", "FAIL", exp, row_count, f"최소 {tc.min_rows:,}건보다 적습니다")
        elif tc.max_rows is not None and row_count > tc.max_rows:
            res.add("건수", tc.table, "최대 건수", "FAIL", exp, row_count, f"최대 {tc.max_rows:,}건보다 많습니다")
        else:
            res.add("건수", tc.table, "수신 건수", "OK", exp, row_count)

        # 2) 스키마 ----------------------------------------------------------
        wanted = [c.name for c in tc.columns]
        if tc.source and tc.source.columns:
            wanted += [c for c in tc.source.columns + tc.source.keys if c.upper() not in {w.upper() for w in wanted}]
        existing: dict[str, str] | None = None
        if tc.check_schema and wanted:
            try:
                existing = get_columns(eng, tc.table)
            except Exception as e:  # noqa: BLE001
                res.add("스키마", tc.table, "컬럼 조회", "WARN", message=f"카탈로그 조회 실패: {e}")
            if existing is not None:
                for rule in tc.columns:
                    actual = existing.get(rule.name.upper())
                    if actual is None:
                        res.add("스키마", rule.name, "컬럼 존재", "FAIL", "있음", "없음",
                                "대상 테이블에 컬럼이 없습니다")
                    elif rule.type and not type_matches(rule.type, actual):
                        res.add("스키마", rule.name, "타입", "WARN", rule.type.upper(), actual,
                                "기대한 타입과 다릅니다")
                    else:
                        res.add("스키마", rule.name, "컬럼 존재", "OK", rule.type or "있음", actual)
                for name in wanted[len(tc.columns):]:
                    if name.upper() not in existing:
                        res.add("스키마", name, "컬럼 존재", "FAIL", "있음", "없음",
                                "원천 비교 컬럼이 대상 테이블에 없습니다")

        # 3) 컬럼 값 검사 (NULL, 허용값) ---------------------------------------
        rules = [r for r in tc.columns if existing is None or r.name.upper() in existing]
        if rules and row_count:
            _column_checks(eng, tc, rules, params, row_count, res, sqls, timeout)

        # 4) 원천 대비 비교 ----------------------------------------------------
        if tc.source:
            source_count = _source_compare(cfg, eng, tc, params, row_count, res, sqls, timeout)

    except Exception as e:  # noqa: BLE001
        log.exception("[%s] 검증 오류", tc.name)
        res.add("오류", tc.table, "실행", "ERROR", message=f"{type(e).__name__}: {e}")

    status = res.status
    run = dict(
        table_name=tc.name, slot_time=slot, win_start=win_start, win_end=win_end, run_type=run_type,
        started_at=started, duration_sec=round(_time.time() - t0, 2), status=status,
        row_count=row_count, min_rows=tc.min_rows, max_rows=tc.max_rows, source_count=source_count,
        summary=_summary(res, row_count, source_count),
        sql_text="\n\n".join(f"-- {title}\n{render_sql(s, p)};" for title, s, p in sqls),
    )
    if store is not None:
        run["id"] = store.save_run(run, res.checks, res.diffs)
    run["checks"] = res.checks
    run["diffs"] = res.diffs
    log.info("[%s] %s ~ %s %s %s", tc.name, win_start, win_end, status, run["summary"])
    return run


def _column_checks(eng, tc: TableConfig, rules: list[ColumnRule], params: dict, row_count: int,
                   res: CheckResult, sqls: list, timeout) -> None:
    parts = []
    qparams = dict(params)
    for i, r in enumerate(rules):
        col = _qi(eng, r.name)
        parts.append(f"SUM(CASE WHEN {col} IS NULL THEN 1 ELSE 0 END) AS n{i}")
        if r.allowed:
            names = []
            for j, v in enumerate(r.allowed):
                qparams[f"a{i}_{j}"] = v
                names.append(f":a{i}_{j}")
            parts.append(f"SUM(CASE WHEN {col} IS NOT NULL AND {col} NOT IN ({','.join(names)}) THEN 1 ELSE 0 END) AS v{i}")
    sql = f"SELECT {', '.join(parts)} FROM {tc.table} WHERE {tc.condition}"
    sqls.append(("컬럼 NULL/허용값", sql, qparams))
    cols, rows = run_query(eng, sql, qparams, timeout)
    vals = dict(zip([c.lower() for c in cols], rows[0]))

    for i, r in enumerate(rules):
        nulls = int(vals.get(f"n{i}") or 0)
        ratio = nulls / row_count if row_count else 0
        actual = f"{nulls:,}건 ({ratio:.1%})"
        if r.not_null and nulls:
            res.add("컬럼", r.name, "NOT NULL", "FAIL", "0건", actual, "값이 비어 있는 행이 있습니다 (매핑 누락 의심)")
        elif r.max_null_ratio is not None and ratio > r.max_null_ratio:
            res.add("컬럼", r.name, "NULL 비율", "WARN", f"<= {r.max_null_ratio:.0%}", actual, "NULL 비율이 기준보다 높습니다")
        else:
            # 빈 값은 정상 데이터일 수 있으므로 건수만 참고로 보여 준다
            res.add("컬럼", r.name, "NOT NULL" if r.not_null else "NULL 건수(참고)", "OK",
                    "0건" if r.not_null else None, actual)

        if r.allowed:
            bad = int(vals.get(f"v{i}") or 0)
            allowed_txt = ", ".join(map(str, r.allowed))
            if bad:
                col = _qi(eng, r.name)
                ap = {k: v for k, v in qparams.items() if k.startswith(f"a{i}_") or k in params}
                names = ",".join(f":a{i}_{j}" for j in range(len(r.allowed)))
                ssql = (f"SELECT {col}, COUNT(*) FROM {tc.table} WHERE ({tc.condition}) "
                        f"AND {col} IS NOT NULL AND {col} NOT IN ({names}) GROUP BY {col} ORDER BY 2 DESC")
                _, srows = run_query(eng, ssql, ap, timeout)
                sample = ", ".join(f"{v!s}({n:,})" for v, n in srows[:5])
                res.add("컬럼", r.name, "허용 값", "FAIL", allowed_txt, f"벗어남 {bad:,}건",
                        f"허용되지 않은 값: {sample}")
            else:
                res.add("컬럼", r.name, "허용 값", "OK", allowed_txt, "모두 허용 값")


def _source_compare(cfg: AppConfig, eng, tc: TableConfig, params: dict, row_count: int | None,
                    res: CheckResult, sqls: list, timeout) -> int | None:
    src = tc.source
    seng = get_engine(cfg, src.db)
    src_sql = src.sql.strip().rstrip(";")

    if src.count_only:
        csql = f"SELECT COUNT(*) FROM ({src_sql}) s"
        sqls.append(("원천 건수", csql, params))
        sc = int(scalar(seng, csql, params, timeout) or 0)
        st = "OK" if sc == row_count else "FAIL"
        res.add("원천비교", tc.table, "건수 일치", st, sc, row_count,
                None if st == "OK" else f"원천 {sc:,}건 / 대상 {row_count:,}건 (차이 {(row_count or 0) - sc:+,})")
        return sc

    sqls.append(("원천 조회", src_sql, params))
    scols, srows = run_query(seng, src_sql, params, timeout)
    scols_u = [c.upper() for c in scols]
    keys = [k.upper() for k in src.keys]
    missing_keys = [k for k in keys if k not in scols_u]
    if missing_keys:
        raise ValueError(f"원천 SQL 결과에 키 컬럼이 없습니다: {', '.join(missing_keys)}")
    cmp_cols = [c.upper() for c in src.columns] if src.columns else [c for c in scols_u if c not in keys]
    miss = [c for c in cmp_cols if c not in scols_u]
    if miss:
        raise ValueError(f"원천 SQL 결과에 비교 컬럼이 없습니다: {', '.join(miss)} (대상 컬럼명으로 별칭을 붙이세요)")

    sc = len(srows)
    truncated = sc > src.max_rows
    if truncated:
        res.add("원천비교", tc.table, "값 비교", "WARN", f"<= {src.max_rows:,}건", f"{sc:,}건",
                "원천 건수가 max_rows를 넘어 건수만 비교했습니다")

    st = "OK" if sc == row_count else "FAIL"
    res.add("원천비교", tc.table, "건수 일치", st, sc, row_count,
            None if st == "OK" else f"원천 {sc:,}건 / 대상 {row_count or 0:,}건 (차이 {(row_count or 0) - sc:+,})")
    if truncated:
        return sc

    sel = ", ".join(_qi(eng, c) for c in keys + cmp_cols)
    tsql = f"SELECT {sel} FROM {tc.table} WHERE {tc.condition}"
    sqls.append(("대상 조회", tsql, params))
    tcols, trows = run_query(eng, tsql, params, timeout)
    tcols_u = [c.upper() for c in tcols]

    def index(cols_u, rows, label):
        kidx = [cols_u.index(k) for k in keys]
        cidx = [cols_u.index(c) for c in cmp_cols]
        out: dict[tuple, tuple] = {}
        dups = 0
        for r in rows:
            k = tuple(norm(r[i]) for i in kidx)
            if k in out:
                dups += 1
            out[k] = tuple(norm(r[i]) for i in cidx)
        return out, dups

    smap, sdup = index(scols_u, srows, "원천")
    tmap, tdup = index(tcols_u, trows, "대상")
    if tdup:
        res.add("원천비교", ",".join(keys), "키 중복", "FAIL", "0건", f"{tdup:,}건", "대상에 같은 키가 여러 번 적재되었습니다")
    if sdup:
        res.add("원천비교", ",".join(keys), "원천 키 중복", "WARN", "0건", f"{sdup:,}건", "원천 SQL 결과에 같은 키가 있습니다 (keys 확인)")

    def ktxt(k):
        return ", ".join(f"{n}={v}" for n, v in zip(keys, k))

    only_s = [k for k in smap if k not in tmap]
    only_t = [k for k in tmap if k not in smap]
    budget = src.max_diffs
    for k in only_s[:budget]:
        res.diffs.append(dict(kind="대상누락", key_text=ktxt(k)))
    for k in only_t[:max(0, budget - len(only_s))]:
        res.diffs.append(dict(kind="대상초과", key_text=ktxt(k)))

    col_bad = {c: 0 for c in cmp_cols}
    for k, sv in smap.items():
        tv = tmap.get(k)
        if tv is None:
            continue
        for c, a, b in zip(cmp_cols, sv, tv):
            if a != b:
                col_bad[c] += 1
                if len(res.diffs) < budget:
                    res.diffs.append(dict(kind="값불일치", key_text=ktxt(k), column_name=c,
                                          source_value=a, target_value=b))

    res.add("원천비교", ",".join(keys), "대상 누락", "FAIL" if only_s else "OK", "0건", f"{len(only_s):,}건",
            "원천에는 있는데 대상에 없는 행" if only_s else None)
    res.add("원천비교", ",".join(keys), "대상 초과", "WARN" if only_t else "OK", "0건", f"{len(only_t):,}건",
            "대상에만 있는 행 (원천 조건 확인)" if only_t else None)
    for c in cmp_cols:
        n = col_bad[c]
        res.add("매핑", c, "원천 값 일치", "FAIL" if n else "OK", "0건", f"{n:,}건",
                "원천 값과 다르게 적재되었습니다" if n else None)
    return sc


def _summary(res: CheckResult, row_count, source_count) -> str:
    parts = []
    if row_count is not None:
        parts.append(f"{row_count:,}건 수신")
    if source_count is not None:
        parts.append(f"원천 {source_count:,}건")
    bad = [c for c in res.checks if c["status"] != "OK"]
    for c in bad[:4]:
        label = c["item"] if c["category"] in ("컬럼", "스키마", "매핑") else c["rule"]
        parts.append(f"{c['status']} {label}: {c['message'] or c['rule']}")
    if len(bad) > 4:
        parts.append(f"외 {len(bad) - 4}건")
    return " · ".join(parts)

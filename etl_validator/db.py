"""DB 접속과 쿼리 실행."""
from __future__ import annotations

import re
import threading
from datetime import datetime
from typing import Any

from sqlalchemy import create_engine, inspect, text
from sqlalchemy.engine import URL, Engine

from .config import AppConfig, DBConfig

_engines: dict[tuple[str, str], Engine] = {}
_lock = threading.Lock()
_thick_done = False


def _init_oracle_client(lib: str | None) -> None:
    global _thick_done
    if lib and not _thick_done:
        import oracledb

        oracledb.init_oracle_client(lib_dir=lib)
        _thick_done = True


def build_url(db: DBConfig) -> str | URL:
    if db.url:
        return db.url
    pw = db.resolved_password()
    if db.dialect == "oracle":
        query = {}
        if db.service_name:
            query["service_name"] = db.service_name
        url = URL.create("oracle+oracledb", username=db.user, password=pw, host=db.host,
                         port=db.port or 1521, database=db.sid if (db.sid and not db.service_name) else None,
                         query=query)
        return url
    drivers = {"postgresql": "postgresql+psycopg2", "mysql": "mysql+pymysql", "mssql": "mssql+pyodbc"}
    return URL.create(drivers.get(db.dialect, db.dialect), username=db.user, password=pw, host=db.host,
                      port=db.port, database=db.database)


def get_engine(cfg: AppConfig, name: str) -> Engine:
    db = cfg.databases[name]
    key = (str(cfg.path), name)
    with _lock:
        if key not in _engines:
            if db.dialect == "oracle" or (db.url or "").startswith("oracle"):
                _init_oracle_client(cfg.oracle_client_lib)
            _engines[key] = create_engine(build_url(db), pool_pre_ping=True, **(db.options or {}))
        return _engines[key]


def dispose_all() -> None:
    with _lock:
        for e in _engines.values():
            e.dispose()
        _engines.clear()


def bind_value(engine: Engine, v: Any) -> Any:
    """SQLite는 날짜를 문자열로 저장하므로 문자열로 바인딩한다."""
    if isinstance(v, datetime) and engine.dialect.name == "sqlite":
        return v.strftime("%Y-%m-%d %H:%M:%S")
    return v


_PARAM_RE = re.compile(r"(?<!:):([A-Za-z_][A-Za-z0-9_]*)")


def used_params(sql: str) -> set[str]:
    # 문자열 리터럴 안의 ':' (예: 'HH24:MI')는 제외
    stripped = re.sub(r"'(?:[^']|'')*'", "''", sql)
    return set(_PARAM_RE.findall(stripped))


def run_query(engine: Engine, sql: str, params: dict[str, Any] | None = None,
              timeout: int | None = None):
    params = params or {}
    names = used_params(sql)
    bound = {k: bind_value(engine, v) for k, v in params.items() if k in names}
    with engine.connect() as conn:
        if timeout and engine.dialect.name == "oracle":
            try:
                conn.connection.driver_connection.call_timeout = timeout * 1000
            except Exception:  # noqa: BLE001
                pass
        res = conn.execute(text(sql), bound)
        cols = list(res.keys())
        rows = res.fetchall()
    return cols, rows


def scalar(engine: Engine, sql: str, params: dict[str, Any] | None = None, timeout: int | None = None):
    _, rows = run_query(engine, sql, params, timeout)
    return rows[0][0] if rows else None


def get_columns(engine: Engine, table: str) -> dict[str, str]:
    """{컬럼명(대문자): 타입문자열}"""
    schema, _, name = table.rpartition(".")
    insp = inspect(engine)
    if engine.dialect.name == "oracle":  # SQLAlchemy는 Oracle의 대문자 이름을 소문자로 다룬다
        name, schema = name.lower(), schema.lower()
    cols = insp.get_columns(name, schema=schema or None)
    out = {}
    for c in cols:
        try:
            t = c["type"].compile(dialect=engine.dialect)
        except Exception:  # noqa: BLE001
            t = str(c["type"])
        out[c["name"].upper()] = t.upper()
    return out


def render_sql(sql: str, params: dict[str, Any]) -> str:
    """화면/로그용으로 바인드 값을 채운 SQL (실행에는 쓰지 않음)."""
    names = used_params(sql)

    def lit(v: Any) -> str:
        if isinstance(v, datetime):
            return f"TO_DATE('{v:%Y-%m-%d %H:%M:%S}', 'YYYY-MM-DD HH24:MI:SS')"
        if isinstance(v, (int, float)):
            return str(v)
        return "'" + str(v).replace("'", "''") + "'"

    def rep(m: re.Match) -> str:
        k = m.group(1)
        return lit(params[k]) if k in names and k in params else m.group(0)

    return _PARAM_RE.sub(rep, sql)

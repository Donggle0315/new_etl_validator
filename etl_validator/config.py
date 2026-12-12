"""설정 파일(YAML) 로딩과 인터페이스 스케줄 계산."""
from __future__ import annotations

import os
from dataclasses import dataclass, field
from datetime import date, datetime, time, timedelta
from pathlib import Path
from typing import Any

import yaml


class ConfigError(ValueError):
    pass


# ---------------------------------------------------------------- 스케줄
@dataclass
class Schedule:
    """인터페이스 수행 시각.

    times: 매일 정해진 시각 (["01:00", "13:30"])
    every_minutes + start: start 시각부터 N분마다 (하루 단위로 반복)
    weekdays: 수행 요일 (0=월 ... 6=일). 비우면 매일.
    """

    times: list[time] = field(default_factory=list)
    every_minutes: int | None = None
    start: time = time(0, 0)
    weekdays: list[int] | None = None

    def describe(self) -> str:
        if self.every_minutes:
            s = f"{self.start:%H:%M}부터 {self.every_minutes}분마다"
        else:
            s = "매일 " + ", ".join(f"{t:%H:%M}" for t in self.times)
        if self.weekdays:
            names = "월화수목금토일"
            s += " (" + "".join(names[d] for d in self.weekdays) + ")"
        return s

    def slots_on(self, d: date) -> list[datetime]:
        if self.weekdays and d.weekday() not in self.weekdays:
            return []
        if self.every_minutes:
            out = []
            cur = datetime.combine(d, self.start)
            end = datetime.combine(d + timedelta(days=1), time(0, 0))
            while cur < end:
                out.append(cur)
                cur += timedelta(minutes=self.every_minutes)
            return out
        return sorted(datetime.combine(d, t) for t in self.times)

    def slots_between(self, start: datetime, end: datetime) -> list[datetime]:
        """start < slot <= end 인 수행 시각."""
        out: list[datetime] = []
        d = start.date() - timedelta(days=1)
        while d <= end.date():
            out.extend(s for s in self.slots_on(d) if start < s <= end)
            d += timedelta(days=1)
        return sorted(out)


def _parse_time(v: Any) -> time:
    if isinstance(v, int):  # YAML이 01:00을 60(분)으로 읽는 경우 (sexagesimal)
        return time(v // 60, v % 60)
    s = str(v).strip()
    try:
        hh, mm = s.split(":")[:2]
        return time(int(hh), int(mm))
    except Exception as e:  # noqa: BLE001
        raise ConfigError(f"시각 형식이 잘못되었습니다: {v!r} (예: '01:30')") from e


_WEEKDAY = {"MON": 0, "TUE": 1, "WED": 2, "THU": 3, "FRI": 4, "SAT": 5, "SUN": 6,
            "월": 0, "화": 1, "수": 2, "목": 3, "금": 4, "토": 5, "일": 6}


def parse_schedule(raw: Any, table: str) -> Schedule:
    if raw is None:
        raise ConfigError(f"[{table}] schedule이 없습니다.")
    if isinstance(raw, (str, int)):
        raw = {"times": [raw]}
    if isinstance(raw, list):
        raw = {"times": raw}
    sch = Schedule()
    if raw.get("every_minutes"):
        sch.every_minutes = int(raw["every_minutes"])
        if sch.every_minutes <= 0:
            raise ConfigError(f"[{table}] every_minutes는 1 이상이어야 합니다.")
        sch.start = _parse_time(raw.get("start", "00:00"))
    elif raw.get("times"):
        sch.times = [_parse_time(t) for t in raw["times"]]
    else:
        raise ConfigError(f"[{table}] schedule에 times 또는 every_minutes가 필요합니다.")
    if raw.get("weekdays"):
        try:
            sch.weekdays = sorted(
                {_WEEKDAY[str(w).upper()] if not isinstance(w, int) else int(w) for w in raw["weekdays"]}
            )
        except KeyError as e:
            raise ConfigError(f"[{table}] weekdays 값이 잘못되었습니다: {e}") from e
    return sch


# ---------------------------------------------------------------- 테이블
@dataclass
class ColumnRule:
    name: str
    type: str | None = None          # 기대 타입 (부분 일치, 예: NUMBER, VARCHAR2, DATE)
    not_null: bool = False           # NULL이면 매핑 오류
    allowed: list[Any] | None = None # 허용 값 목록
    max_null_ratio: float | None = None  # 이 비율 넘게 NULL이면 경고 (0~1)


@dataclass
class SourceCompare:
    """원천(송신) 쪽과 비교. sql은 대상 컬럼명으로 별칭을 붙여 반환해야 한다."""

    db: str
    sql: str
    keys: list[str]
    columns: list[str] | None = None  # 값 비교할 컬럼 (기본: sql 결과의 키 외 전체)
    max_rows: int = 50000
    max_diffs: int = 500
    count_only: bool = False


@dataclass
class TableConfig:
    name: str                       # 화면 표시 / 식별 이름
    table: str                      # 실제 테이블 (SCHEMA.TABLE 가능)
    db: str
    schedule: Schedule
    delay_minutes: int              # 수행 시각 + N분 뒤 조회
    condition: str                  # :win_start, :win_end, :slot 사용 가능
    window_start_offset: int = 0    # 구간 시작 = 수행시각 + offset(분), 음수 가능
    min_rows: int = 1
    max_rows: int | None = None
    columns: list[ColumnRule] = field(default_factory=list)
    check_schema: bool = True
    source: SourceCompare | None = None
    enabled: bool = True
    description: str = ""
    group: str = ""

    def window(self, slot: datetime) -> tuple[datetime, datetime]:
        return (slot + timedelta(minutes=self.window_start_offset),
                slot + timedelta(minutes=self.delay_minutes))

    def check_time(self, slot: datetime) -> datetime:
        return slot + timedelta(minutes=self.delay_minutes)


@dataclass
class DBConfig:
    name: str
    url: str | None = None
    dialect: str = "oracle"
    host: str | None = None
    port: int | None = None
    service_name: str | None = None
    sid: str | None = None
    database: str | None = None
    user: str | None = None
    password: str | None = None
    password_env: str | None = None
    options: dict[str, Any] = field(default_factory=dict)

    def resolved_password(self) -> str | None:
        if self.password_env:
            pw = os.environ.get(self.password_env)
            if pw is not None:
                return pw
            if self.password is None:
                raise ConfigError(
                    f"[databases.{self.name}] 환경변수 {self.password_env}가 없습니다. "
                    f".env 파일에 {self.password_env}=비밀번호 를 적거나 환경변수로 지정하세요.")
        return self.password


def load_dotenv(path: Path) -> list[str]:
    """.env 파일의 KEY=VALUE를 환경변수로 읽는다. 이미 있는 환경변수는 덮어쓰지 않는다.

    값은 '=' 뒤를 그대로 쓴다 (@ : / # $ % 등 특수문자 그대로). 앞뒤를 같은 따옴표로
    감쌌으면 따옴표만 벗긴다. 줄 끝 주석은 지원하지 않는다 (비밀번호의 #과 구분할 수 없음).
    """
    loaded = []
    if not path.is_file():
        return loaded
    for line in path.read_text(encoding="utf-8-sig").splitlines():
        s = line.strip()
        if not s or s.startswith("#") or "=" not in s:
            continue
        key, _, val = s.partition("=")
        key = key.strip()
        if key.lower().startswith("export "):
            key = key[7:].strip()
        val = val.strip()
        if len(val) >= 2 and val[0] == val[-1] and val[0] in "'\"":
            val = val[1:-1]
        if key and key not in os.environ:
            os.environ[key] = val
            loaded.append(key)
    return loaded


@dataclass
class AppConfig:
    path: Path
    databases: dict[str, DBConfig]
    tables: list[TableConfig]
    result_db: Path
    oracle_client_lib: str | None = None
    catchup_hours: float = 6
    poll_seconds: int = 20
    query_timeout_seconds: int = 300
    defaults: dict = field(default_factory=dict)
    ui_tables_file: Path | None = None
    table_raws: dict[str, dict] = field(default_factory=dict)     # 이름 → 원본 설정 (화면 편집용)
    table_origin: dict[str, str] = field(default_factory=dict)    # 이름 → "config" / "ui" / "ui-override"
    watch_files: list[Path] = field(default_factory=list)         # 바뀌면 스케줄러가 다시 읽을 파일

    def table(self, name: str) -> TableConfig:
        for t in self.tables:
            if t.name.upper() == name.upper():
                return t
        raise ConfigError(f"설정에 없는 테이블입니다: {name}")


def _resolve(base: Path, p: str) -> Path:
    q = Path(os.path.expandvars(os.path.expanduser(p)))
    return q if q.is_absolute() else (base / q).resolve()


def _parse_db(name: str, raw: dict) -> DBConfig:
    if isinstance(raw, str):
        raw = {"url": raw}
    known = {f for f in DBConfig.__dataclass_fields__} - {"name"}
    unknown = set(raw) - known
    if unknown:
        msg = f"[databases.{name}] 알 수 없는 항목: {', '.join(sorted(unknown))}."
        envish = [k for k in unknown if k.isupper()]
        if envish:
            k = envish[0]
            msg += (f" {k}는 환경변수 이름이라 config.yaml에 적지 않습니다. "
                    f"config.yaml에는 'password_env: {k}'만 두고, 비밀번호는 프로젝트 폴더의 "
                    f".env 파일에 '{k}=비밀번호' 형식으로 적으세요. "
                    f"(config.yaml에 직접 적으려면 password: '비밀번호' 처럼 작은따옴표로 감싸세요)")
        else:
            msg += f" 쓸 수 있는 항목: {', '.join(sorted(known))}"
        raise ConfigError(msg)
    db = DBConfig(name=name, **raw)
    if db.url:
        db.url = os.path.expandvars(db.url)
    elif not db.host and db.dialect != "sqlite":
        raise ConfigError(f"[databases.{name}] url 또는 host가 필요합니다.")
    return db


def parse_table(cfg: "AppConfig", raw: dict) -> TableConfig:
    """화면에서 입력한 테이블 설정 검증용."""
    return _parse_table(raw, cfg.defaults, cfg.databases, cfg.path.parent)


def _parse_table(raw: dict, defaults: dict, dbs: dict, base: Path) -> TableConfig:
    r = {**defaults, **raw}
    name = r.get("name") or r.get("table")
    if not name:
        raise ConfigError("테이블 설정에 name(또는 table)이 없습니다.")
    table = r.get("table") or name
    db = r.get("db") or (next(iter(dbs)) if len(dbs) == 1 else None)
    if db not in dbs:
        raise ConfigError(f"[{name}] db '{db}'가 databases에 없습니다.")

    if r.get("condition"):
        cond = str(r["condition"])
    elif r.get("date_column"):
        c = r["date_column"]
        cond = f"{c} >= :win_start AND {c} < :win_end"
        if r.get("extra_condition"):
            cond = f"({cond}) AND ({r['extra_condition']})"
    else:
        raise ConfigError(f"[{name}] date_column 또는 condition이 필요합니다.")

    cols: list[ColumnRule] = []
    raw_cols = r.get("columns") or {}
    if isinstance(raw_cols, list):
        raw_cols = {c if isinstance(c, str) else c["name"]: ({} if isinstance(c, str) else c) for c in raw_cols}
    for cname, spec in raw_cols.items():
        spec = dict(spec or {})
        spec.pop("name", None)
        if isinstance(spec.get("allowed"), str):
            spec["allowed"] = [s.strip() for s in spec["allowed"].split(",")]
        cols.append(ColumnRule(name=str(cname), **spec))

    src = None
    if r.get("source"):
        s = dict(r["source"])
        if s.get("db") not in dbs:
            raise ConfigError(f"[{name}] source.db '{s.get('db')}'가 databases에 없습니다.")
        if "sql_file" in s:
            s["sql"] = _resolve(base, s.pop("sql_file")).read_text(encoding="utf-8")
        keys = s.get("keys") or []
        if isinstance(keys, str):
            keys = [k.strip() for k in keys.split(",")]
        s["keys"] = keys
        if not s.get("count_only") and not keys:
            raise ConfigError(f"[{name}] source.keys가 필요합니다 (건수만 비교하려면 count_only: true).")
        src = SourceCompare(**s)

    return TableConfig(
        name=str(name),
        table=str(table),
        db=db,
        schedule=parse_schedule(r.get("schedule"), name),
        delay_minutes=int(r.get("delay_minutes", 30)),
        condition=cond,
        window_start_offset=int(r.get("window_start_offset", 0)),
        min_rows=int(r.get("min_rows", 1)),
        max_rows=int(r["max_rows"]) if r.get("max_rows") is not None else None,
        columns=cols,
        check_schema=bool(r.get("check_schema", True)),
        source=src,
        enabled=bool(r.get("enabled", True)),
        description=str(r.get("description", "")),
        group=str(r.get("group", "")),
    )


def load_config(path: str | os.PathLike) -> AppConfig:
    p = Path(path).resolve()
    if not p.exists():
        raise ConfigError(f"설정 파일이 없습니다: {p}")
    # 설정 파일 폴더와 그 상위(프로젝트 폴더)의 .env를 읽는다
    for env_dir in dict.fromkeys([p.parent, p.parent.parent]):
        load_dotenv(env_dir / ".env")
    raw = yaml.safe_load(p.read_text(encoding="utf-8")) or {}
    base = p.parent

    dbs = {n: _parse_db(n, v or {}) for n, v in (raw.get("databases") or {}).items()}
    if not dbs:
        raise ConfigError("databases가 비어 있습니다.")
    for db in dbs.values():
        if db.dialect == "sqlite" and db.database and not db.url:
            db.url = "sqlite:///" + str(_resolve(base, db.database))

    defaults = raw.get("defaults") or {}
    watch = [p]
    table_raws = list(raw.get("tables") or [])
    for tf in raw.get("table_files") or []:
        tfp = _resolve(base, tf)
        watch.append(tfp)
        data = yaml.safe_load(tfp.read_text(encoding="utf-8")) or []
        table_raws.extend(data.get("tables", []) if isinstance(data, dict) else data)

    tables = [_parse_table(t, defaults, dbs, base) for t in table_raws]
    names = [t.name.upper() for t in tables]
    dup = {n for n in names if names.count(n) > 1}
    if dup:
        raise ConfigError(f"테이블 이름이 중복되었습니다: {', '.join(sorted(dup))}")
    raws = {t.name: dict(r) for t, r in zip(tables, table_raws)}
    origin = {t.name: "config" for t in tables}

    # 화면(대시보드)에서 등록·수정한 테이블. 같은 이름이면 설정 파일보다 우선한다.
    ui_file = _resolve(base, raw.get("ui_tables_file", "tables.ui.yaml"))
    watch.append(ui_file)
    if ui_file.exists():
        ui_raws = yaml.safe_load(ui_file.read_text(encoding="utf-8")) or {}
        ui_raws = ui_raws.get("tables", []) if isinstance(ui_raws, dict) else ui_raws
        for r in ui_raws:
            try:
                t = _parse_table(r, defaults, dbs, base)
            except ConfigError as e:
                raise ConfigError(f"{ui_file.name}: {e}") from e
            idx = next((i for i, x in enumerate(tables) if x.name.upper() == t.name.upper()), None)
            if idx is None:
                tables.append(t)
                origin[t.name] = "ui"
            else:
                old = tables[idx].name
                raws.pop(old, None)
                origin.pop(old, None)
                tables[idx] = t
                origin[t.name] = "ui-override"
            raws[t.name] = dict(r)

    return AppConfig(
        path=p,
        databases=dbs,
        tables=tables,
        result_db=_resolve(base, raw.get("result_db", "results/validator.db")),
        oracle_client_lib=raw.get("oracle_client_lib"),
        catchup_hours=float(raw.get("catchup_hours", 6)),
        poll_seconds=int(raw.get("poll_seconds", 20)),
        query_timeout_seconds=int(raw.get("query_timeout_seconds", 300)),
        defaults=defaults,
        ui_tables_file=ui_file,
        table_raws=raws,
        table_origin=origin,
        watch_files=watch,
    )

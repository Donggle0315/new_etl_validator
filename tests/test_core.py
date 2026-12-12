import sqlite3
from datetime import datetime, time, timedelta
from pathlib import Path

import pytest

from etl_validator.checks import norm, type_matches, validate
from etl_validator.config import ConfigError, load_config, parse_schedule
from etl_validator.db import render_sql, used_params
from etl_validator.scheduler import due_slots, tick
from etl_validator.store import Store


def test_schedule_times_and_interval():
    s = parse_schedule({"times": ["13:00", "01:30"]}, "T")
    d = datetime(2026, 12, 12).date()
    assert s.slots_on(d) == [datetime(2026, 12, 12, 1, 30), datetime(2026, 12, 12, 13, 0)]
    s = parse_schedule({"every_minutes": 360, "start": "02:00"}, "T")
    assert [x.hour for x in s.slots_on(d)] == [2, 8, 14, 20]
    s = parse_schedule({"times": ["09:00"], "weekdays": ["MON", "FRI"]}, "T")
    assert s.slots_on(d) == []  # 2026-12-12 = 토요일
    assert parse_schedule(["01:00"], "T").times == [time(1, 0)]
    assert parse_schedule({"times": [60]}, "T").times == [time(1, 0)]  # YAML 1:00 → 60
    with pytest.raises(ConfigError):
        parse_schedule({}, "T")


def test_slots_between_crosses_midnight():
    s = parse_schedule({"every_minutes": 60}, "T")
    out = s.slots_between(datetime(2026, 12, 11, 22, 30), datetime(2026, 12, 12, 1, 0))
    assert out == [datetime(2026, 12, 11, 23), datetime(2026, 12, 12, 0), datetime(2026, 12, 12, 1)]


def test_norm_and_types():
    from decimal import Decimal
    assert norm(Decimal("10.00")) == norm(10) == norm("10") == "10"
    assert norm(1.5) == norm("1.50") == "1.5"
    assert norm("abc  ") == "abc" and norm("") is None
    assert norm(datetime(2026, 1, 2, 3, 4, 5)) == norm("2026-01-02 03:04:05")
    assert type_matches("NUMBER", "NUMERIC(12)") and type_matches("VARCHAR2", "VARCHAR(10)")
    assert type_matches("DATE", "TIMESTAMP") and not type_matches("NUMBER", "VARCHAR2(10)")
    assert type_matches("NUMBER(10)", "NUMBER(10)") and not type_matches("NUMBER(10)", "NUMBER(12)")


def test_params_ignore_literals():
    sql = "IF_DATE >= :win_start AND TO_CHAR(X,'HH24:MI') = '10:00' AND Y < :win_end"
    assert used_params(sql) == {"win_start", "win_end"}
    assert "TO_DATE('2026-12-12 01:00:00'" in render_sql(sql, {"win_start": datetime(2026, 12, 12, 1)})


@pytest.fixture
def env(tmp_path: Path):
    db = tmp_path / "t.db"
    c = sqlite3.connect(db)
    c.execute("CREATE TABLE T (ID INTEGER, NM TEXT, ST TEXT, INTERFACE_DATE TEXT)")
    c.execute("CREATE TABLE S (ID INTEGER, NAME TEXT, SEND_DT TEXT)")
    rows = [(1, "a", "Y", "2026-12-12 01:05:00"), (2, None, "Y", "2026-12-12 01:10:00"),
            (3, "c", "Z", "2026-12-12 01:15:00"), (9, "x", "Y", "2026-12-12 03:00:00")]
    c.executemany("INSERT INTO T VALUES (?,?,?,?)", rows)
    c.executemany("INSERT INTO S VALUES (?,?,?)", [(1, "a", "2026-12-12 01:00:00"), (2, "b", "2026-12-12 01:00:00"),
                                                  (3, "c", "2026-12-12 01:00:00"), (4, "d", "2026-12-12 01:00:00")])
    c.commit()
    c.close()
    (tmp_path / "c.yaml").write_text(f"""
databases:
  tgt: {{dialect: sqlite, database: t.db}}
result_db: r/v.db
tables:
  - name: T
    db: tgt
    schedule: {{every_minutes: 60}}
    delay_minutes: 30
    date_column: INTERFACE_DATE
    columns:
      NM: {{not_null: true}}
      ST: {{allowed: [Y, N]}}
      NOPE: {{}}
    source:
      db: tgt
      keys: [ID]
      sql: SELECT ID, NAME AS NM FROM S WHERE SEND_DT >= :slot AND SEND_DT < :win_end
""", encoding="utf-8")
    cfg = load_config(tmp_path / "c.yaml")
    return cfg, Store(cfg.result_db)


def test_validate_finds_problems(env):
    cfg, store = env
    tc = cfg.table("T")
    slot = datetime(2026, 12, 12, 1)
    r = validate(cfg, tc, *tc.window(slot), slot=slot, store=store)
    assert r["status"] == "FAIL" and r["row_count"] == 3 and r["source_count"] == 4
    got = {(c["item"], c["rule"]): c["status"] for c in r["checks"]}
    assert got[("NOPE", "컬럼 존재")] == "FAIL"
    assert got[("NM", "NOT NULL")] == "FAIL"
    assert got[("ST", "허용 값")] == "FAIL"
    assert got[("NM", "원천 값 일치")] == "FAIL"
    kinds = sorted(d["kind"] for d in r["diffs"])
    assert kinds == ["값불일치", "대상누락"]
    assert len(store.checks_df(r["id"])) == len(r["checks"])

    empty = datetime(2026, 12, 12, 5)
    r2 = validate(cfg, tc, *tc.window(empty), slot=empty)
    assert r2["status"] == "FAIL" and r2["row_count"] == 0


def test_scheduler_tick(env):
    cfg, store = env
    tc = cfg.table("T")
    now = datetime(2026, 12, 12, 2, 40)
    # 처음: 조회 시점이 지난 가장 최근 수행분(02:00 → 02:30)만 검증
    assert due_slots(tc, store, now, 6) == [datetime(2026, 12, 12, 2)]
    assert tick(cfg, store, now) == 1
    assert tick(cfg, store, now) == 0
    # 5시간 뒤 (07:40): 03~07시 수행분 따라잡기
    assert tick(cfg, store, now + timedelta(hours=5)) == 5
    store.put("table_enabled:T", False)
    assert tick(cfg, store, now + timedelta(hours=6)) == 0


def test_nulls_are_not_errors_by_default(env):
    cfg, store = env
    tc = cfg.table("T")
    tc.columns = [c for c in tc.columns if c.name != "NOPE"]
    tc.columns[0].not_null = False  # NM: 빈 값 허용
    tc.source = None
    tc.columns[1].allowed = None
    slot = datetime(2026, 12, 12, 1)
    r = validate(cfg, tc, *tc.window(slot), slot=slot)
    assert r["status"] == "OK"
    nm = [c for c in r["checks"] if c["item"] == "NM" and c["category"] == "컬럼"][0]
    assert nm["rule"] == "NULL 건수(참고)" and nm["actual"].startswith("1건")


def test_dotenv_password_with_special_chars(tmp_path, monkeypatch):
    from etl_validator.config import load_config
    from etl_validator.db import build_url

    monkeypatch.delenv("T_PW", raising=False)
    (tmp_path / ".env").write_text("# 주석\nT_PW=p@ss:w/rd#1$X%\n", encoding="utf-8")
    (tmp_path / "c.yaml").write_text("""
databases:
  t: {dialect: oracle, host: h, port: 1521, service_name: SVC, user: U, password_env: T_PW}
tables: []
""", encoding="utf-8")
    cfg = load_config(tmp_path / "c.yaml")
    db = cfg.databases["t"]
    assert db.resolved_password() == "p@ss:w/rd#1$X%"
    url = build_url(db)
    assert url.password == "p@ss:w/rd#1$X%" and url.host == "h"
    monkeypatch.delenv("T_PW")
    import pytest
    from etl_validator.config import ConfigError
    with pytest.raises(ConfigError):
        db.resolved_password()


def test_registry_save_override_delete(env):
    from etl_validator.config import ConfigError, load_config
    from etl_validator.registry import delete_table, save_table

    cfg, _ = env
    new = {"name": "T2", "table": "T", "db": "tgt", "schedule": {"times": ["13:00", "01:00"]},
           "delay_minutes": 15, "condition": "INTERFACE_DATE >= :win_start AND NM IS NOT NULL", "min_rows": 0}
    assert save_table(cfg, new) == "T2"
    cfg2 = load_config(cfg.path)
    t2 = cfg2.table("T2")
    assert cfg2.table_origin["T2"] == "ui" and t2.delay_minutes == 15 and "NM IS NOT NULL" in t2.condition
    assert [x.hour for x in t2.schedule.times] == [13, 1]
    with pytest.raises(ConfigError):
        save_table(cfg2, {**new, "name": "T"})  # config.yaml 테이블과 이름 충돌
    # config.yaml 테이블을 화면에서 수정 → 우선 적용, 되돌리기
    raw = dict(cfg2.table_raws["T"], delay_minutes=99)
    save_table(cfg2, raw, old_name="T")
    cfg3 = load_config(cfg.path)
    assert cfg3.table("T").delay_minutes == 99 and cfg3.table_origin["T"] == "ui-override"
    assert delete_table(cfg3, "T") == "restored"
    assert delete_table(cfg3, "T2") == "deleted"
    cfg4 = load_config(cfg.path)
    assert cfg4.table("T").delay_minutes == 30 and [t.name for t in cfg4.tables] == ["T"]
    with pytest.raises(ConfigError):
        delete_table(cfg4, "T")  # config.yaml 테이블은 화면에서 삭제 불가

"""명령행: check-conn / list / run / backfill / schedule / purge"""
from __future__ import annotations

import argparse
import logging
import sys
from datetime import datetime, timedelta
from logging.handlers import RotatingFileHandler

from .checks import validate
from .config import ConfigError, load_config
from .db import get_engine, scalar
from .scheduler import next_check, run_forever
from .store import Store

STATUS_MARK = {"OK": "✅", "WARN": "⚠️", "FAIL": "❌", "ERROR": "💥"}


def _dt(s: str) -> datetime:
    for fmt in ("%Y-%m-%d %H:%M:%S", "%Y-%m-%d %H:%M", "%Y-%m-%d"):
        try:
            return datetime.strptime(s, fmt)
        except ValueError:
            pass
    raise argparse.ArgumentTypeError(f"날짜 형식: 'YYYY-MM-DD HH:MM' ({s})")


def _setup_logging(cfg, console=True):
    logdir = cfg.result_db.parent / "logs"
    logdir.mkdir(parents=True, exist_ok=True)
    fh = RotatingFileHandler(logdir / "etl_validator.log", maxBytes=5_000_000, backupCount=5, encoding="utf-8")
    handlers: list[logging.Handler] = [fh]
    if console:
        handlers.append(logging.StreamHandler())
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s",
                        handlers=handlers, force=True)


def _print_run(r: dict) -> None:
    slot = f"{r['slot_time']:%m-%d %H:%M} " if r.get("slot_time") else ""
    print(f"{STATUS_MARK[r['status']]} {r['status']:5} {r['table_name']:<20} {slot}"
          f"[{r['win_start']:%m-%d %H:%M} ~ {r['win_end']:%m-%d %H:%M}]  {r['summary']}")


def main(argv=None) -> int:
    for s in (sys.stdout, sys.stderr):
        try:
            s.reconfigure(encoding="utf-8", errors="replace")  # Windows cp949 콘솔 대비
        except Exception:  # noqa: BLE001
            pass

    ap = argparse.ArgumentParser(prog="etl_validator", description="ETL 수신 테이블 적재 검증")
    ap.add_argument("-c", "--config", default="config/config.yaml")
    sub = ap.add_subparsers(dest="cmd", required=True)

    sub.add_parser("check-conn", help="DB 접속 확인")
    sub.add_parser("list", help="검증 대상 테이블과 다음 검증 시각")

    p = sub.add_parser("run", help="1회 검증 (기본: 가장 최근에 조회 시점이 지난 수행분)")
    p.add_argument("--table", action="append", help="테이블 (여러 번 지정 가능, 생략하면 전체)")
    p.add_argument("--slot", type=_dt, help="수행 시각 지정 (예: '2026-12-12 13:00')")
    p.add_argument("--start", type=_dt, help="직접 구간 지정 시작")
    p.add_argument("--end", type=_dt, help="직접 구간 지정 끝")
    p.add_argument("--no-save", action="store_true", help="결과를 저장하지 않음")

    p = sub.add_parser("backfill", help="기간 안의 모든 수행분을 검증")
    p.add_argument("--table", action="append")
    p.add_argument("--start", type=_dt, required=True)
    p.add_argument("--end", type=_dt, required=True)

    sub.add_parser("schedule", help="자동 검증 상시 실행")

    p = sub.add_parser("purge", help="오래된 검증 이력 삭제")
    p.add_argument("--days", type=int, required=True)
    p.add_argument("--details-only", action="store_true", help="요약은 남기고 상세만 삭제")
    p.add_argument("--table", action="append")
    p.add_argument("-y", "--yes", action="store_true")

    a = ap.parse_args(argv)
    try:
        cfg = load_config(a.config)
    except ConfigError as e:
        print(f"설정 오류: {e}", file=sys.stderr)
        return 2
    _setup_logging(cfg, console=a.cmd == "schedule")

    if a.cmd == "schedule":
        run_forever(a.config)
        return 0

    store = Store(cfg.result_db)

    if a.cmd == "check-conn":
        ok = True
        for name in cfg.databases:
            try:
                eng = get_engine(cfg, name)
                sql = "SELECT 1 FROM DUAL" if eng.dialect.name == "oracle" else "SELECT 1"
                scalar(eng, sql)
                print(f"✅ {name}: 접속 성공 ({eng.dialect.name})")
            except Exception as e:  # noqa: BLE001
                ok = False
                print(f"❌ {name}: {type(e).__name__}: {e}")
        return 0 if ok else 1

    if a.cmd == "list":
        now = datetime.now()
        for t in cfg.tables:
            nc = next_check(t, now)
            nct = f"{nc:%m-%d %H:%M}" if nc else "-"
            print(f"{'●' if t.enabled else '○'} {t.name:<20} {t.schedule.describe():<28} "
                  f"+{t.delay_minutes}분 조회  다음 검증 {nct}")
        return 0

    tables = [cfg.table(n) for n in a.table] if a.table else [t for t in cfg.tables if t.enabled]
    worst = 0
    if a.cmd == "run":
        now = datetime.now()
        for t in tables:
            if a.start and a.end:
                ws, we, slot = a.start, a.end, None
            else:
                if a.slot:
                    slot = a.slot
                else:
                    prev = t.schedule.slots_between(now - timedelta(days=8), now - timedelta(minutes=t.delay_minutes))
                    if not prev:
                        print(f"[{t.name}] 조회 시점이 지난 수행분이 없습니다.")
                        continue
                    slot = prev[-1]
                ws, we = t.window(slot)
            r = validate(cfg, t, ws, we, slot=slot, run_type="manual", store=None if a.no_save else store)
            _print_run(r)
            worst = max(worst, {"OK": 0, "WARN": 0, "FAIL": 1, "ERROR": 1}[r["status"]])
        return worst

    if a.cmd == "backfill":
        for t in tables:
            for slot in t.schedule.slots_between(a.start - timedelta(seconds=1), a.end):
                if t.check_time(slot) > datetime.now():
                    break
                ws, we = t.window(slot)
                r = validate(cfg, t, ws, we, slot=slot, run_type="manual", store=store)
                _print_run(r)
        return 0

    if a.cmd == "purge":
        before = datetime.now() - timedelta(days=a.days)
        if not a.yes:
            ans = input(f"{before:%Y-%m-%d %H:%M} 이전 이력을 {'상세만 ' if a.details_only else ''}삭제할까요? [y/N] ")
            if ans.strip().lower() != "y":
                return 1
        n = store.purge(before, details_only=a.details_only, tables=a.table)
        print(f"{n}건 삭제했습니다.")
        return 0
    return 0


if __name__ == "__main__":
    sys.exit(main())

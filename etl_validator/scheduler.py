"""자동 검증 스케줄러: 수행 시각 + delay_minutes가 지나면 검증한다."""
from __future__ import annotations

import logging
import os
import signal
import subprocess
import sys
import time
from datetime import datetime, timedelta
from pathlib import Path

from .checks import validate
from .config import AppConfig, TableConfig, load_config
from .store import Store, parse_ts, ts

log = logging.getLogger(__name__)

HEARTBEAT_STALE = 90  # 초. 이보다 오래 갱신이 없으면 스케줄러가 멈춘 것으로 본다.


def scheduler_status(store: Store) -> dict:
    hb = store.get("scheduler_heartbeat")
    alive = bool(hb) and (datetime.now() - parse_ts(hb["at"])).total_seconds() < HEARTBEAT_STALE
    return {"alive": alive, "pid": hb.get("pid") if hb else None, "at": hb.get("at") if hb else None,
            "auto_enabled": bool(store.get("auto_enabled", True))}


def due_slots(tc: TableConfig, store: Store, now: datetime, catchup_hours: float) -> list[datetime]:
    """지금 검증해야 할 수행 시각. 처음이면 지금 이후부터, 멈췄던 구간은 catchup_hours 안의 것만."""
    last = store.last_slot(tc.name)
    floor = now - timedelta(hours=catchup_hours)
    latest_due = now - timedelta(minutes=tc.delay_minutes)  # 이 시각 이전 수행분은 조회 시점이 지남
    if last is None:
        # 처음 켤 때: 조회 시점이 막 지난 슬롯 1개는 바로 검증, 그 전은 건너뛴다
        prev = tc.schedule.slots_between(latest_due - timedelta(days=8), latest_due)
        if prev:
            store.set_last_slot(tc.name, prev[-1] - timedelta(seconds=1))
            last = prev[-1] - timedelta(seconds=1)
        else:
            store.set_last_slot(tc.name, latest_due)
            return []
    start = max(last, floor - timedelta(seconds=1))
    return tc.schedule.slots_between(start, latest_due)


def next_check(tc: TableConfig, now: datetime) -> datetime | None:
    slots = tc.schedule.slots_between(now - timedelta(minutes=tc.delay_minutes), now + timedelta(days=8))
    return tc.check_time(slots[0]) if slots else None


def tick(cfg: AppConfig, store: Store, now: datetime | None = None) -> int:
    now = now or datetime.now().replace(microsecond=0)
    n = 0
    if not store.get("auto_enabled", True):
        return 0
    for tc in cfg.tables:
        if not tc.enabled or not store.table_enabled(tc.name):
            continue
        for slot in due_slots(tc, store, now, cfg.catchup_hours):
            if store.get("stop_requested"):
                return n
            # 조회 시점보다 한참 늦게 검증하면(스케줄러가 꺼져 있던 구간) 'catchup'으로 표시
            late = (now - tc.check_time(slot)).total_seconds() > max(cfg.poll_seconds * 3, 120)
            ws, we = tc.window(slot)
            validate(cfg, tc, ws, we, slot=slot, run_type="catchup" if late else "auto", store=store)
            store.set_last_slot(tc.name, slot)
            n += 1
    return n


def run_forever(config_path: str) -> None:
    cfg = load_config(config_path)
    store = Store(cfg.result_db)
    lock = _acquire_lock(cfg.result_db.parent / "scheduler.lock")
    if lock is None:
        st = scheduler_status(store)
        log.warning("다른 스케줄러가 이미 실행 중입니다 (pid %s). 이 프로세스는 종료합니다.", st["pid"] or "확인 중")
        return
    store.put("stop_requested", False)
    mtime = _files_sig(cfg)
    log.info("스케줄러 시작 (pid %s, 테이블 %d개)", os.getpid(), len(cfg.tables))

    stop = {"flag": False}

    def _sig(*_):
        stop["flag"] = True

    signal.signal(signal.SIGINT, _sig)
    signal.signal(signal.SIGTERM, _sig)

    while not stop["flag"]:
        store.put("scheduler_heartbeat", {"pid": os.getpid(), "at": ts(datetime.now())})
        if store.get("stop_requested"):
            log.info("종료 요청을 받아 스케줄러를 끝냅니다.")
            break
        try:
            m = _files_sig(cfg)
            if m != mtime:
                cfg = load_config(config_path)
                mtime = _files_sig(cfg)
                log.info("설정 파일 변경을 반영했습니다 (테이블 %d개).", len(cfg.tables))
        except Exception as e:  # noqa: BLE001
            log.error("설정 파일 다시 읽기 실패 (이전 설정 유지): %s", e)
        try:
            tick(cfg, store)
        except Exception:  # noqa: BLE001
            log.exception("스케줄러 처리 중 오류")
        for _ in range(cfg.poll_seconds):
            if stop["flag"]:
                break
            time.sleep(1)
    store.put("scheduler_heartbeat", None)
    store.put("stop_requested", False)


def _acquire_lock(path: Path):
    """스케줄러는 하나만 돌도록 OS 파일 잠금을 건다. 프로세스가 끝나면(강제 종료 포함) 자동으로 풀린다."""
    path.parent.mkdir(parents=True, exist_ok=True)
    f = open(path, "a+")
    try:
        if os.name == "nt":
            import msvcrt

            f.seek(0)
            msvcrt.locking(f.fileno(), msvcrt.LK_NBLCK, 1)
        else:
            import fcntl

            fcntl.flock(f.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        f.close()
        return None
    return f  # 열어 둔 채로 유지해야 잠금이 유지된다


def _files_sig(cfg: AppConfig) -> tuple:
    """설정 파일들(config.yaml, table_files, 화면 등록 파일)의 수정 시각."""
    return tuple((str(f), f.stat().st_mtime if f.exists() else None) for f in cfg.watch_files)


def spawn_background(config_path: str, log_dir: Path) -> int:
    """대시보드에서 스케줄러를 별도 프로세스로 띄운다 (대시보드를 꺼도 계속 실행)."""
    log_dir.mkdir(parents=True, exist_ok=True)
    out = open(log_dir / "scheduler_console.log", "a", encoding="utf-8")
    cmd = [sys.executable, "-m", "etl_validator", "-c", str(config_path), "schedule"]
    kw: dict = dict(stdout=out, stderr=subprocess.STDOUT, stdin=subprocess.DEVNULL,
                    cwd=str(Path(__file__).resolve().parent.parent))
    if os.name == "nt":
        kw["creationflags"] = subprocess.CREATE_NEW_PROCESS_GROUP | subprocess.DETACHED_PROCESS  # type: ignore[attr-defined]
    else:
        kw["start_new_session"] = True
    env = dict(os.environ, PYTHONIOENCODING="utf-8")
    return subprocess.Popen(cmd, env=env, **kw).pid

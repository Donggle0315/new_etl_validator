"""ETL 수신 검증 대시보드.

실행: streamlit run dashboard/app.py -- --config config/config.yaml
"""
from __future__ import annotations

import argparse
import sys
from datetime import date, datetime, time, timedelta
from pathlib import Path

import pandas as pd
import plotly.graph_objects as go
import streamlit as st

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from etl_validator.checks import validate  # noqa: E402
from etl_validator.config import ConfigError, load_config  # noqa: E402
from etl_validator.scheduler import next_check, scheduler_status, spawn_background  # noqa: E402
from etl_validator.store import Store, parse_ts  # noqa: E402

sys.path.insert(0, str(Path(__file__).resolve().parent))
import table_admin  # noqa: E402

st.set_page_config(page_title="ETL 수신 검증", page_icon="📥", layout="wide")

MARK = {"OK": "✅", "WARN": "⚠️", "FAIL": "❌", "ERROR": "💥"}
BG = {"OK": "#d9f2e1", "WARN": "#fff1c2", "FAIL": "#ffd6d6", "ERROR": "#f2c4f2",
      "미검증": "#e6e6e6", "대기": "#ffffff", "-": "#ffffff"}
RUN_TYPE = {"auto": "자동", "catchup": "자동(지연)", "manual": "수동"}


def _args():
    p = argparse.ArgumentParser()
    p.add_argument("--config", default=str(ROOT / "config" / "config.yaml"))
    a, _ = p.parse_known_args(sys.argv[1:])
    return a


ARGS = _args()


def get_cfg():
    try:
        return load_config(ARGS.config)
    except (ConfigError, OSError) as e:
        st.error(f"설정을 읽지 못했습니다: {e}")
        st.info("`streamlit run dashboard/app.py -- --config <설정파일>` 로 실행하세요.")
        st.stop()


cfg = get_cfg()
store = Store(cfg.result_db)
TABLES = {t.name: t for t in cfg.tables}


def color_status(v):
    key = next((k for k, m in MARK.items() if isinstance(v, str) and (v == k or v.startswith(m))), None)
    if key is None and isinstance(v, str):
        key = "미검증" if v.startswith("미검증") else ("대기" if v.startswith("대기") else None)
    return f"background-color: {BG[key]}" if key else ""


# ===================================================================== 상세 화면
def render_detail(rid: int, key: str) -> None:
    r = store.run(int(rid))
    if not r:
        st.warning("삭제된 실행입니다.")
        return
    tc = TABLES.get(r["table_name"])
    st.markdown(f"#### {MARK[r['status']]} {r['table_name']} · "
                f"{r['slot_time'][:16] if r['slot_time'] else '구간 지정'}  "
                f"<span style='color:gray;font-size:0.8em'>실행 #{r['id']} · {RUN_TYPE.get(r['run_type'], r['run_type'])} · "
                f"{r['started_at']} · {r['duration_sec']}초</span>", unsafe_allow_html=True)
    c = st.columns(4)
    c[0].metric("수신 건수", f"{r['row_count']:,}" if r["row_count"] is not None else "-")
    c[1].metric("기대 건수", f">= {r['min_rows']:,}" + (f", <= {r['max_rows']:,}" if r["max_rows"] is not None else ""))
    if r["source_count"] is not None:
        diff = (r["row_count"] or 0) - r["source_count"]
        c[2].metric("원천 건수", f"{r['source_count']:,}", delta=f"대상 {diff:+,}" if diff else "일치",
                    delta_color="inverse" if diff else "off")
    c[3].metric("조회 구간", f"{r['win_start'][11:16]} ~ {r['win_end'][11:16]}",
                help=f"{r['win_start']} ~ {r['win_end']}")
    if tc is not None and tc.description:
        st.caption(tc.description)

    if r["detail_purged"]:
        st.info("상세 내역은 이력 정리로 삭제되었습니다. 요약만 남아 있습니다.")
        return

    chk = store.checks_df(rid)
    if not chk.empty:
        bad_only = st.toggle("문제 있는 항목만", value=bool((chk.status != "OK").any()), key=f"bad_{key}")
        view = chk[chk.status != "OK"] if bad_only else chk
        view = view.rename(columns={"category": "구분", "item": "대상", "rule": "검사", "status": "결과",
                                    "expected": "기대", "actual": "실제", "message": "설명"})
        view["결과"] = view["결과"].map(lambda s: f"{MARK[s]} {s}")
        st.dataframe(view.style.map(color_status, subset=["결과"]), hide_index=True, width="stretch")

    diffs = store.diffs_df(rid)
    if not diffs.empty:
        st.markdown("**원천 대비 차이 행**")
        kinds = diffs.kind.value_counts()
        st.caption(" · ".join(f"{k} {v:,}건" for k, v in kinds.items()) + "  (설정의 max_diffs까지 저장)")
        dv = diffs.rename(columns={"kind": "유형", "key_text": "키", "column_name": "컬럼",
                                   "source_value": "원천 값", "target_value": "대상 값"})
        st.dataframe(dv, hide_index=True, width="stretch", height=min(400, 40 + 35 * len(dv)))
        st.download_button("차이 행 CSV", dv.to_csv(index=False).encode("utf-8-sig"),
                           f"diff_{r['table_name']}_{r['id']}.csv", "text/csv", key=f"dl_{key}")
    with st.expander("실행한 SQL"):
        st.code(r["sql_text"] or "", language="sql")


# ===================================================================== 시간대별 현황
def slot_grid(day: date, names: list[str]) -> tuple[pd.DataFrame, pd.DataFrame]:
    """(표시용 표, 셀별 run id 표)"""
    start = datetime.combine(day, time(0))
    end = start + timedelta(days=1)
    latest = store.latest_per_slot(start, end)
    by = {(r.table_name, r.slot_time): r for r in latest.itertuples()}
    now = datetime.now()
    cols: set[str] = set()
    cells: dict[str, dict[str, str]] = {}
    ids: dict[str, dict[str, int | None]] = {}
    for n in names:
        tc = TABLES[n]
        cells[n], ids[n] = {}, {}
        for s in tc.schedule.slots_on(day):
            hh = s.strftime("%H:%M")
            cols.add(hh)
            r = by.get((n, s.strftime("%Y-%m-%d %H:%M:%S")))
            if r is not None:
                cnt = f"{int(r.row_count):,}" if pd.notna(r.row_count) else "-"
                cells[n][hh] = f"{MARK[r.status]} {cnt}"
                ids[n][hh] = int(r.id)
            elif tc.check_time(s) > now:
                cells[n][hh] = f"대기 {tc.check_time(s):%H:%M}"
            else:
                cells[n][hh] = "미검증"
    order = sorted(cols)
    grid = pd.DataFrame.from_dict(cells, orient="index").reindex(columns=order).fillna("")
    idg = pd.DataFrame.from_dict(ids, orient="index").reindex(index=grid.index, columns=order)
    return grid, idg


def tab_overview():
    top = st.columns([1.2, 1.5, 2.5, 1.2])
    day = top[0].date_input("날짜", value=date.today(), key="ov_day")
    groups = sorted({t.group for t in cfg.tables if t.group})
    sel_groups = top[1].multiselect("그룹", groups, key="ov_groups") if groups else []
    pool = [t.name for t in cfg.tables if not sel_groups or t.group in sel_groups]
    sel = top[2].multiselect("테이블", pool, key="ov_tables") or pool
    auto = top[3].toggle("30초마다 새로고침", value=False, key="ov_auto")

    @st.fragment(run_every=30 if auto else None)
    def body():
        if not sel:
            st.info("검증 대상 테이블이 없습니다. 설정 파일의 tables를 확인하세요.")
            return
        grid, idg = slot_grid(day, sel)
        flat = [v for row in grid.values for v in row if v]
        cnt = {k: sum(1 for v in flat if v.startswith(m)) for k, m in MARK.items()}
        unchecked = sum(1 for v in flat if v == "미검증")
        waiting = sum(1 for v in flat if v.startswith("대기"))
        st_ = scheduler_status(store)
        m = st.columns(7)
        m[0].metric("정상", cnt["OK"])
        m[1].metric("경고", cnt["WARN"])
        m[2].metric("실패", cnt["FAIL"])
        m[3].metric("오류", cnt["ERROR"])
        m[4].metric("미검증", unchecked, help="조회 시점이 지났는데 검증 결과가 없는 수행분")
        m[5].metric("대기", waiting, help="아직 조회 시점(수행 시각 + 대기 시간)이 안 된 수행분")
        m[6].metric("자동 검증", "실행 중" if st_["alive"] and st_["auto_enabled"] else
                    ("일시 중지" if st_["alive"] else "꺼짐"))

        st.caption("셀 = 해당 수행분의 수신 건수와 검증 결과. 같은 수행분을 여러 번 검증했으면 마지막 결과. "
                   "‘대기 HH:MM’은 그 시각에 조회 예정. 아래 문제 목록이나 ‘실행 이력’ 탭에서 상세를 봅니다.")
        disp = grid.copy()
        disp.insert(0, "스케줄", [f"{TABLES[n].schedule.describe()} (+{TABLES[n].delay_minutes}분)" for n in disp.index])
        st.dataframe(disp.style.map(color_status), width="stretch",
                     height=min(700, 40 + 35 * len(disp)))

        # 문제 목록
        start = datetime.combine(day, time(0))
        latest = store.latest_per_slot(start, start + timedelta(days=1))
        latest = latest[latest.table_name.isin(sel)]
        issues = latest[latest.status != "OK"].sort_values("slot_time", ascending=False)
        left, right = st.columns([1, 1.3])
        with left:
            st.markdown(f"**문제 있는 수행분 {len(issues)}건**")
            if issues.empty:
                st.success("이 날짜에 경고·실패가 없습니다.")
            else:
                iv = pd.DataFrame({
                    "결과": issues.status.map(lambda s: f"{MARK[s]} {s}"),
                    "테이블": issues.table_name,
                    "수행": issues.slot_time.str[11:16],
                    "건수": issues.row_count,
                    "내용": issues.summary,
                })
                ev = st.dataframe(iv.style.map(color_status, subset=["결과"]), hide_index=True, width="stretch",
                                  on_select="rerun", selection_mode="single-row", key="ov_issue_sel",
                                  height=min(500, 40 + 35 * len(iv)))
                rows = ev.selection.rows if ev and ev.selection else []
                if rows:
                    st.session_state["ov_rid"] = int(issues.iloc[rows[0]].id)
        with right:
            # 건수 추이
            tsel = st.selectbox("건수 추이", sel, key="ov_trend_tbl")
            df = store.runs_df(start - timedelta(days=6), start + timedelta(days=1), tables=[tsel])
            df = df[df.slot_time.notna()]
            if df.empty:
                st.caption("검증 이력이 없습니다.")
            else:
                df = df.sort_values("id").drop_duplicates(["slot_time"], keep="last").sort_values("slot_time")
                fig = go.Figure()
                fig.add_bar(x=pd.to_datetime(df.slot_time), y=df.row_count, name="수신 건수",
                            marker_color=[{"OK": "#3b9c5a", "WARN": "#d9a400", "FAIL": "#d64545",
                                           "ERROR": "#a845a8"}[s] for s in df.status],
                            hovertext=df.summary)
                if df.source_count.notna().any():
                    fig.add_scatter(x=pd.to_datetime(df.slot_time), y=df.source_count, name="원천 건수",
                                    mode="lines+markers", line=dict(color="#555", dash="dot"))
                fig.update_layout(height=280, margin=dict(l=10, r=10, t=10, b=10), showlegend=True,
                                  legend=dict(orientation="h", y=1.1))
                st.plotly_chart(fig, width="stretch")
        rid = st.session_state.get("ov_rid")
        if rid and not issues.empty and rid in set(issues.id):
            st.divider()
            render_detail(rid, "ov")

    body()


# ===================================================================== 실행 이력
def tab_history():
    c = st.columns([1.3, 2.5, 1.5, 1.2])
    rng = c[0].date_input("기간", value=(date.today() - timedelta(days=2), date.today()), key="h_rng")
    tsel = c[1].multiselect("테이블", list(TABLES), key="h_tables")
    ssel = c[2].multiselect("결과", list(MARK), key="h_status")
    tysel = c[3].multiselect("실행 구분", list(RUN_TYPE.values()), key="h_types")
    if isinstance(rng, tuple) and len(rng) == 2:
        s, e = rng
    else:
        s = e = rng[0] if isinstance(rng, tuple) else rng
    df = store.runs_df(datetime.combine(s, time(0)), datetime.combine(e + timedelta(days=1), time(0)),
                       tables=tsel or None, limit=5000)
    if ssel:
        df = df[df.status.isin(ssel)]
    df["구분"] = df.run_type.map(lambda x: RUN_TYPE.get(x, x))
    if tysel:
        df = df[df["구분"].isin(tysel)]
    if df.empty:
        st.info("조건에 맞는 실행 이력이 없습니다.")
        return
    view = pd.DataFrame({
        "ID": df.id, "결과": df.status.map(lambda x: f"{MARK[x]} {x}"), "테이블": df.table_name,
        "수행 시각": df.slot_time.fillna("(구간 지정)"), "구간": df.win_start.str[5:16] + " ~ " + df.win_end.str[11:16],
        "건수": df.row_count, "원천": df.source_count, "구분": df["구분"], "검증 시각": df.started_at,
        "내용": df.summary,
    })
    st.caption(f"{len(view):,}건 (최대 5,000건). 행을 선택하면 상세가 보입니다.")
    ev = st.dataframe(view.style.map(color_status, subset=["결과"]), hide_index=True, width="stretch",
                      on_select="rerun", selection_mode="single-row", key="h_sel", height=420)
    st.download_button("목록 CSV", view.to_csv(index=False).encode("utf-8-sig"), "runs.csv", "text/csv")
    rows = ev.selection.rows if ev and ev.selection else []
    if rows:
        st.divider()
        render_detail(int(view.iloc[rows[0]]["ID"]), "h")

    with st.expander("🗑️ 이력 정리"):
        a, b, cc = st.columns(3)
        days = a.number_input("며칠 지난 이력", min_value=1, value=30)
        scope = b.radio("삭제 범위", ["상세 내역만 (요약은 유지)", "실행 이력 전체"], key="p_scope")
        before = datetime.now() - timedelta(days=int(days))
        allr = store.runs_df()
        n = int((allr.started_at < before.strftime("%Y-%m-%d %H:%M:%S")).sum()) if not allr.empty else 0
        cc.metric("대상", f"{n:,}건", help=f"{before:%Y-%m-%d %H:%M} 이전에 검증한 실행")
        ok = st.checkbox("삭제하면 되돌릴 수 없습니다. 확인했습니다.", key="p_ok")
        if st.button("삭제", disabled=not (ok and n), type="primary"):
            k = store.purge(before, details_only=scope.startswith("상세"))
            st.success(f"{k:,}건 정리했습니다.")
            st.rerun()


# ===================================================================== 수동 검증
def tab_manual():
    st.markdown("자동 검증과 별도로 지금 바로 조회합니다. 결과는 이력에 **수동**으로 저장됩니다.")
    names = st.multiselect("테이블", list(TABLES), default=list(TABLES)[:1], key="m_tables")
    mode = st.radio("검증 대상", ["가장 최근 수행분", "수행 시각 지정", "기간 안의 모든 수행분", "조회 구간 직접 지정"],
                    horizontal=True, key="m_mode")
    now = datetime.now().replace(second=0, microsecond=0)
    jobs: list[tuple] = []  # (tc, win_start, win_end, slot)
    if mode == "수행 시각 지정":
        c = st.columns(2)
        d = c[0].date_input("날짜", value=date.today(), key="m_d")
        tm = c[1].time_input("수행 시각", value=time(now.hour, 0), step=timedelta(minutes=10), key="m_t")
        slot = datetime.combine(d, tm)
        for n in names:
            jobs.append((TABLES[n], *TABLES[n].window(slot), slot))
    elif mode == "기간 안의 모든 수행분":
        c = st.columns(4)
        sd = c[0].date_input("시작일", value=date.today(), key="m_sd")
        stt = c[1].time_input("시작 시각", value=time(0, 0), key="m_st")
        ed = c[2].date_input("종료일", value=date.today(), key="m_ed")
        ett = c[3].time_input("종료 시각", value=time(now.hour, now.minute), key="m_et")
        s, e = datetime.combine(sd, stt), datetime.combine(ed, ett)
        for n in names:
            tc = TABLES[n]
            for slot in tc.schedule.slots_between(s - timedelta(seconds=1), e):
                if tc.check_time(slot) <= datetime.now():
                    jobs.append((tc, *tc.window(slot), slot))
    elif mode == "조회 구간 직접 지정":
        c = st.columns(4)
        sd = c[0].date_input("시작일", value=date.today(), key="m_wsd")
        stt = c[1].time_input("시작", value=time(max(now.hour - 1, 0), 0), key="m_wst")
        ed = c[2].date_input("종료일", value=date.today(), key="m_wed")
        ett = c[3].time_input("종료", value=time(now.hour, now.minute), key="m_wet")
        for n in names:
            jobs.append((TABLES[n], datetime.combine(sd, stt), datetime.combine(ed, ett), None))
    else:
        for n in names:
            tc = TABLES[n]
            prev = tc.schedule.slots_between(now - timedelta(days=8), now - timedelta(minutes=tc.delay_minutes))
            if prev:
                jobs.append((tc, *tc.window(prev[-1]), prev[-1]))

    if jobs:
        st.caption(f"검증 {len(jobs)}건: " + ", ".join(
            f"{tc.name} {(sl or ws):%m-%d %H:%M}" for tc, ws, we, sl in jobs[:8]) + (" ..." if len(jobs) > 8 else ""))
    if st.button("▶️ 검증 실행", type="primary", disabled=not jobs):
        prog = st.progress(0.0)
        out = []
        for i, (tc, ws, we, sl) in enumerate(jobs):
            r = validate(cfg, tc, ws, we, slot=sl, run_type="manual", store=store)
            out.append(r)
            prog.progress((i + 1) / len(jobs), text=f"{tc.name} {(sl or ws):%m-%d %H:%M} {r['status']}")
        st.session_state["m_last"] = [r["id"] for r in out]
    ids = st.session_state.get("m_last") or []
    if ids:
        runs = [store.run(i) for i in ids]
        runs = [r for r in runs if r]
        v = pd.DataFrame({
            "ID": [r["id"] for r in runs], "결과": [f"{MARK[r['status']]} {r['status']}" for r in runs],
            "테이블": [r["table_name"] for r in runs], "수행 시각": [r["slot_time"] or "(구간)" for r in runs],
            "건수": [r["row_count"] for r in runs], "내용": [r["summary"] for r in runs],
        })
        ev = st.dataframe(v.style.map(color_status, subset=["결과"]), hide_index=True, width="stretch",
                          on_select="rerun", selection_mode="single-row", key="m_sel")
        rows = ev.selection.rows if ev and ev.selection else []
        pick = int(v.iloc[rows[0]]["ID"]) if rows else (ids[0] if len(ids) == 1 else None)
        if pick:
            st.divider()
            render_detail(pick, "m")


# ===================================================================== 자동 검증
def ensure_scheduler() -> dict:
    """자동 검증이 켜져 있는데 스케줄러가 없으면 띄운다 (설치 직후·PC 재부팅 후 등).

    방금 띄웠는데 살아나지 않으면 60초 동안 다시 띄우지 않고, 시작 로그를 보여 준다.
    """
    s = scheduler_status(store)
    s["starting"] = s["failed"] = False
    if s["alive"] or not s["auto_enabled"]:
        return s
    last = store.get("scheduler_spawned_at")
    since = (datetime.now() - parse_ts(last)).total_seconds() if last else None
    if since is None or since > 60:
        spawn_background(ARGS.config, cfg.result_db.parent / "logs")
        store.put("scheduler_spawned_at", datetime.now().strftime("%Y-%m-%d %H:%M:%S"))
        s["starting"] = True
    elif since < 20:
        s["starting"] = True
    else:
        s["failed"] = True
    return s


def _console_tail(n: int = 15) -> str:
    f = cfg.result_db.parent / "logs" / "scheduler_console.log"
    try:
        return "\n".join(f.read_text(encoding="utf-8", errors="replace").splitlines()[-n:])
    except OSError:
        return "(로그 파일이 없습니다)"


def tab_auto():
    @st.fragment(run_every=10)
    def status_box():
        s = ensure_scheduler()
        c = st.columns([1.3, 1.3, 1.3, 3])
        if s["alive"]:
            c[0].success(f"스케줄러 실행 중 (pid {s['pid']})")
        elif s["starting"]:
            c[0].info("스케줄러를 시작하는 중...")
        elif not s["auto_enabled"]:
            c[0].warning("자동 검증 꺼짐")
        else:
            c[0].error("스케줄러가 시작되지 않습니다")
        on = c[1].toggle("자동 검증 전체", value=s["auto_enabled"], key="a_on")
        if on != s["auto_enabled"]:
            store.put("auto_enabled", on)
            store.put("scheduler_spawned_at", None)
            st.rerun()
        if s["alive"]:
            if c[2].button("스케줄러 종료", help="자동 검증 전체를 끄고 스케줄러를 끝냅니다"):
                store.put("auto_enabled", False)
                store.put("stop_requested", True)
                st.toast("종료를 요청했습니다. 진행 중인 검증을 마치고 끝납니다.")
        elif s["failed"]:
            if c[2].button("다시 시작"):
                store.put("scheduler_spawned_at", None)
                st.rerun()
        c[3].caption(f"마지막 응답: {s['at'] or '-'} · 로그: {cfg.result_db.parent / 'logs'}\n\n"
                     "자동 검증이 켜져 있으면 대시보드를 열 때 스케줄러가 없을 경우 자동으로 띄우며, "
                     "대시보드를 닫아도 스케줄러는 계속 돕니다. "
                     f"꺼져 있던 구간은 최근 {cfg.catchup_hours:g}시간 안의 것만 따라잡습니다.")
        if s["failed"]:
            st.error("스케줄러를 띄웠지만 바로 종료되었습니다. 아래 시작 로그의 오류를 확인하세요.")
            st.code(_console_tail(), language="text")
    status_box()

    now = datetime.now()
    recent = store.runs_df(now - timedelta(days=8), now + timedelta(days=1), limit=20000)
    last_by = recent[recent.run_type.isin(["auto", "catchup"])].drop_duplicates("table_name") if not recent.empty else recent
    rows = []
    for t in cfg.tables:
        lr = last_by[last_by.table_name == t.name].head(1) if not last_by.empty else pd.DataFrame()
        nc = next_check(t, now)
        last_slot = store.last_slot(t.name)
        rows.append({
            "자동 검증": t.enabled and store.table_enabled(t.name),
            "테이블": t.name, "그룹": t.group, "설명": t.description,
            "수행 주기": t.schedule.describe(), "조회 대기(분)": t.delay_minutes,
            "다음 검증": f"{nc:%m-%d %H:%M}" if nc else "-",
            "마지막 자동 검증": (f"{MARK[lr.iloc[0].status]} {lr.iloc[0].slot_time[5:16]} · {lr.iloc[0].summary}"
                           if not lr.empty else "-"),
            "검증 완료 위치": f"{last_slot:%m-%d %H:%M}" if last_slot else "-",
            "설정 사용": t.enabled,
        })
    df = pd.DataFrame(rows)
    st.markdown("**테이블별 자동 검증** — 체크를 바꾸면 10초 안에 스케줄러에 반영됩니다.")
    ed = st.data_editor(df, hide_index=True, width="stretch", key="a_edit",
                        disabled=[c for c in df.columns if c != "자동 검증"],
                        column_config={"설정 사용": st.column_config.CheckboxColumn(help="설정 파일의 enabled")})
    for _, r in ed.iterrows():
        tc = TABLES[r["테이블"]]
        want = bool(r["자동 검증"])
        if not tc.enabled and want:
            st.warning(f"{tc.name}: 설정 파일에 enabled: false로 되어 있어 켤 수 없습니다.")
            continue
        if tc.enabled and want != store.table_enabled(tc.name):
            store.put(f"table_enabled:{tc.name}", want)
            st.toast(f"{tc.name} 자동 검증 {'켬' if want else '끔'}")


# ===================================================================== 설정
def tab_config():
    table_admin.render(cfg)
    with st.expander("설정 파일 · DB 접속 정보 · 테이블별 상세 설정"):
        tab_config_detail()


def tab_config_detail():
    st.caption(f"설정 파일: `{cfg.path}` · 결과 DB: `{cfg.result_db}` — 설정을 고치면 스케줄러는 자동으로 다시 읽고, "
               "이 화면은 새로고침하면 반영됩니다.")
    for name, db in cfg.databases.items():
        if db.url:
            where = db.url.split("@")[-1]  # 계정/비밀번호는 표시하지 않음
        else:
            where = f"{db.dialect} {db.host}:{db.port or ''} / {db.service_name or db.sid or db.database or ''} (user {db.user})"
        st.markdown(f"- **{name}**: `{where}`")
    for t in cfg.tables:
        with st.expander(f"{'●' if t.enabled else '○'} {t.name} — {t.schedule.describe()}, +{t.delay_minutes}분 조회"):
            st.markdown(f"**대상 테이블** `{t.table}` (db: {t.db}) · **최소 건수** {t.min_rows}"
                        + (f" · **최대 건수** {t.max_rows}" if t.max_rows is not None else ""))
            st.markdown(f"**조회 구간** 수행 시각 {t.window_start_offset:+d}분 ~ 수행 시각 +{t.delay_minutes}분")
            st.code(f"SELECT COUNT(*) FROM {t.table}\n WHERE {t.condition}", language="sql")
            if t.columns:
                st.dataframe(pd.DataFrame([{
                    "컬럼": c.name, "기대 타입": c.type or "", "NOT NULL": "✔" if c.not_null else "",
                    "허용 값": ", ".join(map(str, c.allowed)) if c.allowed else "",
                    "NULL 허용 비율": f"{c.max_null_ratio:.0%}" if c.max_null_ratio is not None else "",
                } for c in t.columns]), hide_index=True, width="stretch")
            if t.source:
                st.markdown(f"**원천 비교** (db: {t.source.db}, " +
                            ("건수만" if t.source.count_only else f"키: {', '.join(t.source.keys)}") + ")")
                st.code(t.source.sql.strip(), language="sql")


# ===================================================================== 레이아웃
st.title("📥 ETL 수신 검증")
_sched = ensure_scheduler()
if _sched["failed"]:
    st.error("자동 검증 스케줄러가 시작되지 않습니다. ‘⏱️ 자동 검증’ 탭에서 시작 로그를 확인하세요.")
tabs = st.tabs(["📊 시간대별 현황", "🔍 실행 이력 · 상세", "▶️ 수동 검증", "⏱️ 자동 검증", "📝 테이블 관리"])
with tabs[0]:
    tab_overview()
with tabs[1]:
    tab_history()
with tabs[2]:
    tab_manual()
with tabs[3]:
    tab_auto()
with tabs[4]:
    tab_config()

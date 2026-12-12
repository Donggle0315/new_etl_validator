"""대시보드 '테이블 관리' 화면: 테이블 등록·수정·삭제, 조회 조건 설정과 미리보기."""
from __future__ import annotations

from datetime import datetime, timedelta

import pandas as pd
import streamlit as st

from etl_validator.checks import validate
from etl_validator.config import AppConfig, ConfigError, parse_table
from etl_validator.db import get_columns, get_engine
from etl_validator.registry import delete_table, guess_date_columns, list_tables, save_table

NEW = "➕ 새 테이블 등록"
ORIGIN = {"config": "config.yaml", "ui": "화면 등록", "ui-override": "화면에서 수정"}
WEEKDAYS = ["MON", "TUE", "WED", "THU", "FRI", "SAT", "SUN"]
WD_KO = dict(zip(WEEKDAYS, "월화수목금토일"))
MARK = {"OK": "✅", "WARN": "⚠️", "FAIL": "❌", "ERROR": "💥"}


def _wd_list(v) -> list[str]:
    out = []
    for w in v or []:
        if isinstance(w, int):
            out.append(WEEKDAYS[w])
        else:
            w = str(w).upper()
            out.append(next((k for k, ko in WD_KO.items() if ko == w), w))
    return [w for w in out if w in WEEKDAYS]


def _times_text(v) -> str:
    if v is None:
        return ""
    if not isinstance(v, list):
        v = [v]
    return ", ".join(f"{x // 60:02d}:{x % 60:02d}" if isinstance(x, int) else str(x) for x in v)


def render(cfg: AppConfig) -> None:
    # ------------------------------------------------------------ 목록
    rows = []
    for t in cfg.tables:
        rows.append({
            "테이블": t.name, "실제 테이블": t.table, "DB": t.db, "그룹": t.group,
            "수행": t.schedule.describe(), "조회": f"+{t.delay_minutes}분",
            "조회 조건": t.condition.replace("\n", " "),
            "사용": "●" if t.enabled else "○", "등록 위치": ORIGIN.get(cfg.table_origin.get(t.name, ""), ""),
        })
    st.markdown(f"**등록된 테이블 {len(rows)}개**")
    if rows:
        st.dataframe(pd.DataFrame(rows), hide_index=True, width="stretch",
                     height=min(320, 40 + 35 * len(rows)))
    st.caption(f"화면에서 저장한 설정은 `{cfg.ui_tables_file}`에 기록되고, 실행 중인 스케줄러는 20초 안에 반영합니다. "
               "config.yaml에 있는 테이블을 여기서 수정하면 원본은 그대로 두고 화면 설정이 우선합니다.")

    # ------------------------------------------------------------ 선택
    if "ta_sel_next" in st.session_state:
        st.session_state["ta_sel"] = st.session_state.pop("ta_sel_next")
    opts = [NEW] + [t.name for t in cfg.tables]
    if st.session_state.get("ta_sel") not in opts:
        st.session_state["ta_sel"] = NEW
    sel = st.selectbox("편집할 테이블", opts, key="ta_sel")
    is_new = sel == NEW
    raw = {} if is_new else dict(cfg.table_raws.get(sel, {}))
    d = {**cfg.defaults, **raw}
    ver = st.session_state.get("ta_ver", 0)
    k = f"ta_{sel}_{ver}_"  # 테이블을 바꾸거나 저장하면 입력칸을 새로 채운다
    origin = None if is_new else cfg.table_origin.get(sel)
    if origin == "config":
        st.info("config.yaml에 있는 테이블입니다. 저장하면 화면 설정으로 덮어쓰며, 원본 파일은 바뀌지 않습니다.")
    elif origin == "ui-override":
        st.info("config.yaml의 테이블을 화면에서 수정한 상태입니다. ‘원래 설정으로 되돌리기’로 되돌릴 수 있습니다.")

    dbs = list(cfg.databases)

    # ------------------------------------------------------------ 1. 기본
    st.markdown("##### 1. 기본 정보")
    c = st.columns([1.3, 1.6, 0.9, 1, 1.6])
    name = c[0].text_input("이름 (화면 표시용)", value=str(d.get("name", "")), key=k + "name",
                           placeholder="TB_ORDER_RCV")
    if k + "table" not in st.session_state:
        st.session_state[k + "table"] = str(raw.get("table", "") or "")
    table = c[1].text_input("실제 테이블 (스키마.테이블)", key=k + "table",
                            placeholder="비우면 이름과 같음 · 예: MY_APP.TB_ORDER_RCV")
    db = c[2].selectbox("DB", dbs, index=dbs.index(d["db"]) if d.get("db") in dbs else 0, key=k + "db")
    group = c[3].text_input("그룹", value=str(d.get("group", "")), key=k + "group")
    desc = c[4].text_input("설명", value=str(d.get("description", "")), key=k + "desc")
    enabled = st.checkbox("사용 (끄면 자동 검증 대상에서 빠짐)", value=bool(d.get("enabled", True)), key=k + "enabled")

    with st.expander("🔎 DB에서 테이블 찾기"):
        f = st.columns([1, 1.5, 0.8])
        schema = f[0].text_input("스키마 (비우면 접속 계정)", key=k + "f_schema")
        like = f[1].text_input("이름에 포함", key=k + "f_like", placeholder="RCV")
        if f[2].button("찾기", key=k + "f_btn"):
            try:
                st.session_state[k + "found"] = list_tables(cfg, db, schema or None, like)[:500]
            except Exception as e:  # noqa: BLE001
                st.error(f"조회 실패: {e}")
        found = st.session_state.get(k + "found")
        if found is not None:
            if not found:
                st.caption("찾은 테이블이 없습니다.")
            else:
                pick = st.selectbox(f"찾은 테이블 {len(found)}개", found, key=k + "f_pick")

                def _use(p=pick):
                    st.session_state[k + "table"] = p
                    st.session_state.pop(k + "catalog", None)

                st.button("이 테이블 사용", on_click=_use, key=k + "f_use")

    target_table = (table or name).strip()

    # ------------------------------------------------------------ 2. 스케줄
    st.markdown("##### 2. 인터페이스 수행 시각과 조회 시점")
    sch = d.get("schedule") or {}
    if isinstance(sch, (list, str, int)):
        sch = {"times": sch if isinstance(sch, list) else [sch]}
    c = st.columns([1.2, 2.2, 1.6])
    mode = c[0].radio("수행 방식", ["정해진 시각", "N분마다"], key=k + "s_mode",
                      index=1 if sch.get("every_minutes") else 0)
    if mode == "정해진 시각":
        times = c[1].text_input("수행 시각 (쉼표로 구분)", value=_times_text(sch.get("times")) or "01:00",
                                key=k + "s_times", placeholder="01:00, 13:00")
        sched = {"times": [t.strip() for t in times.split(",") if t.strip()]}
    else:
        cc = c[1].columns(2)
        every = cc[0].number_input("간격(분)", min_value=1, value=int(sch.get("every_minutes") or 60), key=k + "s_every")
        start = cc[1].text_input("시작 시각", value=_times_text(sch.get("start")) or "00:00", key=k + "s_start")
        sched = {"every_minutes": int(every), "start": start.strip()}
    wds = c[2].multiselect("요일 (비우면 매일)", WEEKDAYS, default=_wd_list(sch.get("weekdays")),
                           format_func=lambda w: WD_KO[w], key=k + "s_wd")
    if wds:
        sched["weekdays"] = wds
    c = st.columns(3)
    delay = c[0].number_input("조회 대기 (수행 후 N분 뒤 조회)", min_value=0, value=int(d.get("delay_minutes", 30)),
                              key=k + "delay")
    offset = c[1].number_input("조회 구간 시작 (수행 시각 기준 ±분)", value=int(d.get("window_start_offset", 0)),
                               step=5, key=k + "offset", help="수행 전에 적재가 시작되면 음수로 (예: -10)")
    c[2].markdown(f"<div style='padding-top:1.9rem;color:gray'>예) 13:00 수행 → 구간 "
                  f"{(datetime(2000, 1, 1, 13) + timedelta(minutes=int(offset))):%H:%M} ~ "
                  f"{(datetime(2000, 1, 1, 13) + timedelta(minutes=int(delay))):%H:%M}, "
                  f"{(datetime(2000, 1, 1, 13) + timedelta(minutes=int(delay))):%H:%M}에 조회</div>",
                  unsafe_allow_html=True)

    # ------------------------------------------------------------ 3. 조회 조건
    st.markdown("##### 3. 조회 조건")
    catalog: dict | None = st.session_state.get(k + "catalog")
    cmode = st.radio("조건 방식", ["날짜 컬럼 + 추가 조건", "WHERE 조건 직접 작성"], horizontal=True, key=k + "c_mode",
                     index=1 if raw.get("condition") else 0)
    if cmode.startswith("날짜"):
        c = st.columns([1.2, 2.8])
        cur = str(d.get("date_column") or "")
        if catalog:
            sugg = guess_date_columns(catalog)
            opts_dc = list(dict.fromkeys(([cur] if cur else []) + sugg + list(catalog)))
            date_col = c[0].selectbox("적재 시각 컬럼", opts_dc, key=k + "c_datecol_sel",
                                      help="날짜 타입·적재 관련 이름의 컬럼을 위에 보여 줍니다")
        else:
            date_col = c[0].text_input("적재 시각 컬럼", value=cur or "INTERFACE_DATE", key=k + "c_datecol",
                                       help="아래 ‘DB에서 컬럼 불러오기’를 누르면 목록에서 고를 수 있습니다")
        extra = c[1].text_area("추가 조건 (선택, AND로 붙음)", value=str(d.get("extra_condition", "") or ""),
                               key=k + "c_extra", height=68, placeholder="IF_FLAG = 'Y' AND IF_STATUS IN ('I','U')")
        cond_part = {"date_column": date_col.strip(), "extra_condition": extra.strip()}
    else:
        default_cond = str(d.get("condition") or
                           f"{d.get('date_column') or 'INTERFACE_DATE'} >= :win_start AND "
                           f"{d.get('date_column') or 'INTERFACE_DATE'} < :win_end")
        cond = st.text_area("WHERE 조건", value=default_cond, key=k + "c_sql", height=110,
                            help=":win_start = 구간 시작, :win_end = 구간 끝(조회 시각), :slot = 수행 시각. "
                                 "Oracle 함수(TRUNC, TO_CHAR 등)도 쓸 수 있습니다.")
        cond_part = {"condition": cond.strip()}
        if ":win_start" not in cond and ":slot" not in cond:
            st.warning("조건에 :win_start나 :slot이 없어 수행 시각과 상관없이 같은 행을 셉니다. 의도한 것인지 확인하세요.")
    c = st.columns([1, 1, 2])
    min_rows = c[0].number_input("최소 건수 (미만이면 실패)", min_value=0, value=int(d.get("min_rows", 1)), key=k + "min")
    use_max = c[1].checkbox("최대 건수 지정", value=d.get("max_rows") is not None, key=k + "use_max")
    max_rows = c[1].number_input("최대 건수", min_value=0, value=int(d.get("max_rows") or 100000), key=k + "max",
                                 disabled=not use_max, label_visibility="collapsed")

    # ------------------------------------------------------------ 4. 컬럼 검사
    st.markdown("##### 4. 컬럼 검사 (선택)")
    c = st.columns([1.2, 3])
    if c[0].button("DB에서 컬럼 불러오기", key=k + "load_cols", disabled=not target_table):
        try:
            st.session_state[k + "catalog"] = get_columns_cached(cfg, db, target_table)
            st.session_state[k + "cols_ver"] = st.session_state.get(k + "cols_ver", 0) + 1
            st.rerun()
        except Exception as e:  # noqa: BLE001
            st.error(f"컬럼을 읽지 못했습니다 ({target_table}): {e}")
    c[1].caption("검사할 컬럼만 ‘검사’에 체크합니다. 빈 값(NULL)은 기본적으로 정상이며, "
                 "비면 안 되는 컬럼만 NOT NULL에 체크하세요. 허용 값은 쉼표로 구분합니다.")
    raw_cols = d.get("columns") or {}
    if isinstance(raw_cols, list):
        raw_cols = {x if isinstance(x, str) else x["name"]: ({} if isinstance(x, str) else x) for x in raw_cols}
    col_rows = []
    for cn, spec in raw_cols.items():
        spec = spec or {}
        al = spec.get("allowed")
        col_rows.append({"검사": True, "컬럼": str(cn), "DB 타입": (catalog or {}).get(str(cn).upper(), ""),
                         "기대 타입": spec.get("type") or "", "NOT NULL": bool(spec.get("not_null")),
                         "허용 값": ", ".join(map(str, al)) if isinstance(al, list) else (al or ""),
                         "NULL 경고 비율(%)": (spec.get("max_null_ratio") * 100) if spec.get("max_null_ratio") is not None else None})
    if catalog:
        have = {r["컬럼"].upper() for r in col_rows}
        for cn, ty in catalog.items():
            if cn not in have:
                col_rows.append({"검사": False, "컬럼": cn, "DB 타입": ty, "기대 타입": "", "NOT NULL": False,
                                 "허용 값": "", "NULL 경고 비율(%)": None})
    col_df = pd.DataFrame(col_rows, columns=["검사", "컬럼", "DB 타입", "기대 타입", "NOT NULL", "허용 값", "NULL 경고 비율(%)"])
    col_df = col_df.astype({"검사": bool, "NOT NULL": bool, "NULL 경고 비율(%)": float})
    edited = st.data_editor(
        col_df, key=k + f"cols_{st.session_state.get(k + 'cols_ver', 0)}", hide_index=True, width="stretch",
        num_rows="dynamic", height=min(420, 40 + 35 * max(3, len(col_df) + 1)),
        column_config={
            "검사": st.column_config.CheckboxColumn(width="small"),
            "DB 타입": st.column_config.TextColumn(disabled=True),
            "기대 타입": st.column_config.TextColumn(help="NUMBER, VARCHAR2, DATE 등. 다르면 경고"),
            "NOT NULL": st.column_config.CheckboxColumn(help="체크하면 빈 값이 1건이라도 있을 때 실패"),
            "허용 값": st.column_config.TextColumn(help="예: 01, 02, 09 (빈 값은 허용)"),
            "NULL 경고 비율(%)": st.column_config.NumberColumn(min_value=0, max_value=100, help="넘으면 경고. 비우면 검사 안 함"),
        })
    columns: dict = {}
    for _, r in edited.iterrows():
        cn = str(r["컬럼"] or "").strip()
        if not cn or not bool(r["검사"]):
            continue
        spec = {}
        if str(r["기대 타입"] or "").strip():
            spec["type"] = str(r["기대 타입"]).strip().upper()
        if bool(r["NOT NULL"]):
            spec["not_null"] = True
        if str(r["허용 값"] or "").strip():
            spec["allowed"] = [v.strip() for v in str(r["허용 값"]).split(",") if v.strip()]
        if pd.notna(r["NULL 경고 비율(%)"]):
            spec["max_null_ratio"] = round(float(r["NULL 경고 비율(%)"]) / 100, 4)
        columns[cn] = spec
    check_schema = st.checkbox("컬럼이 테이블에 있는지·타입 확인", value=bool(d.get("check_schema", True)),
                               key=k + "chk_schema")

    # ------------------------------------------------------------ 5. 원천 비교
    src = d.get("source") or {}
    with st.expander("5. 원천(송신 쪽)과 비교 (선택)", expanded=bool(src)):
        use_src = st.checkbox("원천과 비교", value=bool(src), key=k + "src_on")
        source = None
        if use_src:
            c = st.columns([1, 1.4, 2])
            sdb = c[0].selectbox("원천 DB", dbs, index=dbs.index(src["db"]) if src.get("db") in dbs else 0,
                                 key=k + "src_db")
            smode = c[1].radio("비교 방식", ["건수만", "키로 행·값 비교"], key=k + "src_mode",
                               index=0 if src.get("count_only") or not src else 1)
            keys = src.get("keys") or []
            keys_txt = c[2].text_input("키 컬럼 (쉼표)", value=", ".join(keys) if isinstance(keys, list) else str(keys),
                                       key=k + "src_keys", disabled=smode == "건수만")
            ssql = st.text_area("원천 SQL", value=str(src.get("sql", "") or ""), key=k + "src_sql", height=120,
                                placeholder="SELECT ORD_NO AS ORDER_ID, STAT AS ORD_STAT\n  FROM SRC.ORDER\n"
                                            " WHERE SEND_DT >= :slot AND SEND_DT < :win_end",
                                help="원천 컬럼에 ‘대상 컬럼명’으로 별칭을 붙이면 그 이름끼리 값을 비교합니다.")
            source = {"db": sdb, "sql": ssql.strip()}
            if smode == "건수만":
                source["count_only"] = True
            else:
                source["keys"] = [x.strip() for x in keys_txt.split(",") if x.strip()]
                source["max_rows"] = int(src.get("max_rows", 50000))

    # ------------------------------------------------------------ 결과 설정
    new_raw = {"name": name.strip(), "table": table.strip() if table.strip() and table.strip() != name.strip() else None,
               "db": db if (db != cfg.defaults.get("db") or "db" in raw) else None,
               "group": group.strip(), "description": desc.strip(),
               "schedule": sched, "delay_minutes": int(delay),
               "window_start_offset": int(offset) or None, **cond_part,
               "min_rows": int(min_rows), "max_rows": int(max_rows) if use_max else None,
               "columns": columns, "check_schema": None if check_schema else False,
               "enabled": None if enabled else False, "source": source}
    parsed = None
    err = None
    try:
        if not name.strip():
            raise ConfigError("이름을 입력하세요.")
        from etl_validator.registry import clean
        parsed = parse_table(cfg, clean(new_raw))
    except (ConfigError, ValueError, TypeError) as e:
        err = str(e)

    st.divider()
    if parsed is not None:
        st.code(f"-- {parsed.schedule.describe()}, 수행 +{parsed.delay_minutes}분에 조회\n"
                f"SELECT COUNT(*) FROM {parsed.table}\n WHERE {parsed.condition}", language="sql")
    elif not name.strip():
        st.info("이름을 입력하면 조회 SQL이 여기에 표시됩니다.")
    elif err:
        st.warning(f"설정을 확인하세요: {err}")

    # ------------------------------------------------------------ 미리보기 / 저장 / 삭제
    c = st.columns([2.2, 1, 1, 1.6])
    slot = None
    if parsed is not None:
        now = datetime.now()
        prev = parsed.schedule.slots_between(now - timedelta(days=8), now - timedelta(minutes=parsed.delay_minutes))
        prev = list(reversed(prev[-48:]))
        if prev:
            slot = c[0].selectbox("미리보기할 수행분", prev, format_func=lambda s: f"{s:%m-%d %H:%M} 수행",
                                  key=k + "pv_slot_" + parsed.schedule.describe() + str(parsed.delay_minutes))
    if c[1].button("🔎 미리보기", disabled=slot is None, key=k + "pv",
                   help="저장하지 않고 지금 설정으로 조회해 봅니다"):
        with st.spinner("조회 중..."):
            r = validate(cfg, parsed, *parsed.window(slot), slot=slot, run_type="manual", store=None)
        st.session_state[k + "pv_result"] = r
    if c[2].button("💾 저장", type="primary", disabled=parsed is None, key=k + "save"):
        try:
            saved = save_table(cfg, new_raw, old_name=None if is_new else sel)
            st.session_state["ta_sel_next"] = saved
            st.session_state["ta_ver"] = ver + 1
            st.session_state["ta_flash"] = f"‘{saved}’ 저장했습니다. 자동 검증은 다음 수행분부터 적용됩니다."
            st.rerun()
        except (ConfigError, OSError) as e:
            st.error(str(e))
    if origin in ("ui", "ui-override"):
        label = "원래 설정으로 되돌리기" if origin == "ui-override" else "🗑️ 삭제"
        with c[3].popover(label):
            st.write("config.yaml의 원래 설정으로 되돌립니다." if origin == "ui-override"
                     else f"‘{sel}’ 테이블 등록을 삭제합니다. 검증 이력은 남습니다.")
            if st.button("확인", key=k + "del"):
                try:
                    how = delete_table(cfg, sel)
                    st.session_state["ta_sel_next"] = sel if how == "restored" else NEW
                    st.session_state["ta_ver"] = ver + 1
                    st.session_state["ta_flash"] = f"‘{sel}’ " + ("원래 설정으로 되돌렸습니다." if how == "restored" else "삭제했습니다.")
                    st.rerun()
                except (ConfigError, OSError) as e:
                    st.error(str(e))

    if msg := st.session_state.pop("ta_flash", None):
        st.success(msg)

    r = st.session_state.get(k + "pv_result")
    if r:
        st.markdown(f"**미리보기 결과** {MARK[r['status']]} {r['status']} · "
                    f"구간 {r['win_start']:%m-%d %H:%M} ~ {r['win_end']:%H:%M} · {r['summary']}")
        chk = pd.DataFrame(r["checks"]).rename(columns={"category": "구분", "item": "대상", "rule": "검사", "status": "결과",
                                                        "expected": "기대", "actual": "실제", "message": "설명"})
        if not chk.empty:
            chk["결과"] = chk["결과"].map(lambda s: f"{MARK[s]} {s}")
            st.dataframe(chk, hide_index=True, width="stretch")
        with st.expander("실행한 SQL"):
            st.code(r["sql_text"], language="sql")


@st.cache_data(ttl=300, show_spinner=False)
def _cols(cfg_path: str, db: str, table: str, _cfg: AppConfig) -> dict:
    return get_columns(get_engine(_cfg, db), table)


def get_columns_cached(cfg: AppConfig, db: str, table: str) -> dict:
    return _cols(str(cfg.path), db, table, cfg)

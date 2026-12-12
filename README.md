# ETL 수신 검증 (new_etl_validator)

신규 ETL로 전환한 뒤, **내 시스템(수신 DB)** 에 데이터가 제대로 들어오는지 테이블·수행 시각별로 자동 확인합니다.

- **들어왔는지 / 몇 건인지**: 수행 시각 + 대기 시간이 지나면 `INTERFACE_DATE`가 구간 안인 행을 셉니다. 0건이면 미수신(FAIL).
- **컬럼 매핑이 맞는지**
  - 스키마: 기대한 컬럼이 있는지, 타입 계열이 맞는지
  - 값: 허용 값 밖의 코드. 빈 값(NULL)은 정상으로 보고 건수만 참고로 표시합니다
    (키 컬럼처럼 비면 안 되는 컬럼만 `not_null: true`로 지정)
  - (선택) 원천 비교: 송신 원천을 조회할 수 있으면 원천 SQL 결과와 키 단위로 맞춰 누락·초과·값 불일치를 찾습니다
- **화면**: 테이블 × 수행 시각 표에 건수와 결과(✅⚠️❌)를 보여 주고, 클릭하면 상세와 실행한 SQL을 봅니다.

```
수행 시각 13:00 ──(적재 중)──▶ 13:40 조회:  WHERE INTERFACE_DATE >= 13:00 AND INTERFACE_DATE < 13:40
                                   └ delay_minutes: 40
```

## 빠른 시작 (데모, SQLite)

```bash
python3 -m venv .venv && .venv/bin/pip install -r requirements.txt
.venv/bin/python demo/make_demo.py                      # 최근 24시간치 샘플 (문제를 일부러 넣어 둠)
.venv/bin/python -m etl_validator -c demo/config.demo.yaml backfill \
    --start "$(date -v-12H '+%Y-%m-%d %H:00')" --end "$(date '+%Y-%m-%d %H:%M')"
.venv/bin/streamlit run dashboard/app.py -- --config demo/config.demo.yaml
```

## 실제 환경 (Windows)

```bat
python -m venv .venv
.venv\Scripts\pip install -r requirements.txt
copy config\config.example.yaml config\config.yaml      :: 접속 정보와 테이블 작성
copy .env.example .env                                   :: DB 비밀번호 작성
.venv\Scripts\python -m etl_validator check-conn         :: 접속 확인
.venv\Scripts\python -m etl_validator list               :: 테이블·스케줄·다음 검증 시각
.venv\Scripts\python -m etl_validator run --table TB_ORDER_RCV   :: 가장 최근 수행분 1회 검증
run_dashboard.bat                                        :: 화면 (http://localhost:8501)
```

### DB 비밀번호 (.env)

프로젝트 폴더의 `.env` 파일에 비밀번호를 **그대로** 적습니다. 따옴표나 이스케이프는 필요 없습니다.

```
TARGET_DB_PW=my@pass#1
SOURCE_DB_PW=src@pw
```

- 설정 파일의 `password_env: TARGET_DB_PW`가 이 값을 읽습니다. `@ : / # $ %`가 있어도 그대로 동작합니다.
- 줄 끝 주석은 쓸 수 없습니다(`#`도 비밀번호로 읽음). 주석은 줄 맨 앞에 `#`로 씁니다.
- 앞뒤에 공백이 있는 비밀번호만 `"  pw  "`처럼 따옴표로 감쌉니다.
- 같은 이름의 환경변수가 이미 있으면 그 값을 씁니다.
- `.env`는 `.gitignore`에 있어 GitHub에 올라가지 않습니다.

자동 검증이 켜져 있으면(기본값) 대시보드를 열 때 스케줄러가 없을 경우 자동으로 띄웁니다.
대시보드를 닫아도 스케줄러는 계속 돕니다. PC를 재부팅하면 대시보드를 한 번 열거나,
Windows 작업 스케줄러에 `python -m etl_validator -c config\config.yaml schedule`을 로그온 시 실행으로 등록합니다.

## 화면에서 테이블 등록 (📝 테이블 관리)

대시보드의 **📝 테이블 관리** 탭에서 테이블을 등록·수정·삭제합니다.

1. **편집할 테이블**에서 `➕ 새 테이블 등록` 또는 기존 테이블을 고릅니다.
2. **기본 정보**: 이름, 실제 테이블(스키마.테이블). `🔎 DB에서 테이블 찾기`로 검색해 고를 수 있습니다.
3. **수행 시각과 조회 시점**: 정해진 시각(`01:00, 13:00`) 또는 N분마다, 요일, 조회 대기(분), 구간 시작(±분).
4. **조회 조건**
   - *날짜 컬럼 + 추가 조건*: 적재 시각 컬럼을 고르고(`DB에서 컬럼 불러오기`를 누르면 목록 제공) `IF_FLAG = 'Y'` 같은 조건을 덧붙입니다.
   - *WHERE 조건 직접 작성*: `:win_start`, `:win_end`, `:slot`(수행 시각)을 써서 자유롭게 작성합니다.
   - 최소·최대 건수
5. **컬럼 검사**(선택): 불러온 컬럼 중 검사할 것만 체크하고 NOT NULL·허용 값·기대 타입을 지정합니다.
6. **원천 비교**(선택): 원천 SQL과 건수 또는 키 단위로 비교합니다.
7. **🔎 미리보기**로 저장 전에 최근 수행분을 실제로 조회해 보고, **💾 저장**합니다.

- 저장 위치: 설정 파일 옆의 `tables.ui.yaml` (GitHub에 올라가지 않음). 직접 고쳐도 됩니다.
- 실행 중인 스케줄러는 20초 안에 반영하며, 새 테이블은 조회 시점이 지난 가장 최근 수행분부터 자동 검증합니다.
- config.yaml에 있는 테이블을 화면에서 수정하면 원본은 그대로 두고 화면 설정이 우선합니다.
  **원래 설정으로 되돌리기**로 되돌립니다. config.yaml 테이블 자체를 지우려면 config.yaml에서 지웁니다.

## 테이블 설정

```yaml
tables:
  - name: TB_ORDER_RCV
    table: MY_APP.TB_ORDER_RCV
    schedule: {times: ["01:00", "13:00"]}     # 또는 {every_minutes: 30, start: "00:10"}, weekdays: [MON..FRI]
    delay_minutes: 40                          # 수행 40분 뒤 조회
    date_column: INTERFACE_DATE                # 구간 조건 자동 생성
    extra_condition: IF_FLAG = 'Y'             # (선택) 추가 조건
    # condition: "... :win_start ... :win_end ..."   # 조건을 직접 쓸 때
    # window_start_offset: -10                 # 구간 시작을 수행 10분 전으로
    min_rows: 1                                # 이보다 적으면 FAIL (max_rows도 가능)
    columns:
      ORDER_ID: {type: NUMBER, not_null: true}
      ORD_STAT: {allowed: ["01", "02", "09"]}
      REMARK:   {}                             # 빈 값 허용 (기본)
    source:                                    # (선택) 원천 비교
      db: source
      keys: [ORDER_ID]
      sql: SELECT ORD_NO AS ORDER_ID, STAT AS ORD_STAT FROM SRC.ORD WHERE SEND_DT >= :slot AND SEND_DT < :win_end
      # count_only: true                       # 건수만 비교
```

전체 예시는 `config/config.example.yaml`에 있습니다. 설정을 고치면 실행 중인 스케줄러가 자동으로 다시 읽습니다.

## 결과 판정

| 결과 | 기준 |
|---|---|
| ✅ OK | 건수 범위 안, 모든 검사 통과 |
| ⚠️ WARN | 타입 계열 다름, 대상에만 있는 행, (지정한 경우) NULL 비율 초과 |
| ❌ FAIL | 0건(미수신)·건수 범위 밖, 컬럼 없음, (지정한 경우) NOT NULL 위반, 허용 값 위반, 원천과 건수·값 불일치, 키 중복 |
| 💥 ERROR | 쿼리 실행 오류 (접속, SQL 문법 등) |

## 자동 검증 동작

- 수행 시각 + `delay_minutes`가 지나면 해당 수행분을 검증하고, 검증 완료 위치를 결과 DB에 기록합니다.
- 처음 켜면 조회 시점이 지난 가장 최근 수행분 1개부터 시작합니다.
- 스케줄러가 꺼져 있던 동안의 수행분은 `catchup_hours`(기본 6시간) 안의 것만 다시 켤 때 검증하고 **자동(지연)** 으로 표시합니다.
  그보다 오래된 구간은 화면의 **수동 검증 → 기간 안의 모든 수행분** 또는 `backfill` 명령으로 확인합니다.
- 스케줄러는 하나만 돕니다(`scheduler.lock` 파일 잠금). 테이블별 켜기/끄기는 화면에서 바꾸며 10~20초 안에 반영됩니다.
- **스케줄러 종료** 버튼은 자동 검증 전체를 끄고 스케줄러를 끝냅니다. 다시 켜면 대시보드가 스케줄러를 띄웁니다.
- 스케줄러가 시작하자마자 꺼지면 화면에 "시작되지 않습니다"와 함께 `scheduler_console.log`의 오류가 표시됩니다.
- 로그: `<결과 DB 폴더>/logs/etl_validator.log`, `scheduler_console.log`

## 명령 요약

| 명령 | 설명 |
|---|---|
| `check-conn` | DB 접속 확인 |
| `list` | 테이블, 스케줄, 다음 검증 시각 |
| `run [--table T] [--slot "YYYY-MM-DD HH:MM"] [--start .. --end ..] [--no-save]` | 1회 검증 |
| `backfill --start .. --end .. [--table T]` | 기간 안의 모든 수행분 검증 |
| `schedule` | 자동 검증 상시 실행 |
| `purge --days 30 [--details-only] [-y]` | 오래된 이력 정리 |

## 참고

- 값 비교는 `10`/`10.00`/`'10'`, 날짜/날짜 문자열, 끝 공백, 빈 문자열/NULL을 같은 값으로 봅니다.
  그래서 `'007'` → `7`처럼 앞자리 0이 빠진 매핑은 잡지 못합니다.
- Oracle 11g 이하라서 thin 모드로 접속되지 않으면 `oracle_client_lib`에 Instant Client 경로를 지정합니다.
- 테스트: `.venv/bin/python -m pytest -q`

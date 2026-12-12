"""데모용 SQLite DB 생성: demo/source.db (송신 원천), demo/target.db (수신 대상).

최근 24시간 동안 인터페이스가 돌았다고 가정하고 데이터를 만들며, 일부러 문제를 심어 둔다.
- TB_ORDER_RCV   : 1시간마다. 3시간 전 수행분 미수신, 5시간 전 3건 누락, CUST_NM NULL, 금액 불일치, 잘못된 상태값
- TB_CUSTOMER_RCV: 하루 4번. EMAIL 컬럼이 매핑되지 않아 전부 NULL
- TB_STOCK_RCV   : 30분마다. 원천과 건수만 비교, 2시간 전 수행분 건수 차이
"""
from __future__ import annotations

import random
import sqlite3
from datetime import datetime, timedelta
from pathlib import Path

HERE = Path(__file__).resolve().parent
F = "%Y-%m-%d %H:%M:%S"
random.seed(42)


def fmt(d: datetime) -> str:
    return d.strftime(F)


def main() -> None:
    for name in ("source.db", "target.db"):
        (HERE / name).unlink(missing_ok=True)
    src = sqlite3.connect(HERE / "source.db")
    tgt = sqlite3.connect(HERE / "target.db")

    src.executescript("""
    CREATE TABLE SRC_ORDER (ORDER_ID INTEGER PRIMARY KEY, CUST_NAME TEXT, AMOUNT NUMERIC, STATUS TEXT,
                            ORDER_DT TEXT, SEND_DT TEXT);
    CREATE TABLE SRC_STOCK (ITEM_CD TEXT, WH_CD TEXT, QTY INTEGER, SEND_DT TEXT);
    """)
    tgt.executescript("""
    CREATE TABLE TB_ORDER_RCV (ORDER_ID NUMBER(12) PRIMARY KEY, CUST_NM VARCHAR2(100), ORD_AMT NUMBER(15,2),
                               ORD_STAT VARCHAR2(2), ORD_DT DATE, INTERFACE_DATE DATE);
    CREATE TABLE TB_CUSTOMER_RCV (CUST_ID NUMBER(10), CUST_NM VARCHAR2(100), EMAIL VARCHAR2(200),
                                  GRADE VARCHAR2(1), IF_DATE DATE, IF_FLAG VARCHAR2(1));
    CREATE TABLE TB_STOCK_RCV (ITEM_CD VARCHAR2(20), WH_CD VARCHAR2(10), STOCK_QTY NUMBER(10), INTERFACE_DATE DATE);
    """)

    now = datetime.now().replace(second=0, microsecond=0)
    start = (now - timedelta(hours=24)).replace(minute=0)

    # ---- 주문: 매시 정각 수행, 적재에 1~12분 소요
    oid = 100000
    names = ["김민준", "이서연", "박도윤", "최지우", "정하준", "강서윤", "윤시우", "장하은"]
    slot = start
    while slot <= now - timedelta(minutes=15):
        hours_ago = round((now - slot).total_seconds() / 3600)
        n = random.randint(40, 120)
        for i in range(n):
            oid += 1
            row = [oid, random.choice(names), round(random.uniform(1000, 500000), 2),
                   random.choice(["01", "02", "03", "09"]), fmt(slot - timedelta(minutes=random.randint(5, 300)))]
            src.execute("INSERT INTO SRC_ORDER VALUES (?,?,?,?,?,?)", row + [fmt(slot)])
            if hours_ago == 3:
                continue  # 미수신
            if hours_ago == 5 and i < 3:
                continue  # 누락
            t = list(row)
            if hours_ago == 7 and i < 2:
                t[1] = None  # 매핑 누락
            if hours_ago == 9 and i == 0:
                t[2] = t[2] + 100  # 값 불일치
            if hours_ago == 11 and i < 4:
                t[3] = "X"  # 허용되지 않은 상태값
            load = slot + timedelta(minutes=random.randint(1, 12), seconds=random.randint(0, 59))
            tgt.execute("INSERT INTO TB_ORDER_RCV VALUES (?,?,?,?,?,?)", t + [fmt(load)])
        slot += timedelta(hours=1)

    # ---- 고객: 하루 4번 (03, 09, 15, 21시), EMAIL은 매핑 안 됨
    cid = 5000
    d = start.date()
    while d <= now.date():
        for hh in (3, 9, 15, 21):
            s = datetime(d.year, d.month, d.day, hh)
            if s < start or s > now - timedelta(minutes=40):
                continue
            for _ in range(random.randint(10, 30)):
                cid += 1
                load = s + timedelta(minutes=random.randint(3, 25))
                tgt.execute("INSERT INTO TB_CUSTOMER_RCV VALUES (?,?,?,?,?,?)",
                            [cid, random.choice(names), None, random.choice("ABC"), fmt(load), "Y"])
        d += timedelta(days=1)

    # ---- 재고: 30분마다, 원천과 건수 비교
    slot = start
    while slot <= now - timedelta(minutes=10):
        mins_ago = (now - slot).total_seconds() / 60
        n = random.randint(20, 50)
        for i in range(n):
            item = f"IT{random.randint(1, 999):04d}"
            wh = random.choice(["W01", "W02", "W03"])
            qty = random.randint(0, 900)
            src.execute("INSERT INTO SRC_STOCK VALUES (?,?,?,?)", [item, wh, qty, fmt(slot)])
            if 120 <= mins_ago < 150 and i < 5:
                continue
            tgt.execute("INSERT INTO TB_STOCK_RCV VALUES (?,?,?,?)",
                        [item, wh, qty, fmt(slot + timedelta(minutes=random.randint(1, 7)))])
        slot += timedelta(minutes=30)

    src.commit()
    tgt.commit()
    for c in (src, tgt):
        c.close()
    print(f"생성 완료: {HERE / 'source.db'}, {HERE / 'target.db'} (기준 시각 {now:%Y-%m-%d %H:%M})")


if __name__ == "__main__":
    main()

"""
一次性 demo 假資料產生器。
用法：python seed_demo.py
會往現有 taxi.db 灌入：完成的派車單 + 來電 + 記帳趟次（公司派遣/攔馬）+ 預約。
時間散佈在本月（含今日數筆），讓總覽/營收/訂單紀錄/資料庫看起來有資料。
重複執行會「累加」，不會清空既有資料。
"""
import sqlite3
import uuid
import random
from datetime import datetime, timedelta
from pathlib import Path

DB = Path(__file__).parent / "taxi.db"

DRIVERS = ["d1", "d2", "d3", "d4", "d5", "d6"]

PICKUPS = [
    "中山路 120 號", "中正路 58 號", "中華路 200 號", "國聯一路 33 號", "國聯五路 88 號",
    "民國路 15 號", "林森路 246 號", "公正街 18 號", "博愛街 77 號", "大禹街 9 號",
    "自由街 102 號", "明禮路 41 號", "府前路 300 號", "花蓮火車站", "東大門夜市",
    "花蓮慈濟醫院", "花蓮機場", "美崙工業區", "南京街 64 號", "重慶路 155 號",
    "和平路 88 號", "吉安鄉中山路三段 120 號", "建國路 22 號", "節約街 5 號",
    "信義街 36 號", "光復街 71 號", "成功街 19 號", "新港街 8 號",
]


def now_iso():
    return datetime.now().isoformat()


def rand_phone():
    return "09" + "".join(random.choice("0123456789") for _ in range(8))


def rand_dt_this_month(today_bias=False):
    """本月內的隨機時間；today_bias=True 則落在今天。"""
    now = datetime.now()
    if today_bias:
        return now.replace(hour=random.randint(6, 22), minute=random.randint(0, 59),
                           second=random.randint(0, 59), microsecond=0)
    day = random.randint(1, now.day)
    base = now.replace(day=day, hour=random.randint(6, 22), minute=random.randint(0, 59),
                       second=random.randint(0, 59), microsecond=0)
    return base


def main():
    c = sqlite3.connect(DB)
    c.row_factory = sqlite3.Row

    n_orders = 55      # 完成的公司派遣單
    n_today = 7        # 其中幾筆是今天
    n_street = 14      # 攔馬（路招）趟次，無訂單
    n_resv = 8         # 新增預約

    orders_made = trips_made = calls_made = 0

    # 完成的派車單（call + dispatch_order + trip）
    for i in range(n_orders):
        today = i < n_today
        dt = rand_dt_this_month(today_bias=today)
        ts = dt.isoformat()
        drv = random.choice(DRIVERS)
        pickup = random.choice(PICKUPS)
        fare = random.choice([100, 120, 130, 150, 150, 180, 200, 220, 250, 280, 320, 380, 450])

        call_id = "seed-" + uuid.uuid4().hex[:10]
        order_id = str(uuid.uuid4())
        c.execute(
            "INSERT INTO calls (id,caller_number,started_at,ended_at,transcript_text,status,created_at)"
            " VALUES (?,?,?,?,?, 'completed', ?)",
            (call_id, rand_phone(), ts, ts, "客人：我要從" + pickup + "上車", ts),
        )
        calls_made += 1
        # 約 1/4 的單算「班長手動派」→ 會有班長分潤；其餘系統自動仲裁
        dispatched_by = "d3" if random.random() < 0.25 else None
        c.execute(
            "INSERT INTO dispatch_orders (id,call_id,pickup_normalized,destination_normalized,"
            "status,assigned_driver_id,broadcast_at,created_at,updated_at,"
            "fee_at,fee_driver_id,dispatched_by)"
            " VALUES (?,?,?,?, 'completed', ?,?,?,?, ?,?,?)",
            (order_id, call_id, pickup, None, drv, ts, ts, ts, ts, drv, dispatched_by),
        )
        orders_made += 1
        c.execute(
            "INSERT INTO trips (id,driver_id,type,order_id,fare,created_at) VALUES (?,?, 'dispatch', ?,?,?)",
            (str(uuid.uuid4()), drv, order_id, fare, ts),
        )
        trips_made += 1

    # 攔馬（路招）趟次：只記帳、無訂單、不計派遣費
    for i in range(n_street):
        today = i < 3
        dt = rand_dt_this_month(today_bias=today)
        ts = dt.isoformat()
        drv = random.choice(DRIVERS)
        fare = random.choice([100, 120, 150, 180, 200, 250, 300])
        c.execute(
            "INSERT INTO trips (id,driver_id,type,order_id,fare,created_at) VALUES (?,?, 'street_hail', NULL, ?,?)",
            (str(uuid.uuid4()), drv, fare, ts),
        )
        trips_made += 1

    # 預約（未來幾天）
    for i in range(n_resv):
        when = (datetime.now() + timedelta(days=random.randint(0, 6),
                                           hours=random.randint(0, 10))).replace(microsecond=0)
        name = random.choice([rand_phone(), "愛心車", "陳先生", "林小姐", "王太太", "預約回診"])
        c.execute(
            "INSERT INTO reservations (id,name,address,reserve_at,status,created_at) VALUES (?,?,?,?, 'pending', ?)",
            (str(uuid.uuid4()), name, random.choice(PICKUPS), when.isoformat(), now_iso()),
        )

    c.commit()
    print(f"灌入完成：完成派車單 {orders_made} 筆、來電 {calls_made} 筆、"
          f"記帳趟次 {trips_made} 筆（含攔馬 {n_street}）、預約 {n_resv} 筆。")
    print("各表目前筆數：")
    for t in ["calls", "dispatch_orders", "trips", "reservations"]:
        cnt = c.execute(f'SELECT COUNT(*) FROM "{t}"').fetchone()[0]
        print(f"  {t}: {cnt}")
    c.close()


if __name__ == "__main__":
    main()

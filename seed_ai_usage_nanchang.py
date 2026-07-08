import random
import sqlite3
import uuid
from datetime import datetime, timedelta

import database as db


SIM_PREFIX = "sim-nanchang-"
MONTHLY_0800_PHONE_FEE = 25000
CALLS_PER_DAY = 570
MONTH_DAYS = 30
TOTAL_CALLS = CALLS_PER_DAY * MONTH_DAYS

PICKUPS = [
    "南昌一街 41 號",
    "吉安火車站",
    "慈濟醫院",
    "花蓮火車站",
    "中正路 200 號",
    "中山路 148 號",
    "仁里五街 32 號",
    "自強夜市",
    "東大門夜市",
    "國聯一路 88 號",
    "慶豐市場",
    "北昌國小",
    "建國路二段 120 號",
    "南埔八街 16 號",
]


def duration_seconds() -> int:
    """南昌電話偏短：多數 9-16 秒，少數地址確認會拉長。"""
    r = random.random()
    if r < 0.58:
        return random.randint(8, 13)
    if r < 0.86:
        return random.randint(14, 20)
    if r < 0.97:
        return random.randint(21, 32)
    return random.randint(33, 55)


def random_phone() -> str:
    return "09" + "".join(random.choice("0123456789") for _ in range(8))


def main():
    random.seed(539)
    db.init_db()
    now = datetime.now()
    month_start = datetime(now.year, now.month, 1)
    with sqlite3.connect(db.DB_PATH, timeout=30) as conn:
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA busy_timeout=30000")
        conn.execute("DELETE FROM dispatch_orders WHERE call_id LIKE ?", (SIM_PREFIX + "%",))
        conn.execute("DELETE FROM calls WHERE id LIKE ?", (SIM_PREFIX + "%",))
        for key, value in [
            ("ai_billing_unit_seconds", "10"),
            ("ai_billing_unit_price", "1"),
            ("ai_default_completed_seconds", "12"),
        ]:
            conn.execute(
                "INSERT INTO settings (key,value) VALUES (?,?) "
                "ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                (key, value),
            )

        for i in range(TOTAL_CALLS):
            day = i // CALLS_PER_DAY
            idx = i % CALLS_PER_DAY
            # 進線集中在 07:00-22:30，尖峰略密；這裡用固定分布讓畫面穩定。
            minute_of_day = int(7 * 60 + (idx / CALLS_PER_DAY) * (15.5 * 60))
            jitter = random.randint(-45, 45)
            started = month_start + timedelta(days=day, minutes=minute_of_day, seconds=jitter)
            dur = duration_seconds()
            ended = started + timedelta(seconds=dur)
            call_id = SIM_PREFIX + f"{i:05d}"
            phone = random_phone()
            billable = random.random() > 0.035
            mode = "listen" if random.random() < 0.08 else "dispatch"
            status = "completed"
            billing_status = "billable" if billable else "invalid"
            transcript = f"客人：我要從{random.choice(PICKUPS)}上車。"
            conn.execute(
                """INSERT INTO calls
                   (id,caller_number,started_at,ended_at,transcript_text,status,created_at,
                    duration_seconds,ai_mode,billing_status)
                   VALUES (?,?,?,?,?,?,?,?,?,?)""",
                (
                    call_id, phone, started.isoformat(), ended.isoformat(), transcript,
                    status, started.isoformat(), dur, mode, billing_status,
                ),
            )
            if billable and random.random() > 0.04:
                oid = SIM_PREFIX + "order-" + uuid.uuid4().hex[:10]
                pickup = random.choice(PICKUPS)
                conn.execute(
                    """INSERT INTO dispatch_orders
                       (id,call_id,pickup_normalized,destination_normalized,status,
                        broadcast_at,created_at,updated_at,source)
                       VALUES (?,?,?,?,?,?,?,?,?)""",
                    (
                        oid, call_id, pickup, None, "completed",
                        started.isoformat(), started.isoformat(), ended.isoformat(), "ai",
                    ),
                )

    summary = db.ai_usage_summary()["summary"]
    print(f"已重建南昌 AI 算力模擬資料：{TOTAL_CALLS} 通")
    print(f"0800 月電話費參考：NT${MONTHLY_0800_PHONE_FEE:,}")
    print(f"可計費通話：{summary['billable_calls']} 通")
    print(f"平均秒數：{summary['avg_seconds']} 秒")
    print(f"本月算力費估算：NT${summary['billable_amount']:,}")


if __name__ == "__main__":
    main()

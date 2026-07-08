"""把現有訂單的「來電號碼 → 上車點」回填進 caller_history（常客地址），並印出驗證。
跑：venv/bin/python backfill_caller_history.py
"""
import sqlite3

from dotenv import load_dotenv

load_dotenv()
import database as db  # noqa: E402

db.init_db()  # 確保 caller_history 表存在

con = sqlite3.connect(str(db.DB_PATH))
con.row_factory = sqlite3.Row
rows = con.execute(
    "SELECT c.caller_number cn, o.pickup_normalized pk "
    "FROM dispatch_orders o JOIN calls c ON o.call_id=c.id "
    "WHERE c.caller_number IS NOT NULL AND o.pickup_normalized IS NOT NULL"
).fetchall()

n = 0
for r in rows:
    pk = r["pk"]
    if pk and "聽無線電" not in pk and "衝趟" not in pk:
        db.record_caller_pickup(r["cn"], pk)
        n += 1
print("回填 %d 筆" % n)

print("--- 各號碼的常客地址（次數多的排前面）---")
for cn in sorted(set(r["cn"] for r in rows if r["cn"])):
    h = db.get_caller_history(cn)
    if h:
        print("  %s → %s" % (cn, [(x["pickup"], x["count"]) for x in h]))

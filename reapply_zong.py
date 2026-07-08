import ast, shutil
ROOT="/home/deploy-user/539taxi"
def pf(path, edits):
    src=open(path,encoding="utf-8").read(); ch=False
    for mk,old,new in edits:
        if mk in src: print("  v 已在:",mk[:24]); continue
        n=src.count(old)
        if n!=1: print("  X 錨點對不上(%d)跳過:"%n, mk[:24]); continue
        src=src.replace(old,new,1); ch=True; print("  + 重補:",mk[:24])
    if ch:
        ast.parse(src); shutil.copy(path,path+".bak-reapplyZ")
        open(path,"w",encoding="utf-8").write(src)
    print("==",path.split("/")[-1],"更新" if ch else "無變動"); return ch
DB=ROOT+"/database.py"; MAIN=ROOT+"/main.py"
c1=pf(DB,[
("overflow_unmask",
'''        num = o.pop("_caller", None)
        o["has_phone"] = bool(num) and (o.get("source") or "") in ("ai", "line")
        if o["has_phone"]:
            is_taker = bool(viewer_id) and o.get("assigned_driver_id") == viewer_id
            o["phone"] = str(num) if is_taker else _mask_phone_num(num)
            o["phone_full"] = is_taker''',
'''        _unmask = get_setting("overflow_unmask", "0") == "1"   # 測試露全碼(只真實來電);上線設回0
        num = o.pop("_caller", None)
        o["has_phone"] = bool(num) and ((o.get("source") or "") in ("ai", "line") or (_unmask and (o.get("source") or "") == "phone"))
        if o["has_phone"]:
            is_taker = bool(viewer_id) and o.get("assigned_driver_id") == viewer_id
            o["phone"] = str(num) if (is_taker or _unmask) else _mask_phone_num(num)
            o["phone_full"] = is_taker or _unmask'''),
("def sweep_expired_overflow","def sweep_inactive_drivers():",
'''def sweep_expired_overflow():
    """溢單池滿 N 分(預設20)無人接 -> 自動銷單(純作廢不回撥)。overflow_cancel_min=0 關。"""
    wait_min = int(get_setting("overflow_cancel_min", "20") or "20")
    if wait_min <= 0:
        return
    cutoff = datetime.fromtimestamp(datetime.now().timestamp() - wait_min * 60).isoformat()
    with _conn() as conn:
        cur = conn.execute(
            "UPDATE dispatch_orders SET status='cancelled', updated_at=? "
            "WHERE status='needs_human_review' AND overflow_at IS NOT NULL AND overflow_at < ?",
            (_now(), cutoff))
        if cur.rowcount:
            print(f"[OVERFLOW-EXPIRE] x{cur.rowcount}")


def sweep_inactive_drivers():'''),
("順手標通話結束",
'''    save_call(call_uuid, (num or "").strip() or None)   # 記來電號碼（INSERT OR IGNORE）
    now = _now()
    with _conn() as conn:
        if conn.execute("SELECT 1 FROM dispatch_orders WHERE call_id=?", (call_uuid,)).fetchone():''',
'''    save_call(call_uuid, (num or "").strip() or None)   # 記來電號碼（INSERT OR IGNORE）
    now = _now()
    with _conn() as conn:
        # 掛斷(book=1)順手標通話結束+記秒數;否則無線電/旁聽單一直 active -> 算力 0 秒
        conn.execute(
            "UPDATE calls SET status='completed', ended_at=COALESCE(ended_at,?), "
            "duration_seconds=MAX(1, CAST((julianday(?) - julianday(started_at)) * 86400 AS INTEGER)) "
            "WHERE id=? AND status!='completed'",
            (now, now, call_uuid),
        )
        if conn.execute("SELECT 1 FROM dispatch_orders WHERE call_id=?", (call_uuid,)).fetchone():'''),
("max_billable_seconds",
'''        dur = max(0, dur)

        mode = r.get("ai_mode") or "dispatch"''',
'''        dur = max(0, dur)
        _cap = int(get_setting("max_billable_seconds", "180") or "180")   # 單通計費上限:擋漏掛斷灌爆;0=不限
        if _cap > 0 and dur > _cap:
            dur, estimated = _cap, True

        mode = r.get("ai_mode") or "dispatch"'''),
])
c2=pf(MAIN,[
("db.sweep_expired_overflow",
"    db.sweep_nocar_callbacks()    # 沒車自動回撥（預設關；後台設 nocar_callback=1 才動）",
'''    db.sweep_nocar_callbacks()    # 沒車自動回撥（預設關；後台設 nocar_callback=1 才動）
    db.sweep_expired_overflow()   # 溢單滿 N 分自動銷單(純作廢不回撥;overflow_cancel_min 預設20)'''),
("後台一律顯示全碼",
'''    data = db.ai_usage_summary(month)
    if DEMO_MODE:
        for row in data.get("rows", []):
            row["caller_number"] = _mask_phone(row.get("caller_number"))
    return data''',
'''    data = db.ai_usage_summary(month)
    return data   # 後台一律顯示全碼(不遮罩)'''),
])
print("CHANGED db=%s main=%s"%(c1,c2))

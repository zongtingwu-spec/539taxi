#!/usr/bin/env python3
from pathlib import Path
import py_compile
import shutil
import sys
import time

TAG = "addraudit_20260703"
DRY = "--check" in sys.argv


def read(path):
    return Path(path).read_text(encoding="utf-8")


def write(path, data):
    if DRY:
        return
    Path(path).write_text(data, encoding="utf-8")


def backup(path):
    if DRY:
        return
    p = Path(path)
    b = p.with_name(f"{p.name}.bak-{TAG}_{time.strftime('%H%M%S')}")
    shutil.copy2(p, b)
    print(f"backup {path} -> {b.name}")


def replace_once(s, old, new, label):
    n = s.count(old)
    if n != 1:
        raise SystemExit(f"{label}: expected 1 match, got {n}")
    return s.replace(old, new)


def replace_between(s, start, end, new_block, label):
    if s.count(start) != 1:
        raise SystemExit(f"{label}: start expected 1 match, got {s.count(start)}")
    a = s.index(start)
    b = s.find(end, a)
    if b < 0:
        raise SystemExit(f"{label}: end marker not found")
    return s[:a] + new_block + s[b:]


def patch_database():
    path = "database.py"
    s = read(path)

    old = '''            "CREATE TABLE IF NOT EXISTS extraction_corrections (id INTEGER PRIMARY KEY AUTOINCREMENT, order_id TEXT, transcript TEXT, ai_guess TEXT, correct_address TEXT, created_at DATETIME)",  # 教 AI：人工校正範例（抽取時當 few-shot 餵回 prompt）
            "CREATE TABLE IF NOT EXISTS call_recordings (id INTEGER PRIMARY KEY AUTOINCREMENT, call_id TEXT, wav_file TEXT, transcript TEXT, created_at DATETIME)",  # 錄音綁單：每段話 WAV 對 call_id（校正清單可播）
'''
    new = '''            "CREATE TABLE IF NOT EXISTS extraction_corrections (id INTEGER PRIMARY KEY AUTOINCREMENT, order_id TEXT, transcript TEXT, ai_guess TEXT, correct_address TEXT, created_at DATETIME)",  # 教 AI：人工校正範例（抽取時當 few-shot 餵回 prompt）
            "ALTER TABLE extraction_corrections ADD COLUMN corrected_by TEXT",       # 哪個帳號做了人工修正
            "ALTER TABLE extraction_corrections ADD COLUMN corrected_by_name TEXT",  # 修正者顯示名稱（班長/管理員）
            "ALTER TABLE extraction_corrections ADD COLUMN corrected_via TEXT",      # 修正來源：qa / edit_pickup / open_signup
            "CREATE TABLE IF NOT EXISTS call_recordings (id INTEGER PRIMARY KEY AUTOINCREMENT, call_id TEXT, wav_file TEXT, transcript TEXT, created_at DATETIME)",  # 錄音綁單：每段話 WAV 對 call_id（校正清單可播）
'''
    s = replace_once(s, old, new, "database migration columns")

    add_correction = r'''def add_correction(order_id: str, correct_address: str,
                   by: str | None = None, by_name: str | None = None,
                   via: str | None = "qa") -> bool:
    """後台人工校正：記下（逐字稿→正確地址）當 AI 學習範例。
    既有紀錄再修時，保留第一次的 ai_guess，避免「AI 原辨識」被後續修改洗掉。"""
    correct_address = (correct_address or "").strip()
    if not order_id or not correct_address:
        return False
    by = (by or "").strip() or None
    by_name = (by_name or "").strip() or None
    via = (via or "").strip() or None
    with _conn() as conn:
        o = conn.execute(
            "SELECT ai_transcript, pickup_normalized FROM dispatch_orders WHERE id=?", (order_id,)
        ).fetchone()
        transcript = (o["ai_transcript"] if o else "") or ""
        ai_guess = (o["pickup_normalized"] if o else "") or ""
        exists = conn.execute(
            "SELECT id, ai_guess FROM extraction_corrections WHERE order_id=? LIMIT 1", (order_id,)
        ).fetchone()
        if exists:
            first_guess = (exists["ai_guess"] or "").strip() or ai_guess
            conn.execute(
                "UPDATE extraction_corrections SET transcript=?, ai_guess=?, correct_address=?, "
                "corrected_by=?, corrected_by_name=?, corrected_via=?, created_at=? "
                "WHERE id=?",
                (transcript, first_guess, correct_address, by, by_name, via, _now(), exists["id"]),
            )
        else:
            conn.execute(
                "INSERT INTO extraction_corrections "
                "(order_id, transcript, ai_guess, correct_address, corrected_by, corrected_by_name, corrected_via, created_at) "
                "VALUES (?,?,?,?,?,?,?,?)",
                (order_id, transcript, ai_guess, correct_address, by, by_name, via, _now()),
            )
    return True


'''
    s = replace_between(
        s,
        "def add_correction(order_id: str, correct_address: str) -> bool:\n",
        "def learn_pickup_correction",
        add_correction,
        "database add_correction",
    )

    learn_pickup = r'''def learn_pickup_correction(order_id: str, correct_address: str,
                            by: str | None = None, by_name: str | None = None,
                            via: str | None = "edit_pickup") -> bool:
    """手動改上車地址時，若有 AI 逐字稿，就把這次修正存成 AI 學習樣本。
    既有紀錄再修時，保留第一次的 ai_guess，讓後台永遠看得到 AI 一開始辨識出的地址。"""
    correct_address = (correct_address or "").strip()
    if not order_id or not correct_address:
        return False
    by = (by or "").strip() or None
    by_name = (by_name or "").strip() or None
    via = (via or "").strip() or None
    with _conn() as conn:
        o = conn.execute(
            "SELECT ai_transcript, pickup_normalized FROM dispatch_orders WHERE id=?", (order_id,)
        ).fetchone()
        if not o:
            return False
        transcript = (o["ai_transcript"] or "").strip()
        ai_guess = (o["pickup_normalized"] or "").strip()
        if not transcript or ai_guess == correct_address:
            return False
        exists = conn.execute(
            "SELECT id, ai_guess FROM extraction_corrections WHERE order_id=? LIMIT 1", (order_id,)
        ).fetchone()
        if exists:
            first_guess = (exists["ai_guess"] or "").strip() or ai_guess
            conn.execute(
                "UPDATE extraction_corrections SET transcript=?, ai_guess=?, correct_address=?, "
                "corrected_by=?, corrected_by_name=?, corrected_via=?, created_at=? "
                "WHERE id=?",
                (transcript, first_guess, correct_address, by, by_name, via, _now(), exists["id"]),
            )
        else:
            conn.execute(
                "INSERT INTO extraction_corrections "
                "(order_id, transcript, ai_guess, correct_address, corrected_by, corrected_by_name, corrected_via, created_at) "
                "VALUES (?,?,?,?,?,?,?,?)",
                (order_id, transcript, ai_guess, correct_address, by, by_name, via, _now()),
            )
    return True


'''
    s = replace_between(
        s,
        "def learn_pickup_correction(order_id: str, correct_address: str) -> bool:\n",
        "def get_recent_corrections",
        learn_pickup,
        "database learn_pickup_correction",
    )

    get_accuracy = r'''def get_correction_accuracy(limit: int = 200, days: int = 0) -> dict:
    """AI 辨識準度檢視：把每筆人工校正（AI 原辨識 vs 修正後地址）分級 + 統計。
    days>0 只看近 N 天；limit 只限「明細列表」筆數，統計(counts)一律涵蓋全期間。
    ⚠️ 注意：此表只含「有被人工改過」的旁聽單，不是全部辨識的抽樣 → counts 反映
    『被修正時差多遠』的嚴重度分布，另附 ai_orders(同期旁聽單總數)當分母算修正率。"""
    days = int(days or 0)
    lim = max(1, min(int(limit or 200), 500))
    dwhere_plain = " AND created_at > datetime('now', ?)" if days > 0 else ""
    dwhere_ec = " AND ec.created_at > datetime('now', ?)" if days > 0 else ""
    dparam = [f"-{days} day"] if days > 0 else []
    with _conn() as conn:
        allrows = conn.execute(
            "SELECT ai_guess, correct_address FROM extraction_corrections WHERE 1=1" + dwhere_plain,
            tuple(dparam),
        ).fetchall()
        rows = conn.execute(
            "SELECT ec.id, ec.order_id, ec.transcript, ec.ai_guess, ec.correct_address, ec.created_at, "
            "ec.corrected_by, ec.corrected_by_name, ec.corrected_via, o.call_id "
            "FROM extraction_corrections ec LEFT JOIN dispatch_orders o ON o.id=ec.order_id "
            "WHERE 1=1" + dwhere_ec + " ORDER BY ec.id DESC LIMIT ?",
            (*dparam, lim),
        ).fetchall()
        ao = conn.execute(
            "SELECT COUNT(*) n FROM dispatch_orders "
            "WHERE ai_transcript IS NOT NULL AND ai_transcript!=''" + dwhere_plain,
            tuple(dparam),
        ).fetchone()
        # 所有「被人工修正過」的訂單（不分時間，給地址修正表逐筆標記與顯示對照）
        cid_rows = conn.execute(
            "SELECT order_id, ai_guess, correct_address, transcript, created_at, "
            "corrected_by, corrected_by_name, corrected_via "
            "FROM extraction_corrections WHERE order_id IS NOT NULL AND order_id!=''"
        ).fetchall()
    ai_orders = ao["n"] if ao else 0
    corrected_ids = [r["order_id"] for r in cid_rows]
    corrected_orders = {
        r["order_id"]: {
            "ai_guess": r["ai_guess"] or "",
            "correct_address": r["correct_address"] or "",
            "transcript": r["transcript"] or "",
            "created_at": r["created_at"],
            "corrected_by": r["corrected_by"],
            "corrected_by_name": r["corrected_by_name"],
            "corrected_via": r["corrected_via"],
        }
        for r in cid_rows
    }
    counts = {"exact": 0, "near": 0, "minor": 0, "major": 0, "missed": 0}
    for a in allrows:
        c, _ = _corr_category(a["ai_guess"], a["correct_address"])
        counts[c] += 1
    items = []
    for r in rows:
        c, ratio = _corr_category(r["ai_guess"], r["correct_address"])
        items.append({
            "id": r["id"], "order_id": r["order_id"], "call_id": r["call_id"],
            "ts": r["created_at"],
            "ai_guess": r["ai_guess"] or "", "correct_address": r["correct_address"] or "",
            "transcript": r["transcript"] or "",
            "corrected_by": r["corrected_by"], "corrected_by_name": r["corrected_by_name"],
            "corrected_via": r["corrected_via"],
            "category": c, "similarity": round(ratio * 100),
        })
    return {"items": items, "counts": counts, "total": len(allrows),
            "ai_orders": ai_orders, "corrected_ids": corrected_ids,
            "corrected_orders": corrected_orders}


'''
    s = replace_between(
        s,
        "def get_correction_accuracy(limit: int = 200, days: int = 0) -> dict:\n",
        "def add_recording",
        get_accuracy,
        "database get_correction_accuracy",
    )

    get_orders = r'''def get_orders(limit: int = 100) -> list[dict]:
    with _conn() as conn:
        rows = conn.execute(
            """SELECT o.id,o.call_id,o.pickup_normalized,o.destination_normalized,o.status,o.created_at,o.updated_at,
                      o.source,o.ai_confidence,o.ai_transcript,o.flagged_inaccurate,o.pickup_changed,
                      o.assigned_driver_id, c.caller_number, d.name as driver_name,
                      o.dropoff_address, o.dropoff_lat, o.dropoff_lng, o.dropoff_at,
                      ec.ai_guess AS correction_ai_guess,
                      ec.correct_address AS correction_correct_address,
                      ec.transcript AS correction_transcript,
                      ec.created_at AS correction_at,
                      ec.corrected_by AS correction_by,
                      ec.corrected_by_name AS correction_by_name,
                      ec.corrected_via AS correction_via,
                      (SELECT COUNT(1) FROM call_recordings cr WHERE cr.call_id=o.call_id) AS recording_count
               FROM dispatch_orders o
               LEFT JOIN calls c ON o.call_id=c.id
               LEFT JOIN drivers d ON o.assigned_driver_id=d.id
               LEFT JOIN extraction_corrections ec ON ec.order_id=o.id
               ORDER BY o.created_at DESC LIMIT ?""", (limit,)).fetchall()
    return [dict(r) for r in rows]


'''
    s = replace_between(
        s,
        "def get_orders(limit: int = 100) -> list[dict]:\n",
        "# ──────────────────────────────────────────────────────────\n# 預約",
        get_orders,
        "database get_orders",
    )

    if "corrected_by_name" not in s:
        raise SystemExit("database marker missing after patch")
    backup(path)
    write(path, s)
    if not DRY:
        py_compile.compile(path, doraise=True)
    print("database.py OK")


def patch_main():
    path = "main.py"
    s = read(path)

    old = '''@app.post("/api/admin/qa-correct")
async def api_qa_correct(request: Request):
    """後台人工校正：教 AI，並同步修正尚在進行中的原單地址。"""
    b = await _body(request)
    order_id = b.get("order_id", "")
    addr = (b.get("correct_address") or "").strip()
    if not order_id or not addr:
        return _deny(400, "缺少訂單或地址")
    if len(addr) > 120:
        return _deny(400, "地址過長")
    lat, lng = await _forward_geocode(addr)
    learned = db.add_correction(order_id, addr)
    updated = db.update_line_order_pickup(order_id, lat, lng, addr)
    return {"ok": learned, "updated": updated, "pickup": addr,
            "lat": lat, "lng": lng, "geocoded": lat is not None}
'''
    new = '''@app.post("/api/admin/qa-correct")
async def api_qa_correct(request: Request):
    """後台人工校正：教 AI，並同步修正尚在進行中的原單地址。"""
    me = await _sess_driver_async(request)
    b = await _body(request)
    order_id = b.get("order_id", "")
    addr = (b.get("correct_address") or "").strip()
    if not order_id or not addr:
        return _deny(400, "缺少訂單或地址")
    if len(addr) > 120:
        return _deny(400, "地址過長")
    lat, lng = await _forward_geocode(addr)
    learned = db.add_correction(
        order_id, addr,
        by=(me or {}).get("id"),
        by_name=(me or {}).get("name") or (me or {}).get("plate"),
        via="qa",
    )
    updated = db.update_line_order_pickup(order_id, lat, lng, addr)
    return {"ok": learned, "updated": updated, "pickup": addr,
            "lat": lat, "lng": lng, "geocoded": lat is not None}
'''
    s = replace_once(s, old, new, "main qa-correct")

    old = '''    is_admin = bool(me.get("is_admin"))
    is_leader = bool(me.get("is_leader"))
    on_shift = bool(me.get("is_online"))
    if not (is_admin or (is_leader and on_shift)):
        return _deny(403, "改地址需要『當班班長』（班長且在線）或管理員")
    b = await _body(request)
'''
    new = '''    is_admin = bool(me.get("is_admin"))
    is_leader = bool(me.get("is_leader"))
    on_shift = bool(me.get("is_online"))
    if not (is_admin or (is_leader and on_shift)):
        return _deny(403, "改地址需要『當班班長』（班長且在線）或管理員")
    actor_id = me.get("id")
    actor_name = me.get("name") or me.get("plate") or actor_id
    b = await _body(request)
'''
    s = replace_once(s, old, new, "main edit-pickup actor")

    old = '''    # DEMO 放行也走這支：只認 needs_human_review/dispatched/broadcasting（update_line_order_pickup 內含狀態鎖）
    learned = db.learn_pickup_correction(order_id, addr)
    updated = db.update_line_order_pickup(order_id, lat, lng, addr)
'''
    new = '''    # DEMO 放行也走這支：只認 needs_human_review/dispatched/broadcasting（update_line_order_pickup 內含狀態鎖）
    learned = db.learn_pickup_correction(order_id, addr, by=actor_id, by_name=actor_name, via="edit_pickup")
    updated = db.update_line_order_pickup(order_id, lat, lng, addr)
'''
    s = replace_once(s, old, new, "main edit-pickup learn")

    old = '''@app.post("/api/orders/{order_id}/open-signup")
async def api_open_signup(order_id: str, request: Request):
    # 班長把關：確認/修正地址後開放報名（pickup 可帶修正後的地址，不帶就用 AI 抓的）
    # needed = 客人要幾台車（預設 1）→ N>1 自動多開同地址廣播單
    b = await _body(request)
    pickup = b.get("pickup")
    learned = False
    if pickup and str(pickup).strip():
        learned = db.learn_pickup_correction(order_id, str(pickup).strip())
    return {"ok": db.open_signup(order_id, pickup, b.get("needed", 1)), "learned": learned}
'''
    new = '''@app.post("/api/orders/{order_id}/open-signup")
async def api_open_signup(order_id: str, request: Request):
    # 班長把關：確認/修正地址後開放報名（pickup 可帶修正後的地址，不帶就用 AI 抓的）
    # needed = 客人要幾台車（預設 1）→ N>1 自動多開同地址廣播單
    me = await _sess_driver_async(request)
    b = await _body(request)
    pickup = b.get("pickup")
    learned = False
    if pickup and str(pickup).strip():
        learned = db.learn_pickup_correction(
            order_id, str(pickup).strip(),
            by=(me or {}).get("id"),
            by_name=(me or {}).get("name") or (me or {}).get("plate"),
            via="open_signup",
        )
    return {"ok": db.open_signup(order_id, pickup, b.get("needed", 1)), "learned": learned}
'''
    s = replace_once(s, old, new, "main open-signup")

    backup(path)
    write(path, s)
    if not DRY:
        py_compile.compile(path, doraise=True)
    print("main.py OK")


def patch_admin():
    path = "admin_app.html"
    s = read(path)

    old = '''      <div class="panel"><table><thead><tr>
        <th>建單時間</th><th>狀態</th><th>來電</th><th>錄音</th><th>司機</th><th style="min-width:360px">上車地址</th><th></th>
      </tr></thead><tbody id="addrBody"></tbody></table></div>
'''
    new = '''      <div class="panel"><table><thead><tr>
        <th>建單時間</th><th>狀態</th><th>來電</th><th>錄音</th><th>司機</th><th style="min-width:300px">AI原辨識 / 修正紀錄</th><th style="min-width:360px">上車地址</th><th></th>
      </tr></thead><tbody id="addrBody"></tbody></table></div>
'''
    s = replace_once(s, old, new, "admin addr table header")

    new_render = r'''  function correctionViaLabel(v){
    return ({qa:'辨識校正',edit_pickup:'地址修正',open_signup:'開報名前修正'}[v] || v || '人工修正');
  }
  function renderAddressOrders(orders){
    const body=$('addrBody'); if(!body) return;
    body.innerHTML = orders.length ? orders.map(o=>{
      const editable=orderEditable(o);
      const oid=escAttr(o.id);
      const pickup=escAttr(o.pickup_normalized||'');
      const state=ostat[o.status]||o.status||'—';
      const input=editable
        ? `<input id="addr_${oid}" value="${pickup}" placeholder="上車地址" style="width:100%;min-width:320px">`
        : `<span style="color:var(--gray)">${escHtml(o.pickup_normalized||'—')}</span>`;
      const action=editable
        ? `<button class="btn p sm" id="addrBtn_${oid}" onclick="saveOrderAddress('${oid}')">同步修改</button>`
        : '<span style="color:var(--gray);font-size:12px">已結束</span>';
      const audio=(o.call_id && (o.recording_count||0)>0)
        ? `<audio controls preload="none" src="/api/admin/qa-audio/${encodeURIComponent(o.call_id)}" style="width:210px;max-width:22vw"></audio>`
        : '<span style="color:var(--gray);font-size:12px">無錄音</span>';
      const corrAddr=o.correction_correct_address||'';
      const corrGuess=o.correction_ai_guess||'';
      const corrected = !!corrAddr || (qaCorrectedIds && qaCorrectedIds.has(o.id));
      const who=o.correction_by_name||o.correction_by||'未記錄';
      const via=correctionViaLabel(o.correction_via);
      const when=o.correction_at?fmtTime(o.correction_at):'';
      const aiOriginal=corrGuess || o.pickup_normalized || '';
      const transcript=o.correction_transcript || o.ai_transcript || '';
      const transcriptShort=transcript ? escHtml(transcript).slice(0,260) : '';
      const audit =
        `<div style="font-size:12.5px;line-height:1.55;min-width:280px">
          <div><b style="color:#2563eb">AI原辨識：</b>${aiOriginal?escHtml(aiOriginal):'<span style="color:var(--gray)">—</span>'}${o.ai_confidence!=null?` <span style="color:var(--gray)">(${o.ai_confidence}%)</span>`:''}</div>
          ${corrected?`<div><b style="color:#16a34a">改完地址：</b>${escHtml(corrAddr||o.pickup_normalized||'—')}</div>
          <div style="color:var(--gray)">修正者：${escHtml(who)}${when?' · '+when:''} · ${escHtml(via)}</div>`:'<div style="color:var(--gray)">尚未人工修正</div>'}
          ${transcriptShort?`<details style="margin-top:3px"><summary style="cursor:pointer;color:var(--gray)">逐字稿</summary><div style="white-space:normal;color:var(--gray);max-width:420px">${transcriptShort}${transcript.length>260?'…':''}</div></details>`:''}
        </div>`;
      const corrBadge = corrected
        ? '<span style="margin-left:6px;display:inline-block;background:#16a34a;color:#fff;border-radius:999px;padding:2px 8px;font-size:11px;font-weight:700;white-space:nowrap">✍️ 已人工修正</span>'
        : '';
      return `<tr${corrected?' style="background:#16a34a14"':''}>
        <td>${fmtTime(o.created_at)}</td>
        <td>${state}${o.flagged_inaccurate?'<span class="tag" style="margin-left:6px">待校正</span>':''}${corrBadge}</td>
        <td>${escHtml(o.caller_number||'—')}</td>
        <td>${audio}</td>
        <td>${escHtml(o.driver_name||'—')}</td>
        <td>${audit}</td>
        <td>${input}</td>
        <td style="white-space:nowrap">${action}</td>
      </tr>`;
    }).join('') : '<tr><td colspan="8" class="empty">目前沒有訂單</td></tr>';
  }
'''
    s = replace_between(
        s,
        "  function renderAddressOrders(orders){\n",
        "  async function saveOrderAddress(oid){",
        new_render,
        "admin renderAddressOrders",
    )

    backup(path)
    write(path, s)
    print("admin_app.html OK")


def main():
    for p in ["database.py", "main.py", "admin_app.html"]:
        if not Path(p).exists():
            raise SystemExit(f"missing {p}; run inside ~/539taxi")
    patch_database()
    patch_main()
    patch_admin()
    print("CHECK_OK" if DRY else "PATCH_OK")


if __name__ == "__main__":
    main()

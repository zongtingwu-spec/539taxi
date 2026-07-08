"""LINE 對話式叫車流程 —— 全程在 LINE 聊天裡(quick reply / 自動定位網頁 / Flex)。
第一次:選付款 → 留手機 → 自動定位 →（送出即叫車）。手機+上車點都會記住。
老主顧:選付款 →「上車點:[常用點] 確定?」→ 確定 → 叫車(連定位都免)。
"""
import asyncio
import os
import re
import secrets

import httpx

import database as db
import line_client as lc

CONVOS: dict[str, dict] = {}
LOCATE_TOKENS: dict[str, str] = {}
PAY_LABEL = {"cash": "現金 💵", "card": "敬老/愛心卡 🪪"}
BASE_URL = os.getenv("LINE_BASE_URL", "https://demo539.jinti.studio")
LIFF_URL = os.getenv("LINE_LIFF_URL", "https://liff.line.me/2010462659-jF8zfILn")  # 定位 LIFF(叫完車自動跳回)
VERIFY_PHONE = os.getenv("LINE_VERIFY_PHONE", "038521712")            # 客人撥這支市話做未接來電驗證
VERIFY_DISPLAY = os.getenv("LINE_VERIFY_DISPLAY", "03-852-1712")      # 顯示給客人的格式


async def handle_event(ev: dict):
    et = ev.get("type")
    uid = (ev.get("source") or {}).get("userId")
    rt = ev.get("replyToken")
    if not uid:
        return
    try:
        verified = db.is_line_verified(uid)
        if et == "follow":
            if verified:
                await lc.reply(rt, [{"type": "text", "text": "歡迎回來南昌車行 🚕"}, lc.book_menu()])
            else:
                await _ask_verify(uid, rt, first=True)
            return
        if not verified:                    # 沒驗證手機 → 一律導去驗證,不放行任何叫車動作
            await _verify_gate(uid, rt, ev)
            return
        if et == "postback":
            await _postback(uid, rt, (ev.get("postback") or {}).get("data", ""))
        elif et == "message":
            m = ev.get("message") or {}
            if m.get("type") == "location":
                await _native_location(uid, rt, m)
            elif m.get("type") == "text":
                await _text(uid, rt, m.get("text", ""))
    except Exception as e:
        print(f"[LINEFLOW] handle error: {e}")


async def _ask_verify(uid, rt=None, first=False):
    """導去『綁定手機』網頁(填手機 → 撥市話)。rt 有就 reply、沒有就 push。打字仍可當備援(見 _verify_gate)。"""
    CONVOS[uid] = {"step": "verify_phone"}
    hello = "歡迎加入南昌車行 🚕\n" if first else ""
    msg = lc.verify_button(f"{LIFF_URL}?mode=verify", hello)
    if rt:
        await lc.reply(rt, [msg])
    else:
        await lc.push(uid, [msg])


async def _verify_gate(uid, rt, ev):
    """未驗證者的所有訊息都走這:輸入手機 → 存待驗證 + 請他撥市話;其餘 → 重新提示。"""
    et = ev.get("type")
    c = CONVOS.get(uid) or {}
    if et == "message" and (ev.get("message") or {}).get("type") == "text":
        text = (ev.get("message") or {}).get("text", "")
        digits = "".join(ch for ch in text if ch.isdigit())
        if c.get("step") in ("verify_phone", "verify_wait"):
            if len(digits) >= 9 and (digits.startswith("09") or digits.startswith("9") or digits.startswith("886")):
                db.set_pending_verify(uid, digits)
                CONVOS[uid] = {"step": "verify_wait", "phone": digits}
                await lc.reply(rt, [{"type": "text", "text":
                    f"好的!請用『這支手機』撥打 ☎️ {VERIFY_DISPLAY}\n\n撥通後系統會自動驗證(不用講話、接通就可掛斷)😊\n驗證成功會在這裡通知您 ✅"}])
            else:
                await lc.reply(rt, [{"type": "text", "text": "手機號碼怪怪的,請輸入正確手機(例:0912345678)📱"}])
            return
        await _ask_verify(uid, rt)
        return
    await _ask_verify(uid, rt)      # postback / 傳位置 等 → 先去驗證


async def notify_verified(uid):
    """call-meta 比對到來電號碼 → 推 LINE「驗證成功」+ 解鎖叫車選單。"""
    CONVOS[uid] = {"step": "pay"}
    try:
        await lc.push(uid, [{"type": "text", "text": "✅ 手機驗證成功!現在可以叫車了 🚕"}, lc.book_menu()])
        print(f"[LINEFLOW] verified push → {uid[:8]}")
    except Exception as e:
        print(f"[LINEFLOW] notify_verified error: {e}")


def _parse(data: str) -> dict:
    out = {}
    for kv in data.split("&"):
        if "=" in kv:
            k, v = kv.split("=", 1)
            out[k] = v
    return out


async def _send_locate(uid, rt):
    tok = secrets.token_urlsafe(8)
    LOCATE_TOKENS[tok] = uid
    await lc.reply(rt, [lc.locate_button(f"{LIFF_URL}?t={tok}")])


async def _postback(uid, rt, data):
    d = _parse(data)
    act = d.get("act")
    if act == "pay":
        pay = d.get("v", "cash")
        phone = (db.get_line_user(uid) or {}).get("phone")
        if phone:                          # 手機記住了 → 直接定位（上車點每次都重抓，客人會亂跑）
            CONVOS[uid] = {"step": "loc", "pay": pay, "phone": phone}
            await _send_locate(uid, rt)
        else:                              # 第一次 → 先留手機，再定位
            CONVOS[uid] = {"step": "phone", "pay": pay}
            await lc.reply(rt, [lc.ask_phone()])
    elif act == "typeaddr":
        # #2 客人選「直接打地址」→ 維持 loc 步驟、提示輸入,下一則文字當上車地址直接叫車(不靠 GPS)
        c = CONVOS.get(uid) or {}
        c["step"] = "loc"
        c.setdefault("pay", "cash")
        if "phone" not in c:
            c["phone"] = (db.get_line_user(uid) or {}).get("phone")
        CONVOS[uid] = c
        await lc.reply(rt, [{"type": "text",
            "text": "好的,請直接輸入您的上車地址 📍\n（例：國聯一路100號 / 花蓮火車站前）"}])
    elif act == "cancel":
        order = db.get_active_line_order(uid)
        if order and db.cancel_line_order(order["id"]):
            CONVOS[uid] = {"step": "pay"}
            await lc.reply(rt, [{"type": "text", "text": "已為您取消叫車 😊\n需要再叫車,點下方選單即可。"}])
        else:
            await lc.reply(rt, [{"type": "text", "text": "目前沒有可取消的叫車 😊"}])
    elif act == "linewait":
        # #4 溢單滿5分主動問「要等嗎」→ 客人選「繼續等」：留在溢單池、不被逾時作廢
        oid = d.get("oid", "")
        if db.line_order_wait(oid):
            await lc.reply(rt, [{"type": "text", "text": "好的，我們繼續幫您留意有沒有空車 🚕\n有司機接單會馬上通知您。"}])
        else:
            await lc.reply(rt, [{"type": "text", "text": "這筆叫車已經有司機接了或已結束囉 😊"}])
    elif act == "linecancel":
        # #4 客人選「不等了」→ 作廢這張溢單（篩單）
        oid = d.get("oid", "")
        db.line_order_cancel(oid)
        await lc.reply(rt, [{"type": "text", "text": "已為您取消這次叫車，謝謝 😊\n需要再叫車，點下方選單即可。"}])
    elif act == "changepay":
        if db.get_active_line_order(uid):
            await lc.reply(rt, [lc.pay_choose()])
        else:
            await lc.reply(rt, [{"type": "text", "text": "目前沒有進行中的叫車 😊"}])
    elif act == "setpay":
        order = db.get_active_line_order(uid)
        if order:
            pay = d.get("v", "cash")
            db.update_line_order_payment(order["id"], pay)
            await lc.reply(rt, [{"type": "text", "text": f"已改為 {PAY_LABEL.get(pay, '現金')} ✅",
                                 "quickReply": lc.manage_qr()}])
        else:
            await lc.reply(rt, [{"type": "text", "text": "目前沒有進行中的叫車 😊"}])
    elif act == "changeaddr":
        if db.get_active_line_order(uid):
            CONVOS[uid] = {"step": "changeaddr"}
            await lc.reply(rt, [{"type": "text",
                "text": "好的,請改上車點 📍\n點【重新定位】抓現在位置,或直接打字輸入新地址。",
                "quickReply": {"items": [{"type": "action", "action": {
                    "type": "uri", "label": "📍 重新定位", "uri": f"{LIFF_URL}?mode=change"}}]}}])
        else:
            await lc.reply(rt, [{"type": "text", "text": "目前沒有進行中的叫車 😊"}])
    elif act == "cancelresv":
        rid = d.get("id", "")
        ok = db.cancel_reservation(rid, line_user_id=uid)
        await lc.reply(rt, [{"type": "text", "text":
            "✅ 已為您取消預約 😊" if ok else "這筆預約已經不能取消了（可能已在派車中），要取消請打給我們 😊"}])
    elif act == "addnote":
        if db.get_active_line_order(uid):
            CONVOS[uid] = {"step": "addnote"}
            await lc.reply(rt, [{"type": "text",
                "text": "請輸入備註給司機看 ✏️\n（例：我在 7-11 門口、需要大車、行李較多）"}])
        else:
            await lc.reply(rt, [{"type": "text", "text": "目前沒有進行中的叫車 😊"}])


async def _text(uid, rt, text):
    c = CONVOS.get(uid)
    if c and c.get("step") == "phone":
        digits = "".join(ch for ch in text if ch.isdigit())
        if len(digits) < 8:
            await lc.reply(rt, [{"type": "text", "text": "手機號碼怪怪的，再輸入一次 📱"}])
            return
        db.register_line_user(uid, "", digits)
        if c.get("lat") is not None or c.get("addr"):
            # LIFF 已先定位 → 補完手機直接叫車
            await _book(uid, c.get("pay", "cash"), c.get("lat"), c.get("lng"), c.get("addr"), digits, rt=rt)
        else:
            await lc.reply(rt, [{"type": "text", "text": "收到 😊 請點下方選單叫車 🚕"}, lc.book_menu()])
    elif c and c.get("step") == "loc":
        # 打字輸入地址(自動定位備援)→ 直接叫車
        await _book(uid, c.get("pay", "cash"), None, None, text.strip() or "（地址）", c.get("phone"), rt=rt)
    elif c and c.get("step") == "addnote":
        note = text.strip()
        if not note:
            await lc.reply(rt, [{"type": "text", "text": "備註是空的，再輸入一次 ✏️"}])
            return
        order = db.get_active_line_order(uid)
        CONVOS[uid] = {"step": "pay"}
        if order:
            db.update_order_note(order["id"], note, line_user_id=uid)
            await lc.reply(rt, [{"type": "text", "text": f"✅ 備註已記下：\n{note}",
                                 "quickReply": lc.manage_qr()}])
        else:
            await lc.reply(rt, [{"type": "text", "text": "目前沒有進行中的叫車 😊"}])
    elif c and c.get("step") == "changeaddr":
        # 改上車點:打字輸入新地址 → 改原單(不開新單)
        addr = text.strip()
        if not addr:                                   # 空白/貼圖 → 不汙染上車點,維持 changeaddr 讓他重打
            await lc.reply(rt, [{"type": "text", "text": "地址好像是空的,再輸入一次 📍"}])
            return
        order = db.get_active_line_order(uid)
        CONVOS[uid] = {"step": "pay"}
        if order:
            db.update_line_order_pickup(order["id"], None, None, addr)
            await lc.reply(rt, [{"type": "text", "text": f"📍 上車點已更新：\n{addr} ✅",
                                 "quickReply": lc.manage_qr()}])
        else:
            await lc.reply(rt, [{"type": "text", "text": "目前沒有進行中的叫車 😊"}])
    elif db.get_active_line_order(uid):
        # 有進行中的單 → 給三顆管理鍵(別再叫他重新叫車)
        await lc.reply(rt, [{"type": "text", "text": "您有一筆叫車進行中 🚕\n要改上車點 / 付款或取消,點下面 👇",
                             "quickReply": lc.manage_qr()}])
    else:
        CONVOS[uid] = {"step": "pay"}
        await lc.reply(rt, [lc.book_menu()])


async def _native_location(uid, rt, m):
    c = CONVOS.get(uid)
    lat, lng = m.get("latitude"), m.get("longitude")
    addr = m.get("address") or await _geocode(lat, lng)
    if c and c.get("step") == "changeaddr":
        # 改上車點:分享 LINE 位置 → 改原單(不開新單)
        order = db.get_active_line_order(uid)
        CONVOS[uid] = {"step": "pay"}
        if order:
            db.update_line_order_pickup(order["id"], lat, lng, addr)
            await lc.reply(rt, [{"type": "text", "text": f"📍 上車點已更新：\n{addr} ✅",
                                 "quickReply": lc.manage_qr()}])
        else:
            await lc.reply(rt, [{"type": "text", "text": "目前沒有進行中的叫車 😊"}])
        return
    if not c or c.get("step") != "loc":
        CONVOS[uid] = {"step": "pay"}
        await lc.reply(rt, [lc.book_menu()])
        return
    await _book(uid, c.get("pay", "cash"), lat, lng, addr, c.get("phone"), rt=rt)


async def handle_locate(uid, pay, lat, lng, mode=""):
    """LIFF 定位送出 → 直接叫車;mode=change → 改作用中訂單的上車點(不開新單)。
       第一次沒手機 → 暫存上車點、回聊天補手機。回傳 {booked / needPhone / changed}。"""
    if not uid or lat is None:
        return {"booked": False}
    if not db.is_line_verified(uid):            # 沒驗證手機 → 擋,導去綁定網頁
        await _ask_verify(uid)
        return {"booked": False, "needVerify": True}
    addr = await _geocode(lat, lng)
    if mode == "change":
        order = db.get_active_line_order(uid)
        CONVOS[uid] = {"step": "pay"}   # 改址完成 → 離開 changeaddr,避免之後閒聊被當成新地址
        if order:
            db.update_line_order_pickup(order["id"], lat, lng, addr)
            await lc.push(uid, [{"type": "text", "text": f"📍 上車點已更新：\n{addr} ✅",
                                 "quickReply": lc.manage_qr()}])
            return {"booked": True, "changed": True}
        await lc.push(uid, [{"type": "text", "text": "目前沒有進行中的叫車 😊"}])
        return {"booked": False, "changed": False}   # 沒單 → 不要 fall through 開新單
    if db.get_active_line_order(uid):                 # 重複叫車防呆:已有進行中的單 → 不開新單
        await lc.push(uid, [lc.already_booking()])
        return {"booked": False, "duplicate": True}
    phone = (db.get_line_user(uid) or {}).get("phone")
    if not phone:
        CONVOS[uid] = {"step": "phone", "pay": pay or "cash", "lat": lat, "lng": lng, "addr": addr}
        await lc.push(uid, [{"type": "text", "text": f"📍 上車點：{addr}"}, lc.ask_phone()])
        return {"booked": False, "needPhone": True}
    await _book(uid, pay or "cash", lat, lng, addr, phone, push=True)
    return {"booked": True}


async def handle_reserve(uid, lat, lng, addr, reserve_at, tip=0):
    """LIFF 預約送出 → 建一筆 reservation（限 10 分鐘後 ~ 3 天，含小費）。司機在預約池看得到小費 → 激勵接單。"""
    if not uid:
        return {"ok": False}
    if not db.is_line_verified(uid):
        await _ask_verify(uid)
        return {"ok": False, "needVerify": True}
    from datetime import datetime as _dt, timedelta as _td
    try:
        when = _dt.fromisoformat((reserve_at or "").replace("Z", "").strip())
    except Exception:
        return {"ok": False, "error": "時間格式怪怪的，請重選"}
    now = _dt.now()
    if when < now + _td(minutes=10):
        return {"ok": False, "error": "預約時間至少要 10 分鐘後 😊"}
    if when > now + _td(days=3):
        return {"ok": False, "error": "預約最多只能到 3 天後 😊"}
    addr = (addr or "").strip()
    if not addr and lat is None:
        return {"ok": False, "error": "請輸入地址，或開啟定位 📍"}
    if lat is not None and not addr:
        addr = await _geocode(lat, lng)
    phone = (db.get_line_user(uid) or {}).get("phone")
    try:
        tip = max(0, int(tip or 0))
    except Exception:
        tip = 0
    rid = db.add_reservation(phone or "LINE客人", addr or "（預約）", when.isoformat(),
                       lat=lat, lng=lng, tip=tip, line_user_id=uid, phone=phone)
    wd = "日一二三四五六"[int(when.strftime("%w"))]
    tiptext = f"\n💰 小費：${tip}" if tip else ""
    await lc.push(uid, [{"type": "text", "text":
        f"✅ 預約成功！\n📅 {when.strftime('%m/%d')}（{wd}）{when.strftime('%H:%M')}\n📍 {addr or '（已記下位置）'}{tiptext}\n\n"
        f"車輛安排以當時為主，系統會在預約時間前自動為您安排車輛 🚕",
        "quickReply": {"items": [{"type": "action", "action": {
            "type": "postback", "label": "❌ 取消這筆預約", "data": f"act=cancelresv&id={rid}", "displayText": "取消預約"}}]}}])
    return {"ok": True}


async def list_line_reservations(uid):
    """LIFF 開預約頁：列出客人進行中的預約（給他看/取消）。"""
    if not uid:
        return {"reservations": []}
    rs = db.line_reservations(uid)
    return {"reservations": [
        {"id": r["id"], "reserve_at": r["reserve_at"], "address": r.get("address"),
         "tip": r.get("tip") or 0, "status": r["status"]} for r in rs]}


async def cancel_line_reservation(uid, rid):
    """LIFF 取消預約 → 取消成功推 LINE 訊息確認（不然聊天室靜悄悄）。"""
    if not uid or not rid:
        return {"ok": False}
    ok = db.cancel_reservation(rid, line_user_id=uid)
    if ok:
        await lc.push(uid, [{"type": "text", "text": "✅ 已為您取消預約 😊\n需要再叫車，點下方選單即可。"}])
    return {"ok": bool(ok)}


async def _book(uid, pay, lat, lng, addr, phone, rt=None, push=False):
    if not db.is_line_verified(uid):                  # 未驗證手機 → 擋(保險),導去綁定網頁
        await _ask_verify(uid, rt=rt)
        return
    if db.get_active_line_order(uid):                 # 重複叫車防呆(保險:涵蓋打字/補手機路徑)
        dup = [lc.already_booking()]
        if rt:
            await lc.reply(rt, dup)
        elif push:
            await lc.push(uid, dup)
        return
    db.create_line_order(addr, lat, lng, phone, "", pay, line_user_id=uid)
    CONVOS[uid] = {"step": "pay"}
    msg = [{"type": "text", "text": f"📍 上車點：{addr}"}, lc.finding()]
    if rt:
        await lc.reply(rt, msg)
    elif push:
        await lc.push(uid, msg)


async def _geocode(lat, lng):
    key = os.getenv("GOOGLE_MAPS_API_KEY", "").strip()
    if not key or lat is None:
        return (f"緯度 {lat:.4f}、經度 {lng:.4f}" if lat is not None else "（位置）")
    try:
        async with httpx.AsyncClient(timeout=6) as c:
            r = await c.get("https://maps.googleapis.com/maps/api/geocode/json"
                            f"?latlng={lat},{lng}&key={key}&language=zh-TW&region=TW")
        db.bump_usage("geocode_customer")   # 客人地址反查計次(後台用量追蹤)
        data = r.json()
        if data.get("results"):
            a = data["results"][0]["formatted_address"]
            a = re.sub(r"^\d{3,6}\s*", "", a)
            a = re.sub(r"^台灣[,，]?\s*", "", a)
            return a
    except Exception as e:
        print(f"[LINEFLOW] geocode error: {e}")
    return f"緯度 {lat:.4f}、經度 {lng:.4f}"


async def notify_line_customer(order_id, kind):
    """司機按『完成載客』/『客人未到』→ 推訊息給該 LINE 客人。"""
    try:
        uid = db.get_order_line_user_id(order_id)
        if not uid:
            return
        if kind == "thanks":
            msg = {"type": "text", "text": "🚕 感謝您搭乘南昌車行！\n期待再次為您服務,祝您一路順風 😊"}
        elif kind == "noshow":
            msg = {"type": "text", "text": "很抱歉,此次司機在上車點沒等到您 😢\n如仍需要用車,請重新叫車,謝謝您！"}
        elif kind == "redispatch":
            msg = {"type": "text",
                   "text": "不好意思,原本的車臨時無法前往,正在為您重新安排車輛 🚕\n請稍候,找到馬上通知您 😊",
                   "quickReply": lc.manage_qr()}
        elif kind == "nocar":
            msg = lc.no_car()
        else:
            return
        await lc.push(uid, [msg])
        print(f"[LINEFLOW] notify {kind} → {uid[:8]}")
    except Exception as e:
        print(f"[LINEFLOW] notify error: {e}")


def _eta_min(plat, plng, dlat, dlng):
    """保守估:直線距離 ×1.3(路繞) ÷ 20km/h(市區慢速) 無條件進位。寧可說久、提早到。沒座標給 8。"""
    if None in (plat, plng, dlat, dlng):
        return 8
    import math
    dla = math.radians(dlat - plat)
    dln = math.radians(dlng - plng)
    a = math.sin(dla / 2) ** 2 + math.cos(math.radians(plat)) * math.cos(math.radians(dlat)) * math.sin(dln / 2) ** 2
    km = 6371.0 * 2 * math.asin(math.sqrt(a))
    return max(3, math.ceil(km * 1.3 / 20 * 60))


async def push_loop():
    while True:
        try:
            for o in db.get_pending_line_pushes():
                o["eta_min"] = _eta_min(o.get("pickup_lat"), o.get("pickup_lng"),
                                        o.get("driver_lat"), o.get("driver_lng"))
                await lc.push(o["line_user_id"], [lc.car_arrived(o)])
                db.mark_line_notified(o["id"])
                print(f"[LINEFLOW] pushed 車來了 → {o['line_user_id'][:8]} ({o.get('plate')})")
        except Exception as e:
            print(f"[LINEFLOW] push_loop error: {e}")
        await asyncio.sleep(4)

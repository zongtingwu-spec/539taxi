"""LINE Messaging API client + 訊息建構器 —— 南昌539計程車叫車機器人(@526kzygc)。
憑證從 demo .env 讀:LINE_CHANNEL_ACCESS_TOKEN / LINE_CHANNEL_SECRET。
"""
import base64
import hashlib
import hmac
import os

import httpx

CHANNEL_SECRET = os.getenv("LINE_CHANNEL_SECRET", "").strip()
CHANNEL_TOKEN = os.getenv("LINE_CHANNEL_ACCESS_TOKEN", "").strip()
TAXI_PHONE = os.getenv("TAXI_PHONE", "").strip()
MAPS_KEY = os.getenv("GOOGLE_MAPS_API_KEY", "").strip()
LIFF_URL = os.getenv("LINE_LIFF_URL", "https://liff.line.me/2010462659-jF8zfILn")  # 定位 LIFF
_API = "https://api.line.me/v2/bot"
GREEN = "#06C755"


def _headers():
    return {"Authorization": f"Bearer {CHANNEL_TOKEN}", "Content-Type": "application/json"}


def configured() -> bool:
    return bool(CHANNEL_SECRET and CHANNEL_TOKEN)


def verify_signature(body: bytes, signature: str) -> bool:
    if not CHANNEL_SECRET or not signature:
        return False
    mac = hmac.new(CHANNEL_SECRET.encode(), body, hashlib.sha256).digest()
    return hmac.compare_digest(base64.b64encode(mac).decode(), signature)


async def reply(reply_token: str, messages: list):
    try:
        async with httpx.AsyncClient(timeout=8) as c:
            r = await c.post(f"{_API}/message/reply", headers=_headers(),
                             json={"replyToken": reply_token, "messages": messages})
        if r.status_code != 200:
            print(f"[LINE] reply {r.status_code}: {r.text[:200]}")
        return r.status_code
    except Exception as e:
        print(f"[LINE] reply error: {e}")
        return 0


async def push(user_id: str, messages: list):
    try:
        async with httpx.AsyncClient(timeout=8) as c:
            r = await c.post(f"{_API}/message/push", headers=_headers(),
                             json={"to": user_id, "messages": messages})
        if r.status_code != 200:
            print(f"[LINE] push {r.status_code}: {r.text[:200]}")
        else:
            try:
                import database as _db
                _db.bump_usage("line_push", len(messages) if isinstance(messages, list) else 1)
            except Exception:
                pass
        return r.status_code
    except Exception as e:
        print(f"[LINE] push error: {e}")
        return 0


def push_sync(user_id: str, messages: list):
    """同步版 push —— 給在執行緒池／sync sweep 裡（無事件迴圈）主動推播用（如溢單 5 分問等不等）。"""
    try:
        with httpx.Client(timeout=8) as c:
            r = c.post(f"{_API}/message/push", headers=_headers(),
                       json={"to": user_id, "messages": messages})
        if r.status_code != 200:
            print(f"[LINE] push_sync {r.status_code}: {r.text[:200]}")
        else:
            try:
                import database as _db
                _db.bump_usage("line_push", len(messages) if isinstance(messages, list) else 1)
            except Exception:
                pass
        return r.status_code
    except Exception as e:
        print(f"[LINE] push_sync error: {e}")
        return 0


# ── 訊息建構器（全部走 LINE 原生:quick reply / location / Flex）──
def _qr(items):
    return {"items": items}


def _pb(label, data, display):
    return {"type": "action", "action": {"type": "postback", "label": label, "data": data, "displayText": display}}


def _manage_items():
    """進行中訂單的管理鍵。"""
    return [_pb("📍 改上車點", "act=changeaddr", "改上車點"),
            _pb("✏️ 加備註", "act=addnote", "加備註"),
            _pb("❌ 取消叫車", "act=cancel", "取消叫車")]


def manage_qr():
    return _qr(_manage_items())


def already_booking():
    return {"type": "text",
            "text": "您已經有一張叫車進行中囉 🚕\n如果還需要多台車,請朋友加我們 LINE 一起幫忙叫 😊",
            "quickReply": manage_qr()}


def book_menu(text="您好 😊 請問需要什麼服務？"):
    items = [
        {"type": "action", "action": {"type": "uri", "label": "🚕 現在叫車", "uri": f"{LIFF_URL}?mode=now"}},
    ]
    return {"type": "text", "text": text, "quickReply": _qr(items)}


def ask_location():
    return {"type": "text", "text": "好的！請分享您的上車位置 📍",
            "quickReply": _qr([{"type": "action", "action": {"type": "location", "label": "📍 傳送我的位置"}}])}


def locate_button(url):
    """#2 叫車給上車點：兩個明確選項 —— 用現在位置(GPS/LIFF) 或 直接打上車地址(自己打最準)。"""
    return {"type": "text",
            "text": "請選擇要怎麼給上車點 👇\n\n📍 用現在位置：自動抓 GPS（跳視窗請按「允許」）\n⌨️ 直接打地址：自己輸入最準（例：國聯一路100號）",
            "quickReply": _qr([
                {"type": "action", "action": {"type": "uri", "label": "📍 用現在位置", "uri": url}},
                {"type": "action", "action": {"type": "postback", "label": "⌨️ 直接打地址",
                                              "data": "act=typeaddr", "displayText": "我要直接打上車地址"}},
            ])}


def ask_phone():
    return {"type": "text", "text": "麻煩留一下手機 📱\n司機到了好打給您（輸入一次，下次叫車免填）"}


def verify_button(url, hello=""):
    """綁定手機:開驗證網頁（填手機 → 撥市話響一聲自動掛斷 → 完成）。"""
    return {"type": "text",
            "text": (hello or "") + "叫車前先綁定手機（只要一次）📱\n點下面【綁定手機】填號碼，再撥一通電話就完成 😊",
            "quickReply": _qr([{"type": "action", "action": {"type": "uri", "label": "📱 綁定手機", "uri": url}}])}


def confirm(addr, pay_label):
    return {"type": "text",
            "text": f"📍 上車點：{addr}\n💳 付款：{pay_label}\n\n確定要叫車嗎？",
            "quickReply": _qr([
                _pb("✅ 確定叫車", "act=confirm&v=yes", "確定叫車"),
                _pb("📍 換上車點", "act=relocate", "換上車點"),
                _pb("取消", "act=confirm&v=no", "取消"),
            ])}


def finding():
    return {"type": "text", "text": "✅ 收到！正在幫您找最近的車 🚕…\n找到馬上通知您",
            "quickReply": manage_qr()}


def pay_choose():
    return {"type": "text", "text": "要改成哪種付款？",
            "quickReply": _qr([
                _pb("🪪 敬老/愛心卡", "act=setpay&v=card", "改敬老/愛心卡"),
                _pb("💵 現金", "act=setpay&v=cash", "改現金"),
            ])}


def no_car():
    return {"type": "text", "text": "不好意思，目前附近沒有空車 😢\n建議您稍後再試或打給真人安排"}


def car_arrived(info: dict):
    plate = info.get("plate") or "—"
    drv = info.get("driver_name") or "司機"
    eta = info.get("eta_min") or 5
    phone = info.get("driver_phone")

    def _row(label, value, color="#222222", big=False):
        return {"type": "box", "layout": "baseline", "margin": "md", "contents": [
            {"type": "text", "text": label, "size": "sm", "color": "#999999", "flex": 2},
            {"type": "text", "text": str(value), "size": ("xl" if big else "md"),
             "weight": "bold", "color": color, "flex": 5}]}

    bubble = {"type": "bubble", "body": {"type": "box", "layout": "vertical", "spacing": "sm", "contents": [
        {"type": "text", "text": "🚕 車來了！", "weight": "bold", "size": "xl", "color": GREEN},
        {"type": "separator", "margin": "md"},
        _row("車牌", plate, big=True),
        _row("時間", f"約 {eta} 分鐘到", color="#e17055"),
        _row("代號", drv),
    ]}}
    call = phone or TAXI_PHONE
    if call:
        bubble["footer"] = {"type": "box", "layout": "vertical", "contents": [
            {"type": "button", "style": "primary", "color": GREEN, "height": "sm",
             "action": {"type": "uri",
                        "label": ("📞 打給司機" if phone else "📞 打給車行"),
                        "uri": f"tel:{call}"}}]}
    return {"type": "flex", "altText": f"🚕 車來了！車牌 {plate}", "contents": bubble, "quickReply": manage_qr()}

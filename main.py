import os
import sys
import time
import math
import asyncio
import anyio
import secrets
import threading
import subprocess
import copy
import urllib.request
from pathlib import Path
from datetime import datetime

# Windows 主控台預設 cp950，print 到無法編碼的字元（→、簡體、emoji）會丟 UnicodeEncodeError，
# 在背景 task 裡會把那一回合打斷。強制 stdout/stderr 用 UTF-8，永不因列印崩潰。
for _s in (sys.stdout, sys.stderr):
    try:
        _s.reconfigure(encoding="utf-8", errors="replace")
    except Exception:
        pass
from contextlib import asynccontextmanager
from fastapi import FastAPI, Request, WebSocket, BackgroundTasks
from fastapi.responses import HTMLResponse, Response, JSONResponse, RedirectResponse, FileResponse
from twilio.twiml.voice_response import VoiceResponse
from dotenv import load_dotenv

load_dotenv()

import database as db
from database import init_db, save_call
from dialogue import CallSession
from stream_handler import handle_stream
import tts
import json
import line_client
import line_flow

sessions: dict[str, CallSession] = {}
_PROCESS_STARTED_AT = time.time()

# 跳錶事件（記憶體）：driver_id → 最近一次下車自動回程，給司機 App 彈「自動回程」動畫用
METER_EVENTS: dict[str, dict] = {}

# 空車燈狀態（記憶體）：driver_id → "occupied"(載客/燈滅) / "vacant"(空車/燈亮)
# 規則：燈未亮(occupied)時，司機「不可手動按回程」（列印自動回程不受此限）
METER_OCCUPANCY: dict[str, str] = {}

# 攔馬「未結車資」的趟 id（記憶體）：driver_id → trip_id
# 規則：壓表載客且無派遣 → 當下就計一趟攔馬(fare=0)，列印/回程再把車資補進同一趟（不重複計）
OPEN_TRIP: dict[str, str] = {}

DEMO_MODE = os.getenv("DEMO_MODE", "").strip().lower() in ("1", "true", "yes")
GOOGLE_MAPS_API_KEY = os.getenv("GOOGLE_MAPS_API_KEY", "").strip()
print(f"[INIT] DEMO_MODE={DEMO_MODE}  MAPS_KEY={'set' if GOOGLE_MAPS_API_KEY else 'none'}")
if DEMO_MODE:
    print("[INIT] ⚠️ DEMO_MODE 開啟：API 權限閘放寬（除後台外免登入直連）。正式對外務必設 DEMO_MODE=0 才會全面嚴管。")

_APP_HTML_PATH = Path(__file__).parent / "driver_app.html"
_ADMIN_HTML_PATH = Path(__file__).parent / "admin_app.html"
_APP_HTML = _APP_HTML_PATH.read_text(encoding="utf-8")
_ADMIN_HTML = _ADMIN_HTML_PATH.read_text(encoding="utf-8")


# HTML 頁面每次開啟都重讀磁碟，避免只更新前端檔案時司機重整仍拿到舊版。
# Feed 是高頻 API；HTML 只在開頁/重整時讀，成本很低。
def _app_html() -> str:
    return _APP_HTML_PATH.read_text(encoding="utf-8")


def _admin_html() -> str:
    return _ADMIN_HTML_PATH.read_text(encoding="utf-8")


def _driver_app_version() -> str:
    try:
        st = _APP_HTML_PATH.stat()
        return f"{int(st.st_mtime)}-{st.st_size}"
    except OSError:
        return "unknown"


def _money_html() -> str:
    return (Path(__file__).parent / "money_app.html").read_text(encoding="utf-8")


_SERVER_METRICS_CACHE = {"at": 0.0, "data": None}
_SERVER_METRICS_CACHE_SEC = float(os.getenv("SERVER_METRICS_CACHE_SEC", "5") or 5)


def _metric_cmd(args: list[str], timeout: float = 0.8) -> str:
    try:
        r = subprocess.run(args, capture_output=True, text=True, timeout=timeout)
        if r.returncode != 0:
            return ""
        return (r.stdout or "").strip()
    except Exception:
        return ""


def _parse_systemd_show(text: str) -> dict:
    out = {}
    for line in (text or "").splitlines():
        if "=" in line:
            k, v = line.split("=", 1)
            out[k] = v
    return out


def _proc_fd_stats(pid: int) -> dict:
    fd_dir = Path(f"/proc/{pid}/fd")
    total = dbfd = 0
    if not fd_dir.exists():
        return {"fd": None, "db_fd": None}
    try:
        for p in fd_dir.iterdir():
            total += 1
            try:
                if "taxi.db" in os.readlink(p):
                    dbfd += 1
            except OSError:
                pass
    except OSError:
        return {"fd": None, "db_fd": None}
    return {"fd": total, "db_fd": dbfd}


def _tcp_established_count(port: int) -> int | None:
    out = _metric_cmd(["ss", "-tan", "sport", "=", f":{port}"], timeout=0.8)
    if not out:
        return None
    return sum(1 for line in out.splitlines() if "ESTAB" in line)


def _local_health_latency(port: int) -> dict:
    t0 = time.monotonic()
    try:
        with urllib.request.urlopen(f"http://127.0.0.1:{port}/health", timeout=1.5) as r:
            body = r.read(300).decode("utf-8", "replace")
            return {
                "ok": 200 <= r.status < 400,
                "status": r.status,
                "ms": round((time.monotonic() - t0) * 1000),
                "body": body[:160],
            }
    except Exception as e:
        return {
            "ok": False,
            "status": None,
            "ms": round((time.monotonic() - t0) * 1000),
            "error": f"{type(e).__name__}: {str(e)[:120]}",
        }


def _server_metrics_snapshot() -> dict:
    now_m = time.monotonic()
    cached = _SERVER_METRICS_CACHE.get("data")
    if cached and now_m - float(_SERVER_METRICS_CACHE.get("at") or 0) < _SERVER_METRICS_CACHE_SEC:
        return cached

    pid = os.getpid()
    service = os.getenv("APP_SYSTEMD_SERVICE", "taxi.service")
    port = int(os.getenv("PORT", "8000") or 8000)
    ps_out = _metric_cmd(["ps", "-p", str(pid), "-o", "%cpu=,%mem=,nlwp=,etime="], timeout=0.8)
    ps_parts = ps_out.split()
    cpu_pct = mem_pct = None
    thread_count = threading.active_count()
    etime = ""
    if len(ps_parts) >= 3:
        try:
            cpu_pct = float(ps_parts[0])
        except ValueError:
            pass
        try:
            mem_pct = float(ps_parts[1])
        except ValueError:
            pass
        try:
            thread_count = int(ps_parts[2])
        except ValueError:
            pass
        etime = ps_parts[3] if len(ps_parts) >= 4 else ""

    sysd = _parse_systemd_show(_metric_cmd([
        "systemctl", "show", service,
        "-p", "ActiveState", "-p", "SubState", "-p", "NRestarts",
        "-p", "ExecMainStartTimestamp", "-p", "ActiveEnterTimestamp",
    ], timeout=0.9))
    fd_stats = _proc_fd_stats(pid)
    health = _local_health_latency(port)
    db_path = Path(__file__).parent / "taxi.db"
    try:
        db_size_mb = round(db_path.stat().st_size / 1024 / 1024, 1)
    except OSError:
        db_size_mb = None
    try:
        loadavg = [round(x, 2) for x in os.getloadavg()]
    except (AttributeError, OSError):
        loadavg = []

    issues = []
    active = sysd.get("ActiveState") or "unknown"
    if active not in ("active", "unknown"):
        issues.append({"level": "danger", "text": f"服務不是 active：{active}"})
    if not health.get("ok"):
        issues.append({"level": "danger", "text": f"/health 失敗：{health.get('error') or health.get('status')}"})
    elif health.get("ms", 0) >= 2000:
        issues.append({"level": "danger", "text": f"/health 延遲 {health.get('ms')} ms"})
    elif health.get("ms", 0) >= 500:
        issues.append({"level": "warn", "text": f"/health 變慢 {health.get('ms')} ms"})
    if fd_stats.get("db_fd") is not None:
        if fd_stats["db_fd"] >= 60:
            issues.append({"level": "danger", "text": f"SQLite 連線偏高：{fd_stats['db_fd']}"})
        elif fd_stats["db_fd"] >= 20:
            issues.append({"level": "warn", "text": f"SQLite 連線上升：{fd_stats['db_fd']}"})
    if fd_stats.get("fd") is not None:
        if fd_stats["fd"] >= 250:
            issues.append({"level": "danger", "text": f"FD 偏高：{fd_stats['fd']}"})
        elif fd_stats["fd"] >= 120:
            issues.append({"level": "warn", "text": f"FD 上升：{fd_stats['fd']}"})
    if cpu_pct is not None:
        if cpu_pct >= 120:
            issues.append({"level": "danger", "text": f"CPU 偏高：{cpu_pct:.0f}%"})
        elif cpu_pct >= 80:
            issues.append({"level": "warn", "text": f"CPU 上升：{cpu_pct:.0f}%"})
    est = _tcp_established_count(port)
    if est is not None and est >= 40:
        issues.append({"level": "warn", "text": f"連線較多：{est}"})

    level = "ok"
    if any(i["level"] == "danger" for i in issues):
        level = "danger"
    elif issues:
        level = "warn"
    data = {
        "ok": True,
        "level": level,
        "checked_at": datetime.now().isoformat(timespec="seconds"),
        "service": {
            "name": service,
            "active": active,
            "sub": sysd.get("SubState") or "unknown",
            "restarts": int(sysd.get("NRestarts") or 0),
            "started_at": sysd.get("ExecMainStartTimestamp") or "",
            "active_since": sysd.get("ActiveEnterTimestamp") or "",
        },
        "process": {
            "pid": pid,
            "uptime_sec": int(time.time() - _PROCESS_STARTED_AT),
            "etime": etime,
            "cpu_pct": cpu_pct,
            "mem_pct": mem_pct,
            "threads": thread_count,
            "fd": fd_stats.get("fd"),
            "db_fd": fd_stats.get("db_fd"),
        },
        "network": {"port": port, "established": est},
        "database": {"path": str(db_path), "size_mb": db_size_mb},
        "runtime": {
            "loadavg": loadavg,
            "python_threads": threading.active_count(),
            "feed_cache": len(_feed_cache) if "_feed_cache" in globals() else 0,
            "driver_feed_cache": len(_driver_feed_payload_cache) if "_driver_feed_payload_cache" in globals() else 0,
            "threadpool_tokens": os.getenv("APP_THREADPOOL_TOKENS", "12"),
        },
        "health": health,
        "issues": issues,
    }
    _SERVER_METRICS_CACHE.update({"at": now_m, "data": data})
    return data

# ──────────────────────────────────────────────────────────
# 登入 session（SQLite 為來源，記憶體只做快取；服務重啟後司機不用重登）
# ──────────────────────────────────────────────────────────
AUTH_SESSIONS: dict[str, str] = {}
AUTH_SESSION_KIND: dict[str, str] = {}
ACTIVE_DEVICE: dict[str, str] = {}   # driver_id -> 目前有效裝置 token(單一裝置;新登入覆蓋舊的)


def _session_driver(request: Request) -> dict | None:
    did = _sess_id(request)
    return db.get_driver(did) if did else None


@asynccontextmanager
async def lifespan(app: FastAPI):
    init_db()
    anyio.to_thread.current_default_thread_limiter().total_tokens = int(os.getenv("APP_THREADPOOL_TOKENS", "12"))
    asyncio.create_task(line_flow.push_loop())   # LINE 推播輪詢(車到通知等)
    yield


app = FastAPI(title="南昌 AI 派車系統", lifespan=lifespan)


# ──────────────────────────────────────────────────────────
# API 權限閘（集中式）：所有 /api/* 動作端點在這裡一次把關。
# 不靠「頁面有登入」——頁面登入可被直接打底層 API 繞過（個資/亂改的洞）。
#   · 後台 /api/admin/*            → 需 is_admin（DEMO 也強制：tunnel 已公開）
#   · 司機自身 /api/driver/{id}/…  → session 必須是本人（可從 SQLite 恢復）
#   · 派遣/班長動作                → 需 can_dispatch / is_leader / is_admin
#   · 訂單本人操作 / 預約 / demo    → 需登入
#   · 裝置(asterisk/meter)、客人(line-demo)、登入、語音音檔 → 放行（另行保護，見 TODO）
#   · 其餘未分類 /api/*            → 預設需登入（safe default，杜絕漏網）
# ⚠️ DEMO_MODE=1 時除後台外一律放行（保住免登入展示）；正式對外務必 DEMO_MODE=0。
# ──────────────────────────────────────────────────────────
_AUTH_PUBLIC_PREFIXES = ("/api/auth/", "/api/go/auth/", "/api/asterisk/", "/api/meter/", "/api/line-demo/", "/api/line/")
_AUTH_PUBLIC_EXACT = {"/api/voice", "/api/usage/track"}
_AUTH_SELF_ACTIONS = {
    "feed", "password", "elderly-fare", "signup", "cancel-signup", "claim",
    "online", "offline", "mount", "dismount", "depart", "location",
    "start-carry", "return", "become-leader", "resign-leader", "pull-comp",
    "elder-trip", "elder-trips", "report-error",
}
_AUTH_DISPATCH_DRIVER_ACTIONS = {"assign-direct", "rush"}
_AUTH_DISPATCH_ORDER_ACTIONS = {"assign", "rebroadcast", "cancel", "open-signup", "reject", "flag-inaccurate", "callback", "edit-pickup", "makeup", "add-dispatch", "chase-handled"}
_AUTH_LOGIN_ORDER_ACTIONS = {"complete", "no-show", "reassign"}
MONEY_OWNER_IDS = {"boss"}   # 損益儀表板只給老闆看(其他 is_admin 股東/班長都不給)


def _sess_id(request: Request) -> str | None:
    """Get driver_id from session cookie.

    Memory is only a hot cache. If the service was restarted, recover the
    session from SQLite so a driver coming back from another app does not get
    401 on the next button press.
    """
    tok = request.cookies.get("sid")
    if not tok:
        return None
    did = AUTH_SESSIONS.get(tok)
    if did:
        return did
    info = db.get_auth_session_info(tok)
    if info:
        did = info["driver_id"]
        AUTH_SESSIONS[tok] = did
        AUTH_SESSION_KIND[tok] = info.get("kind") or "primary"
        if AUTH_SESSION_KIND[tok] == "primary":
            ACTIVE_DEVICE[did] = tok
        return did
    return None


def _sess_kind(request: Request) -> str | None:
    tok = request.cookies.get("sid")
    if not tok:
        return None
    kind = AUTH_SESSION_KIND.get(tok)
    if kind:
        return kind
    info = db.get_auth_session_info(tok)
    if not info:
        return None
    AUTH_SESSIONS[tok] = info["driver_id"]
    AUTH_SESSION_KIND[tok] = info.get("kind") or "primary"
    if AUTH_SESSION_KIND[tok] == "primary":
        ACTIVE_DEVICE[info["driver_id"]] = tok
    return AUTH_SESSION_KIND[tok]


async def _sess_driver_async(request: Request) -> dict | None:
    """需要角色旗標（is_admin/can_dispatch）時才查 DB；丟執行緒避免卡事件迴圈。"""
    did = _sess_id(request)
    if not did:
        return None
    return await asyncio.to_thread(db.get_driver, did)


def _deny(code: int, msg: str):
    return JSONResponse({"ok": False, "error": msg}, status_code=code)


@app.middleware("http")
async def _api_auth_gate(request: Request, call_next):
    path = request.url.path
    if request.headers.get("host", "").startswith("go."):
        _gok = (path == "/" or path == "/health" or path == "/sw.js"
                or path.startswith("/go") or path.startswith("/api/go/"))
        if not _gok:
            if request.method == "GET" and not path.startswith("/api/"):
                return RedirectResponse("/go", status_code=302)
            return _deny(404, "not available on go subdomain")
    if request.headers.get("host", "").startswith("cost."):   # cost.* = 老闆指揮中心(損益/資料庫/訓練AI),其餘擋掉
        _cok = (path == "/money" or path.startswith("/money/")
                or path.startswith("/api/admin/money") or path.startswith("/api/admin/db")
                or path.startswith("/api/admin/qa")
                or path.startswith("/api/auth/") or path == "/health" or path == "/sw.js" or path.startswith("/icon-"))
        if not _cok:
            if request.method == "GET" and not path.startswith("/api/"):
                return RedirectResponse("/money", status_code=302)
            return _deny(404, "not available on cost subdomain")
        if path.startswith("/api/admin/"):   # cost.* 的所有後台 API 一律鎖到只有老闆(boss)
            _ome = await _sess_driver_async(request)
            if not _ome:
                return _deny(401, "未登入")
            if _ome.get("id") not in MONEY_OWNER_IDS:
                return _deny(403, "此頁僅限老闆檢視")
    if not path.startswith("/api/"):
        return await call_next(request)                      # 頁面/靜態：各自處理
    if path in _AUTH_PUBLIC_EXACT or path.startswith(_AUTH_PUBLIC_PREFIXES):
        # asterisk 端點只給本機 Asterisk 直連(dialplan CURL 127.0.0.1)；走公網 tunnel 的一律擋。
        # cloudflared 會帶 cf-connecting-ip / cf-ray，本機直連不會 → 防外人 GET /api/asterisk/incoming-call
        # 灌假單洗版、或(沒車回撥開著時)誘導系統外撥任意號碼。LINE/meter 端點為遠端來源，不在此擋。
        if path.startswith("/api/asterisk/") and (request.headers.get("cf-connecting-ip") or request.headers.get("cf-ray")):
            return _deny(403, "device endpoint not public")
        return await call_next(request)                      # 登入/裝置/客人端：放行
    parts = path.split("/")                                  # ['', 'api', seg, id, action, …]
    seg = parts[2] if len(parts) > 2 else ""
    action = parts[4] if len(parts) > 4 else ""

    # 後台：永遠需要 is_admin
    if seg == "admin":
        me = await _sess_driver_async(request)
        if not me:
            return _deny(401, "未登入")
        if not me.get("is_admin"):
            return _deny(403, "需要管理員權限")
        if path.startswith("/api/admin/money") and me.get("id") not in MONEY_OWNER_IDS:
            return _deny(403, "此頁僅限老闆檢視")
        return await call_next(request)

    # DEMO 展示：除後台外免登入直接操作（正式上線設 DEMO_MODE=0 才嚴格把關）
    if DEMO_MODE:
        return await call_next(request)

    # ── 以下為正式（DEMO_MODE=0）嚴格把關 ──
    if _sess_kind(request) == "ai_aux" and not (seg == "driver" and action.startswith("ai-")):
        return JSONResponse({"ok": False, "error": "ai-aux-only", "superseded": True}, status_code=409)

    # 單一裝置：同一司機只認主工作台；AI 校正輔助 API 允許多開，不接管接單主機。
    if seg == "driver" and not action.startswith("ai-"):
        _tok = request.cookies.get("sid")
        _did = _sess_id(request) if _tok else None
        if _tok and not _did:
            return JSONResponse({"ok": False, "error": "session-expired", "superseded": True}, status_code=409)
        if _tok and _did and ACTIVE_DEVICE.get(_did) not in (None, _tok):
            return JSONResponse({"ok": False, "error": "device-superseded", "superseded": True}, status_code=409)
    if seg == "go":
        _gtok = request.cookies.get("gosid")
        gid = _go_sess_id(request)
        if _gtok and gid:
            active = _go_active_device(gid)
            if active and active != _gtok:
                return JSONResponse({"ok": False, "error": "device-superseded", "superseded": True}, status_code=409)
        if not gid:
            return _deny(401, "未登入")
        if len(parts) > 3 and parts[3] != gid:
            return _deny(403, "只能操作自己的帳號")
        return await call_next(request)
    # 司機自身動作：session 必須是本人（服務重啟後可從 SQLite 恢復）
    if seg == "driver" and action in _AUTH_SELF_ACTIONS:
        sid = _sess_id(request)
        if not sid:
            return _deny(401, "未登入")
        if sid != parts[3]:
            _op = await _sess_driver_async(request)   # 班長代操作別人:必須當班班長或管理員
            if not (_op and (_op.get("is_leader") or _op.get("is_admin"))):
                return _deny(403, "代操作需要當班班長或管理員權限")
        return await call_next(request)

    # 派遣/班長動作：需 can_dispatch / is_leader / is_admin
    if (seg == "driver" and action in _AUTH_DISPATCH_DRIVER_ACTIONS) \
            or (seg == "orders" and action in _AUTH_DISPATCH_ORDER_ACTIONS) \
            or path == "/api/dispatch/radio":
        me = await _sess_driver_async(request)
        if not me:
            return _deny(401, "未登入")
        if (path == "/api/dispatch/radio" or action == "callback") and not (me.get("is_leader") or me.get("is_admin")):
            return _deny(403, "只有當班班長或管理員能用（無線電叫車 / 回撥）")
        if action == "cancel" and not (me.get("is_leader") or me.get("is_admin")):
            return _deny(403, "刪單需要當班班長或管理員權限")
        if action in ("assign-direct", "rush") and not (me.get("is_leader") or me.get("is_admin")):
            return _deny(403, "代操作（指派/衝趟）需要當班班長或管理員權限")
        if not (me.get("can_dispatch") or me.get("is_leader") or me.get("is_admin")):
            return _deny(403, "需要派遣權限")
        return await call_next(request)

    # 訂單本人操作 / 預約 / demo：需登入
    if (seg == "orders" and action in _AUTH_LOGIN_ORDER_ACTIONS) \
            or seg in ("reservations", "demo"):
        if not _sess_id(request):
            return _deny(401, "未登入")
        return await call_next(request)

    # safe default：其餘未分類的 /api/* 一律需登入
    if not _sess_id(request):
        return _deny(401, "未登入")
    return await call_next(request)


# ──────────────────────────────────────────────────────────
# 工具：DEMO 電話遮罩
# ──────────────────────────────────────────────────────────
def _mask_phone(phone: str | None, force: bool = False, admin: bool = False) -> str | None:
    """遮罩電話：只露『前 2 碼 ＋ 末 3 碼』，中間用 X（例：0917901991 → 09XXXXX991）。
    force=True ：一律遮 —— 給司機看的「搶單階段」，正式上線也要保護客人隱私。
    force=False：只在 DEMO 遮 —— 後台/原始資料表，正式上線時後台看全碼。"""
    if not phone:
        return phone
    if admin:                    # 管理員(老闆/股東 is_admin)一律看全碼
        return phone
    if not (force or DEMO_MODE):
        return phone
    digits = "".join(ch for ch in str(phone) if ch.isdigit())
    if len(digits) < 6:          # 太短不遮（號碼至少要露得出頭尾才有意義）
        return phone
    return digits[:2] + "X" * (len(digits) - 5) + digits[-3:]


def _mask_order(o: dict | None, force: bool = False, admin: bool = False) -> dict | None:
    if not o:
        return o
    o = dict(o)
    o["caller_number"] = _mask_phone(o.get("caller_number"), force=force, admin=admin)
    return o


# ──────────────────────────────────────────────────────────
# AI 電話（Media Streams）
# ──────────────────────────────────────────────────────────
@app.post("/voice")
async def incoming_call(request: Request):
    form = await request.form()
    call_sid = str(form.get("CallSid", ""))
    from_number = str(form.get("From", ""))
    host = request.headers.get("host", "")
    sessions[call_sid] = CallSession(call_sid)
    save_call(call_sid, from_number)
    twiml = VoiceResponse()
    connect = twiml.connect()
    connect.stream(url=f"wss://{host}/ws")
    return Response(content=str(twiml), media_type="application/xml")


@app.websocket("/ws")
async def media_stream(websocket: WebSocket):
    await websocket.accept()
    await handle_stream(websocket, sessions)


# ──────────────────────────────────────────────────────────
# 司機 App（漂亮版，可切換主題）
# ──────────────────────────────────────────────────────────
def _elder_pin_from_plate(plate):
    """敬老 jinti PIN = 車牌最長連續數字段、左補 0 到 4 碼（已對 49 位南昌司機驗證 100% 命中）。"""
    import re as _re
    runs = _re.findall(r'[0-9]+', str(plate or ''))
    if not runs:
        return ''
    longest = max(runs, key=len)
    return longest.zfill(4)[-4:]


@app.get("/driver", response_class=HTMLResponse)
async def driver_picker():
    rows = "".join(
        f'<a href="/driver/{d["id"]}" style="display:block;background:#fff;margin:10px 0;padding:16px 20px;border-radius:12px;text-decoration:none;color:#222;font-size:17px;font-weight:600;box-shadow:0 2px 8px rgba(0,0,0,.06)">{d["name"]} <span style="color:#888;font-size:13px;float:right">{d.get("pos_label","")}</span></a>'
        for d in db.list_drivers()
    )
    return f"""<!DOCTYPE html><html lang="zh-TW"><head><meta charset="UTF-8">
    <meta name="viewport" content="width=device-width,initial-scale=1">
    <title>選擇司機</title></head>
    <body style="font-family:system-ui;max-width:480px;margin:0 auto;padding:24px;background:#f5f5f7">
    <h1 style="font-size:1.4rem">選擇你的車</h1>{rows}</body></html>"""


_NC_HEADERS = {"Cache-Control": "no-store, no-cache, must-revalidate, max-age=0", "Pragma": "no-cache", "Expires": "0"}


@app.get("/driver/{driver_id}", response_class=HTMLResponse)
async def driver_app(driver_id: str, request: Request):
    # 需登入，且只能開自己的車
    me = _session_driver(request)
    if not me or me["id"] != driver_id:
        return RedirectResponse("/login", status_code=302)
    d = db.get_driver(driver_id)
    if not d:
        return HTMLResponse("司機不存在", status_code=404)
    # 有 key → 用 Maps JavaScript API（即時車輛標記 / 跟著 GPS）；無 key → 靜態嵌入備援
    maps = '<div id="map" class="map"></div>'   # Leaflet+OSM：容器即可,不需 Google key'
    html = (_app_html().replace("{{DRIVER_ID}}", driver_id)
            .replace("{{MAP_IFRAME}}", maps)
            .replace("{{MAPS_KEY}}", GOOGLE_MAPS_API_KEY)
            .replace("{{APP_VERSION}}", _driver_app_version()))
    return HTMLResponse(html, headers=_NC_HEADERS)


@app.get("/driver-demo/{driver_id}", response_class=HTMLResponse)
async def driver_app_demo(driver_id: str, request: Request):
    """DEMO 驗收版:同 /driver 登入保護,但讀 driver_app_demo.html(未定案改動)。線上 /driver 不受影響。"""
    me = _session_driver(request)
    if not me or me["id"] != driver_id:
        return RedirectResponse("/login", status_code=302)
    d = db.get_driver(driver_id)
    if not d:
        return HTMLResponse("司機不存在", status_code=404)
    try:
        html = (Path(__file__).parent / "driver_app_demo.html").read_text(encoding="utf-8")
    except Exception:
        return HTMLResponse("demo 檔尚未上傳", status_code=404)
    maps = '<div id="map" class="map"></div>'
    html = (html.replace("{{DRIVER_ID}}", driver_id)
            .replace("{{MAP_IFRAME}}", maps)
            .replace("{{MAPS_KEY}}", GOOGLE_MAPS_API_KEY)
            .replace("{{APP_VERSION}}", _driver_app_version()))
    return HTMLResponse(html, headers=_NC_HEADERS)


@app.get("/demo/{driver_id}", response_class=HTMLResponse)
async def demo_driver(driver_id: str):
    """DEMO 直連：免登入直接開指定車。用於錄影 / 多開展示——
    同一瀏覽器可同時開 /demo/d1、/demo/d2…各自獨立，不會共用同一個帳號。"""
    if not DEMO_MODE:
        return RedirectResponse("/login", status_code=302)
    d = db.get_driver(driver_id)
    if not d:
        return HTMLResponse("司機不存在", status_code=404)
    maps = '<div id="map" class="map"></div>'   # Leaflet+OSM：容器即可,不需 Google key'
    html = (_app_html().replace("{{DRIVER_ID}}", driver_id)
            .replace("{{MAP_IFRAME}}", maps)
            .replace("{{MAPS_KEY}}", GOOGLE_MAPS_API_KEY)
            .replace("{{APP_VERSION}}", _driver_app_version())
            # 多開展示：不回報 GPS，保留地圖上各車散布的座標
            .replace("</head>", "<script>window.NC_NO_GPS=true;</script></head>", 1))
    return HTMLResponse(html, headers=_NC_HEADERS)


# ──────────────────────────────────────────────────────────
# 登入（司機端 / 後台 兩個入口分開）
# ──────────────────────────────────────────────────────────
def _login_html(kind: str, ai_mode: bool = False) -> str:
    admin = (kind == "admin")
    go = (kind == "go")
    ai_mode = bool(ai_mode and not admin and not go)
    title = "後台登入" if admin else ("539go 支援司機登入" if go else ("AI校正輔助登入" if ai_mode else "司機登入"))
    sub = "管理員 / 老闆專用" if admin else ("外部支援司機專用" if go else ("只做地址校正與 AI 學習，不接管跑車主機" if ai_mode else "輸入車牌＋密碼登入"))
    action = "/api/auth/admin-login" if admin else ("/api/go/auth/login" if go else "/api/auth/login")
    ph = "管理員帳號（例：admin）" if admin else "車牌（例：ABC-1234）"
    accent = "#7C3AED" if admin else "#06C167"
    manifest = "/go/manifest.json" if go else "/manifest.json"
    apple_icon = "/go/icon-192.png" if go else "/icon-192.png?v=2"
    sw_path = "/go/sw.js" if go else "/sw.js"
    logo = "539go <b>支援</b>" if go else "南昌派遣 <b>AI</b>"
    hint = ("只有管理員/老闆帳號可登入後台" if admin else
            ("帳號由後台開通。預設密碼 0000，通過審核且帳務正常才可接單。" if go else
             ("這個入口可多開，限後台有開「AI校正」權限。<br>接單、上下線、定位仍只在主工作台操作。" if ai_mode else
              "車牌格式：英數-英數（例 <b>ABC-1234</b>，自動轉大寫）。<br>首次登入打車牌 ＋ 預設密碼 <b>0000</b> 就自動開通；登入後可在「個人」頁改密碼。")))
    alt_href = "/login" if admin else ("/login" if (go or ai_mode) else "/admin/login")
    alt_text = "← 我是司機" if admin else ("回內部司機登入" if go else ("← 回司機登入" if ai_mode else "我是管理員 / 老闆 →"))
    kp = "nc_go_plate" if go else "nc_plate"
    kw = "nc_go_pw" if go else "nc_pw"
    # 司機車牌強制大寫
    plate_attr = "" if admin else ' style="text-transform:uppercase;letter-spacing:1px" oninput="this.value=this.value.toUpperCase()"'
    return f"""<!DOCTYPE html><html lang="zh-TW"><head><meta charset="UTF-8">
<meta name="viewport" content="width=device-width,initial-scale=1,maximum-scale=1,user-scalable=no,viewport-fit=cover">
<title>南昌派遣 · {title}</title>
<link rel="manifest" href="/manifest.json">
<meta name="theme-color" content="#06C167">
<meta name="mobile-web-app-capable" content="yes">
<meta name="apple-mobile-web-app-capable" content="yes">
<meta name="apple-mobile-web-app-title" content="南昌派遣">
<link rel="apple-touch-icon" href="/icon-192.png?v=2">
<script>if('serviceWorker' in navigator){{window.addEventListener('load',()=>navigator.serviceWorker.register('/sw.js').catch(()=>{{}}));}}</script>
<style>
*{{margin:0;padding:0;box-sizing:border-box}}
body{{font-family:"Noto Sans TC","Microsoft JhengHei",system-ui,sans-serif;background:#0E1320;color:#E8EDF7;
min-height:100dvh;display:flex;align-items:center;justify-content:center;padding:24px}}
.box{{width:100%;max-width:360px}}
.logo{{font-size:26px;font-weight:900;text-align:center;margin-bottom:6px}}
.logo b{{color:{accent}}}
.sub{{text-align:center;color:#8A93A8;font-size:13.5px;margin-bottom:26px}}
.card{{background:#171C2C;border:1px solid rgba(255,255,255,.08);border-radius:18px;padding:22px}}
label{{font-size:12.5px;color:#8A93A8;font-weight:700;display:block;margin:0 0 6px 2px}}
input{{width:100%;background:#0E1320;border:1px solid rgba(255,255,255,.12);color:#E8EDF7;border-radius:12px;
padding:13px 15px;font-size:16px;font-family:inherit;outline:none;margin-bottom:14px}}
input:focus{{border-color:{accent}}}
button{{width:100%;background:linear-gradient(135deg,{accent},{accent}cc);color:#fff;border:none;border-radius:12px;
padding:14px;font-size:16px;font-weight:800;font-family:inherit;cursor:pointer;margin-top:4px}}
.err{{color:#FB7185;font-size:13px;text-align:center;min-height:18px;margin-top:12px}}
.hint{{color:#8A93A8;font-size:12px;text-align:center;margin-top:16px;line-height:1.6}}
.alt{{text-align:center;margin-top:18px}}.alt a{{color:#8A93A8;font-size:12.5px;text-decoration:none}}
</style></head><body>
<div class="box">
  <div class="logo">南昌派遣 <b>AI</b></div>
  <div class="sub">{sub}</div>
  <div class="card">
    <label>{'帳號' if admin else '車牌（帳號）'}</label>
    <input id="plate" placeholder="{ph}" autocomplete="username"{plate_attr}>
    <label>密碼</label>
    <input id="pw" type="password" placeholder="密碼（首次預設 0000）" autocomplete="current-password">
    <button onclick="login()">登入</button>
    <div class="err" id="err"></div>
  </div>
  <div class="hint">{hint}</div>
  <div class="alt"><a href="{alt_href}">{alt_text}</a></div>
  {'' if admin or go or ai_mode else '<div class="alt" style="margin-top:8px"><a href="/login?mode=ai">AI校正輔助登入 →</a></div>'}
</div>
<script>
const REMEMBER = {'false' if admin else 'true'};   // 只有司機端記住帳密自動登入；後台不記
const LOGIN_MODE = {'"ai"' if ai_mode else '""'};
const KP='nc_plate', KW='nc_pw';
async function login(auto){{
  const plate=document.getElementById('plate').value.trim();
  const pw=document.getElementById('pw').value;
  const err=document.getElementById('err'); err.textContent='';
  if(!plate){{ if(!auto) err.textContent='請輸入{'帳號' if admin else '車牌'}'; return; }}
  try{{
    const r=await fetch('{action}',{{method:'POST',headers:{{'Content-Type':'application/json'}},body:JSON.stringify({{plate,password:pw,mode:LOGIN_MODE}})}});
    const j=await r.json();
    if(j.ok){{
      if(REMEMBER){{ try{{ localStorage.setItem(KP,plate); localStorage.setItem(KW,pw); }}catch(e){{}} }}
      location.href=j.redirect;
    }} else {{
      if(REMEMBER){{ try{{ localStorage.removeItem(KP); localStorage.removeItem(KW); }}catch(e){{}} }}  // 帳密失效就清掉，避免一直自動失敗
      err.textContent=j.error||'登入失敗';
    }}
  }}catch(e){{ err.textContent='連線失敗'; }}
}}
document.getElementById('pw').addEventListener('keydown',e=>{{if(e.key==='Enter')login();}});
// 自動登入：之前記住過帳密 → 自動填入並送出
(function(){{
  if(!REMEMBER) return;
  try{{
    const p=localStorage.getItem(KP), w=localStorage.getItem(KW);
    if(p && w){{
      document.getElementById('plate').value=p;
      document.getElementById('pw').value=w;
      login(true);
    }}
  }}catch(e){{}}
}})();
</script></body></html>"""


def _make_session(driver_id: str, kind: str = "primary"):
    kind = kind if kind in ("primary", "ai_aux") else "primary"
    tok = secrets.token_urlsafe(24)
    if kind == "primary":
        # Same-account new primary login invalidates older phones without touching queue state.
        for old_tok, old_driver in list(AUTH_SESSIONS.items()):
            if old_driver == driver_id:
                AUTH_SESSIONS.pop(old_tok, None)
                AUTH_SESSION_KIND.pop(old_tok, None)
    db.create_auth_session(driver_id, tok, kind=kind)
    AUTH_SESSIONS[tok] = driver_id
    AUTH_SESSION_KIND[tok] = kind
    if kind == "primary":
        ACTIVE_DEVICE[driver_id] = tok   # 這支成為唯一有效裝置,舊 token 自動失效
    return tok


@app.get("/", response_class=HTMLResponse)
async def root(request: Request):
    if request.headers.get("host", "").startswith("cost."):
        return RedirectResponse("/money", status_code=302)
    me = _session_driver(request)
    if me:
        return RedirectResponse(f"/driver/{me['id']}", status_code=302)
    return RedirectResponse("/login", status_code=302)


# ── PWA（加到主畫面後全螢幕、無網址列）──
_SW_JS = (
    "self.addEventListener('install',e=>self.skipWaiting());"
    "self.addEventListener('activate',e=>self.clients.claim());"
    "self.addEventListener('fetch',e=>{});"  # 有 fetch handler 才符合可安裝條件
)
_MANIFEST = {
    "name": "539 司機端", "short_name": "539",
    "start_url": "/", "scope": "/", "display": "standalone",
    "orientation": "portrait-primary",
    "background_color": "#0E1320", "theme_color": "#FFCC00",
    "icons": [
        {"src": "/icon-192.png?v=2", "sizes": "192x192", "type": "image/png", "purpose": "any maskable"},
        {"src": "/icon-512.png?v=2", "sizes": "512x512", "type": "image/png", "purpose": "any maskable"},
    ],
}


@app.get("/manifest.json")
async def pwa_manifest():
    return JSONResponse(_MANIFEST)


@app.get("/sw.js")
async def pwa_sw():
    return Response(_SW_JS, media_type="application/javascript")


@app.get("/icon-192.png")
async def pwa_icon_192():
    return FileResponse(Path(__file__).parent / "icon-192.png", media_type="image/png")


@app.get("/icon-512.png")
async def pwa_icon_512():
    return FileResponse(Path(__file__).parent / "icon-512.png", media_type="image/png")


# 語音提示音檔（司機端用 Web Audio 播，iOS 也能出聲；speechSynthesis 在 iOS 事件通知唸不出來）。
# 按文字快取，固定那幾句講過一次就不再產生。
_voice_cache: dict[str, bytes] = {}


@app.get("/api/voice")
async def api_voice(text: str = ""):
    text = (text or "").strip()[:60]
    if not text:
        return Response(status_code=400)
    if text not in _voice_cache:
        try:
            _voice_cache[text] = await tts.synthesize_wav(text)
        except Exception as e:
            print(f"[VOICE] TTS failed: {type(e).__name__}: {str(e)[:120]}")
            return Response(status_code=502)
    return Response(content=_voice_cache[text], media_type="audio/wav",
                    headers={"Cache-Control": "public, max-age=86400"})


@app.get("/login", response_class=HTMLResponse)
async def login_page(request: Request):
    return HTMLResponse(_login_html("driver", request.query_params.get("mode") == "ai"))


@app.get("/admin/login", response_class=HTMLResponse)
async def admin_login_page():
    return HTMLResponse(_login_html("admin"))


@app.get("/money", response_class=HTMLResponse)
async def money_page(request: Request):
    return HTMLResponse(_money_html())   # 一律出頁面;登入在頁內自己處理(損益專用登入,不借後台)


@app.get("/money/manifest.json")
async def money_manifest():
    return JSONResponse({
        "name": "539 損益儀表板", "short_name": "539損益",
        "start_url": "/money", "scope": "/money", "display": "standalone",
        "background_color": "#0f172a", "theme_color": "#0f172a",
        "icons": [{"src": "/icon-192.png", "sizes": "192x192", "type": "image/png"},
                  {"src": "/icon-512.png", "sizes": "512x512", "type": "image/png"}]})


@app.post("/api/auth/login")
async def api_login(request: Request):
    b = await _body(request)
    # 司機入口：新車牌（格式正確）+ 預設 0000 → 自動註冊
    d = db.auth_login(b.get("plate", ""), b.get("password", ""), allow_register=False)
    if not d:
        return JSONResponse({"ok": False, "error": "車牌格式須為 英數-英數（例 ABC-1234），密碼錯誤或不符"}, status_code=401)
    ai_mode = (b.get("mode") == "ai")
    if ai_mode and not d.get("can_ai_train"):
        return JSONResponse({"ok": False, "error": "此帳號尚未開啟 AI 校正權限"}, status_code=403)
    # 單一裝置:登入不再強制下線 → 換手機保留上線+排班順序(原本下線的維持下線)
    resp = JSONResponse({"ok": True, "redirect": f"/driver/{d['id']}{'?mode=ai' if ai_mode else ''}"})
    resp.set_cookie("sid", _make_session(d["id"], "ai_aux" if ai_mode else "primary"), httponly=True, max_age=86400, samesite="lax")
    return resp


@app.post("/api/auth/admin-login")
async def api_admin_login(request: Request):
    b = await _body(request)
    d = db.auth_login(b.get("plate", ""), b.get("password", ""))
    if not d or not d.get("is_admin"):
        return JSONResponse({"ok": False, "error": "帳號密碼錯誤，或此帳號非管理員"}, status_code=401)
    resp = JSONResponse({"ok": True, "redirect": "/admin"})
    resp.set_cookie("sid", _make_session(d["id"]), httponly=True, max_age=86400, samesite="lax")
    return resp


@app.post("/api/auth/logout")
async def api_logout(request: Request):
    tok = request.cookies.get("sid")
    if tok:
        AUTH_SESSIONS.pop(tok, None)
        AUTH_SESSION_KIND.pop(tok, None)
        db.delete_auth_session(tok)
    resp = JSONResponse({"ok": True})
    resp.delete_cookie("sid")
    return resp


@app.post("/api/driver/{driver_id}/password")
async def api_change_password(driver_id: str, request: Request):
    b = await _body(request)
    return {"ok": db.change_password(driver_id, b.get("old", ""), b.get("new", ""))}


@app.post("/api/driver/{driver_id}/elderly-fare")
async def api_elderly_fare(driver_id: str, request: Request):
    # 敬老 iframe 登記後，前端把金額回傳這裡，記成該司機的車資
    drv = _session_driver(request)
    if not drv or drv.get("id") != driver_id:   # 只能寫自己的（_session_driver 回傳 dict）
        return {"ok": False, "error": "unauthorized"}
    b = await _body(request)
    fare = int((b.get("fare") or 0))
    if fare <= 0:
        return {"ok": False, "error": "invalid fare"}
    tid = db.log_elderly_trip(driver_id, fare, (b.get("jinti_trip_id") or None))
    return {"ok": True, "trip_id": tid}


# ──────────────────────────────────────────────────────────
# 仲裁 sweep 去抖：程序內每秒最多跑一次（避免尖峰時每個 feed/後台輪詢都重複掃同一批廣播單）
# ──────────────────────────────────────────────────────────
_sweep_lock = threading.Lock()
_last_sweep = 0.0
_location_lock = threading.Lock()
_location_last_write = {}
_LOCATION_THROTTLE_SEC = 5.0
_feed_cache_lock = threading.Lock()
_feed_cache = {}
_FEED_CACHE_TTL_SEC = 1.0
_driver_feed_payload_cache_lock = threading.Lock()
_driver_feed_payload_cache = {}
_DRIVER_FEED_PAYLOAD_CACHE_TTL_SEC = 1.0

# 營收統計快取:company_stats() 是重量級全表統計(通話×訂單多層 EXISTS),被 admin_feed 每 ~2 秒打一次
# → 單執行緒 CPU 燒滿 85%、health/feed 卡到秒級(2026-07-08 py-spy 抓到 database.py company_stats 常駐 active)。
# 儀表板數字不需要 2 秒新鮮度 → 30 秒 TTL;算的期間其他請求直接拿舊值(不排隊、不擋 feed)。
_cs_lock = threading.Lock()
_cs_cache = {"t": 0.0, "v": None}
_CS_TTL_SEC = 30.0

# 地址修正清單快取:get_mobile_ai_review_list(800單×地標庫比對)被 addr 分頁每 ~2 秒 feed 重載
# → 5 秒 TTL(依 day/q/limit/offset 分開),端點也改 sync 進 threadpool,不再焊死事件迴圈。
_ar_lock = threading.Lock()
_ar_cache = {}
_AR_TTL_SEC = 5.0


def _company_stats_cached() -> dict:
    now = time.monotonic()
    c = _cs_cache
    if c["v"] is not None and now - c["t"] < _CS_TTL_SEC:
        return c["v"]
    if not _cs_lock.acquire(blocking=False):
        if c["v"] is not None:
            return c["v"]          # 有人在算 → 先用舊值,零等待
        with _cs_lock:             # 首次還沒有值 → 等第一份算完
            return c["v"] if c["v"] is not None else {}
    try:
        v = db.company_stats()
        c["v"] = v
        c["t"] = time.monotonic()
        return v
    finally:
        _cs_lock.release()


def _driver_feed_snapshot_cached(driver_id: str, fresh: bool = False) -> dict:
    now_m = time.monotonic()
    if not fresh:
        with _feed_cache_lock:
            item = _feed_cache.get(driver_id)
            if item and now_m - item[0] < _FEED_CACHE_TTL_SEC:
                return copy.deepcopy(item[1])
    snap = db.driver_feed_snapshot(driver_id)
    with _feed_cache_lock:
        _feed_cache[driver_id] = (now_m, copy.deepcopy(snap))
        if len(_feed_cache) > 300:
            cutoff = now_m - (_FEED_CACHE_TTL_SEC * 4)
            for k, v in list(_feed_cache.items()):
                if v[0] < cutoff:
                    _feed_cache.pop(k, None)
    return snap


def _maybe_sweep():
    global _last_sweep
    now = time.time()
    with _sweep_lock:
        if now - _last_sweep < 1.0:
            return
        _last_sweep = now
    db.sweep_reservations()       # 預約：T-10 分自動派車 → 流標重派 → 溢單
    db.sweep_expired_broadcasts()
    db.sweep_inactive_drivers()
    getattr(db,'sweep_makeup_comp',lambda *a,**k:None)()   # E 補班到期→自動空1補償(當下空N/衝趟延後,消耗後補發)
    db.sweep_nocar_callbacks()    # 沒車自動回撥（預設關；後台設 nocar_callback=1 才動）
    # #4 LINE 叫車溢單滿 5 分沒人接 → 主動 LINE 推播問客人「要繼續等嗎」（等→留池、不等→篩單）
    try:
        for _o in db.sweep_line_nocar_ask():
            _pk = _o.get("pickup") or "您叫的車"
            _msg = {"type": "text",
                    "text": f"抱歉，目前附近暫時沒有空車 🚕\n（上車：{_pk}）\n您要繼續等候嗎？",
                    "quickReply": {"items": [
                        {"type": "action", "action": {"type": "postback", "label": "🕐 繼續等", "data": f"act=linewait&oid={_o['id']}", "displayText": "繼續等車"}},
                        {"type": "action", "action": {"type": "postback", "label": "❌ 不等了", "data": f"act=linecancel&oid={_o['id']}", "displayText": "不等了"}},
                    ]}}
            line_client.push_sync(_o["uid"], [_msg])
            print(f"[LINE-ASK] 溢單5分無人接 → 問客人等不等 order={_o['id'][:8]}")
    except Exception as _e:
        print(f"[LINE-ASK] sweep error: {_e}")
    db.sweep_expired_overflow()   # 溢單滿 N 分自動銷單(純作廢不回撥;overflow_cancel_min 預設20;LINE 選繼續等的跳過)
    getattr(db,'sweep_callback_queue',lambda *a,**k:None)()   # 回撥佇列:線路一空就撥排隊中的回撥
    getattr(db,'sweep_callback_timeout',lambda *a,**k:None)()  # #3 AI回撥安全網:撥出18秒沒接通回報→判客人沒接、單留著
    getattr(db,'sweep_callback_autodelete',lambda *a,**k:None)()  # #3 回撥完沒處理:manual20分/auto10分自動刪單


# ──────────────────────────────────────────────────────────
# 司機 Feed（前端約每 2.5-3.5 秒輪詢；操作後 fresh=1 立即略過快取）
# ──────────────────────────────────────────────────────────
# 注意：用「def」不是「async def」。這支裡面全是同步 SQLite 查詢（10 幾條），
# 若用 async def 會直接在事件迴圈上跑、把整台伺服器卡住——司機 App 每 1.5 秒輪詢一次、
# 又開好幾個分頁，就會把「電話語音」的處理卡到跟不上即時，造成第二通後辨識不到。
# 改成 def → FastAPI 自動丟到背景執行緒池跑，不再卡住語音迴圈。
def _driver_feed_payload(driver_id: str, fresh: bool = False):
    _maybe_sweep()                 # 惰性仲裁＋踢線（程序內每秒最多一次，見上方 _maybe_sweep）

    snap = _driver_feed_snapshot_cached(driver_id, fresh=fresh)   # #2 單一連線一次抓齊 + 同司機短快取，避免多分頁/舊版輪詢把 SQLite 打滿
    me = snap["me"]
    if not me:
        return JSONResponse({"error": "no driver"}, status_code=404)
    is_admin = bool(me.get("is_admin"))   # 管理員(老闆/股東)一律看全場全碼

    pos = snap["pos"]
    c = snap["counts"]
    # 廣播階段：全線都看得到，一律遮罩號碼（正式上線也遮，保護客人隱私；得標後 active 看全碼）
    broadcasting = [_mask_order(o, force=True, admin=is_admin) for o in snap["broadcasting"]]
    # 溢單池：流標（廣播後沒人報名）的單，全線都看得到、可直接接走；一律遮號（接走後 active 看全碼）
    overflow = [_mask_order(o, force=True, admin=is_admin) for o in snap["overflow"]]
    # 得標／揹娃娃：只有這位司機看得到，顯示完整號碼（demo 為隨機號）
    active = snap["active"]
    carry = snap["carry"]
    # 剛仲裁出來的派車回合 → 依這位司機算出該看到什麼（得標/流標/缺車/報名結束）＋語音
    round_result = snap["round_result"]

    online = []
    for o in snap["drivers"]:
        online.append({
            "id": o["id"], "name": o["name"], "plate": o.get("plate"),
            "state": o["state"], "pos_label": o.get("pos_label"),
            "pos_tier": o.get("pos_tier"), "online_since": o.get("online_since"),
            "is_leader": bool(o.get("is_leader")), "is_me": o["id"] == driver_id,
            "lat": o.get("lat"), "lng": o.get("lng"),
            "state_at": o.get("state_at"),   # #8 該狀態更新時間
        })

    reservations = snap["reservations"]
    if DEMO_MODE:
        for r in reservations:
            if r.get("name") and r["name"][:2].isdigit():
                r["name"] = _mask_phone(r["name"])

    is_leader = bool(me.get("is_leader"))
    can_dispatch = bool(me.get("can_dispatch")) or is_leader  # 班長或有派車權限者可進調度台
    is_admin = bool(me.get("is_admin"))
    # 補班資格改走班次帳本：前一班未用資格優先，其次當班資格；用過補班的班次不再有自動空趟。
    _mk_status = db.get_leader_makeup_status(driver_id)
    # 調度台：完整電話 + 報名名單（限有派車權限者）
    leader = snap["leader"]          # snapshot 已依 can_dispatch 抓好 leader（含每張單的 caller_history）
    if leader:                       # 常客地址已在 snapshot 帶上；這裡只負責遮號
        for _o in leader:
            _o["caller_number"] = _mask_phone(_o.get("caller_number"), force=True, admin=is_admin)   # #4 正式上線也遮，只有成功接單者(active)看全碼;管理員看全碼
    leader_chases = list(snap.get("leader_chases") or []) if ((is_leader or is_admin) and snap.get("leader_on_duty")) else []   # 催車卡只給有在線班長時的班長/工程師;一般司機看自己載客卡的 urgeBar
    for _o in leader_chases:
        _o["caller_number"] = _mask_phone(_o.get("caller_number"), force=True, admin=is_admin)
    # 待班長開報名的單（AI 抓到、還沒放給司機搶）→ 班長確認/改地址後按「開啟報名」
    pending_leader = [_mask_order(o, force=True, admin=is_admin) for o in snap["pending_leader"]]   # #4 待確認單也遮，只有得標者看全碼;管理員看全碼

    # 跳錶自動回程事件（15 秒內才回給前端，前端用 ts 去重，只彈一次動畫）
    _ev = METER_EVENTS.get(driver_id)
    meter_event = None
    if _ev and (time.time() - _ev["ts"] < 15):
        meter_event = {"id": _ev["ts"], "kind": _ev.get("kind", "dropoff"),
                       "fare": _ev.get("fare"), "action": _ev.get("action"),
                       "distance_km": _ev.get("distance_km"), "wait_time": _ev.get("wait_time")}

    return {
        "me": {"id": me["id"], "name": me["name"], "state": me["state"],
               "pos_label": pos["label"], "pos_tier": pos["tier"], "is_leader": is_leader,
               "can_dispatch": can_dispatch, "is_admin": is_admin,
               "can_ai_train": bool(me.get("can_ai_train")),
               "can_makeup": bool((me.get("role") == "工程師") or _mk_status.get("can")),   # 工程師測試無限；一般司機走班次帳本
               "can_makeup_row": bool((me.get("role") == "工程師") or _mk_status.get("row")),
               "makeup_kind": _mk_status.get("kind"),
               "is_online": bool(me.get("is_online")), "online_since": me.get("online_since"),
               "card_reader_id": me.get("card_reader_id"), "company": me.get("company"), "elder_native": bool(me.get("elder_native")),
               "nav_enabled": bool(me.get("nav_enabled")),
               "elder_pin": _elder_pin_from_plate(me.get("plate"))},
        "counts": c,
        "stats": snap["stats"],
        "broadcasting": broadcasting,
        "overflow": overflow,
        "active": active,
        "carry": carry,
        "round_result": round_result,
        "online": online,
        "reservations": reservations,
        "leader": leader,
        "pending_leader": pending_leader,
        "leader_chases": leader_chases,
        "admin_rides": (snap.get("admin_rides") or []) if is_admin else [],
        "active_call": bool(snap.get("active_call")),
        "meter_event": meter_event,
        "meter_occupancy": METER_OCCUPANCY.get(driver_id),
        "line_events": snap["line_events"],   # #13+#14 全線通知（接單 / 乘客未到）
        "app_version": _driver_app_version(),
    }


@app.get("/api/driver/{driver_id}/feed")
async def driver_feed(driver_id: str, fresh: int = 0):
    now_m = time.monotonic()
    bypass_cache = bool(fresh)
    if not bypass_cache:
        with _driver_feed_payload_cache_lock:
            item = _driver_feed_payload_cache.get(driver_id)
            if item and now_m - item[0] < _DRIVER_FEED_PAYLOAD_CACHE_TTL_SEC:
                return copy.deepcopy(item[1])

    payload = await asyncio.to_thread(_driver_feed_payload, driver_id, bypass_cache)
    if isinstance(payload, JSONResponse):
        return payload

    with _driver_feed_payload_cache_lock:
        _driver_feed_payload_cache[driver_id] = (now_m, copy.deepcopy(payload))
        if len(_driver_feed_payload_cache) > 300:
            cutoff = now_m - (_DRIVER_FEED_PAYLOAD_CACHE_TTL_SEC * 4)
            for k, v in list(_driver_feed_payload_cache.items()):
                if v[0] < cutoff:
                    _driver_feed_payload_cache.pop(k, None)
    return payload


# ──────────────────────────────────────────────────────────
# 司機動作
# ──────────────────────────────────────────────────────────
async def _body(request: Request) -> dict:
    try:
        return await request.json()
    except Exception:
        return {}


@app.post("/api/driver/{driver_id}/signup")
async def api_signup(driver_id: str, request: Request):
    b = await _body(request)
    _oid = b.get("order_id", "")
    _reason = db.signup(_oid, driver_id)   # "" = 成功;非空 = 失敗原因
    _ok = (not _reason)
    _taken = False
    if _ok:
        db.log_dispatch_action("signup", driver_id, _oid, True, "ok")
    if not _ok:
        _ctx = db.dispatch_error_context(driver_id, _oid, action="signup", reason=_reason)
        if "已轉溢單池" in (_reason or ""):
            _late = db.try_late_signup_claim(_oid, driver_id)
            _ctx["late_signup_claim"] = _late
            if _late.get("ok"):
                db.log_dispatch_action("signup_late_claim", driver_id, _oid, True, _late.get("reason"), _ctx)
                db.log_line_event("accept", driver_id, "報名補派")
                return {"ok": True, "taken": False, "late_claim": True, "reason": _late.get("reason")}
        db.log_dispatch_action("signup", driver_id, _oid, False, _reason, _ctx)
        if db.order_still_open(_oid):
            # 只有「司機明明可報名(在線、沒下馬、沒背娃娃2張)卻失敗」才是真異常(6653型);下馬/背娃娃/離線是正常擋單,不記
            _drv = db.get_driver(driver_id)
            _eligible = bool(_drv and _drv.get("is_online") and _drv.get("state") != "下馬"
                             and not (_drv.get("state") == "出班" and _drv.get("carry_order_id")))
            if _eligible:
                db.log_error_report(driver_id, "signup_fail", _oid, _reason, "報名失敗；已記錄當下訂單、司機、報名名單、轉溢單時間差", context=_ctx)
        else:
            _taken = True   # 訂單已結束/被接走 = 正常競爭,不記錯誤
    return {"ok": _ok, "taken": _taken, "reason": _reason}


@app.post("/api/driver/{driver_id}/cancel-signup")
async def api_cancel_signup(driver_id: str, request: Request):
    b = await _body(request)
    db.cancel_signup(b.get("order_id", ""), driver_id)
    return {"ok": True}


@app.post("/api/driver/{driver_id}/claim")
async def api_claim(driver_id: str, request: Request):
    """溢單池接走：司機直接拿走一張流標單（先搶先贏，assign_order 有狀態鎖）。
    #5 若該單在池中已逾 5 分鐘（紅單）→ 接走算「衝趟」（保留排班順位、完成回原順位）。"""
    b = await _body(request)
    oid = b.get("order_id", "")
    as_rush = db.overflow_is_red(oid)
    ok = db.assign_order(oid, driver_id, as_rush=as_rush)
    if ok:
        db.log_line_event("accept", driver_id, "衝趟" if as_rush else "溢單")   # #14 誰接單全線顯示
        db.log_dispatch_action("claim", driver_id, oid, True, "ok")
    _taken = False
    _reason = None
    if not ok:
        _reason = db.diagnose_claim_failure(oid, driver_id)
        _ctx = db.dispatch_error_context(driver_id, oid, action="claim", reason=_reason)
        db.log_dispatch_action("claim", driver_id, oid, False, _reason, _ctx)
        if db.order_still_open(oid):
            db.log_error_report(driver_id, "claim_fail", oid, _reason, "溢單池接單失敗；已記錄當下訂單、司機、報名名單與原子鎖狀態", context=_ctx)
        else:
            _taken = True   # 已被別人接走 = 正常
    return {"ok": ok, "rush": bool(as_rush and ok), "taken": _taken, "reason": _reason}


@app.post("/api/driver/{driver_id}/report-error")
async def api_report_error(driver_id: str, request: Request):
    """司機端回報:接單/報名失敗自動送、或手動回報問題。存進 error_reports 給後台看。"""
    b = await _body(request)
    db.log_error_report(driver_id, (b.get("kind") or "manual"), b.get("order_id"), (b.get("reason") or "司機回報"), b.get("detail"))
    return {"ok": True}


_BILLING_CATALOG = [
    {"key": "openai", "label": "OpenAI API", "purpose": "主要 STT / 地址抽取 / TTS 語音", "cycle": "用量·後付(信用卡)",
     "pay": "https://platform.openai.com/settings/organization/billing/overview", "pay_label": "OpenAI Billing",
     "usage": "https://platform.openai.com/usage", "usage_label": "OpenAI Usage"},
    {"key": "gemini", "label": "Gemini / Google AI Studio", "purpose": "OpenAI 掛掉時備援 STT / 地址抽取", "cycle": "用量·後付",
     "pay": "https://aistudio.google.com/app/apikey", "pay_label": "AI Studio", "usage": "https://aistudio.google.com/app/usage", "usage_label": "AI Studio Usage"},
    {"key": "gmaps", "label": "Google Maps Platform", "purpose": "司機地圖 / 地址轉座標 / 反查地址", "cycle": "用量·月$200 免費額度",
     "pay": "https://console.cloud.google.com/billing", "pay_label": "Cloud Billing", "usage": "https://console.cloud.google.com/google/maps-apis/metrics", "usage_label": "Maps Metrics"},
    {"key": "line", "label": "LINE OA / Messaging / LIFF", "purpose": "LINE 叫車 / 推播 / 定位 LIFF", "cycle": "月費·方案(推播超量另計)",
     "pay": "https://manager.line.biz/", "pay_label": "LINE OA Manager", "usage": "https://developers.line.biz/console/", "usage_label": "LINE Developers"},
    {"key": "domain", "label": "🌐 jinti.studio 域名(年費!)", "purpose": "整個系統的網域 — 過期=所有服務全打不開!", "cycle": "年費·務必別忘",
     "pay": "https://dash.cloudflare.com/", "pay_label": "域名續費(先確認註冊商)", "usage": "", "usage_label": ""},
    {"key": "cf", "label": "Cloudflare(DNS / Tunnel / Pages)", "purpose": "對外網址 / HTTPS / Tunnel 到本機 / 前端 Pages", "cycle": "免費方案為主",
     "pay": "https://dash.cloudflare.com/", "pay_label": "Cloudflare Dashboard", "usage": "https://one.dash.cloudflare.com/", "usage_label": "Zero Trust"},
    {"key": "cht", "label": "中華電信 市話 / 0800 / 網路", "purpose": "0800 / 03 驗證電話 / HT813 市話進線 / 機房網路", "cycle": "月費·帳單",
     "pay": "https://www.cht.com.tw/home/consumer/billpay", "pay_label": "中華電信繳費", "usage": "", "usage_label": "客服 0800-080-123 / 企業 0800-080-365"},
    {"key": "supabase", "label": "Supabase(敬老 eldercard 後端)", "purpose": "敬老/愛心卡紀錄的資料庫後端(jinti App)", "cycle": "月費 or 免費方案",
     "pay": "https://supabase.com/dashboard/project/_/settings/billing", "pay_label": "Supabase Billing", "usage": "https://supabase.com/dashboard", "usage_label": "Supabase Dashboard"},
    {"key": "twilio", "label": "Twilio(閒置·舊線)", "purpose": "程式還有舊 Twilio endpoint;正式主線走 Asterisk+HT813", "cycle": "用量·目前閒置",
     "pay": "https://console.twilio.com/", "pay_label": "Twilio Console", "usage": "https://console.twilio.com/us1/monitor/logs/calls", "usage_label": "Twilio Calls"},
    {"key": "anthropic", "label": "Anthropic / Claude API(閒置)", "purpose": ".env 有 key,但目前沒看到派車主流程使用", "cycle": "用量·目前閒置",
     "pay": "https://console.anthropic.com/settings/billing", "pay_label": "Anthropic Billing", "usage": "https://console.anthropic.com/settings/usage", "usage_label": "Anthropic Usage"},
]


def _billing_status(renew_date):
    import datetime as _dt
    if not renew_date:
        return {"tone": "none", "label": "未設續費日", "days": None}
    try:
        d = _dt.date.fromisoformat(str(renew_date)[:10])
    except Exception:
        return {"tone": "none", "label": "日期格式?", "days": None}
    days = (d - _dt.date.today()).days
    if days < 0:
        return {"tone": "red", "label": "⚠️ 已過期 %d 天" % (-days), "days": days}
    if days <= 7:
        return {"tone": "red", "label": "🔴 剩 %d 天" % days, "days": days}
    if days <= 30:
        return {"tone": "amber", "label": "🟡 剩 %d 天" % days, "days": days}
    return {"tone": "green", "label": "🟢 剩 %d 天" % days, "days": days}


@app.get("/api/admin/billing")
async def api_admin_billing():
    import json as _json
    try:
        overlay = _json.loads(db.get_setting("billing_overlay", "{}") or "{}")
        if not isinstance(overlay, dict):
            overlay = {}
    except Exception:
        overlay = {}
    spend = {}
    try:
        import usage_log
        _sm = usage_log.summary()
        spend["openai"] = {"today_usd": round(_sm["today"]["total_usd"], 2), "month_usd": round(_sm["month"]["total_usd"], 2), "month_twd": _sm["month"]["total_twd"], "calls_month": _sm["month"]["calls"]}
    except Exception:
        pass
    items = []
    for c in _BILLING_CATALOG:
        ov = overlay.get(c["key"], {}) if isinstance(overlay.get(c["key"]), dict) else {}
        rd = ov.get("renew_date")
        items.append({**c, "renew_date": rd, "note": ov.get("note", ""), "method": ov.get("method", ""),
                      "balance": ov.get("balance", ""), "limit": ov.get("limit", ""), "arrears": ov.get("arrears", ""),
                      "status": _billing_status(rd), "spend": spend.get(c["key"])})
    return {"items": items}


@app.post("/api/admin/billing")
async def api_admin_billing_save(request: Request):
    import json as _json
    b = await _body(request)
    key = (b.get("key") or "").strip()
    if not key:
        return {"ok": False}
    try:
        overlay = _json.loads(db.get_setting("billing_overlay", "{}") or "{}")
        if not isinstance(overlay, dict):
            overlay = {}
    except Exception:
        overlay = {}
    overlay[key] = {"renew_date": (b.get("renew_date") or "").strip() or None, "note": (b.get("note") or "").strip(),
                    "method": (b.get("method") or "").strip(), "balance": (b.get("balance") or "").strip(),
                    "limit": (b.get("limit") or "").strip(), "arrears": (b.get("arrears") or "").strip()}
    db.set_setting("billing_overlay", _json.dumps(overlay, ensure_ascii=False))
    return {"ok": True}


@app.get("/api/admin/error-reports")
async def api_error_reports(request: Request):
    return {"reports": db.get_error_reports(limit=200, include_resolved=request.query_params.get("all") == "1")}


@app.get("/api/admin/noshow-stats")
async def api_admin_noshow_stats():
    return {"items": db.get_noshow_phone_stats(limit=80)}


@app.post("/api/admin/error-reports/resolve")
async def api_error_resolve(request: Request):
    b = await _body(request)
    db.resolve_error_report(b.get("id"))
    return {"ok": True}


@app.post("/api/driver/{driver_id}/online")
async def api_online(driver_id: str):
    db.set_online(driver_id, True)
    return {"ok": True}


@app.post("/api/driver/{driver_id}/offline")
async def api_offline(driver_id: str):
    db.complete_active_orders(driver_id)   # 下線前先把手上的單自動完成(防殭屍單)
    db.set_online(driver_id, False)
    return {"ok": True}


@app.post("/api/driver/{driver_id}/mount")
async def api_mount(driver_id: str):
    db.set_mount(driver_id, True)
    return {"ok": True}


@app.post("/api/driver/{driver_id}/dismount")
async def api_dismount(driver_id: str):
    if db.driver_is_carrying(driver_id):
        return {"ok": False, "error": "載客中不能下馬,請先完成載客或回報"}
    db.set_mount(driver_id, False)
    return {"ok": True}


@app.post("/api/driver/{driver_id}/depart")
async def api_depart(driver_id: str):
    oid = db.depart_street_hail(driver_id)
    return {"ok": bool(oid), "order_id": oid}


@app.post("/api/driver/{driver_id}/location")
async def api_location(driver_id: str, request: Request):
    b = await _body(request)
    try:
        lat = float(b.get("lat"))
        lng = float(b.get("lng"))
    except (TypeError, ValueError):
        return {"ok": False}
    now_m = time.monotonic()
    with _location_lock:
        last = _location_last_write.get(driver_id, 0.0)
        if now_m - last < _LOCATION_THROTTLE_SEC:
            return {"ok": True, "throttled": True}
        _location_last_write[driver_id] = now_m
    await asyncio.to_thread(db.update_location, driver_id, lat, lng)
    return {"ok": True}


# ── 🧓 敬老紀錄（原生）端點（免 PIN，走本人權限閘）──
@app.post("/api/driver/{driver_id}/elder-trip")
async def api_elder_trip_save(driver_id: str, request: Request):
    return db.save_elder_trip(driver_id, await _body(request))


@app.get("/api/driver/{driver_id}/elder-trips")
async def api_elder_trips_list(driver_id: str, month: str | None = None):
    return {"ok": True, "trips": db.get_elder_trips(driver_id, month)}


@app.patch("/api/driver/{driver_id}/elder-trip/{tid}")
async def api_elder_trip_update(driver_id: str, tid: str, request: Request):
    return {"ok": db.update_elder_trip(driver_id, tid, await _body(request))}


@app.delete("/api/driver/{driver_id}/elder-trip/{tid}")
async def api_elder_trip_delete(driver_id: str, tid: str):
    return {"ok": db.delete_elder_trip(driver_id, tid)}


@app.post("/api/driver/{driver_id}/start-carry")
async def api_start_carry(driver_id: str, request: Request):
    b = await _body(request)
    ok = db.start_carry(driver_id, b.get("fare", 0))
    return {"ok": ok, "error": None if ok else "目前沒有可接續的揹娃娃單，請重新整理後再試"}


@app.post("/api/driver/{driver_id}/return")
async def api_return(driver_id: str, request: Request):
    b = await _body(request)
    fare = b.get("fare", 0)
    active = db.get_active_order(driver_id)
    if active:
        ok = db.complete_order(active["id"], driver_id, fare)
        if ok:
            OPEN_TRIP.pop(driver_id, None)
            asyncio.create_task(line_flow.notify_line_customer(active["id"], "thanks"))
        return {"ok": ok, "completed_order": active["id"] if ok else None}
    # 規則：空車燈未亮（仍載客）→ 不准手動回程
    if METER_OCCUPANCY.get(driver_id) == "occupied":
        return JSONResponse({"ok": False, "error": "空車燈未亮，仍載客中，不能回程"}, status_code=409)
    open_tid = OPEN_TRIP.get(driver_id)
    if open_tid:
        db.set_trip_fare(open_tid, fare)          # 補車資到壓表時已計的攔馬趟
        OPEN_TRIP.pop(driver_id, None)
        db.return_to_queue(driver_id, 0, log=False)
    else:
        db.return_to_queue(driver_id, fare)
    return {"ok": True}


@app.post("/api/orders/{order_id}/complete")
async def api_complete(order_id: str, request: Request):
    b = await _body(request)
    def _f(v):
        try:
            return float(v)
        except (TypeError, ValueError):
            return None
    ok = db.complete_order(
        order_id, b.get("driver_id", ""), b.get("fare", 0),
        dropoff_lat=_f(b.get("lat")), dropoff_lng=_f(b.get("lng")),
        dropoff_address=(b.get("address") or None),
    )
    if ok:
        asyncio.create_task(line_flow.notify_line_customer(order_id, "thanks"))   # LINE 客人:完成載客致謝
    return {"ok": ok}


# ──────────────────────────────────────────────────────────
# 市話來電號碼（caller-id）：Asterisk dialplan 在接 AudioSocket 前先打這個，
# 把「這通的 UUID → 來電號碼」記進 calls 表；asterisk_handler 之後用同一個 UUID 建單，
# 訂單就帶得到客人電話（司機回撥、放鳥黑名單用）。AudioSocket 本身不傳號碼，靠這條補。
# ──────────────────────────────────────────────────────────
@app.get("/api/asterisk/call-meta")
async def api_asterisk_call_meta(uuid: str = "", num: str = ""):
    uuid = (uuid or "").strip()
    num = db.normalize_caller_number(num)
    if not uuid:
        return JSONResponse({"ok": False, "error": "no uuid"}, status_code=400)
    try:
        save_call(uuid, num)
    except Exception as e:
        return JSONResponse({"ok": False, "error": str(e)[:120]}, status_code=500)
    # LINE 手機驗證(AI 模式):來電對上待驗證名單 → 標記+通知+回 "verify"(dialplan 掛掉不進 AI);否則回 "book" 照常進 AI
    if num:
        try:
            vid = db.try_verify_by_caller(num)
        except Exception as e:
            vid = None
            print(f"[ASTERISK] verify check error: {e}")
        if vid:
            asyncio.create_task(line_flow.notify_verified(vid))
            print(f"[ASTERISK] verify OK (call-meta) num={num} uid={vid[:8]}")
            return Response(content="verify", media_type="text/plain")
    if num:
        try:
            db.early_chase_order(uuid, num)   # #3 催車:來電當下就建催車提示單+ping司機(非催車→不建,交回一般流程)
        except Exception as e:
            print(f"[EARLY-CHASE] call-meta err: {e}")
    print(f"[ASTERISK] call-meta uuid={uuid} num={num}")
    return Response(content="book", media_type="text/plain")


@app.get("/api/asterisk/incoming-call")
async def api_asterisk_incoming_call(uuid: str = "", num: str = "", book: str = "1"):
    """市話來電。book=0：響鈴前只『登記來電號碼』不建單（接通 *7 後才建，避免響兩聲掛斷留垃圾單）；
    book=1（預設）：建一張待確認單。LINE 未接來電驗證一律先檢查。"""
    uuid = (uuid or "").strip()
    num = db.normalize_caller_number(num)
    if not uuid:
        return JSONResponse({"ok": False, "error": "no uuid"}, status_code=400)
    # LINE 手機驗證(未接來電驗證):來電號碼對上待驗證名單 → 標記已驗證 + LINE 通知 + 回 "verify"(dialplan 掛掉、不建單不進無線電)
    if num:
        try:
            vid = db.try_verify_by_caller(num)
        except Exception as e:
            vid = None
            print(f"[ASTERISK] verify check error: {e}")
        if vid:
            asyncio.create_task(line_flow.notify_verified(vid))
            print(f"[ASTERISK] verify OK num={num} uid={vid[:8]}")
            return Response(content="verify", media_type="text/plain")
    if book == "0":
        # 響鈴前：只登記來電號碼（給回撥/旁聽抓號碼用），不建單；接通 *7 後 dialplan 再打一次（book=1）才建
        try:
            db.save_call(uuid, num)
        except Exception as e:
            print(f"[ASTERISK] save_call error: {e}")
        if num:
            try:
                db.early_chase_order(uuid, num)   # #3 催車:響鈴登記階段就建催車提示單(非催車→不建,照舊等*7)
            except Exception as e:
                print(f"[EARLY-CHASE] book0 err: {e}")
        return Response(content="precheck", media_type="text/plain")
    try:
        oid = db.create_incoming_call_order(uuid, num)
    except Exception as e:
        return JSONResponse({"ok": False, "error": str(e)[:120]}, status_code=500)
    print(f"[ASTERISK] incoming-call uuid={uuid} num={num} order={oid}")
    return Response(content="book", media_type="text/plain")


# ── 電話接聽模式開關(後台一鍵切換 AI 派車 / 無線電)──
# dialplan 每通來電先打 GET phone-mode 決定:ai → AudioSocket:8090(AI 接);radio → incoming-call + Dial 無線電。
# 四模式：radio(無線電) / listen(AI旁聽建單,班長送單) / assist(AI接+司機旁聽,框架) / ai(AI全自動)
# mode4 沿用既有值 `ai`(不改名;切換期不弄壞 live AI)。save_order「直接廣播」另用 order_data['auto']=True 旗標(B2 在 ai 模式帶),那是旗標、非 phone_mode 值。
_PHONE_MODES = ("radio", "listen", "assist", "ai")
def _norm_phone_mode(m):
    if m == "auto":             # 容錯：若哪邊送 auto,一律當 ai
        m = "ai"
    return m if m in _PHONE_MODES else "radio"


@app.get("/api/asterisk/phone-mode")
async def api_asterisk_phone_mode():
    # dialplan(B3)依此 4 值分流；未知/舊值安全 fallback radio
    return Response(content=_norm_phone_mode(db.get_setting("phone_mode", "radio")), media_type="text/plain")


@app.get("/api/asterisk/callback-result")
async def api_asterisk_callback_result(r: str = "noanswer", num: str = ""):
    """#3 dialplan 回報 AI 回撥結果：客人接通(callback-nocar 的 s 一跑到就 CURL r=answered)→結案;
    沒接由後端 sweep_callback_timeout 判。只給本機 dialplan 呼叫(/api/asterisk/ 已擋外部 cf 流量)。"""
    res = "answered" if r == "answered" else "noanswer"
    try:
        out = db.callback_mark(res, num or None)
    except Exception as e:
        out = {"ok": False, "error": str(e)}
    return Response(content=("ok" if out.get("ok") else "none"), media_type="text/plain")


@app.post("/api/admin/phone-mode")
async def api_admin_phone_mode(request: Request):
    b = await _body(request)
    mode = _norm_phone_mode(b.get("mode"))
    db.set_setting("phone_mode", mode)
    print(f"[ADMIN] phone_mode -> {mode}")
    return {"ok": True, "phone_mode": mode}


@app.post("/api/admin/clear-test-orders")
async def api_admin_clear_test_orders(request: Request):
    n = db.clear_test_orders()
    print(f"[ADMIN] clear-test-orders -> {n}")
    return {"ok": True, "cleared": n}


# ── 沒車自動回撥開關(後台;預設關)。開了之後:任何來源的單流標 → 系統自動外撥客人說沒車 ──
@app.get("/api/admin/nocar-callback")
async def api_admin_nocar_callback_get():
    return {"enabled": db.get_setting("nocar_callback", "0") == "1"}

@app.post("/api/admin/nocar-callback")
async def api_admin_nocar_callback(request: Request):
    b = await _body(request)
    on = "1" if b.get("enabled") else "0"
    db.set_setting("nocar_callback", on)
    print(f"[ADMIN] nocar_callback -> {on}")
    return {"ok": True, "enabled": on == "1"}


# ── 🎯 旁聽辨識 QA：班長標「辨識不準」+ 後台校正(教 AI) + 聽該通錄音 ──
@app.post("/api/orders/{order_id}/flag-inaccurate")
async def api_flag_inaccurate(order_id: str, request: Request):
    """班長按「辨識不準」→ 標記該單進待校正清單（帶 on:false 可取消）。"""
    b = await _body(request)
    return {"ok": db.flag_order_inaccurate(order_id, bool(b.get("on", True)))}


@app.get("/api/admin/qa-review")
async def api_qa_review():
    """待校正清單：班長標記 or AI 信心低、且尚未校正過的旁聽單（含逐字稿/信心/來電號碼）。"""
    return {"ok": True, "items": db.get_qa_review_list()}


@app.get("/api/admin/address-review")
def api_admin_address_review(limit: int = 800, offset: int = 0,
                                   day: str | None = None, q: str = ""):
    """地址修正主清單：列指定日期所有已建單來電，不限訂單狀態。
    這是後台地址修正與手機 AI 校正共用的資料來源。"""
    limit = max(1, min(int(limit or 800), 1000))
    offset = max(0, int(offset or 0))
    _k = (day or "", q or "", limit, offset)
    _now_m = time.monotonic()
    with _ar_lock:
        _hit = _ar_cache.get(_k)
    if _hit and _now_m - _hit[0] < _AR_TTL_SEC:
        items = _hit[1]
    else:
        items = db.get_mobile_ai_review_list(
            limit + 1, offset, day, q,
            max_limit=1001,
            include_cancelled=True,
            include_call_only=True,
            order_by_call_time=True,
        )
        with _ar_lock:
            _ar_cache[_k] = (time.monotonic(), items)
            if len(_ar_cache) > 40:   # 防塞:留最新的
                for _kk in sorted(_ar_cache, key=lambda x: _ar_cache[x][0])[:-20]:
                    _ar_cache.pop(_kk, None)
    return {"ok": True, "items": items[:limit], "has_more": len(items) > limit,
            "limit": limit, "offset": offset, "day": day or datetime.now().date().isoformat()}


@app.get("/api/admin/qa-corrections")
async def api_qa_corrections(days: int = 0, limit: int = 200):
    """AI 辨識準度檢視：已被人工校正的旁聽單（AI 原辨識 vs 修正後地址）分級 + 統計。
    days>0 只看近 N 天；統計涵蓋全期間、明細列表最多 limit 筆。"""
    return {"ok": True, **db.get_correction_accuracy(limit=limit, days=days)}


@app.post("/api/admin/qa-correct")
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


@app.post("/api/admin/qa-delete")
async def api_qa_delete(request: Request):
    """後台校正頁「刪單」：垃圾/測試單直接刪掉（連錄音索引、校正紀錄）。不可復原。"""
    b = await _body(request)
    return {"ok": db.delete_qa_order(b.get("order_id", ""))}


@app.get("/api/admin/test-mode")
async def api_get_test_mode():
    """測試模式現況(後台開關用)。"""
    return {"ok": True, "on": db.get_test_mode(),
            "auto_dispatch": db.get_setting("auto_dispatch", "0"),
            "overflow_cancel_min": db.get_setting("overflow_cancel_min", "20")}


@app.post("/api/admin/test-mode")
async def api_set_test_mode(request: Request):
    """切換測試模式:{on:true/false} → 同步 auto_dispatch + overflow_cancel_min。"""
    b = await _body(request)
    return {"ok": True, **db.set_test_mode(bool(b.get("on")))}


@app.post("/api/admin/qa-clear-all")
async def api_qa_clear_all():
    """一鍵清空待校正清單(垃圾/測試單)。"""
    return {"ok": True, "cleared": db.clear_qa_review()}


def _qa_audio_response(call_id: str):
    """把該通電話的所有錄音片段合併成一個 WAV 回傳（校正時聽客人原話）。"""
    import struct as _st
    rec_dir = Path(__file__).parent / "recordings"
    pcm = bytearray()
    for r in db.get_recordings(call_id):
        fp = rec_dir / r["wav_file"]
        if fp.exists():
            pcm += fp.read_bytes()[44:]   # 去掉 44-byte WAV 表頭 → 純 slin PCM
    if not pcm:
        return JSONResponse({"ok": False, "error": "no recording"}, status_code=404)
    n = len(pcm); SR = 8000
    head = (b"RIFF" + _st.pack("<I", 36 + n) + b"WAVE"
            + b"fmt " + _st.pack("<IHHIIHH", 16, 1, 1, SR, SR * 2, 2, 16)
            + b"data" + _st.pack("<I", n))
    return Response(content=bytes(head) + bytes(pcm), media_type="audio/wav")


@app.get("/api/admin/qa-audio/{call_id}")
async def api_qa_audio(call_id: str):
    return _qa_audio_response(call_id)


async def _require_ai_train(request: Request, driver_id: str):
    me = await _sess_driver_async(request)
    if not me:
        return None, _deny(401, "未登入")
    if me.get("id") != driver_id:
        return None, _deny(403, "只能使用自己的 AI 校正台")
    if not me.get("can_ai_train"):
        return None, _deny(403, "需要 AI 校正權限")
    return me, None


@app.get("/api/driver/{driver_id}/ai-review")
async def api_driver_ai_review(driver_id: str, request: Request,
                               limit: int = 30, offset: int = 0,
                               day: str | None = None, q: str = ""):
    me, err = await _require_ai_train(request, driver_id)
    if err:
        return err
    limit = 30
    offset = 0
    items = db.get_mobile_ai_review_list(
        limit, offset, day, q,
        max_limit=30,
        include_cancelled=False,
        include_call_only=True,
        call_only_chase_only=True,
        order_by_call_time=True,
    )
    my_id = str((me or {}).get("id") or "").strip()
    if my_id:
        items = [x for x in items if str(x.get("corrected_by") or "").strip() != my_id]
    return {"ok": True, "items": items, "has_more": False,
            "limit": limit, "offset": offset, "day": day or datetime.now().date().isoformat()}


@app.get("/api/driver/{driver_id}/ai-audio/{call_id}")
async def api_driver_ai_audio(driver_id: str, call_id: str, request: Request):
    me, err = await _require_ai_train(request, driver_id)
    if err:
        return err
    return _qa_audio_response(call_id)


@app.post("/api/driver/{driver_id}/ai-correct")
async def api_driver_ai_correct(driver_id: str, request: Request):
    me, err = await _require_ai_train(request, driver_id)
    if err:
        return err
    b = await _body(request)
    order_id = (b.get("order_id") or "").strip()
    addr = (b.get("correct_address") or b.get("pickup") or b.get("address") or "").strip()
    if not order_id or not addr:
        return _deny(400, "缺少訂單或地址")
    if len(addr) > 120:
        return _deny(400, "地址過長")
    lat, lng = await _forward_geocode(addr)
    learned = db.add_correction(order_id, addr, by=me.get("id"), by_name=me.get("name"), via="driver_ai")
    updated = db.update_line_order_pickup(order_id, lat, lng, addr)
    return {"ok": learned, "updated": updated, "pickup": addr,
            "lat": lat, "lng": lng, "geocoded": lat is not None}


@app.get("/api/admin/qa-recording-audio/{recording_id}")
async def api_qa_recording_audio(recording_id: int):
    """回傳單一錄音片段（地標庫整理時逐檔聽、逐檔勾掉）。"""
    r = db.get_recording(recording_id)
    if not r:
        return JSONResponse({"ok": False, "error": "no recording"}, status_code=404)
    rec_dir = Path(__file__).parent / "recordings"
    fp = rec_dir / Path(r.get("wav_file") or "").name
    if not fp.exists() or not fp.is_file():
        return JSONResponse({"ok": False, "error": "recording file missing"}, status_code=404)
    return FileResponse(fp, media_type="audio/wav")



# ----------------------------------------------------------------------
# Admin landmark library
# ----------------------------------------------------------------------
@app.get("/api/admin/landmarks")
async def api_admin_landmarks(include_hidden: bool = False):
    return {"ok": True, "items": db.list_landmarks(include_hidden=include_hidden)}


@app.post("/api/admin/landmarks")
async def api_admin_save_landmark(request: Request):
    b = await _body(request)
    lm_name = (b.get("name") or "").strip()
    if not lm_name:
        return _deny(400, "missing landmark name")
    if len(lm_name) > 80:
        return _deny(400, "landmark name too long")
    address = (b.get("address") or "").strip()
    aliases = (b.get("aliases") or "").strip()
    note = (b.get("note") or "").strip()
    if len(address) > 160 or len(aliases) > 500 or len(note) > 300:
        return _deny(400, "landmark field too long")
    active = b.get("active", True)
    if isinstance(active, str):
        active = active.strip().lower() not in ("0", "false", "off", "no")
    lid = b.get("id") or None
    try:
        lid = int(lid) if lid else None
    except (TypeError, ValueError):
        lid = None
    saved = db.save_landmark(lm_name, address, aliases, bool(active), note, lid=lid)
    if not saved:
        return _deny(404, "landmark not found")
    return {"ok": True, "id": saved}



@app.get("/api/admin/landmarks/{lid}/audio")
async def api_admin_landmark_audio(lid: int):
    return {"ok": True, "cutoff": db.LANDMARK_AUDIO_CUTOFF, "items": db.get_landmark_audio_refs(lid)}


@app.post("/api/admin/landmarks/{lid}/hide")
async def api_admin_hide_landmark(lid: int, request: Request):
    me = await _sess_driver_async(request)
    return {"ok": db.hide_landmark_until_new_audio(lid, (me or {}).get("id"))}


@app.post("/api/admin/landmark-audio/{recording_id}/reviewed")
async def api_admin_landmark_audio_reviewed(recording_id: int, request: Request):
    me = await _sess_driver_async(request)
    return {"ok": db.mark_landmark_recording_reviewed(recording_id, (me or {}).get("id"))}


@app.post("/api/admin/landmark-audio/{recording_id}/correct")
async def api_admin_landmark_audio_correct(recording_id: int, request: Request):
    me = await _sess_driver_async(request)
    b = await _body(request)
    try:
        lid = int(b.get("landmark_id") or 0)
    except (TypeError, ValueError):
        lid = 0
    addr = (b.get("address") or "").strip()
    if not lid or not addr:
        return _deny(400, "missing landmark or address")
    if len(addr) > 160:
        return _deny(400, "address too long")
    ctx = db.get_recording_order_context(recording_id)
    if not ctx:
        return _deny(404, "recording not found")
    ok = db.update_landmark_address(lid, addr)
    learned = False
    updated = False
    lat = lng = None
    if ctx.get("order_id"):
        learned = db.add_correction(
            ctx["order_id"], addr,
            by=(me or {}).get("id"),
            by_name=(me or {}).get("name") or (me or {}).get("plate"),
            via="landmark_audio",
        )
        lat, lng = await _forward_geocode(addr)
        updated = db.update_line_order_pickup(ctx["order_id"], lat, lng, addr)
    return {"ok": ok, "learned": learned, "updated": updated, "lat": lat, "lng": lng}


@app.delete("/api/admin/landmarks/{lid}")
async def api_admin_delete_landmark(lid: int):
    return {"ok": db.delete_landmark(lid)}


# ──────────────────────────────────────────────────────────
# 跳錶橋接（Meter Link）：車上 ESP32 / 讀錶程式偵測到「下車（列印）」後 POST 此端點。
# 用「車牌」自動對到司機 → 自動結束當前趟程、回排班（＝自動回程），並把跳錶實際車資記帳。
# 純新增端點，完全不影響既有派車流程。
#   body: {event, plate 或 driver_id, fare, distance_km, wait_time, raw_hex, timestamp, address?}
# ──────────────────────────────────────────────────────────
@app.post("/api/meter/event")
async def api_meter_event(request: Request):
    b = await _body(request)
    event = (b.get("event") or "dropoff").strip()
    plate = (b.get("plate") or "").strip()
    driver_id = (b.get("driver_id") or "").strip()
    try:
        fare = int(float(b.get("fare") or 0))
    except (TypeError, ValueError):
        fare = 0

    # 識別司機：優先 driver_id，否則用跳錶收據上的車牌
    d = db.get_driver(driver_id) if driver_id else None
    if not d and plate:
        d = db.get_driver_by_plate(plate)
    if not d:
        return JSONResponse(
            {"ok": False, "error": f"找不到對應司機（plate={plate or '—'}, driver_id={driver_id or '—'}）"},
            status_code=404)
    did = d["id"]
    state = d.get("state")
    print(f"[METER] event={event} plate={d.get('plate')} driver={d['name']} state={state} fare={fare}")

    # 上車 / 出車事件（綠線：空車→載客）→ 記空車燈滅(occupied)
    if event in ("pickup", "出車", "occupied"):
        METER_OCCUPANCY[did] = "occupied"
        # 身上有公司派遣 → 這趟算派遣（接單時已計）→ 不壓攔馬
        if db.get_active_order(did):
            return {"ok": True, "driver": d["name"], "action": "pickup_dispatch",
                    "state": state, "note": "身上有公司派遣，不計攔馬"}
        if state != "出班":
            # 壓表載客且無派遣 → 強制上工(防下馬/離線規避) + 計一趟攔馬(車資待列印補)
            db.force_street_hail(did)
            OPEN_TRIP[did] = db.log_trip(did, "street_hail", None, 0)
            METER_EVENTS[did] = {"ts": time.time(), "kind": "pickup", "fare": None,
                                 "distance_km": None, "wait_time": None, "plate": d.get("plate")}
            return {"ok": True, "driver": d["name"], "plate": d.get("plate"),
                    "action": "pickup_streethail", "new_state": "出班", "note": "攔馬趟 +1（強制載客中）"}
        return {"ok": True, "driver": d["name"], "action": "pickup_noop", "state": state,
                "note": "已載客中"}

    # 空車燈亮（綠線：載客→空車）→ 記 vacant，解鎖「手動回程」；不自動改狀態
    if event in ("vacant", "空車"):
        METER_OCCUPANCY[did] = "vacant"
        return {"ok": True, "driver": d["name"], "action": "vacant_signal",
                "note": "空車燈亮 → 手動回程已解鎖"}

    # 只有「下車類」事件才結束趟程
    if event not in ("dropoff", "fare_printed", "trip_end"):
        return {"ok": True, "ignored": True, "event": event, "driver": d["name"]}

    active = db.get_active_order(did)
    open_tid = OPEN_TRIP.get(did)
    if fare and fare > 0:
        # 列印有車資 → 一律自動回程 + 記帳（後台處理，不卡表狀態）
        if active:
            db.complete_order(active["id"], did, fare, dropoff_address=(b.get("address") or None))
            action = "complete_dispatch"
        elif open_tid:
            # 攔馬趟已於壓表時計過 → 只把車資補進同一趟，不重複計趟
            db.set_trip_fare(open_tid, fare)
            OPEN_TRIP.pop(did, None)
            if state == "出班":
                db.return_to_queue(did, 0, log=False)     # 回排班，不再記趟
            action = "fare_to_open_trip"
        elif state == "出班":
            db.return_to_queue(did, fare)                 # 舊流程：記一趟 + 車資 + 回排班
            action = "return_to_queue"
        else:
            db.log_trip(did, "street_hail", None, fare)
            action = "fare_logged"
        ev_fare = fare
    else:
        # 無車資（來自綠線下車）→ 只改狀態回排班、不記帳（車資等列印補）
        if active:
            db.complete_order(active["id"], did, 0, dropoff_address=(b.get("address") or None))
            action = "complete_dispatch_no_fare"
        elif state == "出班":
            db.return_to_queue(did, 0, log=False)
            action = "green_dropoff"
        else:
            return {"ok": True, "driver": d["name"], "plate": d.get("plate"),
                    "action": "noop", "state": state, "note": "司機未在載客"}
        ev_fare = None

    # 記下這次事件，讓司機 App 下一次輪詢時彈動畫
    METER_EVENTS[did] = {"ts": time.time(), "kind": "dropoff", "fare": ev_fare, "action": action,
                         "distance_km": b.get("distance_km"), "wait_time": b.get("wait_time"),
                         "plate": d.get("plate")}
    return {"ok": True, "driver": d["name"], "plate": d.get("plate"),
            "action": action, "fare": ev_fare, "new_state": "排班中",
            "distance_km": b.get("distance_km"), "wait_time": b.get("wait_time")}


@app.post("/api/orders/{order_id}/no-show")
async def api_no_show(order_id: str, request: Request):
    b = await _body(request)
    did = b.get("driver_id", "")
    ok = db.report_no_show(order_id, did)
    if ok:
        db.log_line_event("noshow", did)   # #13 乘客未到全線顯示
        asyncio.create_task(line_flow.notify_line_customer(order_id, "noshow"))   # LINE 客人:司機回報乘客未到
    return {"ok": ok}


@app.post("/api/orders/{order_id}/reassign")
async def api_reassign(order_id: str, request: Request):
    b = await _body(request)
    return {"ok": db.reassign_order(order_id, b.get("driver_id", ""))}


@app.post("/api/orders/{order_id}/callback")
async def api_manual_callback(order_id: str):
    return db.manual_callback(order_id)


async def _forward_geocode(addr: str):
    """地址 → (lat,lng)。用伺服器端 Google Maps forward geocoding（API key 不外流）。
    查不到 / 無 key → 回 (None,None)（仍會存文字地址，只是沒座標）。成功記一次 geocode 用量。"""
    import httpx, re
    from urllib.parse import quote
    key = GOOGLE_MAPS_API_KEY
    if not key or not (addr or "").strip():
        return (None, None)
    q = addr.strip()
    if not re.search(r"花蓮|吉安|新城|壽豐|秀林", q):
        q = "花蓮 " + q            # 補地區前綴，避免 geocode 跑到外縣市同名路
    try:
        url = ("https://maps.googleapis.com/maps/api/geocode/json"
               "?address=" + quote(q) + "&key=" + key + "&language=zh-TW&region=TW"
               "&components=country:TW")
        async with httpx.AsyncClient(timeout=6) as client:
            r = await client.get(url)
        data = r.json()
        if data.get("status") == "OK" and data.get("results"):
            loc = data["results"][0]["geometry"]["location"]
            try:
                db.bump_usage("geocode_customer")   # 進成本追蹤(班長改址查一次地址)
            except Exception:
                pass
            return (loc.get("lat"), loc.get("lng"))
    except Exception as e:
        print(f"[GEOCODE fwd] error: {e}")
    return (None, None)


@app.post("/api/orders/{order_id}/edit-pickup")
async def api_edit_pickup(order_id: str, request: Request):
    """溢單池改上車地址：只給「當班班長(is_leader 且在線)或管理員(is_admin)」。
    存檔時 server 端 forward-geocode → 一併更新 pickup_lat/lng，司機地圖/導航才指到新點。
    （權限閘已擋非 can_dispatch/leader/admin；這裡再補『班長要在班上』與『admin 免在班』的細分。）"""
    me = await _sess_driver_async(request)
    if not me:
        return _deny(401, "未登入")
    is_admin = bool(me.get("is_admin"))
    is_leader = bool(me.get("is_leader"))
    on_shift = bool(me.get("is_online"))
    if not (is_admin or (is_leader and on_shift)):
        return _deny(403, "改地址需要『當班班長』（班長且在線）或管理員")
    actor_id = me.get("id")
    actor_name = me.get("name") or me.get("plate") or actor_id
    b = await _body(request)
    addr = (b.get("pickup") or b.get("address") or "").strip()
    if not addr:
        return _deny(400, "地址不可空白")
    if len(addr) > 120:
        return _deny(400, "地址過長")
    lat, lng = await _forward_geocode(addr)
    # 歷史單也可修正：進行中同步司機端；已完成/取消則更新歷史與 AI 學習樣本。
    learned = db.learn_pickup_correction(order_id, addr, by=actor_id, by_name=actor_name, via="edit_pickup")
    updated = db.update_line_order_pickup(order_id, lat, lng, addr)
    if not updated:
        return _deny(404, "找不到訂單")
    return {"ok": True, "pickup": addr, "lat": lat, "lng": lng, "geocoded": lat is not None, "learned": learned}


# ── 班長（調度）動作 ──
@app.post("/api/driver/{driver_id}/become-leader")
async def api_become_leader(driver_id: str):
    d = db.get_driver(driver_id)
    if not d or not (d.get("can_dispatch") or d.get("is_admin")):
        return JSONResponse({"ok": False, "error": "需要後台開「派車權限」才能當班長"}, status_code=403)
    db.set_leader(driver_id)
    return {"ok": True}


@app.post("/api/driver/{driver_id}/resign-leader")
async def api_resign_leader(driver_id: str):
    db.resign_leader(driver_id)
    return {"ok": True}


@app.post("/api/orders/{order_id}/assign")
async def api_assign(order_id: str, request: Request):
    b = await _body(request)
    # by = 執行指派的派車班長 id（分潤用）
    did = b.get("driver_id", "")
    ok = db.assign_order(order_id, did, by_leader=(b.get("by") or None))
    if ok:
        db.log_line_event("accept", did)   # #14 誰接單全線顯示
    return {"ok": ok}


# ── 班長在上線名單代操作（driver_id = 被操作的司機）──
@app.post("/api/driver/{driver_id}/pull-comp")
async def api_pull_comp(driver_id: str):
    db.set_comp(driver_id)
    return {"ok": True}


@app.post("/api/driver/{driver_id}/assign-direct")
async def api_assign_direct(driver_id: str, request: Request):
    b = await _body(request)
    oid = db.assign_direct(driver_id, by_leader=(b.get("by") or None))
    if oid:
        db.log_line_event("accept", driver_id)   # #14 誰接單全線顯示
    return {"ok": bool(oid), "order_id": oid}


@app.post("/api/driver/{driver_id}/rush")
async def api_rush(driver_id: str, request: Request):
    # 衝趟：直接派一張任務但保留司機排班順位（完成後回原順位）
    b = await _body(request)
    oid = db.assign_rush(driver_id, by_leader=(b.get("by") or None))
    if oid:
        db.log_line_event("accept", driver_id, "衝趟")   # #5 壓衝趟也進全線動態
    return {"ok": bool(oid), "order_id": oid}


@app.post("/api/orders/{order_id}/makeup")
async def api_makeup(order_id: str, request: Request):
    """D2 補班：班長/管理員保留排班順位接這張單（機制同衝趟，名詞為補班）。
    資格：當班班長 / 前一班班長未用資格；工程師測試例外。完成後回原排班順位。"""
    b = await _body(request)
    did = b.get("driver_id", "")
    drv = db.get_driver(did)
    if not drv:
        reason = "司機不存在"
        db.log_dispatch_action("makeup", did, order_id, False, reason, db.dispatch_error_context(did, order_id, action="makeup", reason=reason))
        return _deny(404, "司機不存在")
    mk = db.get_leader_makeup_status(did)
    if not ((drv.get("role") == "工程師") or mk.get("can")):
        reason = "目前沒有可用的班長補班資格"
        ctx = db.dispatch_error_context(did, order_id, action="makeup", reason=reason)
        ctx["makeup_status"] = mk
        db.log_dispatch_action("makeup", did, order_id, False, reason, ctx)
        return _deny(403, "目前沒有可用的班長補班資格")
    if db.has_available_comp_driver(did):
        reason = "空車優先"
        ctx = db.dispatch_error_context(did, order_id, action="makeup", reason=reason)
        ctx["makeup_status"] = mk
        db.log_dispatch_action("makeup", did, order_id, False, reason, ctx)
        return {"ok": False, "reason": reason, "error": "🔒 有空車(空N)司機在等 → 依鐵則空車最優先,補班不能壓過。請讓這張走正常派車(開啟報名/繼續廣播),空車司機會接到。"}
    ok = db.assign_order(order_id, did, by_leader=did, as_makeup=True)
    if ok:
        db.log_line_event("accept", did, "補班")
        db.log_dispatch_action("makeup", did, order_id, True, "ok", {"makeup_status": mk})
        return {"ok": True}
    reason = db.diagnose_claim_failure(order_id, did)
    ctx = db.dispatch_error_context(did, order_id, action="makeup", reason=reason)
    ctx["makeup_status"] = mk
    db.log_dispatch_action("makeup", did, order_id, False, reason, ctx)
    taken = not db.order_still_open(order_id)
    return {"ok": False, "taken": taken, "reason": reason, "error": "補班失敗：" + (reason or "單已被接走，或你手上已有 2 趟")}


@app.post("/api/orders/{order_id}/rebroadcast")
async def api_rebroadcast(order_id: str):
    return {"ok": db.rebroadcast_order(order_id)}


@app.post("/api/dispatch/radio")
async def api_radio_dispatch(request: Request):
    b = await _body(request)
    # by = 發起無線電叫車的派車班長 id（這批算班長派、分潤、不可再派）
    ids = db.create_radio_orders(b.get("count", 1), by_leader=(b.get("by") or None), pickup=b.get("pickup"), note=b.get("note"), phone=b.get("phone"), rush_free=bool(b.get("rush_free")))
    return {"ok": True, "count": len(ids)}


@app.post("/api/orders/{order_id}/cancel")
async def api_cancel(order_id: str, request: Request):
    _me = await _sess_driver_async(request)
    return {"ok": db.cancel_order(order_id, by=(_me or {}).get("id"))}


@app.post("/api/orders/{order_id}/open-signup")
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


@app.post("/api/orders/{order_id}/add-dispatch")
async def api_add_dispatch(order_id: str, request: Request):
    # 催車卡上的「追加派車」：只有班長/派遣確認後才建立新廣播單，避免同號碼來電自動重複建單。
    me = await _sess_driver_async(request)
    b = await _body(request)
    pickup = b.get("pickup")
    learned = False
    if pickup and str(pickup).strip():
        learned = db.learn_pickup_correction(
            order_id, str(pickup).strip(),
            by=(me or {}).get("id"),
            by_name=(me or {}).get("name") or (me or {}).get("plate"),
            via="add_dispatch",
        )
    ids = db.create_addon_dispatch_orders(
        order_id,
        b.get("needed", b.get("count", 1)),
        by_leader=(b.get("by") or (me or {}).get("id")),
        pickup=pickup,
        note=b.get("note") or "追加派車",
    )
    return {"ok": bool(ids), "count": len(ids), "learned": learned}


@app.post("/api/orders/{order_id}/chase-handled")
async def api_chase_handled(order_id: str):
    # 班長確認只是催車，不追加派車：收掉本次催車提示；下次同電話再催會重新出現。
    return {"ok": db.mark_chase_handled(order_id)}


@app.post("/api/orders/{order_id}/reject")
async def api_reject_pending(order_id: str, request: Request):
    # 班長退單：AI 抓錯或不派 → 退掉這張待開報名的單
    _me = await _sess_driver_async(request)
    return {"ok": db.reject_pending(order_id, by=(_me or {}).get("id"))}


# 模擬建單（demo 用，等同 AI 接到一通電話建單並廣播）
@app.post("/api/demo/order")
async def api_demo_order(request: Request):
    b = await _body(request)
    pickup = b.get("pickup") or "文化五街 123 號"
    dest = b.get("destination")
    phone = (b.get("phone") or "").strip() or None
    oid = db.create_manual_order(pickup, dest, phone)
    return {"ok": True, "order_id": oid}


# 模擬客人 LINE 叫車（demo：正式 LINE OA 串接前的展示，等同收到一筆 LINE 叫車並廣播）
@app.post("/api/demo/line-order")
async def api_demo_line_order(request: Request):
    b = await _body(request)
    pickup = (b.get("pickup") or "").strip() or "（LINE 叫車）"
    phone = (b.get("phone") or "").strip() or None
    oid = db.create_line_order(pickup, b.get("lat"), b.get("lng"), phone,
                               b.get("name") or "LINE客人", b.get("payment_type") or "cash")
    return {"ok": True, "order_id": oid}


# ──────────────────────────────────────────────────────────
# 預約
# ──────────────────────────────────────────────────────────
@app.post("/api/reservations")
async def api_add_reservation(request: Request):
    b = await _body(request)
    rid = db.add_reservation(b.get("name", ""), b.get("address", ""), b.get("reserve_at", ""))
    return {"ok": True, "id": rid}


@app.delete("/api/reservations/{rid}")
async def api_del_reservation(rid: str):
    db.delete_reservation(rid)
    return {"ok": True}


# ──────────────────────────────────────────────────────────
# 後台（調度台）
# ──────────────────────────────────────────────────────────
@app.get("/admin", response_class=HTMLResponse)
async def admin(request: Request):
    me = _session_driver(request)
    if not me or not me.get("is_admin"):
        return RedirectResponse("/admin/login", status_code=302)
    return HTMLResponse(_admin_html().replace("{{MAPS_KEY}}", GOOGLE_MAPS_API_KEY))


@app.get("/api/admin/server-metrics")
def api_admin_server_metrics():
    return _server_metrics_snapshot()


@app.get("/api/admin/feed")
def admin_feed():  # def（非 async）：同步 DB 查詢丟背景執行緒，不卡語音事件迴圈
    _maybe_sweep()                 # 惰性仲裁＋踢線（程序內每秒最多一次，見上方 _maybe_sweep）

    # 司機看板：合併順位 + 個人統計
    online_drivers = db.list_drivers()
    all_driver_rows = db.list_all_drivers()
    stats_by_id = db.driver_stats_batch({d["id"] for d in online_drivers + all_driver_rows})

    drivers = []
    for d in online_drivers:
        st = stats_by_id.get(d["id"], {})
        drivers.append({
            "id": d["id"], "name": d["name"], "plate": d.get("plate"),
            "state": d["state"], "pos_label": d.get("pos_label"), "pos_tier": d.get("pos_tier"),
            "role": d.get("role") or db.normalize_driver_role(None),
            "is_leader": bool(d.get("is_leader")),
            "can_dispatch": bool(d.get("can_dispatch")), "is_admin": bool(d.get("is_admin")),
            "can_ai_train": bool(d.get("can_ai_train")),
            "rating": st["rating"], "fulfillment": st["fulfillment"],
            "reassign_count": st.get("reassign_count", 0),
            "today_trips": st["today_trips"], "month_dispatch": st["month_dispatch"],
            "month_street": st["month_street"],
            "lead_dispatched": st["lead_dispatched"], "lead_commission": st["lead_commission"],
            "lat": d.get("lat"), "lng": d.get("lng"), "loc_at": d.get("loc_at"),
            "card_reader_id": d.get("card_reader_id"), "company": d.get("company"), "phone": d.get("phone"), "real_name": d.get("real_name"),
            "nav_enabled": bool(d.get("nav_enabled")),
        })

    # 全部司機（含未上線）→ 司機管理 / 權限用。上線者重用上面算好的 dict；未上線者補 0 統計、無排班順位。
    _online = {x["id"]: x for x in drivers}
    all_drivers = []
    for d in all_driver_rows:
        if d["id"] in _online:
            all_drivers.append(_online[d["id"]])
            continue
        st = stats_by_id.get(d["id"], {})
        all_drivers.append({
            "id": d["id"], "name": d["name"], "plate": d.get("plate"),
            "state": d["state"], "pos_label": "—", "pos_tier": None,
            "role": d.get("role") or db.normalize_driver_role(None),
            "is_leader": bool(d.get("is_leader")),
            "can_dispatch": bool(d.get("can_dispatch")), "is_admin": bool(d.get("is_admin")),
            "can_ai_train": bool(d.get("can_ai_train")),
            "rating": st["rating"], "fulfillment": st["fulfillment"],
            "reassign_count": st.get("reassign_count", 0),
            "today_trips": st["today_trips"], "month_dispatch": st["month_dispatch"],
            "month_street": st["month_street"],
            "lead_dispatched": st["lead_dispatched"], "lead_commission": st["lead_commission"],
            "lat": d.get("lat"), "lng": d.get("lng"), "loc_at": d.get("loc_at"),
            "card_reader_id": d.get("card_reader_id"), "company": d.get("company"), "phone": d.get("phone"), "real_name": d.get("real_name"),
            "nav_enabled": bool(d.get("nav_enabled")),
            "is_online": False,
        })

    # 即時派車：廣播中訂單 + 報名名單（後台看完整，DEMO 仍遮罩保護客人）
    board = []
    for o in db.leader_board():
        board.append({
            "id": o["id"], "pickup": o.get("pickup_normalized"),
            "caller_number": _mask_phone(o.get("caller_number")),
            "status": o["status"], "created_at": o.get("created_at"),
            "signups": o.get("signups", []),
            "noshow_warn": o.get("noshow_warn"),  # 放鳥警告（曾放鳥的電話/地址）
        })

    orders = [_mask_order(o) for o in db.get_orders(200, apply_landmarks=False)]

    reservations = db.active_reservations()
    if DEMO_MODE:
        for r in reservations:
            if r.get("name") and r["name"][:2].isdigit():
                r["name"] = _mask_phone(r["name"])

    return {
        "counts": db.counts(),
        "phone_mode": db.get_setting("phone_mode", "radio"),  # 電話接聽模式:radio=無線電 / ai=AI 派車
        "nocar_callback": db.get_setting("nocar_callback", "0") == "1",  # 沒車自動回撥開關(後台按鈕)
        "drivers": drivers,
        "all_drivers": all_drivers,
        "board": board,
        "orders": orders,
        "reservations": reservations,
        "revenue": _company_stats_cached(),   # 30s TTL 快取,別讓每次 feed 都重算全表統計
        "dispatch_mode": db.get_dispatch_mode(),
        "dispatch_modes": db.DISPATCH_MODES,
        "dispatch_fee": db.DISPATCH_FEE,
    }


@app.get("/api/admin/frequent-customers")
async def api_admin_frequent_customers(q: str | None = None, limit: int = 200):
    data = db.list_frequent_customers(limit=limit, q=q)
    return {"ok": True, **data}


@app.get("/api/admin/frequent-customers/{caller_number}")
async def api_admin_frequent_customer_detail(caller_number: str, limit: int = 100):
    data = db.get_frequent_customer_detail(caller_number, limit=limit)
    if not data:
        return _deny(404, "frequent customer not found")
    return {"ok": True, **data}


@app.post("/api/admin/dispatch-mode")
async def api_set_dispatch_mode(request: Request):
    return {"ok": False, "locked": True, "error": "dispatch mode is locked"}


@app.get("/api/admin/ai-usage")
async def api_ai_usage(month: str | None = None, day: str | None = None):
    data = db.ai_usage_summary(month, day=day)
    return data   # 後台一律顯示全碼(不遮罩)


@app.post("/api/admin/ai-usage/settings")
async def api_set_ai_usage_settings(request: Request):
    return {"ok": False, "locked": True, "error": "ai usage settings are locked"}


@app.get("/api/admin/cost")
async def api_admin_cost(day: str | None = None):
    """OpenAI API 實際成本(STT/LLM/TTS 用量估算)。與『AI 算力追蹤器』(對南昌計費=收入)不同，這是我們付給 OpenAI 的成本。"""
    import usage_log
    data = usage_log.summary()
    data["bd"] = usage_log.breakdown(day)
    _u = db.get_usage_summary()   # Google Maps/geocode 用量→估算成本(每月約US$200免費額度,實際以Google帳單為準)
    _RATE = {"map_load": 0.007, "geocode_customer": 0.005, "geocode_driver": 0.005}
    _NAME = {"map_load": "🗺️ 地圖載入", "geocode_customer": "📍 地址查詢(客人)", "geocode_driver": "📍 地址查詢(司機)"}
    _items, _tu, _td = [], 0.0, 0.0
    for _k, _v in _u.items():
        _r = _RATE.get(_k, 0.0)
        _items.append({"name": _NAME.get(_k, _k), "today": _v["today"], "total": _v["total"], "rate_usd": _r, "today_usd": round(_v["today"]*_r, 4), "total_usd": round(_v["total"]*_r, 4)})
        _tu += _v["total"]*_r; _td += _v["today"]*_r
    data["maps"] = {"items": _items, "today_usd": round(_td, 4), "total_usd": round(_tu, 4),
                    "note": "Google Maps Platform 每月約 US$200 免費額度(≈28,500 次地圖載入);超過才計費,實際帳單以 Google Cloud 後台為準"}
    return data


@app.get("/api/admin/cost/hourly")
async def api_admin_cost_hourly(day: str | None = None):
    """某日 Google API 每小時用量+估算成本(成本頁小時查詢)。"""
    import datetime as _dt
    if not day:
        day = _dt.datetime.now().strftime("%Y-%m-%d")
    _RATE = {"map_load": 0.007, "geocode_customer": 0.005, "geocode_driver": 0.005}
    _NAME = {"map_load": "🗺️ 地圖載入", "geocode_customer": "📍 地址查詢(客人)", "geocode_driver": "📍 地址查詢(司機)"}
    hd = db.get_usage_hourly(day)
    hours = ["%02d" % h for h in range(24)]
    rows = []
    for k in _RATE:
        per = hd.get(k, {})
        cnts = [int(per.get(h, 0) or 0) for h in hours]
        tot = sum(cnts)
        rows.append({"kind": k, "name": _NAME.get(k, k), "rate_usd": _RATE[k], "hours": cnts, "total": tot, "total_usd": round(tot*_RATE[k], 4)})
    return {"day": day, "hours": hours, "rows": rows}


@app.get("/api/admin/money")
async def api_admin_money(month: str | None = None):
    # 損益:收入(算力對南昌計費) − 成本(OpenAI+Google全額+LINE超量) = 淨利。金額一律台幣。
    import usage_log
    TWD = 31.5
    ai = db.ai_usage_summary(month)
    mon = ai.get("month")
    revenue = float((ai.get("summary") or {}).get("billable_amount", 0) or 0)
    ul = usage_log.summary(TWD); ulm = ul.get("month") or {}
    openai_usd = float(ulm.get("total_usd", 0) or 0); openai_twd = round(openai_usd * TWD, 2)
    um = db.get_usage_month(mon)
    GRATE = {"map_load": 0.007, "geocode_customer": 0.005, "geocode_driver": 0.005}
    google_usd = sum(int(um.get(k, 0) or 0) * GRATE[k] for k in GRATE); google_twd = round(google_usd * TWD, 2)
    line_used = int(um.get("line_push", 0) or 0)
    try: line_free = int(db.get_setting("line_free_quota", "200") or 200)
    except (TypeError, ValueError): line_free = 200
    try: line_price = float(db.get_setting("line_unit_price", "0") or 0)
    except (TypeError, ValueError): line_price = 0.0
    line_over = max(0, line_used - line_free); line_twd = round(line_over * line_price, 2)
    cost_twd = round(openai_twd + google_twd + line_twd, 2)
    return {
        "month": mon, "twd_rate": TWD,
        "revenue_twd": round(revenue, 2), "cost_twd": cost_twd, "net_twd": round(revenue - cost_twd, 2),
        "cost": {"openai_twd": openai_twd, "openai_usd": round(openai_usd, 4), "openai_by": ulm.get("by_kind") or {},
                 "google_twd": google_twd, "google_usd": round(google_usd, 4),
                 "google_detail": [
                     {"name": "🗺️ 地圖載入", "count": int(um.get("map_load", 0) or 0), "usd": round(int(um.get("map_load",0) or 0)*0.007, 4)},
                     {"name": "📍 地址查詢(客)", "count": int(um.get("geocode_customer", 0) or 0), "usd": round(int(um.get("geocode_customer",0) or 0)*0.005, 4)},
                     {"name": "📍 地址查詢(司)", "count": int(um.get("geocode_driver", 0) or 0), "usd": round(int(um.get("geocode_driver",0) or 0)*0.005, 4)}],
                 "line_twd": line_twd},
        "line_quota": {"used": line_used, "free": line_free, "remaining": max(0, line_free - line_used),
                       "over": line_over, "unit_price_twd": line_price, "over_twd": line_twd},
        "revenue_detail": ai.get("summary") or {}, "revenue_rate": ai.get("settings") or {}, "revenue_calls": (ai.get("rows") or [])}


@app.post("/api/admin/money/settings")
async def api_admin_money_settings(request: Request):
    b = await _body(request)
    if "line_free_quota" in b:
        try: db.set_setting("line_free_quota", str(max(0, int(b["line_free_quota"]))))
        except (TypeError, ValueError): pass
    if "line_unit_price" in b:
        try: db.set_setting("line_unit_price", str(max(0.0, float(b["line_unit_price"]))))
        except (TypeError, ValueError): pass
    return {"ok": True}


# ── 🧓 敬老紀錄（原生）：結算 + 費率（管理員）──
@app.get("/api/admin/elder/filing")
async def api_elder_filing(month: str | None = None):
    return db.elder_filing(month)


@app.get("/api/admin/elder/records")
async def api_elder_records(month: str | None = None, driver_id: str | None = None):
    return {"ok": True, **db.admin_elder_records(month=month, driver_id=driver_id)}


@app.post("/api/admin/elder/records")
async def api_elder_record_add(request: Request):
    return db.admin_add_elder_record(await _body(request))


@app.patch("/api/admin/elder/records/{record_id}")
async def api_elder_record_update(record_id: str, request: Request):
    return db.admin_update_elder_record(record_id, await _body(request))


@app.delete("/api/admin/elder/records/{record_id}")
async def api_elder_record_delete(record_id: str, request: Request):
    b = await _body(request)
    return db.admin_delete_elder_record(record_id, b.get("source") or "native")


@app.get("/api/admin/elder/rates")
async def api_elder_rates_get():
    return db.get_elder_rates()


@app.post("/api/admin/elder/rates")
async def api_elder_rates_set(request: Request):
    db.set_elder_rates(await _body(request))
    return {"ok": True}


@app.get("/api/admin/elder/export")
async def api_elder_export(month: str | None = None, kind: str = "swipes"):
    from urllib.parse import quote
    text, fname = db.elder_export_csv(month, kind)
    return Response(text, media_type="text/csv; charset=utf-8",
                    headers={"Content-Disposition": "attachment; filename*=UTF-8\'\'" + quote(fname)})


# ── 基本月費 + 支出（拆帳） ──
@app.post("/api/admin/base-fee")
async def api_set_base_fee(request: Request):
    b = await _body(request)
    try:
        db.set_base_fee(int(b.get("amount")))
    except (TypeError, ValueError):
        return {"ok": False}
    return {"ok": True}


@app.post("/api/admin/partners")
async def api_set_partners(request: Request):
    b = await _body(request)
    return {"ok": db.set_partners(b.get("partners", []))}


@app.post("/api/admin/expenses")
async def api_add_expense(request: Request):
    b = await _body(request)
    item = (b.get("item") or "").strip()
    if not item:
        return {"ok": False, "error": "no item"}
    try:
        amount = int(b.get("amount") or 0)
    except (TypeError, ValueError):
        amount = 0
    eid = db.add_expense(item, amount, (b.get("category") or "").strip(),
                         (b.get("spent_at") or "").strip(), (b.get("note") or "").strip())
    return {"ok": True, "id": eid}


@app.delete("/api/admin/expenses/{eid}")
async def api_del_expense(eid: str):
    db.delete_expense(eid)
    return {"ok": True}


@app.post("/api/admin/drivers")
async def api_add_driver(request: Request):
    b = await _body(request)
    name = (b.get("name") or "").strip()
    if not name:
        return {"ok": False, "error": "no name"}
    did = db.add_driver(name, (b.get("plate") or "").strip() or None, b.get("role"),
                        card_reader_id=(b.get("card_reader_id") or "") or None,  # 原樣存（不 strip token）
                        company=(b.get("company") or "").strip() or None)
    return {"ok": True, "id": did}


@app.delete("/api/admin/drivers/{driver_id}")
async def api_del_driver(driver_id: str):
    db.remove_driver(driver_id)
    return {"ok": True}


@app.patch("/api/admin/drivers/{driver_id}")
async def api_update_driver(driver_id: str, request: Request):
    b = await _body(request)
    name = (b.get("name") or "").strip()
    if not name:
        return {"ok": False, "error": "no name"}
    # 敬老刷卡機登入碼 / 車行：body 帶 key 才更新（不帶=None=不動）；登入碼原樣存
    cr = b.get("card_reader_id")
    comp = b.get("company")
    return {"ok": db.update_driver_profile(
        driver_id, name, (b.get("plate") or "").strip() or None,
        card_reader_id=(None if cr is None else cr),
        company=(None if comp is None else comp.strip()))}


@app.post("/api/admin/drivers/{driver_id}/permission")
async def api_set_permission(driver_id: str, request: Request):
    b = await _body(request)
    return {"ok": db.set_permission(driver_id, b.get("field", ""), bool(b.get("value")))}


@app.post("/api/admin/drivers/{driver_id}/role")
async def api_set_driver_role(driver_id: str, request: Request):
    b = await _body(request)
    return {"ok": db.set_driver_role(driver_id, b.get("role"))}


# ── 資料庫瀏覽 ──
@app.get("/api/admin/db/tables")
async def api_db_tables():
    return {"tables": db.list_tables()}


@app.get("/api/admin/db/table/{name}")
async def api_db_table(name: str, limit: int = 200, offset: int = 0):
    data = db.dump_table(name, limit, offset)
    # DEMO_MODE：遮罩電話欄位，避免在原始資料表露出真實號碼
    if DEMO_MODE and not data.get("error"):
        for row in data["rows"]:
            if "caller_number" in row:
                row["caller_number"] = _mask_phone(row["caller_number"])
    return data


_health_ch_cache = {"ts": 0.0, "val": None}
_HEALTH_ASTERISK_CACHE_SEC = 60


def _asterisk_channels():
    """Asterisk 目前通道數（快取 60 秒）；避免頻繁 health check 反而拖慢主服務。"""
    now = time.time()
    if now - _health_ch_cache["ts"] < _HEALTH_ASTERISK_CACHE_SEC:
        return _health_ch_cache["val"]
    val = None
    try:
        r = subprocess.run(["sudo", "asterisk", "-rx", "core show channels count"],
                           capture_output=True, text=True, timeout=1.2)
        for line in r.stdout.splitlines():
            if "active channel" in line:
                val = int(line.split()[0])
                break
    except Exception:
        val = None
    _health_ch_cache["ts"] = now
    _health_ch_cache["val"] = val
    return val


@app.get("/health")
async def health():
    # 公開健檢：DB 可讀寫？Asterisk 通道數（洩漏告警）？— 任何一項異常 status=degraded
    out = {"status": "ok", "ts": int(time.time())}
    try:
        await asyncio.to_thread(db.health_probe)
        out["db"] = "ok"
    except Exception as e:
        out["db"] = f"fail:{type(e).__name__}"
        out["status"] = "degraded"
    ch = await asyncio.to_thread(_asterisk_channels)
    out["asterisk_channels"] = ch
    if ch is not None and ch >= 20:
        out["status"] = "degraded"
        out["note"] = f"asterisk 通道數偏高（{ch}）— 可能來電收聽洩漏"
    return out


# ──────────────────────────────────────────────────────────
# LINE 叫車 Demo（正式 LINE OA 串接前的展示介面）
# ──────────────────────────────────────────────────────────
_LINE_DEMO_HTML: str | None = None


def _line_demo_html() -> str:
    global _LINE_DEMO_HTML
    if DEMO_MODE or _LINE_DEMO_HTML is None:
        p = Path(__file__).parent / "line_demo.html"
        _LINE_DEMO_HTML = p.read_text(encoding="utf-8")
    return _LINE_DEMO_HTML


@app.get("/line-demo", response_class=HTMLResponse)
async def line_demo_page():
    html = _line_demo_html()
    taxi_phone = os.getenv("TAXI_PHONE", "")
    html = html.replace("__TAXI_PHONE__", taxi_phone)
    return HTMLResponse(html)


@app.get("/api/line-demo/geocode")
async def line_demo_geocode(lat: float, lng: float):
    """Google Maps Reverse Geocoding — API key 留在伺服器，前端不暴露。"""
    import httpx
    key = GOOGLE_MAPS_API_KEY
    if not key:
        return {"address": f"緯度 {lat:.4f}、經度 {lng:.4f}（未設定 GOOGLE_MAPS_API_KEY）"}
    try:
        url = (f"https://maps.googleapis.com/maps/api/geocode/json"
               f"?latlng={lat},{lng}&key={key}&language=zh-TW&region=TW")
        async with httpx.AsyncClient(timeout=6) as client:
            r = await client.get(url)
        data = r.json()
        if data.get("results"):
            raw = data["results"][0]["formatted_address"]
            import re
            addr = raw
            addr = re.sub(r'^\d{3,6}\s*', '', addr)   # 1. 先去郵遞區號 "970..."
            addr = re.sub(r'^台灣[,，]?\s*', '', addr) # 2. 再去「台灣」前綴
            addr = re.sub(r'號號', '號', addr)          # 3. 修重複「號號」
            addr = re.sub(r'號,.*$', '號', addr)        # 4. 去 Google 尾綴
            return {"address": addr}
    except Exception as e:
        print(f"[GEOCODE] error: {e}")
    return {"address": f"緯度 {lat:.4f}、經度 {lng:.4f}"}


def _demo_auto_dispatch_sync(order_id: str):
    """Demo 專用（同步背景執行）：~8 秒後自動找一台示範司機接單。"""
    import time as _t, random as _r
    _t.sleep(8)
    try:
        # 找第一台在線 demo 種子司機；找不到就強制讓 d2 上線
        demo_drivers = ["d1", "d2", "d3", "d4", "d5", "d6"]
        picked = None
        for did in demo_drivers:
            drv = db.get_driver(did)
            if drv and drv.get("is_online"):
                picked = did
                break
        if not picked:
            picked = "d2"
            db.set_online(picked, True)
            _t.sleep(0.3)

        # 設定 demo 司機的 GPS（距上車點約 0.5–1.5 km，模擬正在趕來）
        order = db.get_order_with_driver(order_id)
        if order and order.get("pickup_lat") and order.get("pickup_lng"):
            angle = _r.uniform(0, 2 * 3.14159)
            dist  = _r.uniform(0.005, 0.013)   # ~0.5–1.5 km
            import math as _m
            dlat = order["pickup_lat"] + dist * _m.cos(angle)
            dlng = order["pickup_lng"] + dist * _m.sin(angle)
            db.update_location(picked, dlat, dlng)

        db.signup(order_id, picked)
        print(f"[DEMO-AUTO] {picked} signed up for {order_id[:8]}")
    except Exception as e:
        print(f"[DEMO-AUTO] signup error: {e}")
        return
    _t.sleep(db.get_broadcast_window() + 0.5)
    try:
        db.sweep_expired_broadcasts()
        print(f"[DEMO-AUTO] swept {order_id[:8]}")
    except Exception as e:
        print(f"[DEMO-AUTO] sweep error: {e}")


@app.post("/api/line-demo/book")
async def line_demo_book(request: Request, bg: BackgroundTasks):
    b = await _body(request)
    pickup = (b.get("pickup_address") or "").strip() or "（位置未知）"
    lat = b.get("lat")
    lng = b.get("lng")
    payment_type = b.get("payment_type", "cash")
    name = b.get("name", "")
    phone = b.get("phone", "")
    order_id = db.create_line_order(pickup, lat, lng, phone, name, payment_type)
    # Demo 模式：背景自動模擬司機接單（約 15 秒後派出）
    bg.add_task(_demo_auto_dispatch_sync, order_id)
    return {"order_id": order_id}


def _haversine_km(lat1, lng1, lat2, lng2) -> float:
    R = 6371.0
    rl = math.radians
    dlat = rl(lat2 - lat1)
    dlng = rl(lng2 - lng1)
    a = math.sin(dlat / 2) ** 2 + math.cos(rl(lat1)) * math.cos(rl(lat2)) * math.sin(dlng / 2) ** 2
    return R * 2 * math.asin(math.sqrt(a))


@app.get("/api/line-demo/order/{order_id}")
async def line_demo_order_status(order_id: str):
    o = db.get_order_with_driver(order_id)
    if not o:
        return JSONResponse({"error": "not found"}, status_code=404)
    result = {
        "status": o["status"],
        "plate": o.get("plate"),
        "driver_name": o.get("driver_name"),
        "driver_phone": o.get("driver_phone"),
        "car_color": "白色・豐田 Toyota",
        "eta_min": None,
        "driver_lat": o.get("driver_lat"),
        "driver_lng": o.get("driver_lng"),
    }
    # ETA 估算：司機座標 → 上車點距離 / 36 km/h
    dlat, dlng = o.get("driver_lat"), o.get("driver_lng")
    plat, plng = o.get("pickup_lat"), o.get("pickup_lng")
    if all(v is not None for v in (dlat, dlng, plat, plng)):
        km = _haversine_km(dlat, dlng, plat, plng)
        result["eta_min"] = max(2, round(km / 0.6))
    else:
        result["eta_min"] = 5
    return result


# ── 來電收聽:司機登入後可聽即時來電(個資保護:必須登入才放行)──
# 聲音機房 sip_listen.py 只綁 127.0.0.1:8001;這裡只做「登入驗證 + 代理串流」。
import httpx as _httpx
from fastapi.responses import StreamingResponse as _StreamingResponse

_LISTEN_BACKEND = "http://127.0.0.1:8001/radio.mp3"


def _listen_html() -> str:
    h = (Path(__file__).parent / "radio_listen.html").read_text(encoding="utf-8")
    return h.replace("/radio.mp3", "/listen/radio.mp3")


@app.get("/listen", response_class=HTMLResponse)
async def listen_page(request: Request):
    if not _session_driver(request):
        return RedirectResponse("/login", status_code=302)
    return HTMLResponse(_listen_html())


@app.get("/listen/radio.mp3")
async def listen_stream(request: Request):
    if not _session_driver(request):
        return Response("請先登入", status_code=401)

    async def gen():
        try:
            async with _httpx.AsyncClient(timeout=None) as client:
                async with client.stream("GET", _LISTEN_BACKEND) as r:
                    async for chunk in r.aiter_bytes():
                        yield chunk
        except Exception:
            return

    return _StreamingResponse(gen(), media_type="audio/mpeg")


# ── Google API 用量回報(LIFF / 司機端) ──
@app.post("/api/usage/track")
async def api_usage_track(request: Request):
    b = await _body(request)
    kind = b.get("kind", "")
    if kind in ("map_load", "geocode_driver"):
        try:
            _n = max(1, min(int(b.get("n", 1) or 1), 50))
        except (TypeError, ValueError):
            _n = 1
        db.bump_usage(kind, _n)
    return {"ok": True}


# ──────────────────────────────────────────────────────────
# LINE 叫車機器人 webhook（南昌539計程車）
# ──────────────────────────────────────────────────────────
LINE_BOOK_URL = os.getenv("LINE_BOOK_URL", "https://539taxi.jinti.studio/line-demo")


@app.post("/api/line/webhook")
async def line_webhook(request: Request):
    body = await request.body()
    if not line_client.verify_signature(body, request.headers.get("x-line-signature", "")):
        return JSONResponse({"error": "bad signature"}, status_code=400)
    try:
        events = json.loads(body or b"{}").get("events", [])
    except Exception:
        return {"ok": True}
    for ev in events:
        await line_flow.handle_event(ev)
    return {"ok": True}


@app.get("/line-locate", response_class=HTMLResponse)
async def line_locate_page():
    return HTMLResponse((Path(__file__).parent / "line_locate.html").read_text(encoding="utf-8"))


@app.post("/api/line/locate")
async def line_locate_api(request: Request):
    b = await _body(request)
    r = await line_flow.handle_locate(b.get("uid", ""), b.get("pay", "cash"), b.get("lat"), b.get("lng"), b.get("mode", ""))
    return {"ok": True, **(r or {})}


@app.post("/api/line/reserve")
async def line_reserve_api(request: Request):
    """LIFF 預約叫車送出（地點 + 時間 + 小費）→ 建 reservation（10 分鐘後~3 天）。"""
    b = await _body(request)
    r = await line_flow.handle_reserve(b.get("uid", ""), b.get("lat"), b.get("lng"),
                                       b.get("addr"), b.get("reserve_at", ""), b.get("tip", 0))
    return {"ok": True, **(r or {})}


@app.post("/api/line/my-reservations")
async def line_my_reservations_api(request: Request):
    """LIFF 預約頁開啟：列出客人進行中的預約。"""
    b = await _body(request)
    return await line_flow.list_line_reservations(b.get("uid", ""))


@app.post("/api/line/cancel-reservation")
async def line_cancel_reservation_api(request: Request):
    """LIFF 取消預約。"""
    b = await _body(request)
    return await line_flow.cancel_line_reservation(b.get("uid", ""), b.get("id", ""))


@app.post("/api/line/set-phone")
async def line_set_phone(request: Request):
    """LIFF 驗證網頁:客人填手機 → 存待驗證 → 回傳要撥的市話(顯示+撥號)。之後撥那支市話比對 caller-id 完成驗證。"""
    b = await _body(request)
    uid = (b.get("uid") or "").strip()
    digits = "".join(c for c in str(b.get("phone") or "") if c.isdigit())
    if not uid or len(digits) < 9:
        return JSONResponse({"ok": False, "error": "bad phone"}, status_code=400)
    db.set_pending_verify(uid, digits)
    print(f"[LINE] set-phone uid={uid[:8]} phone={digits}")
    return {"ok": True,
            "verify_phone": os.getenv("LINE_VERIFY_DISPLAY", "03-852-1712"),
            "verify_tel": os.getenv("LINE_VERIFY_PHONE", "038521712")}


# ── 🚗 539go 全域 ──
_GO_HTML_PATH = Path(__file__).parent / "539go.html"
_GO_HTML = _GO_HTML_PATH.read_text(encoding="utf-8") if _GO_HTML_PATH.exists() else ""
GO_AUTH_SESSIONS: dict[str, str] = {}
GO_ACTIVE_DEVICE: dict[str, str] = {}


# ── 🚗 539go 外部支援司機端點/工具（承接溢單）──
def _go_html() -> str:
    if DEMO_MODE or not _GO_HTML:
        return _GO_HTML_PATH.read_text(encoding="utf-8")
    return _GO_HTML

def _go_sess_id(request: Request) -> str | None:
    tok = request.cookies.get("gosid")
    if not tok:
        return None
    gid = GO_AUTH_SESSIONS.get(tok)
    if gid:
        return gid
    d = db.go_driver_by_token(tok)
    if d:
        gid = d["id"]
        GO_AUTH_SESSIONS[tok] = gid
        GO_ACTIVE_DEVICE[gid] = tok
        return gid
    return None

def _go_active_device(gid: str) -> str | None:
    tok = GO_ACTIVE_DEVICE.get(gid)
    if tok:
        return tok
    tok = db.go_active_device(gid)
    if tok:
        GO_ACTIVE_DEVICE[gid] = tok
    return tok

def _go_make_session(gid: str, ua: str | None = None):
    tok = secrets.token_urlsafe(24)
    GO_AUTH_SESSIONS[tok] = gid
    GO_ACTIVE_DEVICE[gid] = tok
    db.go_register_device(gid, tok, ua)
    return tok

@app.get("/go/login", response_class=HTMLResponse)
async def go_login_page():
    return HTMLResponse(_login_html("go"))

@app.get("/go", response_class=HTMLResponse)
async def go_page(request: Request):
    tok = request.cookies.get("gosid")
    gid = _go_sess_id(request)
    if not gid:
        return RedirectResponse("/go/login", status_code=302)
    active = _go_active_device(gid)
    if tok and active and active != tok:
        return RedirectResponse("/go/login", status_code=302)
    html = _go_html().replace("{{GO_DRIVER_ID}}", gid)
    return HTMLResponse(html)

_GO_MANIFEST = {
    "name": "539go 支援司機",
    "short_name": "539go",
    "start_url": "/go",
    "scope": "/go",
    "display": "standalone",
    "orientation": "portrait-primary",
    "background_color": "#0E1320",
    "theme_color": "#06C167",
    "icons": [
        {"src": "/go/icon-192.png", "sizes": "192x192", "type": "image/png", "purpose": "any maskable"},
        {"src": "/go/icon-512.png", "sizes": "512x512", "type": "image/png", "purpose": "any maskable"},
    ],
}

@app.get("/go/manifest.json")
async def go_manifest():
    return JSONResponse(_GO_MANIFEST)

@app.get("/go/sw.js")
async def go_sw():
    return Response(_SW_JS, media_type="application/javascript")

def _go_icon_path(size: int) -> Path:
    p = Path(__file__).parent / f"icon-go-{size}.png"
    return p if p.exists() else Path(__file__).parent / f"icon-{size}.png"

@app.get("/go/icon-192.png")
async def go_icon_192():
    return FileResponse(_go_icon_path(192), media_type="image/png")

@app.get("/go/icon-512.png")
async def go_icon_512():
    return FileResponse(_go_icon_path(512), media_type="image/png")

@app.post("/api/go/auth/login")
async def api_go_login(request: Request):
    b = await _body(request)
    d = db.go_auth_login(b.get("plate", ""), b.get("password", ""))
    if not d:
        return JSONResponse({"ok": False, "error": "車牌或密碼錯誤"}, status_code=401)
    if d.get("review_status") == "rejected":
        return JSONResponse({"ok": False, "error": "此帳號已被拒絕，請洽車行"}, status_code=403)
    resp = JSONResponse({"ok": True, "redirect": "/go", "id": d["id"]})
    resp.set_cookie("gosid", _go_make_session(d["id"], request.headers.get("user-agent")),
                    httponly=True, max_age=86400, samesite="lax")
    return resp

@app.post("/api/go/auth/logout")
async def api_go_logout(request: Request):
    tok = request.cookies.get("gosid")
    if tok:
        gid = GO_AUTH_SESSIONS.pop(tok, None)
        if gid and GO_ACTIVE_DEVICE.get(gid) == tok:
            GO_ACTIVE_DEVICE.pop(gid, None)
    resp = JSONResponse({"ok": True})
    resp.delete_cookie("gosid")
    return resp

def _go_me_payload(gid: str) -> dict | None:
    d = db.go_get_driver(gid)
    if not d:
        return None
    bill = db.go_my_billing(gid)
    return {
        "id": d["id"],
        "name": d["name"],
        "code": d.get("code"),
        "phone": d.get("phone"),
        "plate": d.get("plate"),
        "vehicle": d.get("vehicle"),
        "review_status": d.get("review_status"),
        "billing_status": d.get("billing_status"),
        "return_count": d.get("return_count") or 0,
        "no_car_count": d.get("no_car_count") or 0,
        "last_seen_at": d.get("last_seen_at"),
        "elder_native": False,
        "card_reader_id": d.get("card_reader_id"),
        "month": bill["month"],
        "month_claims": bill["claims"],
        "base_fee": bill["base_fee"],
        "per_claim": bill["per_claim"],
        "month_due": bill["due"],
        "go_open_sec": db.get_go_open_sec(),
        "go_cooldown_sec": db.get_go_cooldown_sec(),
    }

@app.get("/api/go/{gid}/feed")
def go_feed(gid: str, request: Request):
    _maybe_sweep()
    tok = request.cookies.get("gosid")
    db.go_touch_device(gid, tok)
    me = _go_me_payload(gid)
    if not me:
        return JSONResponse({"ok": False, "error": "no driver"}, status_code=404)
    orders = db.get_go_orders(gid)
    mine = sorted([o for o in orders if o.get("is_mine")], key=lambda o: o.get("go_claimed_at") or "")
    active = mine[0] if mine else None
    carry = mine[1] if len(mine) > 1 else None
    return {"ok": True, "me": me, "orders": [o for o in orders if not o.get("is_mine")],
            "active": active, "carry": carry, "server_time": time.strftime("%Y-%m-%dT%H:%M:%S")}

@app.get("/api/go/{gid}/me")
async def go_me(gid: str):
    me = _go_me_payload(gid)
    return {"ok": bool(me), "me": me}

@app.post("/api/go/{gid}/heartbeat")
async def go_heartbeat(gid: str, request: Request):
    return {"ok": db.go_heartbeat(gid, request.cookies.get("gosid"))}

@app.post("/api/go/{gid}/claim")
async def go_claim(gid: str, request: Request):
    b = await _body(request)
    return db.go_claim_order(b.get("order_id", ""), gid)

@app.post("/api/go/{gid}/complete")
async def go_complete(gid: str, request: Request):
    b = await _body(request)
    return db.go_complete(b.get("order_id", ""), gid)

@app.post("/api/go/{gid}/return")
async def go_return(gid: str, request: Request):
    b = await _body(request)
    return db.go_return(b.get("order_id", ""), gid, b.get("reason", ""))

@app.post("/api/go/{gid}/no-car")
async def go_no_car(gid: str, request: Request):
    b = await _body(request)
    return db.go_no_car(b.get("order_id", ""), gid, b.get("reason", ""))

@app.post("/api/go/{gid}/dialed")
async def go_dialed(gid: str, request: Request):
    b = await _body(request)
    return db.go_log_dial(b.get("order_id", ""), gid)

@app.post("/api/go/{gid}/report")
async def go_report(gid: str, request: Request):
    b = await _body(request)
    return db.go_report(b.get("order_id", ""), gid, b.get("text", ""))

@app.post("/api/go/{gid}/elder-trip")
async def go_elder_trip_save(gid: str, request: Request):
    return db.save_elder_trip(gid, await _body(request))

@app.get("/api/go/{gid}/elder-trips")
async def go_elder_trips_list(gid: str, month: str | None = None):
    return {"ok": True, "trips": db.get_elder_trips(gid, month)}

@app.patch("/api/go/{gid}/elder-trip/{tid}")
async def go_elder_trip_update(gid: str, tid: str, request: Request):
    return {"ok": db.update_elder_trip(gid, tid, await _body(request))}

@app.delete("/api/go/{gid}/elder-trip/{tid}")
async def go_elder_trip_delete(gid: str, tid: str):
    return {"ok": db.delete_elder_trip(gid, tid)}

@app.get("/api/admin/go/drivers")
async def api_admin_go_drivers(month: str | None = None):
    return {"ok": True, "drivers": db.go_list_drivers(month)}

@app.post("/api/admin/go/drivers")
async def api_admin_go_add_driver(request: Request):
    b = await _body(request)
    return db.go_add_driver(
        b.get("name", ""),
        b.get("phone", ""),
        b.get("plate", ""),
        vehicle=b.get("vehicle", ""),
        code=b.get("code", ""),
        review_status=b.get("review_status") or "pending",
        card_reader_id=b.get("card_reader_id", ""),
    )

@app.post("/api/admin/go/drivers/{gid}/review")
async def api_admin_go_review(gid: str, request: Request):
    b = await _body(request)
    return {"ok": db.go_set_review(gid, b.get("status", ""))}

@app.post("/api/admin/go/drivers/{gid}/billing")
async def api_admin_go_billing(gid: str, request: Request):
    b = await _body(request)
    return {"ok": db.go_set_billing(gid, b.get("status", ""))}

@app.get("/api/admin/go/fees")
async def api_admin_go_fees(month: str | None = None):
    return db.go_month_fees(month)

@app.get("/api/admin/go/claims")
async def api_admin_go_claims(month: str | None = None):
    return db.go_claims(month)

@app.get("/api/admin/go/returns")
async def api_admin_go_returns(month: str | None = None):
    return db.go_returns(month)

@app.post("/api/admin/go/fees/{fee_id}/void")
async def api_admin_go_void_fee(fee_id: int, request: Request):
    b = await _body(request)
    return {"ok": db.go_void_fee(fee_id, b.get("reason", ""))}

@app.get("/api/admin/go/settings")
async def api_admin_go_settings():
    return {"ok": True, "go_open_sec": db.get_go_open_sec(),
            "go_cooldown_sec": db.get_go_cooldown_sec(),
            "go_heartbeat_stale_sec": db.get_go_heartbeat_stale_sec()}

@app.post("/api/admin/go/settings")
async def api_admin_go_settings_set(request: Request):
    b = await _body(request)
    for key in ("go_open_sec", "go_cooldown_sec", "go_heartbeat_stale_sec"):
        if key in b:
            try:
                db.set_setting(key, str(max(0, int(float(b.get(key) or 0)))))
            except (TypeError, ValueError):
                pass
    return {"ok": True, "go_open_sec": db.get_go_open_sec(),
            "go_cooldown_sec": db.get_go_cooldown_sec(),
            "go_heartbeat_stale_sec": db.get_go_heartbeat_stale_sec()}
# ── 🚗 539go 端點結束 ──

"""
南昌派遣 — 完整派車資料模型（報名制 + 三層優先佇列）

規格書 §8.7：
- 報名制：訂單廣播給全線，司機自願報名，系統在報名者中依優先序選得標者
- 三層優先佇列：空N（放鳥補償）> 排班N（空車待命）> 出班N（載客中仍可搶下一單）
- 狀態：排班中 / 出班 / 下馬
- 動作：報名 / 放棄 / 上馬 / 下馬 / 出班(攔馬) / 回程 / 完成 / 空趟 / 再派 / 揹娃娃
"""
import os
import json
import re
from functools import lru_cache
import sqlite3
import uuid
import hashlib
import secrets
import math
from contextlib import contextmanager
from datetime import datetime, timedelta
from pathlib import Path

# 預設放在程式旁；部署時可用環境變數 TAXI_DB 指到持久磁碟（如 Fly volume /data/taxi.db）
DB_PATH = Path(os.getenv("TAXI_DB", str(Path(__file__).parent / "taxi.db")))

# 報名仲裁視窗（秒）：訂單廣播後等這麼久才仲裁，給司機報名時間。
# 越短派車越快、但司機反應時間越少。可用 settings 的 broadcast_window_sec 覆蓋。
BROADCAST_WINDOW_SEC = 7


def get_broadcast_window() -> float:
    try:
        return float(get_setting("broadcast_window_sec", str(BROADCAST_WINDOW_SEC)) or BROADCAST_WINDOW_SEC)
    except (TypeError, ValueError):
        return BROADCAST_WINDOW_SEC

# 派遣費：每通「公司派遣」趟抽多少（攔馬路招不算）
DISPATCH_FEE = 10
# 派車班長分潤：若這張單是派車班長手動派出去的，10 元拆成 公司 7 / 班長 3
LEADER_COMMISSION = 0   # 2026-07-04 分潤歸零:實際已不發班長、後台淨利不再扣(原=3;company_net=派遣費全額)
COMPANY_SHARE_LEADER = DISPATCH_FEE - LEADER_COMMISSION  # = 7

# #13+#14 全線通知：接單 / 乘客未到 事件 → 全線跑馬燈（記憶體,重啟即清,只留 3 分鐘內）
import time as _time
LINE_EVENTS = []


def log_line_event(kind: str, driver_id: str, detail: str = ""):
    """記一筆全線事件（kind='accept'|'noshow'）。安全包起來,絕不影響主流程。"""
    try:
        d = get_driver(driver_id)
        nm = ((d or {}).get("name") or "司機").strip()
        LINE_EVENTS.append({"kind": kind, "name": nm, "detail": detail or "", "t": _time.time()})
        del LINE_EVENTS[:-40]
    except Exception:
        pass


def get_line_events(within_sec: int = 180, conn=None):
    try:
        now = _time.time()
        return [{"kind": e["kind"], "name": e["name"], "detail": e["detail"]}
                for e in LINE_EVENTS if now - e["t"] < within_sec][-8:]
    except Exception:
        return []

DRIVER_ROLES = {
    "司機": {"is_leader": 0, "can_dispatch": 0, "is_admin": 0},
    "班長": {"is_leader": 1, "can_dispatch": 1, "is_admin": 0},
    "股東": {"is_leader": 0, "can_dispatch": 1, "is_admin": 1},
    "工程師": {"is_leader": 0, "can_dispatch": 1, "is_admin": 1},
}


def normalize_driver_role(role: str | None) -> str:
    role = (role or "司機").strip()
    return role if role in DRIVER_ROLES else "司機"

# 閒置踢下線：超過這麼久沒出車（攔馬/派遣）就自動踢下線（含出班）。可後台調，測試可調短。
INACTIVITY_TIMEOUT_SEC = 7200  # 2 小時


def get_inactivity_timeout() -> float:
    try:
        return float(get_setting("inactivity_timeout_sec", str(INACTIVITY_TIMEOUT_SEC)) or INACTIVITY_TIMEOUT_SEC)
    except (TypeError, ValueError):
        return INACTIVITY_TIMEOUT_SEC


# 衝趟是否收派遣費（老闆未定案，先預設收；定案後改設定即可）
def rush_charges_fee() -> bool:
    return (get_setting("rush_charge_fee", "1") or "1").strip().lower() not in ("0", "false", "no", "")

# 班長福利規則：整點前後 5 分鐘視為交班緩衝；自動空趟要累計滿 40 分鐘。
LEADER_HANDOFF_BUFFER_MIN = 5
LEADER_BOUNDARY_GRACE_MINUTES = 5
LEADER_AUTO_COMP_MINUTES = 40

# 基本月費：每台車每月固定費（吃到飽底費），可在後台調整
BASE_MONTHLY_FEE = 2000


def get_base_fee() -> int:
    try:
        return int(get_setting("base_monthly_fee", str(BASE_MONTHLY_FEE)) or BASE_MONTHLY_FEE)
    except (TypeError, ValueError):
        return BASE_MONTHLY_FEE


def set_base_fee(v: int):
    set_setting("base_monthly_fee", str(int(v)))


# 老闆（股東）拆帳：預設 4 位均分
DEFAULT_PARTNERS = [{"name": f"老闆{i}", "share": 25} for i in range(1, 5)]


def get_partners() -> list[dict]:
    raw = get_setting("partners")
    if raw:
        try:
            data = json.loads(raw)
            if isinstance(data, list) and data:
                return [{"name": str(p.get("name") or "老闆"),
                         "share": float(p.get("share") or 0)} for p in data]
        except (ValueError, TypeError):
            pass
    return [dict(p) for p in DEFAULT_PARTNERS]


def set_partners(partners: list[dict]) -> bool:
    clean = []
    for p in (partners or []):
        name = str(p.get("name") or "").strip() or "老闆"
        try:
            share = float(p.get("share") or 0)
        except (TypeError, ValueError):
            share = 0
        clean.append({"name": name, "share": share})
    if not clean:
        return False
    set_setting("partners", json.dumps(clean, ensure_ascii=False))
    return True

# ──────────────────────────────────────────────────────────
# 派車模式（權重分配）— 規格書 §D1 加權派車
# 目前後台預設「傳統模式」（純排班輪流，無 GPS）。
# 之後接上 GPS / 評價系統，可在後台切換為平衡 / 效率模式，
# 司機個人頁會即時顯示「目前模式」與四項權重分配。
#   queue=排班順位  distance=距離  rating=乘客評價  fulfillment=履約率
# 四項加總固定 100。
# ──────────────────────────────────────────────────────────
DISPATCH_MODES = {
    "traditional": {
        "label": "傳統模式",
        "desc": "純排班輪流，先到先派（南昌現行）",
        "weights": {"queue": 100, "distance": 0, "rating": 0, "fulfillment": 0},
    },
    "balanced": {
        "label": "平衡模式",
        "desc": "排班為主，兼顧距離、評價與履約率",
        "weights": {"queue": 40, "distance": 30, "rating": 15, "fulfillment": 15},
    },
    "efficiency": {
        "label": "效率模式",
        "desc": "就近優先，縮短乘客等待",
        "weights": {"queue": 20, "distance": 50, "rating": 10, "fulfillment": 20},
    },
}
# 目前啟用的模式（之後改為後台可設定；先寫死傳統，因尚無 GPS/評價來源）
ACTIVE_DISPATCH_MODE = "traditional"


def _now() -> str:
    return datetime.now().isoformat()


@contextmanager
def _conn():
    c = sqlite3.connect(DB_PATH, timeout=30)
    c.row_factory = sqlite3.Row
    c.execute("PRAGMA synchronous=NORMAL")   # WAL 下安全又快;synchronous 不持久、每連線都要設,否則預設 FULL→每寫 fsync→磁碟滿載卡 feed
    try:
        yield c
        c.commit()
    except:
        c.rollback()
        raise
    finally:
        c.close()


@contextmanager
def _use_conn(conn=None):
    """借用呼叫者傳入的連線（不關不 commit）；沒傳就自己 with _conn() 開一條。給 feed 共用單一連線用。"""
    if conn is not None:
        yield conn
    else:
        with _conn() as c:
            yield c


def _parse_dt(v):
    if not v:
        return None
    if isinstance(v, datetime):
        return v
    try:
        return datetime.fromisoformat(str(v))
    except Exception:
        return None


def _shift_key(dt: datetime) -> str:
    return dt.replace(microsecond=0).isoformat()


def _leader_shift_start(dt: datetime) -> datetime:
    """班長整點班次：整點前 5 分鐘開始算下一班，其餘算當小時。"""
    dt = dt.replace(second=0, microsecond=0)
    base = dt.replace(minute=0)
    if dt.minute >= (60 - LEADER_HANDOFF_BUFFER_MIN):
        base += timedelta(hours=1)
    return base


def _current_leader_shift_key(now_dt: datetime | None = None) -> str:
    return _shift_key(_leader_shift_start(now_dt or datetime.now()))


def _leader_auto_comp_minutes() -> int:
    try:
        return max(1, int(get_setting("leader_auto_comp_minutes", str(LEADER_AUTO_COMP_MINUTES)) or LEADER_AUTO_COMP_MINUTES))
    except (TypeError, ValueError):
        return LEADER_AUTO_COMP_MINUTES


def _leader_slot_keys_for_segment(started_at, ended_at, now_dt: datetime | None = None, include_future_open: bool = False) -> list[str]:
    start_dt = _parse_dt(started_at)
    if not start_dt:
        return []
    now_dt = now_dt or datetime.now()
    end_dt = _parse_dt(ended_at) or now_dt
    first = _leader_shift_start(start_dt)
    keys = []
    slot = first
    while slot < end_dt:
        keys.append(_shift_key(slot))
        slot += timedelta(hours=1)
    if include_future_open and not ended_at and first >= now_dt:
        keys.append(_shift_key(first))
    return sorted(set(keys))


def _leader_minutes_in_slot(started_at, ended_at, shift_start: str, now_dt: datetime | None = None) -> int:
    start_dt = _parse_dt(started_at)
    slot_start = _parse_dt(shift_start)
    if not start_dt or not slot_start:
        return 0
    now_dt = now_dt or datetime.now()
    end_dt = _parse_dt(ended_at) or now_dt
    slot_end = slot_start + timedelta(hours=1)
    a = max(start_dt, slot_start)
    b = min(end_dt, slot_end)
    return max(0, int((b - a).total_seconds() // 60))


def _leader_segment_touches_slot_boundary(started_at, ended_at, shift_start: str, now_dt: datetime | None = None) -> bool:
    start_dt = _parse_dt(started_at)
    slot_start = _parse_dt(shift_start)
    if not start_dt or not slot_start:
        return False
    now_dt = now_dt or datetime.now()
    end_dt = _parse_dt(ended_at) or now_dt
    if end_dt < start_dt:
        end_dt = start_dt
    grace = timedelta(minutes=LEADER_BOUNDARY_GRACE_MINUTES)
    for boundary in (slot_start, slot_start + timedelta(hours=1)):
        if start_dt <= boundary + grace and end_dt >= boundary - grace:
            return True
    return False


def _driver_makeup_comp_busy(conn, driver_id: str, row=None) -> bool:
    d = row or conn.execute(
        "SELECT id,is_online,state,comp_at,rush_return_at,carry_order_id FROM drivers WHERE id=?",
        (driver_id,),
    ).fetchone()
    if not d or not d["is_online"]:
        return True
    if d["comp_at"] or d["rush_return_at"] or d["carry_order_id"]:
        return True
    state = (d["state"] or "").strip()
    if state != "排班中":
        return True
    return bool(conn.execute(
        "SELECT 1 FROM dispatch_orders WHERE assigned_driver_id=? AND status='dispatched' LIMIT 1",
        (driver_id,),
    ).fetchone())


def _close_leader_shifts(conn, now: str, driver_id: str | None = None, except_driver: str | None = None):
    if driver_id:
        conn.execute("UPDATE leader_shifts SET ended_at=? WHERE ended_at IS NULL AND driver_id=?", (now, driver_id))
    elif except_driver:
        conn.execute("UPDATE leader_shifts SET ended_at=? WHERE ended_at IS NULL AND driver_id<>?", (now, except_driver))
    else:
        conn.execute("UPDATE leader_shifts SET ended_at=? WHERE ended_at IS NULL", (now,))


def _open_leader_shift(conn, driver_id: str, now: str):
    if conn.execute("SELECT 1 FROM leader_shifts WHERE driver_id=? AND ended_at IS NULL LIMIT 1", (driver_id,)).fetchone():
        return
    start_dt = _parse_dt(now) or datetime.now()
    conn.execute(
        "INSERT INTO leader_shifts (driver_id, started_at, shift_start, created_at) VALUES (?,?,?,?)",
        (driver_id, now, _shift_key(_leader_shift_start(start_dt)), now),
    )


def _ensure_current_leader_shift(conn):
    now = _now()
    leaders = [dict(r) for r in conn.execute(
        "SELECT id, became_leader_at, online_since FROM drivers WHERE COALESCE(is_leader,0)=1"
    ).fetchall()]
    if not leaders:
        _close_leader_shifts(conn, now)
        return
    current = leaders[0]
    _close_leader_shifts(conn, now, except_driver=current["id"])
    if not conn.execute("SELECT 1 FROM leader_shifts WHERE driver_id=? AND ended_at IS NULL LIMIT 1", (current["id"],)).fetchone():
        started = current.get("became_leader_at") or current.get("online_since") or now
        start_dt = _parse_dt(started) or _parse_dt(now) or datetime.now()
        conn.execute(
            "INSERT INTO leader_shifts (driver_id, started_at, shift_start, created_at) VALUES (?,?,?,?)",
            (current["id"], started, _shift_key(_leader_shift_start(start_dt)), now),
        )


def get_leader_makeup_status(driver_id: str, conn=None) -> dict:
    """回傳正班/前一班班長是否還有補班資格。補班資格用班次帳本判斷，不再看單一欄位。"""
    now_dt = datetime.now()
    cur_shift = _current_leader_shift_key(now_dt)
    with _use_conn(conn) as conn:
        d = conn.execute("SELECT id, role, is_admin FROM drivers WHERE id=?", (driver_id,)).fetchone()
        if not d or d["is_admin"]:
            return {"can": False, "row": False, "kind": None, "shift_start": None}
        _ensure_current_leader_shift(conn)
        rewards = {r["shift_start"] for r in conn.execute("SELECT shift_start FROM leader_shift_rewards").fetchall()}
        min_minutes = _leader_auto_comp_minutes()
        slots = {}
        candidates = []
        rows = conn.execute(
            "SELECT * FROM leader_shifts WHERE driver_id=? ORDER BY started_at DESC LIMIT 48",
            (driver_id,),
        ).fetchall()
        for r in rows:
            for key in _leader_slot_keys_for_segment(r["started_at"], r["ended_at"], now_dt, include_future_open=True):
                slot_dt = _parse_dt(key)
                if not slot_dt or now_dt >= slot_dt + timedelta(hours=2):
                    continue
                if key in rewards:
                    continue
                info = slots.setdefault(key, {"minutes": 0, "touches": False})
                info["minutes"] += _leader_minutes_in_slot(r["started_at"], r["ended_at"], key, now_dt)
                if _leader_segment_touches_slot_boundary(r["started_at"], r["ended_at"], key, now_dt):
                    info["touches"] = True
        for key, info in slots.items():
            if info["minutes"] < min_minutes or not info["touches"]:
                continue
            kind = "previous" if key < cur_shift else "current"
            candidates.append({"kind": kind, "shift_start": key, "minutes": int(info["minutes"])})
        if not candidates:
            return {"can": False, "row": False, "kind": None, "shift_start": None}
        candidates.sort(key=lambda x: (0 if x["kind"] == "previous" else 1, x["shift_start"]))
        out = candidates[0]
        return {"can": True, "row": True, "kind": out["kind"], "shift_start": out["shift_start"]}


def _claim_leader_makeup(conn, driver_id: str, order_id: str, now: str) -> dict | None:
    st = get_leader_makeup_status(driver_id, conn=conn)
    if not st.get("can"):
        return None
    kind = "makeup_previous" if st["kind"] == "previous" else "makeup_current"
    cur = conn.execute(
        "INSERT OR IGNORE INTO leader_shift_rewards "
        "(shift_start, driver_id, kind, order_id, status, minutes, reason, created_at, issued_at) "
        "VALUES (?,?,?,?, 'issued', 0, ?, ?, ?)",
        (st["shift_start"], driver_id, kind, order_id, st["kind"], now, now),
    )
    if cur.rowcount == 0:
        return None
    return st


def driver_feed_snapshot(driver_id: str) -> dict:
    """#2：在「單一連線」裡一次抓齊司機 feed 需要的所有讀取，取代原本每次 feed ~15 條獨立連線。
    回傳原始資料；遮罩/組裝/記憶體事件仍由 main.py 的 feed 負責。me=None 代表查無此司機。"""
    with _conn() as conn:
        me = get_driver(driver_id, conn=conn)
        if not me:
            return {"me": None}
        want_leader = bool(me.get("is_leader")) or bool(me.get("is_admin"))   # 只有當班班長/管理員看 AI 待確認單
        leader_online = leader_on_duty(conn=conn)
        carry = get_carry_order(driver_id, conn=conn)
        has_carry = bool(carry)
        drivers = list_drivers(conn=conn)
        snap = {
            "me": me,
            "pos": my_queue_position(driver_id, conn=conn),
            "counts": counts(conn=conn),
            "broadcasting": [] if has_carry else get_broadcasting_orders(driver_id, conn=conn, apply_landmarks=False),
            "overflow": [] if has_carry else get_overflow_orders(driver_id, conn=conn, is_admin=bool(me.get("is_admin")), apply_landmarks=False),
            "active": get_active_order(driver_id, conn=conn),
            "carry": carry,
            "round_result": get_recent_round(driver_id, conn=conn),
            "drivers": drivers,
            "reservations": active_reservations(conn=conn),
            "stats": driver_stats(driver_id, conn=conn),
            "line_events": get_line_events(conn=conn),
            "active_call": bool(conn.execute("SELECT 1 FROM calls WHERE status='active' AND started_at >= ? LIMIT 1", ((datetime.now()-timedelta(minutes=3)).isoformat(),)).fetchone()),   # item2 有電話進線中(Codex併版漏掉、重加)
            "leader": None,
            "pending_leader": [],
            "leader_chases": [],
            "leader_on_duty": leader_online,
            "admin_rides": [],
        }
        if me.get("is_admin"):
            snap["admin_rides"] = active_driver_status_board(drivers=drivers, conn=conn)
        if want_leader:
            leader = leader_board(conn=conn)
            for _o in leader:   # 常客地址：每張單帶上「這號碼以前都叫去哪」（用未遮罩號碼查）
                _o["caller_history"] = get_caller_history(_o.get("caller_number"), conn=conn)
            snap["leader"] = leader
            snap["pending_leader"] = get_pending_leader_orders(conn=conn)
            if leader_online:
                snap["leader_chases"] = leader_chase_alerts(conn=conn)
    return snap


# ── 系統設定（後台可調）──
def get_setting(key: str, default: str | None = None) -> str | None:
    try:
        with _conn() as conn:
            r = conn.execute("SELECT value FROM settings WHERE key=?", (key,)).fetchone()
        return r["value"] if r else default
    except sqlite3.OperationalError:
        return default


def set_setting(key: str, value: str):
    with _conn() as conn:
        conn.execute(
            "INSERT INTO settings (key,value) VALUES (?,?) "
            "ON CONFLICT(key) DO UPDATE SET value=excluded.value",
            (key, value),
        )


def health_probe():
    """#6 /health 用：測 DB 可讀（SELECT 1）+ 可寫（寫一筆探針）。失敗就讓呼叫端抓到。"""
    with _conn() as conn:
        conn.execute("SELECT 1").fetchone()
        conn.execute(
            "INSERT INTO settings (key,value) VALUES ('_health_probe',?) "
            "ON CONFLICT(key) DO UPDATE SET value=excluded.value", (_now(),))


def get_dispatch_mode() -> dict:
    key = get_setting("dispatch_mode", ACTIVE_DISPATCH_MODE) or ACTIVE_DISPATCH_MODE
    if key not in DISPATCH_MODES:
        key = "traditional"
    m = DISPATCH_MODES[key]
    return {"key": key, "label": m["label"], "desc": m["desc"], "weights": m["weights"]}


def set_dispatch_mode(key: str) -> bool:
    if key not in DISPATCH_MODES:
        return False
    set_setting("dispatch_mode", key)
    return True


# ──────────────────────────────────────────────────────────
# 登入 / 帳號（車牌＝帳號，密碼預設 0000）
# ──────────────────────────────────────────────────────────
DEFAULT_PASSWORD = "0000"


def _hash_pw(pw: str, salt: str | None = None) -> str:
    if salt is None:
        salt = secrets.token_hex(8)
    h = hashlib.pbkdf2_hmac("sha256", (pw or "").encode(), bytes.fromhex(salt), 100_000).hex()
    return f"{salt}${h}"


def _verify_pw(pw: str, stored: str | None) -> bool:
    if not stored or "$" not in stored:
        return False
    salt, h = stored.split("$", 1)
    try:
        calc = hashlib.pbkdf2_hmac("sha256", (pw or "").encode(), bytes.fromhex(salt), 100_000).hex()
    except ValueError:
        return False
    return secrets.compare_digest(calc, h)


def _norm_plate(plate: str) -> str:
    """正規化車牌：去空白、強制大寫。"""
    return (plate or "").strip().upper()


def _valid_plate(p: str) -> bool:
    """車牌格式：英數 + '-' + 英數（例：ABC-1234 / 1234-AB）。"""
    return bool(re.match(r"^[A-Z0-9]+-[A-Z0-9]+$", p or ""))


def get_driver_by_plate(plate: str) -> dict | None:
    """車牌查司機（不分大小寫；容錯有沒有 #）。"""
    p = _norm_plate(plate)
    if not p:
        return None
    with _conn() as conn:
        r = conn.execute(
            "SELECT * FROM drivers WHERE UPPER(plate)=? OR UPPER(plate)=? "
            "OR REPLACE(UPPER(plate),'#','')=REPLACE(?,'#','')",
            (p, "#" + p.lstrip("#"), p),
        ).fetchone()
    return dict(r) if r else None


def register_driver(plate: str) -> dict:
    """自助註冊：用真實車牌開一個新司機帳號，進入排班佇列。回傳 driver dict。"""
    p = _norm_plate(plate)
    now = _now()
    did = "drv-" + uuid.uuid4().hex[:8]
    with _conn() as conn:
        conn.execute(
            """INSERT INTO drivers (id,name,plate,state,is_online,online_since,queue_at,created_at)
               VALUES (?,?,?, '排班中', 1, ?, ?, ?)""",
            (did, p, p, now, now, now),
        )
    return get_driver(did)


def auth_login(plate: str, password: str, allow_register: bool = False) -> dict | None:
    """車牌（強制大寫）＋密碼登入。
    - 已存在：首次（無密碼）輸入預設 0000 即註冊密碼；之後驗證密碼。
    - 不存在且 allow_register：車牌格式正確 + 密碼為預設 0000 → 自動開新帳號（登入+註冊）。
    成功回傳 driver dict。"""
    p = _norm_plate(plate)
    if not p:
        return None
    d = get_driver_by_plate(p)
    if d:
        ph = d.get("password_hash")
        if not ph:
            if (password or "") == DEFAULT_PASSWORD:
                set_password(d["id"], DEFAULT_PASSWORD)
                return get_driver(d["id"])
            return None
        return d if _verify_pw(password or "", ph) else None
    # 不存在 → 自助註冊（限司機登入入口、格式正確、預設密碼）
    if allow_register and (password or "") == DEFAULT_PASSWORD and _valid_plate(p):
        nd = register_driver(p)
        set_password(nd["id"], DEFAULT_PASSWORD)
        return nd
    return None


def set_password(driver_id: str, new_password: str):
    with _conn() as conn:
        conn.execute("UPDATE drivers SET password_hash=? WHERE id=?", (_hash_pw(new_password), driver_id))


def change_password(driver_id: str, old: str, new: str) -> bool:
    """司機端改密碼。舊密碼驗證（沒設過視為預設 0000）；新密碼至少 4 碼。"""
    d = get_driver(driver_id)
    if not d:
        return False
    ph = d.get("password_hash")
    ok = _verify_pw(old or "", ph) if ph else ((old or "") == DEFAULT_PASSWORD)
    if not ok:
        return False
    if not new or len(new.strip()) < 4:
        return False
    set_password(driver_id, new.strip())
    return True


SESSION_TTL_SECONDS = 86400


def create_auth_session(driver_id: str, token: str, ttl_seconds: int = SESSION_TTL_SECONDS,
                        kind: str = "primary"):
    """Create a login session for a driver.

    primary: normal driver workstation; replaces older sessions for this driver.
    ai_aux: AI correction helper; does not replace the driving workstation.
    """
    kind = kind if kind in ("primary", "ai_aux") else "primary"
    now = _now()
    expires = (datetime.now() + timedelta(seconds=int(ttl_seconds))).isoformat()
    with _conn() as conn:
        if kind == "primary":
            conn.execute("DELETE FROM auth_sessions WHERE driver_id=? OR expires_at<=?", (driver_id, now))
        else:
            conn.execute("DELETE FROM auth_sessions WHERE expires_at<=?", (now,))
        conn.execute(
            "INSERT INTO auth_sessions (token, driver_id, created_at, expires_at, kind) VALUES (?,?,?,?,?)",
            (token, driver_id, now, expires, kind),
        )


def get_auth_session_info(token: str | None) -> dict | None:
    if not token:
        return None
    now = _now()
    with _conn() as conn:
        r = conn.execute(
            "SELECT driver_id, COALESCE(kind,'primary') AS kind FROM auth_sessions WHERE token=? AND expires_at>?",
            (token, now),
        ).fetchone()
        if not r:
            conn.execute("DELETE FROM auth_sessions WHERE token=? OR expires_at<=?", (token, now))
            return None
        return dict(r)


def get_auth_session_driver(token: str | None) -> str | None:
    info = get_auth_session_info(token)
    return info["driver_id"] if info else None


def delete_auth_session(token: str | None):
    if not token:
        return
    with _conn() as conn:
        conn.execute("DELETE FROM auth_sessions WHERE token=?", (token,))


# ──────────────────────────────────────────────────────────
# Schema
# ──────────────────────────────────────────────────────────
def init_db():
    with sqlite3.connect(DB_PATH) as conn:
        conn.execute("PRAGMA journal_mode=WAL")     # 併發讀寫不互鎖、commit fsync 大減（高負載穩定；2026-06-19 壓測後加）
        conn.execute("PRAGMA synchronous=NORMAL")   # WAL 下安全又較快
        conn.executescript("""
            CREATE TABLE IF NOT EXISTS calls (
                id TEXT PRIMARY KEY,
                caller_number TEXT,
                started_at DATETIME NOT NULL,
                ended_at DATETIME,
                transcript_text TEXT,
                status TEXT NOT NULL DEFAULT 'active',
                created_at DATETIME NOT NULL
            );

            CREATE TABLE IF NOT EXISTS dispatch_orders (
                id TEXT PRIMARY KEY,
                call_id TEXT,
                pickup_normalized TEXT,
                destination_normalized TEXT,
                status TEXT NOT NULL DEFAULT 'broadcasting',
                assigned_driver_id TEXT,
                broadcast_at DATETIME,
                created_at DATETIME NOT NULL,
                updated_at DATETIME
            );

            CREATE TABLE IF NOT EXISTS drivers (
                id TEXT PRIMARY KEY,
                name TEXT NOT NULL,
                plate TEXT,
                state TEXT NOT NULL DEFAULT '排班中',   -- 排班中 / 出班 / 下馬
                is_online INTEGER NOT NULL DEFAULT 1,
                online_since DATETIME,
                queue_at DATETIME,        -- 進入排班佇列時間（排序依據）
                dispatched_at DATETIME,   -- 出班時間（出班佇列依據）
                comp_at DATETIME,         -- 放鳥補償時間（空N，最高優先；null 表示不在補償佇列）
                carry_order_id TEXT,      -- 揹娃娃：出班中搶到的下一張單
                carry_rush_return_at DATETIME, -- 揹娃娃若是衝趟/補班，接續後要保留的排班順位
                carry_rush_kind TEXT,      -- 揹娃娃保順位種類：rush / makeup
                is_leader INTEGER NOT NULL DEFAULT 0,
                rating REAL DEFAULT 5.0,        -- 乘客評價（1~5）
                reassign_count INTEGER DEFAULT 0,  -- 再派次數（履約率分母）
                dispatch_done INTEGER DEFAULT 0,   -- 完成派遣趟累計（履約率分子）
                can_dispatch INTEGER NOT NULL DEFAULT 0,  -- 派車權限（可進調度台、手動指派）
                is_admin INTEGER NOT NULL DEFAULT 0,      -- 管理員權限（可進後台、管理司機/設定）
                nav_enabled INTEGER NOT NULL DEFAULT 0,
                can_ai_train INTEGER NOT NULL DEFAULT 0,  -- 手機端 AI 校正權限（可多開輔助台）
                lat REAL,                  -- 即時緯度（司機端回報）
                lng REAL,                  -- 即時經度
                loc_at DATETIME,           -- 座標最後更新時間
                last_active_at DATETIME,   -- 最後一次出車活動（攔馬/派遣/完成/上線）時間，閒置踢線用
                rush_return_at DATETIME,   -- 衝趟完成後要還原的原排班順位（queue_at）；null=非衝趟
                created_at DATETIME NOT NULL
            );

            CREATE TABLE IF NOT EXISTS signups (
                order_id TEXT NOT NULL,
                driver_id TEXT NOT NULL,
                signup_at DATETIME NOT NULL,
                PRIMARY KEY (order_id, driver_id)
            );

            -- 派車回合結果：仲裁後記一筆，給司機端跳通知＋語音。
            -- 得標→您得標請前往載客；流標(filled=0)→無人報名徵求勇士一名；
            -- 缺車(needed>filled>0)→缺M台請踴躍報名(只給沒報名者)；其餘→報名結束XX得標。
            CREATE TABLE IF NOT EXISTS round_results (
                round_id TEXT PRIMARY KEY,   -- 一般單=單號；無線電整批=batch_id
                needed INTEGER NOT NULL,      -- 需要幾台
                filled INTEGER NOT NULL,      -- 成功幾台
                winners TEXT,                 -- JSON: [{"id","name","pickup"}]
                participants TEXT,            -- JSON: [driver_id,...] 有報名的
                decided_at DATETIME NOT NULL
            );

            CREATE TABLE IF NOT EXISTS leader_shifts (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                driver_id TEXT NOT NULL,
                started_at DATETIME NOT NULL,
                ended_at DATETIME,
                shift_start DATETIME NOT NULL,
                created_at DATETIME NOT NULL
            );
            CREATE INDEX IF NOT EXISTS idx_leader_shifts_driver ON leader_shifts(driver_id, started_at);
            CREATE INDEX IF NOT EXISTS idx_leader_shifts_open ON leader_shifts(ended_at);

            CREATE TABLE IF NOT EXISTS leader_shift_rewards (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                shift_start DATETIME NOT NULL UNIQUE,
                driver_id TEXT NOT NULL,
                kind TEXT NOT NULL,
                order_id TEXT,
                status TEXT NOT NULL DEFAULT 'issued',
                minutes INTEGER NOT NULL DEFAULT 0,
                reason TEXT,
                created_at DATETIME NOT NULL,
                issued_at DATETIME
            );
            CREATE INDEX IF NOT EXISTS idx_leader_rewards_driver ON leader_shift_rewards(driver_id, status, shift_start);

            CREATE TABLE IF NOT EXISTS reservations (
                id TEXT PRIMARY KEY,
                name TEXT,
                address TEXT,
                reserve_at DATETIME,
                status TEXT NOT NULL DEFAULT 'pending',  -- pending / done
                created_at DATETIME NOT NULL
            );

            CREATE TABLE IF NOT EXISTS trips (
                id TEXT PRIMARY KEY,
                driver_id TEXT NOT NULL,
                type TEXT NOT NULL,        -- dispatch（公司派遣，計派遣費）/ street_hail（攔馬路招，不計費）
                order_id TEXT,
                fare INTEGER DEFAULT 0,    -- 車資（司機記帳）
                created_at DATETIME NOT NULL
            );

            CREATE TABLE IF NOT EXISTS settings (
                key TEXT PRIMARY KEY,
                value TEXT
            );

            CREATE TABLE IF NOT EXISTS auth_sessions (
                token TEXT PRIMARY KEY,
                driver_id TEXT NOT NULL,
                created_at DATETIME NOT NULL,
                expires_at DATETIME NOT NULL,
                kind TEXT NOT NULL DEFAULT 'primary'
            );

            CREATE TABLE IF NOT EXISTS expenses (
                id TEXT PRIMARY KEY,
                item TEXT NOT NULL,       -- 支出項目
                category TEXT,            -- 分類（例：無線電/系統/油資/雜支）
                amount INTEGER NOT NULL DEFAULT 0,  -- 金額
                spent_at DATE,            -- 支出日期（YYYY-MM-DD）
                note TEXT,                -- 備註
                created_at DATETIME NOT NULL
            );

            CREATE TABLE IF NOT EXISTS noshow_flags (
                kind TEXT NOT NULL,        -- phone（電話一律記）/ address（門牌才記，地標不算）
                value TEXT NOT NULL,
                count INTEGER NOT NULL DEFAULT 0,  -- 放鳥累計次數
                last_at DATETIME,                  -- 最後一次放鳥時間
                PRIMARY KEY (kind, value)
            );

            CREATE TABLE IF NOT EXISTS caller_history (
                caller_number TEXT NOT NULL,
                pickup TEXT NOT NULL,
                count INTEGER NOT NULL DEFAULT 1,   -- 此號叫去這上車點幾次（越多＝越可信的常客地址）
                last_at DATETIME,
                PRIMARY KEY (caller_number, pickup)
            );

            CREATE TABLE IF NOT EXISTS frequent_customers (
                caller_number TEXT PRIMARY KEY,
                ride_count INTEGER NOT NULL,
                active_days INTEGER NOT NULL,
                days TEXT NOT NULL,
                first_order_at DATETIME,
                last_order_at DATETIME,
                source_window_start DATETIME NOT NULL,
                source_window_end DATETIME NOT NULL,
                rule TEXT NOT NULL,
                snapshot_id TEXT NOT NULL,
                updated_at DATETIME NOT NULL
            );
            CREATE TABLE IF NOT EXISTS frequent_customer_rides (
                order_id TEXT PRIMARY KEY,
                caller_number TEXT NOT NULL,
                order_at DATETIME NOT NULL,
                pickup TEXT NOT NULL,
                dropoff TEXT,
                dropoff_at DATETIME,
                driver_id TEXT,
                driver_name TEXT,
                status TEXT,
                snapshot_id TEXT NOT NULL,
                updated_at DATETIME NOT NULL
            );
            CREATE TABLE IF NOT EXISTS frequent_customer_routes (
                caller_number TEXT NOT NULL,
                pickup TEXT NOT NULL,
                dropoff TEXT NOT NULL DEFAULT '',
                ride_count INTEGER NOT NULL,
                first_order_at DATETIME,
                last_order_at DATETIME,
                last_order_id TEXT,
                sample_order_times TEXT,
                snapshot_id TEXT NOT NULL,
                updated_at DATETIME NOT NULL,
                PRIMARY KEY (caller_number, pickup, dropoff)
            );
            CREATE INDEX IF NOT EXISTS idx_freq_rides_phone_time ON frequent_customer_rides(caller_number, order_at DESC);
            CREATE INDEX IF NOT EXISTS idx_freq_routes_phone ON frequent_customer_routes(caller_number, ride_count DESC, last_order_at DESC);

            CREATE TABLE IF NOT EXISTS line_users (
                line_user_id TEXT PRIMARY KEY,
                name         TEXT,
                phone        TEXT,
                registered_at DATETIME NOT NULL DEFAULT (datetime('now','localtime'))
            );

            CREATE TABLE IF NOT EXISTS error_reports (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                driver_id TEXT, driver_name TEXT, plate TEXT,
                kind TEXT, order_id TEXT, reason TEXT, detail TEXT,
                created_at DATETIME NOT NULL DEFAULT (datetime('now','localtime')),
                resolved INTEGER NOT NULL DEFAULT 0,
                first_at DATETIME,
                last_at DATETIME,
                occurrences INTEGER NOT NULL DEFAULT 1,
                context_json TEXT
            );

            CREATE TABLE IF NOT EXISTS dispatch_action_logs (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                action TEXT NOT NULL,
                driver_id TEXT,
                order_id TEXT,
                ok INTEGER NOT NULL DEFAULT 0,
                reason TEXT,
                context_json TEXT,
                created_at DATETIME NOT NULL DEFAULT (datetime('now','localtime'))
            );

            CREATE TABLE IF NOT EXISTS landmarks (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                name TEXT NOT NULL,
                aliases TEXT,
                address TEXT,
                lat REAL,
                lng REAL,
                area TEXT,
                external_id TEXT,
                active INTEGER NOT NULL DEFAULT 1,
                note TEXT,
                auto_created INTEGER NOT NULL DEFAULT 0,
                import_source TEXT,
                latest_audio_at DATETIME,
                latest_audio_recording_id INTEGER,
                review_hidden_at DATETIME,
                review_hidden_by TEXT,
                created_at DATETIME NOT NULL DEFAULT (datetime('now','localtime')),
                updated_at DATETIME
            );
            CREATE INDEX IF NOT EXISTS idx_landmarks_active ON landmarks(active, name);
        """)
        # 遷移：舊 DB 補欄位
        for stmt in [
            "ALTER TABLE drivers ADD COLUMN plate TEXT",
            "ALTER TABLE drivers ADD COLUMN state TEXT NOT NULL DEFAULT '排班中'",
            "ALTER TABLE drivers ADD COLUMN online_since DATETIME",
            "ALTER TABLE drivers ADD COLUMN queue_at DATETIME",
            "ALTER TABLE drivers ADD COLUMN dispatched_at DATETIME",
            "ALTER TABLE drivers ADD COLUMN comp_at DATETIME",
            "ALTER TABLE drivers ADD COLUMN carry_order_id TEXT",
            "ALTER TABLE drivers ADD COLUMN carry_rush_return_at DATETIME",
            "ALTER TABLE drivers ADD COLUMN carry_rush_kind TEXT",
            "ALTER TABLE drivers ADD COLUMN is_leader INTEGER NOT NULL DEFAULT 0",
            "ALTER TABLE drivers ADD COLUMN rating REAL DEFAULT 5.0",
            "ALTER TABLE drivers ADD COLUMN reassign_count INTEGER DEFAULT 0",
            "ALTER TABLE drivers ADD COLUMN dispatch_done INTEGER DEFAULT 0",
            "ALTER TABLE drivers ADD COLUMN can_dispatch INTEGER NOT NULL DEFAULT 0",
            "ALTER TABLE drivers ADD COLUMN is_admin INTEGER NOT NULL DEFAULT 0",
            "ALTER TABLE drivers ADD COLUMN can_ai_train INTEGER NOT NULL DEFAULT 0",
            "ALTER TABLE drivers ADD COLUMN role TEXT DEFAULT '司機'",
            "ALTER TABLE drivers ADD COLUMN lat REAL",
            "ALTER TABLE drivers ADD COLUMN lng REAL",
            "ALTER TABLE drivers ADD COLUMN loc_at DATETIME",
            "ALTER TABLE drivers ADD COLUMN password_hash TEXT",  # 登入密碼（pbkdf2 雜湊；空=首次用預設 0000 登入即註冊）
            "ALTER TABLE drivers ADD COLUMN last_active_at DATETIME",  # 最後出車活動時間（閒置踢線）
            "ALTER TABLE drivers ADD COLUMN rush_return_at DATETIME",  # 衝趟完成後還原的原排班順位
            "ALTER TABLE drivers ADD COLUMN rush_kind TEXT",           # 保順位種類：'rush'=衝趟 / 'makeup'=補班（顯示用；rush_return_at 為 null 時無意義）
            "ALTER TABLE drivers ADD COLUMN makeup_used_at DATETIME",   # #3 補班一班用一次：用過補班的時間（上線/新班長時清）；有值＝這班已用過、按鈕暗掉
            "ALTER TABLE drivers ADD COLUMN became_leader_at DATETIME",  # #3 這位司機「當上班長」的時間 → 判「當班/前一班班長」補班資格
            "ALTER TABLE drivers ADD COLUMN pending_makeup_comp INTEGER DEFAULT 0",  # E 補班到期但當下忙(空N/衝趟)→ 標延後,消耗後補發空N
            "ALTER TABLE drivers ADD COLUMN makeup_shift_start DATETIME",  # 班長補班所屬整點班次：用來分前一班/當班補班優先層
            "CREATE TABLE IF NOT EXISTS leader_shifts (id INTEGER PRIMARY KEY AUTOINCREMENT, driver_id TEXT NOT NULL, started_at DATETIME NOT NULL, ended_at DATETIME, shift_start DATETIME NOT NULL, created_at DATETIME NOT NULL)",
            "CREATE INDEX IF NOT EXISTS idx_leader_shifts_driver ON leader_shifts(driver_id, started_at)",
            "CREATE INDEX IF NOT EXISTS idx_leader_shifts_open ON leader_shifts(ended_at)",
            "CREATE TABLE IF NOT EXISTS leader_shift_rewards (id INTEGER PRIMARY KEY AUTOINCREMENT, shift_start DATETIME NOT NULL UNIQUE, driver_id TEXT NOT NULL, kind TEXT NOT NULL, order_id TEXT, status TEXT NOT NULL DEFAULT 'issued', minutes INTEGER NOT NULL DEFAULT 0, reason TEXT, created_at DATETIME NOT NULL, issued_at DATETIME)",
            "CREATE INDEX IF NOT EXISTS idx_leader_rewards_driver ON leader_shift_rewards(driver_id, status, shift_start)",
            "ALTER TABLE calls ADD COLUMN duration_seconds INTEGER",    # 通話秒數（結束時鎖定；舊資料可由 started/ended 推估）
            "ALTER TABLE calls ADD COLUMN ai_mode TEXT DEFAULT 'dispatch'",  # listen=旁聽 / dispatch=接聽派車 / manual=人工
            "ALTER TABLE calls ADD COLUMN billing_status TEXT DEFAULT 'billable'",  # billable / free / waived / invalid
            "ALTER TABLE dispatch_orders ADD COLUMN broadcast_at DATETIME",
            "ALTER TABLE dispatch_orders ADD COLUMN updated_at DATETIME",
            "ALTER TABLE dispatch_orders ADD COLUMN dispatched_by TEXT",      # 派這張單的派車班長 id（分潤用；null=系統自動仲裁）
            "ALTER TABLE dispatch_orders ADD COLUMN batch_id TEXT",           # 無線電叫 N 台：同一批 N 張單共用一個 batch_id（整批一起仲裁）
            "ALTER TABLE dispatch_orders ADD COLUMN lead_credit_at DATETIME", # 班長派單分潤鎖定時間（派出+接單當下；再派/完成都不影響）
            "ALTER TABLE dispatch_orders ADD COLUMN fee_at DATETIME",         # 派遣費發生時間（派出+接單當下鎖定；再派不退）
            "ALTER TABLE dispatch_orders ADD COLUMN callback_queued_at DATETIME",  # 班長押回撥但線忙->排隊;sweep_callback_queue 線路空了自動撥
            "ALTER TABLE dispatch_orders ADD COLUMN fee_driver_id TEXT",      # 該趟派遣費由哪位司機負擔（第一個接單者）
            "ALTER TABLE dispatch_orders ADD COLUMN source TEXT DEFAULT 'ai'",  # 來源：ai/line→可再派；radio（班長無線電）→不可再派
            "ALTER TABLE dispatch_orders ADD COLUMN cancel_reason TEXT",       # 取消原因:invalid(建單壓無效)/deleted(班長刪單)/overflow_expired(溢單過期)/cleared/assign_failed
            "ALTER TABLE dispatch_orders ADD COLUMN cancelled_by TEXT",        # 取消操作者 driver id（system=自動 / admin=一鍵清）
            "ALTER TABLE dispatch_orders ADD COLUMN dropoff_lat REAL",        # 完成載客時下車點緯度
            "ALTER TABLE dispatch_orders ADD COLUMN dropoff_lng REAL",        # 下車點經度
            "ALTER TABLE dispatch_orders ADD COLUMN dropoff_address TEXT",    # 反查的下車地址
            "ALTER TABLE dispatch_orders ADD COLUMN dropoff_at DATETIME",     # 下車時間
            "ALTER TABLE dispatch_orders ADD COLUMN payment_type TEXT DEFAULT 'cash'",   # LINE/手動叫車付款方式：cash/card
            "ALTER TABLE dispatch_orders ADD COLUMN line_user_id TEXT",                  # LINE 使用者 id（推播用）
            "ALTER TABLE dispatch_orders ADD COLUMN line_notified_at DATETIME",          # 已推播車到通知的時間（防重複）
            "ALTER TABLE dispatch_orders ADD COLUMN pickup_lat REAL",                    # 上車點緯度（LINE GPS 或手動輸入）
            "ALTER TABLE dispatch_orders ADD COLUMN pickup_lng REAL",                    # 上車點經度
            "ALTER TABLE dispatch_orders ADD COLUMN overflow_at DATETIME",                # #7 流標進溢單池的時間（旗標：承接後仍留池中，完成才消失）
            "ALTER TABLE dispatch_orders ADD COLUMN line_asked_at DATETIME",              # LINE 溢單滿5分「主動推播問等不等」的時間（一單問一次）
            "ALTER TABLE dispatch_orders ADD COLUMN line_wait INTEGER DEFAULT 0",         # LINE 客人選「繼續等」=1 → 留在溢單池、不被逾時自動作廢
            "ALTER TABLE drivers ADD COLUMN phone TEXT",                                 # 司機手機（LINE 叫車「打給司機」用）
            "ALTER TABLE drivers ADD COLUMN card_reader_id TEXT",                        # 敬老刷卡機登入碼（jinti 平台；6碼短碼或長 token，原樣存）
            "ALTER TABLE drivers ADD COLUMN company TEXT",                               # 車行（刷卡機所屬）
            "ALTER TABLE reservations ADD COLUMN order_id TEXT",                          # 預約自動派車：連到的廣播單
            "ALTER TABLE reservations ADD COLUMN attempt INTEGER DEFAULT 0",              # 已派幾次（1=首派 2=重派）
            "ALTER TABLE reservations ADD COLUMN next_at DATETIME",                       # 下次排程動作時間（重派/溢單判斷）
            "ALTER TABLE line_users ADD COLUMN verified INTEGER DEFAULT 0",               # LINE 客人手機已驗證(未接來電驗證)
            "ALTER TABLE line_users ADD COLUMN verify_phone TEXT",                        # 待驗證/已驗證的手機(原樣)
            "ALTER TABLE line_users ADD COLUMN verify_norm TEXT",                         # 比對用:末9碼正規化
            "ALTER TABLE dispatch_orders ADD COLUMN pickup_changed INTEGER DEFAULT 0",    # LINE 客人改上車點計數(免費再派判斷,reassign 之後補)
            "ALTER TABLE dispatch_orders ADD COLUMN callback_at DATETIME",                # 沒車自動回撥已外撥的時間(旗標：一單只撥一次)
            "ALTER TABLE dispatch_orders ADD COLUMN callback_state TEXT",                 # #3 AI回撥狀態: calling(回撥中)/answered(接通,結案)/noanswer(沒接,單留著)
            "ALTER TABLE dispatch_orders ADD COLUMN callback_mode TEXT",                  # #3 回撥發起者: manual(班長,20分沒處理自動刪)/auto(無班長自動,10分自動刪)
            "ALTER TABLE dispatch_orders ADD COLUMN claim_rush INTEGER DEFAULT 0",        # 衝趟+不計費單:接了變衝趟(保排班順位)
            "ALTER TABLE dispatch_orders ADD COLUMN no_fee INTEGER DEFAULT 0",            # 衝趟+不計費單:不記派遣費
            "ALTER TABLE dispatch_orders ADD COLUMN tip INTEGER DEFAULT 0",               # LINE 預約小費（司機在預約池/廣播看得到，激勵接單）
            "ALTER TABLE reservations ADD COLUMN lat REAL",                               # 預約上車點緯度（LINE 預約 GPS）
            "ALTER TABLE reservations ADD COLUMN lng REAL",                               # 預約上車點經度
            "ALTER TABLE reservations ADD COLUMN tip INTEGER DEFAULT 0",                  # 預約小費
            "ALTER TABLE reservations ADD COLUMN line_user_id TEXT",                      # LINE 預約客人 id（派車後推播車到通知）
            "ALTER TABLE reservations ADD COLUMN phone TEXT",                             # LINE 預約客人手機（司機聯絡）
            # 派遣費流水帳：每次有人接到單就記一筆(空趟才標退)。取代「fee_driver_id 單欄位只算第一人」→ 再派重得標各算一筆
            "CREATE TABLE IF NOT EXISTS dispatch_fee_log (id INTEGER PRIMARY KEY AUTOINCREMENT, order_id TEXT, driver_id TEXT, at DATETIME, voided_at DATETIME)",
            "CREATE INDEX IF NOT EXISTS idx_fee_log_driver ON dispatch_fee_log(driver_id, voided_at)",
            # 一次性 backfill 既有已收費單(冪等：NOT IN 已記過的)，免切流水帳後歷史派遣費歸零
            "INSERT INTO dispatch_fee_log (order_id, driver_id, at) SELECT id, fee_driver_id, fee_at FROM dispatch_orders WHERE fee_driver_id IS NOT NULL AND fee_at IS NOT NULL AND id NOT IN (SELECT order_id FROM dispatch_fee_log)",
            # 🎯 旁聽辨識 QA + 教 AI（2026-06-25）：信心值/逐字稿/班長標記 + 校正學習庫 + 錄音綁單
            "ALTER TABLE dispatch_orders ADD COLUMN ai_confidence INTEGER",                 # 旁聽抽取自評信心 0-100（null=非旁聽單）
            "ALTER TABLE dispatch_orders ADD COLUMN ai_transcript TEXT",                    # 旁聽整段逐字稿（校正時看 AI 聽到什麼）
            "ALTER TABLE dispatch_orders ADD COLUMN flagged_inaccurate INTEGER DEFAULT 0",  # 班長按「辨識不準」→ 進待校正清單
            "CREATE TABLE IF NOT EXISTS extraction_corrections (id INTEGER PRIMARY KEY AUTOINCREMENT, order_id TEXT, transcript TEXT, ai_guess TEXT, correct_address TEXT, created_at DATETIME)",  # 教 AI：人工校正範例（抽取時當 few-shot 餵回 prompt）
            "ALTER TABLE extraction_corrections ADD COLUMN corrected_by TEXT",       # 哪個帳號做了人工修正
            "ALTER TABLE extraction_corrections ADD COLUMN corrected_by_name TEXT",  # 修正者顯示名稱（班長/管理員）
            "ALTER TABLE extraction_corrections ADD COLUMN corrected_via TEXT",      # 修正來源：qa / edit_pickup / open_signup
            "CREATE TABLE IF NOT EXISTS call_recordings (id INTEGER PRIMARY KEY AUTOINCREMENT, call_id TEXT, wav_file TEXT, transcript TEXT, created_at DATETIME)",  # 錄音綁單：每段話 WAV 對 call_id（校正清單可播）
            "ALTER TABLE call_recordings ADD COLUMN landmark_reviewed_at DATETIME",  # 地標庫整理：聽過沒問題後隱藏該錄音
            "ALTER TABLE call_recordings ADD COLUMN landmark_reviewed_by TEXT",
            "CREATE INDEX IF NOT EXISTS idx_call_rec ON call_recordings(call_id)",
            "CREATE INDEX IF NOT EXISTS idx_call_rec_landmark_review ON call_recordings(landmark_reviewed_at, created_at)",
            "ALTER TABLE landmarks ADD COLUMN auto_created INTEGER NOT NULL DEFAULT 0",
            "ALTER TABLE landmarks ADD COLUMN import_source TEXT",
            "ALTER TABLE landmarks ADD COLUMN latest_audio_at DATETIME",
            "ALTER TABLE landmarks ADD COLUMN latest_audio_recording_id INTEGER",
            "ALTER TABLE landmarks ADD COLUMN review_hidden_at DATETIME",
            "ALTER TABLE landmarks ADD COLUMN review_hidden_by TEXT",
            "ALTER TABLE landmarks ADD COLUMN lat REAL",
            "ALTER TABLE landmarks ADD COLUMN lng REAL",
            "ALTER TABLE landmarks ADD COLUMN area TEXT",
            "ALTER TABLE landmarks ADD COLUMN external_id TEXT",
            "CREATE INDEX IF NOT EXISTS idx_landmarks_review ON landmarks(active, review_hidden_at, latest_audio_at)",
            "CREATE INDEX IF NOT EXISTS idx_landmarks_external ON landmarks(import_source, external_id)",
            "ALTER TABLE dispatch_orders ADD COLUMN note TEXT",                              # LINE 客人叫車後加的備註（司機端顯示）
            "ALTER TABLE dispatch_orders ADD COLUMN urged_at DATETIME",                       # 客人催車/重複來電時間(給司機與班長提示)
            "ALTER TABLE dispatch_orders ADD COLUMN chase_addon_at DATETIME",                 # 班長已處理本次催車提示(只催車/追加派車)，新催車會重開
            # 🧓 敬老紀錄原生化（2026-06-27）：派車端原生記敬老/愛心趟。elder_native=司機走原生(1)還是維持 jinti iframe(0)；現有全部0、新司機 add_driver 設1。
            "ALTER TABLE drivers ADD COLUMN elder_native INTEGER NOT NULL DEFAULT 0",
            "ALTER TABLE drivers ADD COLUMN nav_enabled INTEGER NOT NULL DEFAULT 0",
            "CREATE TABLE IF NOT EXISTS elder_trips (id TEXT PRIMARY KEY, driver_id TEXT NOT NULL, year INTEGER NOT NULL, month INTEGER NOT NULL, seq_in_month INTEGER NOT NULL, trip_date TEXT, pickup_time TEXT, dropoff_time TEXT, category TEXT NOT NULL, pickup_address TEXT, pickup_place TEXT, pickup_lat REAL, pickup_lon REAL, pickup_source TEXT, dropoff_address TEXT, dropoff_place TEXT, dropoff_lat REAL, dropoff_lon REAL, dropoff_source TEXT, stopovers TEXT, fare INTEGER, note TEXT, client_id TEXT, status TEXT NOT NULL DEFAULT 'OK', created_at DATETIME NOT NULL, updated_at DATETIME, UNIQUE(driver_id, year, month, seq_in_month))",
            "CREATE INDEX IF NOT EXISTS idx_elder_trips_dym ON elder_trips(driver_id, year, month)",
            "CREATE INDEX IF NOT EXISTS idx_elder_trips_client ON elder_trips(client_id)",
            "CREATE TABLE IF NOT EXISTS elder_filing (year INTEGER NOT NULL, month INTEGER NOT NULL, generated_at DATETIME, data TEXT, PRIMARY KEY(year, month))",
        ]:
            try:
                conn.execute(stmt)
            except sqlite3.OperationalError as e:
                if "duplicate column" not in str(e).lower():
                    raise   # #5 非「欄位已存在」= 真的出錯 → 明確拋出，別默默漏欄位

        conn.execute("CREATE TABLE IF NOT EXISTS api_usage (kind TEXT NOT NULL, day TEXT NOT NULL, count INTEGER DEFAULT 0, PRIMARY KEY(kind, day))")  # Google API 用量追蹤(LINE/geocode)
        conn.execute("CREATE TABLE IF NOT EXISTS api_usage_hourly (kind TEXT NOT NULL, day TEXT NOT NULL, hour TEXT NOT NULL, count INTEGER DEFAULT 0, PRIMARY KEY(kind, day, hour))")  # 用量細到每小時(成本頁小時查詢)
        # 索引（2026-06-19 加）：feed/後台/報表常查欄位，隨資料長大仍快。CREATE…IF NOT EXISTS，冪等。
        for stmt in [
            "CREATE INDEX IF NOT EXISTS idx_trips_driver_created ON trips(driver_id, created_at)",  # driver_stats 每次 feed 都 SUM trips
            "CREATE INDEX IF NOT EXISTS idx_trips_order ON trips(order_id)",
            "CREATE INDEX IF NOT EXISTS idx_orders_status_bcast ON dispatch_orders(status, broadcast_at)",
            "CREATE INDEX IF NOT EXISTS idx_orders_assigned_status ON dispatch_orders(assigned_driver_id, status)",
            "CREATE INDEX IF NOT EXISTS idx_orders_overflow_status ON dispatch_orders(overflow_at, status)",
            "CREATE INDEX IF NOT EXISTS idx_orders_batch ON dispatch_orders(batch_id)",
            "CREATE INDEX IF NOT EXISTS idx_signups_driver ON signups(driver_id)",
            "CREATE INDEX IF NOT EXISTS idx_drivers_online_state ON drivers(is_online, state)",
            "CREATE INDEX IF NOT EXISTS idx_round_decided ON round_results(decided_at)",
            "CREATE INDEX IF NOT EXISTS idx_auth_sessions_driver ON auth_sessions(driver_id)",
            "CREATE INDEX IF NOT EXISTS idx_auth_sessions_expires ON auth_sessions(expires_at)",
            "ALTER TABLE auth_sessions ADD COLUMN kind TEXT NOT NULL DEFAULT 'primary'",
            "ALTER TABLE dispatch_orders ADD COLUMN taker_type TEXT",
            "ALTER TABLE dispatch_orders ADD COLUMN external_taker_id TEXT",
            "ALTER TABLE dispatch_orders ADD COLUMN go_claimed_at DATETIME",
            "CREATE TABLE IF NOT EXISTS external_drivers (id TEXT PRIMARY KEY, name TEXT NOT NULL, code TEXT, phone TEXT, phone_norm TEXT, plate TEXT, plate_norm TEXT, vehicle TEXT, password_hash TEXT, review_status TEXT NOT NULL DEFAULT 'pending', billing_status TEXT NOT NULL DEFAULT 'normal', agreed_terms INTEGER NOT NULL DEFAULT 0, return_count INTEGER NOT NULL DEFAULT 0, no_car_count INTEGER NOT NULL DEFAULT 0, last_login_at DATETIME, last_claim_at DATETIME, last_seen_at DATETIME, active_device TEXT, created_at DATETIME NOT NULL, updated_at DATETIME)",
            "CREATE INDEX IF NOT EXISTS idx_extdrv_plate ON external_drivers(plate_norm)",
            "CREATE INDEX IF NOT EXISTS idx_extdrv_phone ON external_drivers(phone_norm)",
            "CREATE INDEX IF NOT EXISTS idx_extdrv_status ON external_drivers(review_status, billing_status)",
            "CREATE TABLE IF NOT EXISTS go_devices (id TEXT PRIMARY KEY, external_driver_id TEXT NOT NULL, device_token TEXT NOT NULL, user_agent TEXT, is_active INTEGER NOT NULL DEFAULT 1, login_at DATETIME NOT NULL, last_seen_at DATETIME, created_at DATETIME NOT NULL)",
            "CREATE INDEX IF NOT EXISTS idx_godev_drv ON go_devices(external_driver_id, is_active)",
            "CREATE INDEX IF NOT EXISTS idx_godev_token ON go_devices(device_token)",
            "CREATE TABLE IF NOT EXISTS go_claim_log (id INTEGER PRIMARY KEY AUTOINCREMENT, order_id TEXT NOT NULL, external_driver_id TEXT NOT NULL, result TEXT NOT NULL, reason TEXT, at DATETIME NOT NULL)",
            "CREATE INDEX IF NOT EXISTS idx_goclaim_order ON go_claim_log(order_id)",
            "CREATE INDEX IF NOT EXISTS idx_goclaim_drv ON go_claim_log(external_driver_id, at)",
            "CREATE TABLE IF NOT EXISTS go_fees (id INTEGER PRIMARY KEY AUTOINCREMENT, order_id TEXT NOT NULL, external_driver_id TEXT NOT NULL, amount INTEGER NOT NULL DEFAULT 15, at DATETIME NOT NULL, voided_at DATETIME, void_reason TEXT)",
            "CREATE INDEX IF NOT EXISTS idx_gofees_drv ON go_fees(external_driver_id, voided_at)",
            "CREATE INDEX IF NOT EXISTS idx_gofees_order ON go_fees(order_id)",
            "CREATE TABLE IF NOT EXISTS go_events (id INTEGER PRIMARY KEY AUTOINCREMENT, order_id TEXT, external_driver_id TEXT NOT NULL, kind TEXT NOT NULL, detail TEXT, at DATETIME NOT NULL)",
            "CREATE INDEX IF NOT EXISTS idx_goevt_order ON go_events(order_id)",
            "CREATE INDEX IF NOT EXISTS idx_goevt_drv ON go_events(external_driver_id, at)",
            "CREATE INDEX IF NOT EXISTS idx_orders_go_taker ON dispatch_orders(taker_type, external_taker_id, status)",
            "CREATE INDEX IF NOT EXISTS idx_calls_caller_started ON calls(caller_number, started_at)",
            "CREATE INDEX IF NOT EXISTS idx_calls_started_day ON calls(substr(started_at,1,10))",
            "CREATE INDEX IF NOT EXISTS idx_calls_started_month ON calls(substr(started_at,1,7))",
            "CREATE INDEX IF NOT EXISTS idx_orders_call_created ON dispatch_orders(call_id, created_at)",
            "CREATE INDEX IF NOT EXISTS idx_orders_status_cancel_created ON dispatch_orders(status, cancel_reason, created_at)",
            "CREATE INDEX IF NOT EXISTS idx_orders_fee_at ON dispatch_orders(fee_at)",
            "CREATE INDEX IF NOT EXISTS idx_orders_lead_credit_at ON dispatch_orders(lead_credit_at)",
            "CREATE INDEX IF NOT EXISTS idx_fee_log_void_at ON dispatch_fee_log(voided_at, at)",
            "ALTER TABLE error_reports ADD COLUMN first_at DATETIME",
            "ALTER TABLE error_reports ADD COLUMN last_at DATETIME",
            "ALTER TABLE error_reports ADD COLUMN occurrences INTEGER NOT NULL DEFAULT 1",
            "ALTER TABLE error_reports ADD COLUMN context_json TEXT",
            "CREATE INDEX IF NOT EXISTS idx_error_reports_open ON error_reports(resolved, kind, created_at)",
            "CREATE INDEX IF NOT EXISTS idx_error_reports_order ON error_reports(order_id, kind, resolved)",
            "CREATE TABLE IF NOT EXISTS dispatch_action_logs (id INTEGER PRIMARY KEY AUTOINCREMENT, action TEXT NOT NULL, driver_id TEXT, order_id TEXT, ok INTEGER NOT NULL DEFAULT 0, reason TEXT, context_json TEXT, created_at DATETIME NOT NULL DEFAULT (datetime('now','localtime')))",
            "CREATE INDEX IF NOT EXISTS idx_dispatch_action_order ON dispatch_action_logs(order_id, action, created_at)",
            "CREATE INDEX IF NOT EXISTS idx_dispatch_action_driver ON dispatch_action_logs(driver_id, action, created_at)",
        ]:
            try:
                conn.execute(stmt)
            except sqlite3.OperationalError:
                pass

        # #5 版本化遷移框架（2026-06-19）：未來 schema 變更寫進 _MIGRATIONS，
        # 會「依序套用 + 記錄版本 + 失敗即拋（不 swallow）」。上面的 CREATE/ALTER 維持冪等 baseline。
        conn.execute("CREATE TABLE IF NOT EXISTS schema_migrations ("
                     "version INTEGER PRIMARY KEY, name TEXT, applied_at DATETIME NOT NULL)")
        _MIGRATIONS = [
            # (version, name, [sql, ...]) ← 例：(1, "add foo", ["ALTER TABLE bar ADD COLUMN foo TEXT"])
        ]
        _applied = {r[0] for r in conn.execute("SELECT version FROM schema_migrations").fetchall()}
        for _ver, _name, _stmts in _MIGRATIONS:
            if _ver in _applied:
                continue
            for _s in _stmts:
                conn.execute(_s)   # 失敗直接拋 → 明確知道遷移壞在哪，不會默默跑過
            conn.execute("INSERT INTO schema_migrations(version,name,applied_at) VALUES(?,?,?)",
                         (_ver, _name, _now()))
            print(f"[migrate] applied #{_ver} {_name}", flush=True)

        # Seed landmark library from places.json once, then let admins maintain DB rows.
        try:
            if conn.execute("SELECT COUNT(*) FROM landmarks").fetchone()[0] == 0:
                data = json.loads((Path(__file__).parent / "places.json").read_text(encoding="utf-8"))
                src = data.get("landmarks", []) if isinstance(data, dict) else data
                now_lm = _now()
                for p in src:
                    if not isinstance(p, dict):
                        continue
                    lm_name = (p.get("name") or "").strip()
                    if not lm_name:
                        continue
                    aliases = "\n".join(
                        str(a).strip() for a in (p.get("aliases") or []) if str(a).strip()
                    )
                    conn.execute(
                        "INSERT INTO landmarks (name, aliases, address, active, note, created_at, updated_at) "
                        "VALUES (?,?,?,?,?,?,?)",
                        (lm_name, aliases, "", 1, "places.json import", now_lm, now_lm),
                    )
        except Exception as e:
            print(f"[landmarks] seed skipped: {e}", flush=True)

        conn.execute(
            """UPDATE drivers
               SET role = CASE
                   WHEN is_leader=1 THEN '班長'
                   WHEN is_admin=1 AND can_dispatch=1 THEN '工程師'
                   WHEN is_admin=1 THEN '股東'
                   ELSE '司機'
               END
               WHERE role IS NULL OR role='' OR role='值班人員'"""
        )

        # #7 溢單池 backfill：現有流標單（needs_human_review）補 overflow_at，改版後仍留在池子裡（只動 NULL，冪等）
        conn.execute(
            "UPDATE dispatch_orders SET overflow_at=COALESCE(updated_at,created_at) "
            "WHERE status='needs_human_review' AND overflow_at IS NULL"
        )

        # 種子司機（代號，不放真實身分）
        if conn.execute("SELECT COUNT(*) FROM drivers").fetchone()[0] == 0:
            now = _now()
            seed = [
                ("d1", "01 車", "AKD-3721", "排班中", 1),
                ("d2", "02 車", "BNV-5588", "排班中", 0),
                ("d3", "03 車", "KEB-8090", "排班中", 0),  # 班長
                ("d4", "04 車", "RBC-1234", "排班中", 0),
                ("d5", "05 車", "MED-6677", "出班",   0),
                ("d6", "06 車", "TXG-2468", "出班",   0),
            ]
            for i, (did, name, plate, state, leader) in enumerate(seed):
                conn.execute(
                    """INSERT INTO drivers (id,name,plate,state,is_online,online_since,
                       queue_at,dispatched_at,is_leader,created_at)
                       VALUES (?,?,?,?,1,?,?,?,?,?)""",
                    (did, name, plate, state, now,
                     f"{now}-{i:02d}" if state == "排班中" else None,
                     f"{now}-{i:02d}" if state == "出班" else None,
                     leader, now),
                )
            # 設 03 車為班長（先清掉其他人，確保同時只有一位班長）
            conn.execute("UPDATE drivers SET is_leader=0")
            conn.execute("UPDATE drivers SET is_leader=1 WHERE id='d3'")
            # demo：評價 + 歷史完成派遣趟 + 再派次數 + 散佈在花蓮的座標（讓地圖看得到多台車；
            # 真實 GPS 會覆蓋開著 App 那台司機自己的座標）
            for did, rating, done, reassign, lat, lng in [
                ("d1", 4.9, 128, 1, 23.9876, 121.6015),
                ("d2", 4.7, 96, 3, 23.9760, 121.6042),
                ("d3", 5.0, 210, 0, 23.9935, 121.6090),
                ("d4", 4.8, 74, 2, 24.0020, 121.6022),
                ("d5", 4.6, 53, 4, 23.9690, 121.5952),
                ("d6", 4.9, 145, 1, 24.0098, 121.6105),
            ]:
                conn.execute(
                    "UPDATE drivers SET rating=?, dispatch_done=?, reassign_count=?, lat=?, lng=?, loc_at=? WHERE id=?",
                    (rating, done, reassign, lat, lng, now, did))
            # demo 預設權限：班長 03 車兼派車+管理員權限
            conn.execute("UPDATE drivers SET can_dispatch=1, is_admin=1 WHERE id='d3'")
            # 純管理員（老闆）帳號：帳號 admin、不是實體車（is_online=0 不上地圖），只進後台
            conn.execute(
                """INSERT OR IGNORE INTO drivers (id,name,plate,state,is_online,is_admin,can_dispatch,created_at)
                   VALUES ('boss','老闆','admin','下馬',0,1,1,?)""", (now,))

        # 種子預約（假資料）已移除：先前每次重啟若預約表為空就會重塞 3 筆假預約 → 看起來「自己增生」。
        # 正式上線不要假預約；要展示就由司機端「新增預約」手動加。


# ──────────────────────────────────────────────────────────
# Calls / Orders (AI 流程用)
# ──────────────────────────────────────────────────────────
_BAD_CALLER_IDS = {"", "0", "unknown", "anonymous", "private", "restricted", "unavailable", "none", "null", "ht813"}


def normalize_caller_number(caller_number: str | None) -> str | None:
    """Normalize real caller IDs; device names/placeholders become None."""
    raw = (caller_number or "").strip()
    if not raw:
        return None
    compact = re.sub(r"[\s\-()]", "", raw)
    low = compact.lower()
    if low in _BAD_CALLER_IDS or re.fullmatch(r"ht\d+", low):
        return None
    digits = re.sub(r"\D", "", compact)
    if len(digits) < 5:
        return None
    return compact


def _caller_digits(caller_number: str | None) -> str:
    return re.sub(r"\D", "", caller_number or "")


def is_complete_caller_number(caller_number: str | None) -> bool:
    """True for complete Taiwan mobile/landline caller IDs we trust as recovery sources."""
    digits = _caller_digits(caller_number)
    return bool(
        re.fullmatch(r"09\d{8}", digits)
        or re.fullmatch(r"0[2-8]\d{7,8}", digits)
    )


def recover_caller_number(compact: str | None, conn=None) -> str | None:
    """Recover CID values with missing leading digits by unique historical suffix match."""
    if not compact:
        return compact
    digits = _caller_digits(compact)
    if not digits:
        return compact
    if is_complete_caller_number(digits):
        return compact
    # Hualien local 8xxxxxx-style numbers should be completed as 03xxxxxxx elsewhere,
    # not matched against mobile suffixes.
    if re.fullmatch(r"8\d{5,7}", digits):
        return compact
    if len(digits) < 6:
        return compact
    with _use_conn(conn) as c:
        rows = c.execute(
            "SELECT DISTINCT caller_number FROM calls "
            "WHERE caller_number LIKE '0%' "
            "AND LENGTH(caller_number) BETWEEN 9 AND 10 "
            "AND caller_number LIKE '%' || ?",
            (digits,),
        ).fetchall()
    matches = sorted({
        str(r["caller_number"]).strip()
        for r in rows
        if r["caller_number"]
        and is_complete_caller_number(str(r["caller_number"]).strip())
        and _caller_digits(str(r["caller_number"]).strip()).endswith(digits)
    })
    if len(matches) == 1:
        print(f"[CID-RECOVER] {compact} -> {matches[0]}")
        return matches[0]
    return compact


def _should_replace_caller_number(old: str | None, new: str | None) -> bool:
    if not new:
        return False
    if not old:
        return True
    if old == new:
        return False
    if is_complete_caller_number(old):
        return False
    return is_complete_caller_number(new)


def save_call(call_id: str, caller_number: str | None = None):
    caller_number = normalize_caller_number(caller_number)
    with _conn() as conn:
        if caller_number:
            caller_number = recover_caller_number(caller_number, conn)
        now = _now()
        existing = conn.execute("SELECT caller_number FROM calls WHERE id=?", (call_id,)).fetchone()
        if existing:
            old = normalize_caller_number(existing["caller_number"])
            if _should_replace_caller_number(old, caller_number):
                conn.execute("UPDATE calls SET caller_number=? WHERE id=?", (caller_number, call_id))
            return
        conn.execute(
            "INSERT INTO calls (id,caller_number,started_at,created_at,status) VALUES (?,?,?,?,'active')",
            (call_id, caller_number, now, now),
        )


def order_accepted(order_id: str) -> bool:
    """訂單是否已有司機得標（status='dispatched'）。偏遠聚落「線上等司機接」用。"""
    with _conn() as conn:
        r = conn.execute("SELECT status FROM dispatch_orders WHERE id=?", (order_id,)).fetchone()
    return bool(r and r["status"] == "dispatched")


def leader_on_duty(conn=None) -> bool:
    """目前有沒有在班班長 = is_leader=1 且 is_online=1(旗標離線也保留,故要加 is_online)。#7 無班長自動化用。"""
    with _use_conn(conn) as conn:
        n = conn.execute("SELECT COUNT(*) FROM drivers WHERE is_leader=1 AND is_online=1").fetchone()[0]
    return n > 0


def save_order(call_id: str, order_data: dict) -> str:
    """AI 建單。回傳 order_id。
    - 一般單 → 'pending_leader'（待班長開報名；旁聽期把關，班長確認/改地址後才廣播）。
    - 偏遠聚落單（remote）→ 'broadcasting'（直接廣播、線上等司機接，流程不變）。"""
    now = _now()
    order_id = str(uuid.uuid4())
    transcript_json = json.dumps(order_data.get("transcript", []), ensure_ascii=False)
    if order_data.get("remote") or order_data.get("auto") or get_setting("auto_dispatch", "0") == "1" or (get_setting("auto_when_no_leader", "1") == "1" and not leader_on_duty()):   # remote/auto/auto_dispatch;或 #7「無班長時段」自動廣播跳過班長確認
        status, bcast = "broadcasting", now
    else:
        status, bcast = "pending_leader", None   # 等班長開報名才設 broadcast_at（模式2旁聽建單走這條）
    with _conn() as conn:
        # 修「AI 一通電話重複建單」: 掛斷時 create_incoming_call_order(或早建催車)可能已先建一張佔位單。
        # AI 事後才轉出地址呼叫本函式時,同 call_id 只要已有任何單就不再新增第二張；未派出的單才補地址。
        _exist = conn.execute(
            "SELECT id,status FROM dispatch_orders WHERE call_id=? "
            "ORDER BY CASE WHEN status IN ('pending_leader','broadcasting','needs_human_review') THEN 0 "
            "WHEN status='dispatched' THEN 1 ELSE 2 END, created_at LIMIT 1",
            (call_id,),
        ).fetchone()
        if _exist:
            order_id = _exist["id"]
            if _exist["status"] in ("pending_leader", "broadcasting", "needs_human_review"):
                conn.execute(
                    "UPDATE dispatch_orders SET pickup_normalized=COALESCE(?, pickup_normalized), "
                    "destination_normalized=COALESCE(?, destination_normalized), updated_at=? WHERE id=?",
                    (order_data.get("pickup"), order_data.get("destination"), now, order_id),
                )
            else:
                print(
                    f"[DEDUP-HARD] save_order 擋掉晚到 AI 建單 call={call_id} "
                    f"existing={order_id[:8]} status={_exist['status']} pickup={order_data.get('pickup')!r}"
                )
        else:
            _act = _find_chase_source_order(conn, call_id)
            if _act:
                _mark_existing_chase(conn, _act, now)
                order_id = _act["id"]
                print(
                    f"[DEDUP-CHASE] save_order 擋掉晚到 AI 建單 call={call_id} "
                    f"existing={order_id[:8]} status={_act['status']} pickup={order_data.get('pickup')!r}"
                )
            else:
                # 原子去重:同 call_id 只要「已有任何單」(被退/已派/已完成/剛建)就不再 INSERT 第二張。
                # INSERT...SELECT...WHERE NOT EXISTS 讓「檢查+建立」同一句原子完成,關掉先查再建之間的競態/可見性空窗(班長回報去重仍失效的真兇)。
                cur = conn.execute(
                    "INSERT INTO dispatch_orders (id,call_id,pickup_normalized,destination_normalized,status,broadcast_at,created_at,updated_at) "
                    "SELECT ?,?,?,?,?,?,?,? WHERE NOT EXISTS (SELECT 1 FROM dispatch_orders WHERE call_id=?)",
                    (order_id, call_id, order_data.get("pickup"), order_data.get("destination"), status, bcast, now, now, call_id),
                )
                if not cur.rowcount:
                    _e = conn.execute("SELECT id FROM dispatch_orders WHERE call_id=? ORDER BY created_at DESC LIMIT 1", (call_id,)).fetchone()
                    if _e:
                        order_id = _e["id"]
                    print(f"[DEDUP] save_order 擋掉重複建單 call={call_id} pickup={order_data.get('pickup')!r}")
        conn.execute(
            "UPDATE calls SET status='completed', ended_at=?, transcript_text=?, "
            "duration_seconds=MAX(1, CAST((julianday(?) - julianday(started_at)) * 86400 AS INTEGER)) WHERE id=?",
            (now, transcript_json, now, call_id),
        )
        # 常客地址：把「這號碼 → 這上車點」記一筆累計（排除無線電佔位地址）
        _cnr = conn.execute("SELECT caller_number FROM calls WHERE id=?", (call_id,)).fetchone()
        _cn = normalize_caller_number(_cnr["caller_number"] if _cnr else None)
        _pk = order_data.get("pickup")
        if _cn and _pk and "聽無線電" not in _pk:
            conn.execute(
                "INSERT INTO caller_history (caller_number,pickup,count,last_at) VALUES (?,?,1,?) "
                "ON CONFLICT(caller_number,pickup) DO UPDATE SET count=count+1, last_at=excluded.last_at",
                (str(_cn).strip(), str(_pk).strip(), now))
        _upsert_landmark_candidate(conn, _pk, address=_pk, call_id=call_id, source="ai_order")
    return order_id


def record_caller_pickup(caller_number: str, pickup: str):
    """手動補記一筆常客地址（caller_number → pickup），累計次數。"""
    caller_number = normalize_caller_number(caller_number)
    if not caller_number or not pickup:
        return
    with _conn() as conn:
        conn.execute(
            "INSERT INTO caller_history (caller_number,pickup,count,last_at) VALUES (?,?,1,?) "
            "ON CONFLICT(caller_number,pickup) DO UPDATE SET count=count+1, last_at=excluded.last_at",
            (str(caller_number).strip(), str(pickup).strip(), _now()))


def get_caller_history(caller_number: str | None, limit: int = 5, conn=None) -> list[dict]:
    """此號碼最常/最近叫的上車點 [{pickup,count,last_at}]，常用的排前面（常客快速派 / 班長核對 AI 抽的地址）。"""
    caller_number = normalize_caller_number(caller_number)
    if not caller_number:
        return []
    with _use_conn(conn) as conn:
        rows = conn.execute(
            "SELECT pickup, count, last_at FROM caller_history WHERE caller_number=? "
            "ORDER BY count DESC, last_at DESC LIMIT ?",
            (str(caller_number).strip(), int(limit))).fetchall()
    return [dict(r) for r in rows]


def _decode_days(raw: str | None) -> list[str]:
    try:
        val = json.loads(raw or "[]")
        return val if isinstance(val, list) else []
    except Exception:
        return []


def list_frequent_customers(limit: int = 200, q: str | None = None) -> dict:
    """Back-office frequent customer list built from successful recent rides."""
    limit = max(1, min(int(limit or 200), 500))
    q = (q or "").strip()
    where = ""
    params: list = []
    if q:
        like = f"%{q}%"
        where = (
            "WHERE fc.caller_number LIKE ? OR EXISTS ("
            "SELECT 1 FROM frequent_customer_rides fr "
            "WHERE fr.caller_number=fc.caller_number "
            "AND (fr.pickup LIKE ? OR COALESCE(fr.dropoff,'') LIKE ?))"
        )
        params.extend([like, like, like])
    with _conn() as conn:
        total = conn.execute("SELECT COUNT(*) FROM frequent_customers").fetchone()[0]
        stats = conn.execute(
            "SELECT COUNT(*) phones, COALESCE(SUM(ride_count),0) rides, "
            "MIN(source_window_start) window_start, MAX(source_window_end) window_end, "
            "MAX(updated_at) updated_at FROM frequent_customers"
        ).fetchone()
        rows = conn.execute(
            "SELECT * FROM frequent_customers fc "
            f"{where} "
            "ORDER BY active_days DESC, ride_count DESC, last_order_at DESC, caller_number "
            "LIMIT ?",
            (*params, limit),
        ).fetchall()
        items: list[dict] = []
        for r in rows:
            d = dict(r)
            d["days"] = _decode_days(d.get("days"))
            d["routes"] = [dict(x) for x in conn.execute(
                "SELECT pickup, dropoff, ride_count, first_order_at, last_order_at "
                "FROM frequent_customer_routes WHERE caller_number=? "
                "ORDER BY ride_count DESC, last_order_at DESC LIMIT 5",
                (d["caller_number"],),
            ).fetchall()]
            items.append(d)
    return {"items": items, "total": total, "stats": dict(stats) if stats else {}}


def get_frequent_customer_detail(caller_number: str, limit: int = 100) -> dict | None:
    caller_number = normalize_caller_number(caller_number)
    if not caller_number:
        return None
    limit = max(1, min(int(limit or 100), 300))
    with _conn() as conn:
        c = conn.execute(
            "SELECT * FROM frequent_customers WHERE caller_number=?",
            (caller_number,),
        ).fetchone()
        if not c:
            return None
        customer = dict(c)
        customer["days"] = _decode_days(customer.get("days"))
        rides = [dict(r) for r in conn.execute(
            "SELECT * FROM frequent_customer_rides WHERE caller_number=? "
            "ORDER BY order_at DESC LIMIT ?",
            (caller_number, limit),
        ).fetchall()]
        routes = [dict(r) for r in conn.execute(
            "SELECT pickup, dropoff, ride_count, first_order_at, last_order_at, last_order_id, sample_order_times "
            "FROM frequent_customer_routes WHERE caller_number=? "
            "ORDER BY ride_count DESC, last_order_at DESC LIMIT 50",
            (caller_number,),
        ).fetchall()]
        for r in routes:
            r["sample_order_times"] = _decode_days(r.get("sample_order_times"))
    return {"customer": customer, "rides": rides, "routes": routes}


def get_pending_leader_orders(conn=None) -> list[dict]:
    """待班長開報名的單（AI 抓到、還沒放給司機搶）。班長端顯示，可改地址 / 可退單。"""
    with _use_conn(conn) as conn:
        rows = conn.execute(
            """SELECT o.*, c.caller_number FROM dispatch_orders o
               LEFT JOIN calls c ON o.call_id=c.id
               WHERE o.status='pending_leader' ORDER BY o.created_at""").fetchall()
    return _apply_landmark_display_to_orders([dict(r) for r in rows])


def open_signup(order_id: str, pickup: str | None = None, needed: int = 1) -> bool:
    """班長按「開啟報名」：待班長單 → 廣播中（司機開始可搶）。可順手把地址改正。
    needed>1（客人要 N 台車）：原單為第 1 台，另開 needed-1 張同地址、同來電號碼的廣播單，各自找司機。"""
    now = _now()
    try:
        needed = max(1, min(int(needed or 1), 10))
    except (TypeError, ValueError):
        needed = 1
    with _conn() as conn:
        o = conn.execute("SELECT status, call_id, pickup_normalized FROM dispatch_orders WHERE id=?", (order_id,)).fetchone()
        if not o or o["status"] != "pending_leader":
            return False
        pk = pickup.strip() if (pickup and pickup.strip()) else (o["pickup_normalized"] or "")
        if pk:
            conn.execute("UPDATE dispatch_orders SET pickup_normalized=? WHERE id=?", (pk, order_id))
        cur = conn.execute(
            "UPDATE dispatch_orders SET status='broadcasting', broadcast_at=?, updated_at=? "
            "WHERE id=? AND status='pending_leader'",
            (now, now, order_id),
        )
        if cur.rowcount <= 0:
            return False
        # 客人要多台車：另開 needed-1 張同地址、同來電號碼（共用 call_id）的廣播單。
        # ⚠️ 綁同一個 batch_id → 整批一起仲裁（arbitrate_batch），報名者一次配 N 台；
        #    否則各單獨立仲裁，而前端只顯示第一張、司機只報得到第一張 → 只中 1 台、其餘全流標進溢單池。
        batch_id = ("rb-" + uuid.uuid4().hex[:12]) if needed > 1 else None
        if batch_id:
            conn.execute("UPDATE dispatch_orders SET batch_id=? WHERE id=?", (batch_id, order_id))
        for _ in range(needed - 1):
            conn.execute(
                "INSERT INTO dispatch_orders (id,call_id,pickup_normalized,status,broadcast_at,created_at,updated_at,source,batch_id) "
                "VALUES (?,?,?, 'broadcasting', ?, ?, ?, 'phone', ?)",
                (str(uuid.uuid4()), o["call_id"], pk, now, now, now, batch_id),
            )
        return True


def reject_pending(order_id: str, by: str | None = None) -> bool:
    """班長退單：待班長單 → 取消（地址錯/不派）。記 cancel_reason='invalid'。"""
    now = _now()
    with _conn() as conn:
        cur = conn.execute(
            "UPDATE dispatch_orders SET status='cancelled', cancel_reason='invalid', cancelled_by=?, updated_at=? "
            "WHERE id=? AND status='pending_leader'",
            (by, now, order_id),
        )
        return cur.rowcount > 0


def create_manual_order(pickup: str, destination: str | None = None,
                         caller_number: str | None = None) -> str:
    """調度員 / demo 手動建單 → 廣播。demo 會給一組隨機來電號碼，接單後可顯示客人電話。"""
    import random
    now = _now()
    order_id = str(uuid.uuid4())
    call_id = "demo-" + uuid.uuid4().hex[:10]
    if not caller_number:
        caller_number = "09" + "".join(random.choice("0123456789") for _ in range(8))
    else:
        caller_number = normalize_caller_number(caller_number)
    with _conn() as conn:
        conn.execute(
            "INSERT INTO calls (id,caller_number,started_at,created_at,status) VALUES (?,?,?,?,'completed')",
            (call_id, caller_number, now, now),
        )
        conn.execute(
            """INSERT INTO dispatch_orders
               (id,call_id,pickup_normalized,destination_normalized,status,broadcast_at,created_at,updated_at)
               VALUES (?,?,?,?,'broadcasting',?,?,?)""",
            (order_id, call_id, pickup, destination, now, now, now),
        )
    return order_id


# 相容舊呼叫：AI 建單後不再「指定單一司機」，而是廣播。保留函式避免 import 失敗。
def offer_to_next_driver(order_id: str):
    return None


# ──────────────────────────────────────────────────────────
# 三層優先佇列：仲裁
# ──────────────────────────────────────────────────────────
def _tier_key(d: sqlite3.Row):
    """回傳 (tier, 時間戳) 供排序。tier 越小越優先。
    優先序：空N ＞ 前一班班長補班 ＞ 當班班長補班 ＞ 排班N ＞ 出班N。
    衝趟 rush_kind='rush' 不算補班，照排班順位(queue_at)在排班N層競爭。"""
    _mk = ("rush_kind" in d.keys()) and d["rush_kind"] == "makeup" and d["rush_return_at"]
    if d["comp_at"]:
        return (0, d["comp_at"])           # 空N
    if _mk:
        ms = d["makeup_shift_start"] if "makeup_shift_start" in d.keys() else None
        tier = 1 if ms and ms < _current_leader_shift_key() else 2
        return (tier, d["queue_at"] or d["rush_return_at"] or d["dispatched_at"] or "")   # 補班：分前班/當班，層內仍照原排班順位
    if d["state"] == "排班中":
        return (3, d["queue_at"] or "")    # 排班N（含衝趟：照排班順位競爭）
    if d["state"] == "出班":
        return (4, d["dispatched_at"] or "")  # 出班N
    return (9, "")                          # 下馬等不參與


def _record_round(conn, round_id: str, needed: int, winners: list, participants: list, now: str):
    """記一筆派車回合結果（給司機端通知＋語音）。
    winners=[{id,name,pickup}]、participants=[driver_id]。filled=len(winners)。"""
    conn.execute(
        "INSERT OR REPLACE INTO round_results(round_id,needed,filled,winners,participants,decided_at) "
        "VALUES (?,?,?,?,?,?)",
        (round_id, needed, len(winners),
         json.dumps(winners, ensure_ascii=False), json.dumps(participants, ensure_ascii=False), now))
    conn.execute("DELETE FROM round_results WHERE decided_at < ?",
                 ((datetime.now() - timedelta(hours=1)).isoformat(),))   # 順手清舊的


def arbitrate(order_id: str) -> dict | None:
    """在報名者中依三層優先序選出得標者，派發訂單。回傳得標司機 dict 或 None。"""
    with _conn() as conn:
        order = conn.execute(
            "SELECT * FROM dispatch_orders WHERE id=? AND status='broadcasting' AND COALESCE(callback_state,'') != 'calling'", (order_id,)
        ).fetchone()
        if not order:
            return None
        rows = conn.execute(
            """SELECT d.* FROM signups s JOIN drivers d ON s.driver_id=d.id
               WHERE s.order_id=? AND d.is_online=1 AND d.state!='下馬'
               AND d.carry_order_id IS NULL""",
            (order_id,),
        ).fetchall()
        # E2 統一「最多 2 趟」：只要手上不到 2 趟(carry_order_id 空)都能競標。
        #   衝趟/補班(state='排班中' + rush_return_at)→ _tier_key 用保留的 queue_at 排 → 保順位競爭。
        #   一般出班(1 趟)→ _tier_key 用 dispatched_at 排。手上已 2 趟(有 carry)→ 上面 WHERE 排除。
        if not rows:
            return None
        winner = sorted(rows, key=_tier_key)[0]
        now = _now()
        # 原子搶單：只有還在 broadcasting 才搶得到 → 防「web sweep + AI handler(asterisk_handler:210) 兩程序同時仲裁同一單」雙派、雙記派遣費
        claimed = conn.execute(
            "UPDATE dispatch_orders SET status='dispatched', assigned_driver_id=?, "
            "fee_at=COALESCE(fee_at, ?), fee_driver_id=COALESCE(fee_driver_id, ?), "
            "lead_credit_at=COALESCE(lead_credit_at, ?), updated_at=? WHERE id=? AND status='broadcasting' AND COALESCE(callback_state,'') != 'calling'",
            (winner["id"], now, winner["id"], now, now, order_id),
        )
        if claimed.rowcount == 0:
            return None   # 已被另一個 sweep/程序搶走 → 不重複派、不重複記費
        if order["no_fee"]:
            conn.execute("UPDATE dispatch_orders SET fee_at=NULL, fee_driver_id=NULL, lead_credit_at=NULL WHERE id=?", (order_id,))   # 不計費單:退掉claim剛記的費
        else:
            _log_dispatch_fee(conn, order_id, winner["id"], now)   # 接到單→記一筆派遣費（搶到才記）
        if winner["state"] == "出班" or winner["rush_return_at"]:
            # 已有 1 趟（出班載客中 / 衝趟·補班保順位中）搶到下一單 → 當背娃娃掛身上，狀態與排班順位都不動
            if order["claim_rush"]:
                conn.execute(
                    "UPDATE drivers SET carry_order_id=?, carry_rush_return_at=COALESCE(queue_at, rush_return_at, ?), carry_rush_kind='rush' WHERE id=?",
                    (order_id, now, winner["id"]),
                )
            else:
                conn.execute(
                    "UPDATE drivers SET carry_order_id=?, carry_rush_return_at=NULL, carry_rush_kind=NULL WHERE id=?",
                    (order_id, winner["id"]),
                )
            conn.execute("DELETE FROM signups WHERE driver_id=? AND order_id<>?", (winner["id"], order_id))
        elif order["claim_rush"]:
            # 衝趟+不計費單:純排班中得標 → 保留排班順位(衝趟不洗班),完成回原順位
            conn.execute(
                "UPDATE drivers SET state='排班中', dispatched_at=?, comp_at=NULL, rush_return_at=COALESCE(queue_at, ?), rush_kind='rush' WHERE id=?",
                (now, now, winner["id"]),
            )
        else:
            # 純排班中（手上 0 趟）得標 → 變出班，用掉這一輪（清空排班/補償順位）
            conn.execute(
                "UPDATE drivers SET state='出班', dispatched_at=?, queue_at=NULL, comp_at=NULL WHERE id=?",
                (now, winner["id"]),
            )
        conn.execute("UPDATE drivers SET last_active_at=? WHERE id=?", (now, winner["id"]))  # 出車活動
        # 記回合結果（在刪 signups 前抓參與者）→ 司機端跳通知＋語音。一般單需要 1 台。
        parts = [r["driver_id"] for r in conn.execute(
            "SELECT driver_id FROM signups WHERE order_id=?", (order_id,)).fetchall()]
        _record_round(conn, order_id, 1,
                      [{"id": winner["id"], "name": winner["name"], "pickup": order["pickup_normalized"]}],
                      parts, now)
        conn.execute("DELETE FROM signups WHERE order_id=?", (order_id,))
        return dict(winner)


def arbitrate_batch(batch_id: str):
    """無線電叫 N 台：整批一起仲裁。把全批報名者（跨整批的報名）依三層優先序排序，
    取前 K 名分配給 K 張還在廣播的單（K=剩餘台數）→ 一次配出 N 台。
    報名人數不足 → 多出來的單轉調度員（needs_human_review）。"""
    now = _now()
    with _conn() as conn:
        orders = [r["id"] for r in conn.execute(
            "SELECT id FROM dispatch_orders WHERE batch_id=? AND status='broadcasting' AND COALESCE(callback_state,'') != 'calling' ORDER BY created_at",
            (batch_id,)).fetchall()]
        if not orders:
            return
        qm = ",".join("?" * len(orders))
        # 跨整批的報名者（去重）
        rows = conn.execute(
            f"""SELECT DISTINCT d.* FROM signups s JOIN drivers d ON s.driver_id=d.id
                WHERE s.order_id IN ({qm}) AND d.is_online=1 AND d.state!='下馬'
                AND d.carry_order_id IS NULL""",
            orders).fetchall()
        reporters = sorted((dict(r) for r in rows), key=_tier_key)
        # 整批報名者（記回合結果用，要在刪 signups 前抓）
        batch_parts = [r["driver_id"] for r in conn.execute(
            f"SELECT DISTINCT driver_id FROM signups WHERE order_id IN ({qm})", orders).fetchall()]
        winners = []
        oi = 0
        for drv in reporters:
            if oi >= len(orders):
                break
            if drv["state"] == "出班" and drv["carry_order_id"]:
                continue  # 已有揹娃娃，不能再塞
            oid = orders[oi]
            _of = conn.execute("SELECT claim_rush, no_fee FROM dispatch_orders WHERE id=?", (oid,)).fetchone()
            if drv["state"] == "出班":
                if _of and _of["claim_rush"]:
                    conn.execute(
                        "UPDATE drivers SET carry_order_id=?, carry_rush_return_at=COALESCE(queue_at, rush_return_at, ?), carry_rush_kind='rush' WHERE id=?",
                        (oid, now, drv["id"]),
                    )
                else:
                    conn.execute(
                        "UPDATE drivers SET carry_order_id=?, carry_rush_return_at=NULL, carry_rush_kind=NULL WHERE id=?",
                        (oid, drv["id"]),
                    )
                conn.execute("DELETE FROM signups WHERE driver_id=? AND order_id<>?", (drv["id"], oid))
            elif _of and _of["claim_rush"]:
                conn.execute(
                    "UPDATE drivers SET state='排班中', dispatched_at=?, comp_at=NULL, rush_return_at=COALESCE(queue_at, ?), rush_kind='rush' WHERE id=?",
                    (now, now, drv["id"]))
            else:
                conn.execute(
                    "UPDATE drivers SET state='出班', dispatched_at=?, queue_at=NULL, comp_at=NULL WHERE id=?",
                    (now, drv["id"]))
            conn.execute("UPDATE drivers SET last_active_at=? WHERE id=?", (now, drv["id"]))  # 出車活動
            conn.execute(
                "UPDATE dispatch_orders SET status='dispatched', assigned_driver_id=?, "
                "fee_at=COALESCE(fee_at, ?), fee_driver_id=COALESCE(fee_driver_id, ?), "
                "lead_credit_at=COALESCE(lead_credit_at, ?), updated_at=? WHERE id=?",
                (drv["id"], now, drv["id"], now, now, oid))
            if _of and _of["no_fee"]:
                conn.execute("UPDATE dispatch_orders SET fee_at=NULL, fee_driver_id=NULL, lead_credit_at=NULL WHERE id=?", (oid,))
            else:
                _log_dispatch_fee(conn, oid, drv["id"], now)   # 接到單→記一筆派遣費
            pk = conn.execute("SELECT pickup_normalized FROM dispatch_orders WHERE id=?", (oid,)).fetchone()
            winners.append({"id": drv["id"], "name": drv["name"], "pickup": pk["pickup_normalized"] if pk else None})
            oi += 1
        conn.execute(f"DELETE FROM signups WHERE order_id IN ({qm})", orders)
        # 報名不足，剩下的單轉調度員處理
        for j in range(oi, len(orders)):
            conn.execute(
                "UPDATE dispatch_orders SET status='needs_human_review', overflow_at=COALESCE(overflow_at,?), updated_at=? WHERE id=? AND status='broadcasting'",
                (now, now, orders[j]))
        # 整批記一筆回合結果：需要 len(orders) 台、成功 len(winners) 台（缺 M=需要-成功）→ 每位得標者都收到、缺車通知沒報名的人
        _record_round(conn, batch_id, len(orders), winners, batch_parts, now)


def sweep_expired_broadcasts():
    """惰性仲裁：把廣播超過視窗的訂單仲裁掉。前端輪詢時呼叫。
    一般單：單張仲裁；無線電批次（batch_id）：整批一起仲裁，一次配 N 台。"""
    cutoff = datetime.now().timestamp() - get_broadcast_window()
    with _conn() as conn:
        rows = [dict(r) for r in conn.execute(
            "SELECT id, broadcast_at, batch_id FROM dispatch_orders WHERE status='broadcasting'").fetchall()]
    done_batches = set()
    for r in rows:
        try:
            ts = datetime.fromisoformat(r["broadcast_at"]).timestamp()
        except Exception:
            ts = 0
        if ts > cutoff:
            continue
        bid = r.get("batch_id")
        if bid:
            if bid in done_batches:
                continue
            done_batches.add(bid)
            arbitrate_batch(bid)
            continue
        with _conn() as conn:
            has = conn.execute("SELECT COUNT(*) c FROM signups WHERE order_id=?", (r["id"],)).fetchone()["c"]
        if has:
            arbitrate(r["id"])
        else:
            # 無人報名（流標）→ 轉調度員 + 記流標回合（全線跳「此次任務無人報名，徵求勇士一名」）
            with _conn() as conn:
                now = _now()
                # 預約自動派車的單仍在重派階段(attempt<2) → 不進溢單池、維持廣播，交給 sweep_reservations 重派/最終溢單
                if conn.execute("SELECT 1 FROM reservations WHERE order_id=? AND status='dispatching' AND COALESCE(attempt,0)<2",
                                (r["id"],)).fetchone():
                    continue
                conn.execute(
                    "UPDATE dispatch_orders SET status='needs_human_review', overflow_at=COALESCE(overflow_at,?), updated_at=? WHERE id=? AND status='broadcasting'",
                    (now, now, r["id"]),
                )
                _record_round(conn, r["id"], 1, [], [], now)


def get_test_mode() -> bool:
    return get_setting("test_mode", "0") == "1"


def set_test_mode(on) -> dict:
    """測試模式總開關:ON=建單即自動派(auto_dispatch=1)+溢單10分自動刪;OFF=正常(等班長確認、溢單20分)。"""
    on = bool(on)
    set_setting("test_mode", "1" if on else "0")
    set_setting("auto_dispatch", "1" if on else "0")
    set_setting("overflow_cancel_min", "10" if on else "20")
    return {"on": on, "auto_dispatch": "1" if on else "0", "overflow_cancel_min": "10" if on else "20"}


def _fxo_line_busy() -> bool:
    """FXO(ht813)單線是否真的在通話。排除卡在 h(掛斷handler)的殭屍 channel(FXO 不偵測對方掛斷會殘留死通道->誤判忙線)。"""
    import subprocess
    try:
        out = subprocess.run(["sudo", "asterisk", "-rx", "core show channels concise"],
                             timeout=8, capture_output=True, text=True).stdout
    except Exception:
        return False
    for ln in out.splitlines():
        if not ln.startswith("PJSIP/ht813"):
            continue
        parts = ln.split("!")
        if len(parts) > 2 and parts[2] == "h":
            continue
        return True
    return False


def _dial_num(num) -> str:
    """AI 回撥從花蓮本地線(ht813)撥出用:花蓮本地市話(03開頭)去掉區碼再撥(本地撥本地不帶03);
    手機(09)、外縣市長途(02/04/07…)保留全碼。只認得數字。"""
    d = "".join(ch for ch in str(num or "") if ch.isdigit())
    if d.startswith("03") and len(d) >= 8:   # 03 + 本地市話 → 去區碼(例 038xxxxxx → 8xxxxxx)
        return d[2:]
    return d


def _local_landline_03(num) -> str:
    """顯示用:花蓮本地市話(8開頭、6-8碼、非0開頭)補上區碼03 → 038xxxxxx,司機手機才直撥得通。
    手機(09)、已含區碼(0開頭)不動。"""
    s = str(num or "").strip()
    d = "".join(ch for ch in s if ch.isdigit())
    if re.fullmatch(r"8\d{5,7}", d):
        return "03" + s
    return s


def sweep_callback_queue():
    """回撥佇列:押回撥但線忙->排隊(callback_queued_at)。線路一空就撥(每輪最多1通避免搶線);撥完標 callback_at、清佇列。"""
    import subprocess
    with _conn() as conn:
        rows = [dict(r) for r in conn.execute(
            "SELECT o.id AS id, c.caller_number AS num FROM dispatch_orders o LEFT JOIN calls c ON c.id=o.call_id "
            "WHERE o.callback_queued_at IS NOT NULL AND o.callback_at IS NULL ORDER BY o.callback_queued_at ASC LIMIT 1").fetchall()]
    if not rows:
        return
    if _fxo_line_busy():
        return
    o = rows[0]
    num = (o.get("num") or "").strip()
    if not num:
        with _conn() as conn:
            conn.execute("UPDATE dispatch_orders SET callback_queued_at=NULL WHERE id=?", (o["id"],))
        return
    try:
        subprocess.run(["sudo", "asterisk", "-rx", f"channel originate PJSIP/{_dial_num(num)}@ht813 extension s@callback-nocar"],
                       timeout=12, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    except Exception as e:
        print(f"[CB-QUEUE] originate fail {num}: {e}")
        return
    with _conn() as conn:
        conn.execute("UPDATE dispatch_orders SET callback_at=?, callback_queued_at=NULL WHERE id=?", (_now(), o["id"]))
    print(f"[CB-QUEUE] line free -> auto callback {num}")


def _cb_originate(num: str) -> None:
    """撥 AI 回撥給客人。優先用 call file(WaitTime:15 → 響滿 15 秒沒接就自動放棄、清空電話線);
    寫檔/搬檔任何失敗 → 退回原本 channel originate(電信商預設鈴時),確保至少撥得出去、不 regression。
    (app 以 deploy-user 跑、有 NOPASSWD sudo;spool 屬 asterisk,故 sudo 寫 tmp→chown→原子 mv 進 outgoing。)"""
    import subprocess, uuid as _uuid
    dn = _dial_num(num)   # #1 花蓮本地市話去區碼(038xxxxxx→8xxxxxx)才撥得通;手機/外縣市保留
    content = (f"Channel: PJSIP/{dn}@ht813\n"
               "WaitTime: 15\nMaxRetries: 0\nRetryTime: 5\n"
               "Context: callback-nocar\nExtension: s\nPriority: 1\n")
    fn = f"cb_{_uuid.uuid4().hex[:12]}.call"
    tmp, dst = f"/var/spool/asterisk/tmp/{fn}", f"/var/spool/asterisk/outgoing/{fn}"
    try:
        subprocess.run(["sudo", "tee", tmp], input=content.encode(), timeout=6, check=True,
                       stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        subprocess.run(["sudo", "chown", "asterisk:asterisk", tmp], timeout=6, check=True,
                       stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        subprocess.run(["sudo", "mv", tmp, dst], timeout=6, check=True,
                       stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        return
    except Exception as e:
        print(f"[CB] call-file fail \u2192 fallback CLI originate: {e}")
        subprocess.run(["sudo", "asterisk", "-rx", f"channel originate PJSIP/{dn}@ht813 extension s@callback-nocar"],
                       timeout=12, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)


def manual_callback(order_id: str) -> dict:
    """班長手動回撥:線路空->立刻撥;線路忙(真通話,排除殭屍死通道)->排隊,sweep_callback_queue 線路一空自動撥。
    #3 壓 AI 回撥 → 單標『回撥中(calling)』留在池子裡，不立刻作廢。
       接通(dialplan CURL callback-result answered)→ 結案作廢；15秒沒接(sweep_callback_timeout)→ 標 noanswer、單留著，
       這樣客人打來催車時看得到『幾點幾分 AI 回撥過、客人沒接』。"""
    with _conn() as conn:
        row = conn.execute(
            "SELECT c.caller_number AS num FROM dispatch_orders o LEFT JOIN calls c ON c.id=o.call_id WHERE o.id=?",
            (order_id,)).fetchone()
    num = ((row["num"] if row else None) or "").strip()
    if not num:
        return {"ok": False, "error": "這張單沒有客人號碼(無線電叫車不能回撥)"}
    digits = "".join(ch for ch in num if ch.isdigit())
    if not ((num.startswith("0") and len(digits) >= 8) or re.fullmatch(r"8\d{5,7}", digits)):   # 花蓮本地市話(8開頭6-8碼、無區碼)也可回撥
        return {"ok": False, "error": "號碼格式不正常"}
    # #3 不再立刻作廢：標『回撥中』留在池子裡。接通→結案；15秒沒接→標沒接、單留著。
    with _conn() as conn:
        conn.execute("UPDATE dispatch_orders SET callback_state='calling', callback_mode='manual', callback_queued_at=NULL, callback_at=NULL, updated_at=? "
                     "WHERE id=? AND status IN ('needs_human_review','broadcasting','pending_leader')", (_now(), order_id))
    if _fxo_line_busy():
        with _conn() as conn:
            conn.execute("UPDATE dispatch_orders SET callback_queued_at=? WHERE id=? AND callback_at IS NULL", (_now(), order_id))
        print(f"[MANUAL-CB] line busy -> queued {num}")
        return {"ok": True, "queued": True, "num": num}
    try:
        _cb_originate(num)   # #3 call file WaitTime:15 → 響15秒沒接自動放棄清線;失敗自動退回 CLI originate
    except Exception as e:
        with _conn() as conn:
            conn.execute("UPDATE dispatch_orders SET callback_state=NULL WHERE id=?", (order_id,))
        return {"ok": False, "error": f"撥出失敗: {e}"}
    with _conn() as conn:
        conn.execute("UPDATE dispatch_orders SET callback_at=?, callback_queued_at=NULL WHERE id=?", (_now(), order_id))
    print(f"[MANUAL-CB] line free -> dialed {num}")
    return {"ok": True, "queued": False, "num": num}


def callback_mark(result: str, num: str | None = None) -> dict:
    """dialplan/前端回報 AI 回撥結果。answered=客人接通→結案(單消失);noanswer=沒接→標記、單留著。
    單線路,對象=最近一張『回撥中且已外撥(calling+callback_at)』的單;有帶號碼就優先對號。"""
    now = _now()
    with _conn() as conn:
        row = None
        if num:
            digits = "".join(ch for ch in str(num) if ch.isdigit())[-8:]
            if digits:
                row = conn.execute(
                    "SELECT o.id FROM dispatch_orders o LEFT JOIN calls c ON c.id=o.call_id "
                    "WHERE o.callback_state='calling' AND o.callback_at IS NOT NULL "
                    "AND replace(replace(c.caller_number,'-',''),' ','') LIKE ? "
                    "ORDER BY o.callback_at DESC LIMIT 1", ('%' + digits,)).fetchone()
        if not row:
            row = conn.execute(
                "SELECT id FROM dispatch_orders WHERE callback_state='calling' AND callback_at IS NOT NULL "
                "ORDER BY callback_at DESC LIMIT 1").fetchone()
        if not row:
            return {"ok": False, "error": "no calling order"}
        oid = row["id"]
        if result == "answered":
            conn.execute("UPDATE dispatch_orders SET callback_state='answered', status='cancelled', "
                         "cancel_reason='callback_answered', cancelled_by='ai', updated_at=? WHERE id=?", (now, oid))
        else:
            conn.execute("UPDATE dispatch_orders SET callback_state='noanswer', updated_at=? WHERE id=?", (now, oid))
    print(f"[CB-RESULT] {result} -> {oid}")
    return {"ok": True, "order_id": oid, "result": result}


def sweep_callback_timeout(ring_sec: int = 18):
    """安全網:AI 回撥已外撥(calling+callback_at)但超過 ring_sec 秒仍沒收到接通回報 → 判定客人沒接(noanswer),單留著。
    避免 dialplan CURL 沒送達時卡在『回撥中』。"""
    cutoff = (datetime.now() - timedelta(seconds=ring_sec)).isoformat()
    with _conn() as conn:
        conn.execute("UPDATE dispatch_orders SET callback_state='noanswer', updated_at=? "
                     "WHERE callback_state='calling' AND callback_at IS NOT NULL AND callback_at <= ?",
                     (_now(), cutoff))


def sweep_callback_autodelete():
    """#3 回撥完保險刪單：AI 回撥過(callback_at 有值)但一直沒人處理的單,過視窗自動作廢、從溢單池消失。
    manual(班長手動)=20分、auto(無班長自動)=10分,皆從 callback_at 起算;接通的(answered→已 cancelled)不受影響。
    視窗可後台調 callback_del_manual_min / callback_del_auto_min(設 0 = 該模式不自動刪)。"""
    try:
        man_min = int(get_setting("callback_del_manual_min", "10") or "10")
        auto_min = int(get_setting("callback_del_auto_min", "10") or "10")
    except (TypeError, ValueError):
        man_min, auto_min = 10, 10
    now_ts = datetime.now().timestamp()
    with _conn() as conn:
        for mode, mins in (("manual", man_min), ("auto", auto_min)):
            if mins <= 0:
                continue
            cutoff = datetime.fromtimestamp(now_ts - mins * 60).isoformat()
            cur = conn.execute(
                "UPDATE dispatch_orders SET status='cancelled', cancel_reason='callback_autodelete', cancelled_by='system', updated_at=? "
                "WHERE status='needs_human_review' AND callback_mode=? AND callback_at IS NOT NULL AND callback_at < ?",
                (_now(), mode, cutoff))
            if cur.rowcount:
                print(f"[CB-AUTODEL] {mode} x{cur.rowcount}")


def sweep_nocar_callbacks():
    """沒車自動回撥：訂單流標進溢單池、過了 N 分（無班長301秒 / 否則預設8分）還沒人接
    → #3 自動外撥客人(AI說沒車)、單標『回撥中(auto)』留在池子(不立刻作廢);
      接通→結案、響15秒沒接→sweep 標 noanswer、回撥完10分沒處理→sweep_callback_autodelete 自動刪。惰性、_maybe_sweep 觸發。
    安全閘：① nocar_callback='1' 才動（預設關）② callback_at 一單一次 ③ 等滿 N 分才撥、太舊(>40分)不撥
            ④ 號碼長相檢查 ⑤ 每輪最多 5 通。撥出複用 sip_listen 同招；語音走 [callback-nocar]→:8191。"""
    _no_leader = not leader_on_duty()   # #7 無班長時段自動啟用回撥
    if get_setting("nocar_callback", "0") != "1" and not _no_leader:
        return
    import subprocess
    wait_min = int(get_setting("nocar_callback_min", "8") or "8")   # 溢單滿幾分還沒人接才回撥（後台可調）
    now_ts = datetime.now().timestamp()
    ready_before = now_ts - (int(get_setting("noleader_callback_sec", "301") or "301") if _no_leader else wait_min * 60)   # #7 無班長:301秒(可後台調);否則 nocar_callback_min 分
    too_old_before = now_ts - 40 * 60            # 太舊不撥（避免翻歷史單）
    with _conn() as conn:
        rows = [dict(r) for r in conn.execute(
            "SELECT o.id AS id, o.overflow_at AS ofa, c.caller_number AS num "
            "FROM dispatch_orders o JOIN calls c ON c.id = o.call_id "
            "WHERE o.status='needs_human_review' AND o.overflow_at IS NOT NULL AND o.callback_at IS NULL "
            "  AND o.line_user_id IS NULL "   # #4 LINE 叫車不走電話回撥（改走 LINE 推播問等不等，見 sweep_line_nocar_ask）
            "  AND c.caller_number IS NOT NULL AND c.caller_number != '' "
            "ORDER BY o.overflow_at ASC LIMIT 5").fetchall()]
    for r in rows:
        oid = r["id"]
        num = (r["num"] or "").strip()
        try:
            ofa_ts = datetime.fromisoformat(r["ofa"]).timestamp()
        except Exception:
            continue
        if ofa_ts > ready_before:        # 還沒等滿 N 分（衝趟獎勵期還在徵人）→ 先放著、下一輪再看
            continue
        digits = "".join(ch for ch in num if ch.isdigit())
        ok_num = (num.startswith("0") and len(digits) >= 8) or bool(re.fullmatch(r"8\d{5,7}", digits))   # 花蓮本地市話(8開頭6-8碼)也回撥
        # 先搶占 callback_at（防同一單被連撥兩次）+ 標成『回撥中(auto)』；並發沒搶到 / 已不在池 → 跳過
        with _conn() as conn:
            claim = conn.execute("UPDATE dispatch_orders SET callback_at=?, callback_state='calling', callback_mode='auto' "
                                 "WHERE id=? AND callback_at IS NULL AND status='needs_human_review'", (_now(), oid))
        if claim.rowcount == 0:
            continue                      # 別的 sweep 已搶占 / 已不在池 → 不重複撥
        if ofa_ts < too_old_before or not ok_num:
            with _conn() as conn:         # 太舊 / 號碼怪：不撥,清回撥旗標(退回一般溢單過期邏輯);callback_at 留著防重試
                conn.execute("UPDATE dispatch_orders SET callback_state=NULL, callback_mode=NULL WHERE id=?", (oid,))
            continue
        # #3 無班長自動回撥：跟班長手動一樣走狀態機,不立刻作廢。留單標『回撥中』,接通→結案、
        #    響15秒沒接→sweep_callback_timeout 標 noanswer、回撥完10分沒處理→sweep_callback_autodelete 自動刪。
        try:
            _cb_originate(num)            # call file WaitTime:15,失敗自動退回 CLI originate
            print(f"[NOCAR-CB] 無人接 → 自動回撥(留單) {num} order={oid[:8]}")
        except Exception as e:
            with _conn() as conn:
                conn.execute("UPDATE dispatch_orders SET callback_state=NULL, callback_mode=NULL, callback_at=NULL WHERE id=?", (oid,))
            print(f"[NOCAR-CB] 撥出失敗 {num}: {e}")


def sweep_line_nocar_ask(wait_sec: int = 300, limit: int = 5) -> list:
    """#4 LINE 叫車溢單滿 wait_sec 秒（預設 5 分）沒人接 → 回傳「該主動 LINE 推播問客人要不要繼續等」的單。
    原子搶占 line_asked_at 防重複問；實際推播由呼叫端（main._maybe_sweep）用 line_client.push_sync 送。回 [{id, uid, pickup}]。"""
    cutoff = datetime.fromtimestamp(datetime.now().timestamp() - wait_sec).isoformat()
    out = []
    with _conn() as conn:
        rows = [dict(r) for r in conn.execute(
            "SELECT id, line_user_id AS uid, pickup_normalized AS pickup FROM dispatch_orders "
            "WHERE status='needs_human_review' AND overflow_at IS NOT NULL AND overflow_at < ? "
            "  AND line_user_id IS NOT NULL AND line_user_id != '' AND line_asked_at IS NULL "
            "ORDER BY overflow_at ASC LIMIT ?", (cutoff, limit)).fetchall()]
        for r in rows:
            claim = conn.execute("UPDATE dispatch_orders SET line_asked_at=? WHERE id=? AND line_asked_at IS NULL",
                                 (_now(), r["id"]))
            if claim.rowcount:   # 搶到才推（並發 sweep 只有一個問到）
                out.append(r)
    return out


def line_order_wait(order_id: str) -> bool:
    """#4 LINE 客人選「繼續等」→ 標 line_wait=1（留在溢單池、不被逾時自動作廢）。只動還在池中的單。"""
    if not order_id:
        return False
    with _conn() as conn:
        cur = conn.execute("UPDATE dispatch_orders SET line_wait=1, updated_at=? WHERE id=? AND status='needs_human_review'",
                           (_now(), order_id))
        return cur.rowcount > 0


def line_order_cancel(order_id: str) -> bool:
    """#4 LINE 客人選「不等了」→ 作廢該溢單（篩單）。只動還沒派出去的單。"""
    if not order_id:
        return False
    with _conn() as conn:
        cur = conn.execute(
            "UPDATE dispatch_orders SET status='cancelled', cancel_reason='line_customer_declined', cancelled_by='line', updated_at=? "
            "WHERE id=? AND status IN ('needs_human_review','broadcasting','pending_leader')",
            (_now(), order_id))
        return cur.rowcount > 0


def sweep_expired_overflow():
    """溢單池滿 N 分(預設20)無人接 -> 自動銷單(純作廢不回撥)。overflow_cancel_min=0 關。
    #4：LINE 客人選了「繼續等」(line_wait=1) 的單跳過、不作廢（要等就一直留池）。"""
    wait_min = int(get_setting("overflow_cancel_min", "20") or "20")
    if wait_min <= 0:
        return
    cutoff = datetime.fromtimestamp(datetime.now().timestamp() - wait_min * 60).isoformat()
    with _conn() as conn:
        cur = conn.execute(
            "UPDATE dispatch_orders SET status='cancelled', cancel_reason='overflow_expired', cancelled_by='system', updated_at=? "
            "WHERE status='needs_human_review' AND overflow_at IS NOT NULL AND overflow_at < ? "
            "  AND COALESCE(line_wait,0)=0 AND callback_state IS NULL",
            (_now(), cutoff))
        if cur.rowcount:
            print(f"[OVERFLOW-EXPIRE] x{cur.rowcount}")


def sweep_makeup_comp():
    """班長自動空趟結算。
    鐵則：
    1) 以整點班次帳本 leader_shift_rewards 去重，同一 shift_start 最多一份班長福利。
    2) 該班次已用補班(makeup_*)就不再給自動空趟。
    3) 正班班長在該班次累計滿設定分鐘數(預設40)且過了「班次+2h」才結算。
    4) 當下已有空N或衝趟中就建立 pending，等空下來再發。"""
    now = _now()
    now_dt = datetime.now()
    with _conn() as conn:
        _ensure_current_leader_shift(conn)

        def _comp1():
            m = conn.execute("SELECT MIN(comp_at) m FROM drivers WHERE comp_at IS NOT NULL AND is_online=1").fetchone()["m"]
            if m:
                try:
                    return (datetime.fromisoformat(m) - timedelta(seconds=1)).isoformat()
                except Exception:
                    pass
            return now

        min_minutes = _leader_auto_comp_minutes()
        existing = {r["shift_start"] for r in conn.execute("SELECT shift_start FROM leader_shift_rewards").fetchall()}
        minutes_by_slot = {}
        for r in conn.execute(
            "SELECT s.*, d.is_admin FROM leader_shifts s JOIN drivers d ON d.id=s.driver_id "
            "WHERE COALESCE(d.is_admin,0)=0"
        ).fetchall():
            for key in _leader_slot_keys_for_segment(r["started_at"], r["ended_at"], now_dt):
                slot_dt = _parse_dt(key)
                if not slot_dt or now_dt < slot_dt + timedelta(hours=2):
                    continue
                if key in existing:
                    continue
                mins = _leader_minutes_in_slot(r["started_at"], r["ended_at"], key, now_dt)
                if mins <= 0:
                    continue
                bucket = minutes_by_slot.setdefault(key, {})
                info = bucket.setdefault(r["driver_id"], {"minutes": 0, "touches": False})
                info["minutes"] += mins
                if _leader_segment_touches_slot_boundary(r["started_at"], r["ended_at"], key, now_dt):
                    info["touches"] = True

        for key in sorted(minutes_by_slot):
            if key in existing:
                continue
            qualified = [
                (driver_id, int(info["minutes"]))
                for driver_id, info in minutes_by_slot[key].items()
                if info["minutes"] >= min_minutes and info["touches"]
            ]
            if not qualified:
                continue
            driver_id, mins = max(qualified, key=lambda x: x[1])
            d = conn.execute(
                "SELECT id, is_online, state, comp_at, rush_return_at, rush_kind, carry_order_id FROM drivers WHERE id=?",
                (driver_id,),
            ).fetchone()
            if not d or not d["is_online"]:
                continue
            busy = _driver_makeup_comp_busy(conn, driver_id, d)
            status = "pending" if busy else "issued"
            issued_at = None if busy else now
            cur = conn.execute(
                "INSERT OR IGNORE INTO leader_shift_rewards "
                "(shift_start, driver_id, kind, status, minutes, reason, created_at, issued_at) "
                "VALUES (?,?,'auto_comp',?,?,?,?,?)",
                (key, driver_id, status, int(mins), f"auto_comp_min={min_minutes}", now, issued_at),
            )
            if cur.rowcount == 0:
                continue
            existing.add(key)
            if busy:
                conn.execute("UPDATE drivers SET pending_makeup_comp=1 WHERE id=?", (driver_id,))
                print(f"[MAKEUP-COMP] defer {driver_id[:8]} shift={key} mins={mins}")
            else:
                conn.execute("UPDATE drivers SET comp_at=?, rush_kind='makeup', makeup_shift_start=? WHERE id=?", (_comp1(), key, driver_id))
                print(f"[MAKEUP-COMP] 空1 {driver_id[:8]} shift={key} mins={mins}")

        issued_drivers = set()
        pending = conn.execute(
            "SELECT r.id AS rid, r.driver_id AS driver_id, r.shift_start AS shift_start, "
            "d.is_online, d.state, d.comp_at, d.rush_return_at, d.carry_order_id "
            "FROM leader_shift_rewards r JOIN drivers d ON d.id=r.driver_id "
            "WHERE r.kind='auto_comp' AND r.status='pending' AND d.is_online=1 "
            "ORDER BY r.shift_start ASC"
        ).fetchall()
        for r in pending:
            if r["driver_id"] in issued_drivers:
                continue
            if _driver_makeup_comp_busy(conn, r["driver_id"], r):
                continue
            conn.execute("UPDATE drivers SET comp_at=?, rush_kind='makeup', makeup_shift_start=? WHERE id=?", (_comp1(), r["shift_start"], r["driver_id"]))
            conn.execute("UPDATE leader_shift_rewards SET status='issued', issued_at=? WHERE id=?", (now, r["rid"]))
            if not conn.execute(
                "SELECT 1 FROM leader_shift_rewards WHERE driver_id=? AND kind='auto_comp' AND status='pending' LIMIT 1",
                (r["driver_id"],),
            ).fetchone():
                conn.execute("UPDATE drivers SET pending_makeup_comp=0 WHERE id=?", (r["driver_id"],))
            issued_drivers.add(r["driver_id"])
            print(f"[MAKEUP-COMP] 延後發放空1 {r['driver_id'][:8]} shift={r['shift_start']}")


def sweep_inactive_drivers():
    """閒置踢下線 + 自癒孤兒衝趟旗標。
    ① 自癒:rush_return_at 掛著但名下沒 dispatched 單(某取消/作廢路徑漏清)→ 清掉,不再假顯示衝趟中。
    ② 閒置踢線:線上司機超過 get_inactivity_timeout()(預設 2h)沒出車活動(攔馬/派遣/完成/上線)
       → 自動下線(含出班),先完成手上 dispatched 單(防殭屍)。時間戳缺失者保守不動。可後台 inactivity_timeout_sec 調。"""
    # ① 自癒:清孤兒衝趟旗標
    with _conn() as conn:
        conn.execute(
            "UPDATE drivers SET rush_return_at=NULL, rush_kind=NULL, makeup_shift_start=NULL "
            "WHERE rush_return_at IS NOT NULL AND is_online=1 "
            "AND NOT EXISTS (SELECT 1 FROM dispatch_orders o WHERE o.assigned_driver_id=drivers.id AND o.status='dispatched')"
        )
    # ② 閒置踢下線
    timeout = get_inactivity_timeout()
    cutoff = (datetime.now() - timedelta(seconds=timeout)).isoformat()
    with _conn() as conn:
        ids = [r["id"] for r in conn.execute(
            "SELECT id FROM drivers WHERE is_online=1 AND COALESCE(is_leader,0)=0 AND COALESCE(is_admin,0)=0 "
            "AND COALESCE(last_active_at, online_since) IS NOT NULL "
            "AND COALESCE(last_active_at, online_since) < ?",
            (cutoff,)
        ).fetchall()]
    for did in ids:
        try:
            complete_active_orders(did)
            set_online(did, False)
        except Exception as e:
            print(f"[IDLE-KICK] fail {did}: {e}")
    if ids:
        print(f"[IDLE-KICK] x{len(ids)} (timeout={int(timeout)}s)")


def sweep_reservations(conn=None):
    """預約自動派車排程（惰性、輪詢觸發）：
       · pending 且「預約時間前 10 分」到 → 建廣播單派車（attempt 1）。
       · dispatching：被接走→assigned；到 next_at 還流標→1 分後再廣播一次（attempt 2）；第 2 次流標→溢單池（status=overflow）。
       · 有人報名 → 由 sweep_expired_broadcasts 照常仲裁得標 → 這裡標 assigned。"""
    now_dt = datetime.now()
    now = now_dt.isoformat()
    with _use_conn(conn) as conn:
        # 1) 到「預約時間前 10 分」→ 自動派車（建廣播單）
        for r in conn.execute("SELECT id,name,address,reserve_at,tip,lat,lng,line_user_id,phone FROM reservations WHERE status='pending'").fetchall():
            try:
                if now_dt < datetime.fromisoformat(r["reserve_at"]) - timedelta(minutes=10):
                    continue
            except Exception:
                continue
            oid = str(uuid.uuid4())
            cid = "resv-" + uuid.uuid4().hex[:10]
            caller = normalize_caller_number((r["phone"] or "").strip() or "".join(c for c in (r["name"] or "") if c.isdigit()) or None)   # LINE 預約帶手機；舊資料名稱含電話也帶上來電顯示
            conn.execute("INSERT INTO calls (id,caller_number,started_at,created_at,status) VALUES (?,?,?,?,'completed')",
                         (cid, caller, now, now))
            conn.execute("INSERT INTO dispatch_orders (id,call_id,pickup_normalized,status,broadcast_at,created_at,updated_at,source,tip,line_user_id,pickup_lat,pickup_lng) "
                         "VALUES (?,?,?, 'broadcasting', ?, ?, ?, 'reservation', ?, ?, ?, ?)",
                         (oid, cid, r["address"] or "（預約）", now, now, now, r["tip"] or 0, r["line_user_id"], r["lat"], r["lng"]))
            conn.execute("UPDATE reservations SET status='dispatching', order_id=?, attempt=1, next_at=? WHERE id=?",
                         (oid, (now_dt + timedelta(seconds=60)).isoformat(), r["id"]))
        # 2) dispatching：跟著訂單狀態走
        for r in conn.execute("SELECT id,order_id,attempt,next_at FROM reservations WHERE status='dispatching'").fetchall():
            o = conn.execute("SELECT status FROM dispatch_orders WHERE id=?", (r["order_id"],)).fetchone()
            ost = o["status"] if o else None
            if ost == "dispatched":
                conn.execute("UPDATE reservations SET status='assigned' WHERE id=?", (r["id"],))
                continue
            if (r["attempt"] or 0) >= 2 and ost in ("needs_human_review", None):
                conn.execute("UPDATE reservations SET status='overflow' WHERE id=?", (r["id"],))
                continue
            try:
                if r["next_at"] and now_dt < datetime.fromisoformat(r["next_at"]):
                    continue
            except Exception:
                pass
            if (r["attempt"] or 0) < 2:   # 流標 → 1 分後再廣播一次
                rebroadcast_order(r["order_id"])
                conn.execute("UPDATE reservations SET attempt=2, next_at=? WHERE id=?",
                             ((now_dt + timedelta(seconds=60)).isoformat(), r["id"]))


# ──────────────────────────────────────────────────────────
# 班長（調度）功能
# ──────────────────────────────────────────────────────────
def set_leader(driver_id: str):
    """換班長：把班長身分交給指定司機（同時只有一位班長）。
    班次與自動空趟改由 leader_shifts/leader_shift_rewards 結算，避免重複補。"""
    now = _now()
    with _conn() as conn:
        cur = conn.execute("SELECT id FROM drivers WHERE COALESCE(is_leader,0)=1 LIMIT 1").fetchone()
        if cur and cur["id"] == driver_id:
            _open_leader_shift(conn, driver_id, now)
            conn.execute("UPDATE drivers SET role='班長', can_dispatch=1, last_active_at=? WHERE id=?", (now, driver_id))
            return
        _close_leader_shifts(conn, now, except_driver=driver_id)
        conn.execute("UPDATE drivers SET is_leader=0")
        conn.execute("UPDATE drivers SET is_leader=1, role='班長', can_dispatch=1, "
                     "became_leader_at=?, makeup_used_at=NULL WHERE id=?", (now, driver_id))
        _open_leader_shift(conn, driver_id, now)


def resign_leader(driver_id: str):
    """#8 卸任班長：換回一般司機（管理員/股東不動，避免誤砍派車權限）。卸任時重置閒置計時 → 從此重新算 2h（當班班長免踢，卸任後才開始算）。"""
    now = _now()
    with _conn() as conn:
        _close_leader_shifts(conn, now, driver_id=driver_id)
        conn.execute("UPDATE drivers SET is_leader=0, last_active_at=?, role=CASE WHEN is_admin=1 THEN '股東' ELSE '司機' END WHERE id=?", (now, driver_id))  # #1 卸任班長:清 is_leader、保留 admin/派車權限(can_dispatch);管理員 role 回股東、一般人回司機


def has_available_comp_driver(exclude_id: str | None = None) -> bool:
    """有沒有『空車(空N,comp_at)』司機在線且可接單(排除指定 id)。鐵則:空N 最優先,補班/手動指派不准壓過。"""
    with _conn() as conn:
        r = conn.execute(
            "SELECT 1 FROM drivers WHERE comp_at IS NOT NULL AND is_online=1 AND state!='下馬' "
            "AND carry_order_id IS NULL AND (? IS NULL OR id<>?) LIMIT 1",
            (exclude_id, exclude_id),
        ).fetchone()
    return bool(r)


def assign_order(order_id: str, driver_id: str, by_leader: str | None = None, as_rush: bool = False, as_makeup: bool = False) -> bool:
    """班長手動指派：把廣播中／無人報名的單直接派給指定司機（跳過仲裁）。
    出班中司機→變揹娃娃；其餘→變出班載客。
    by_leader：執行指派的派車班長 id；有值代表這是「班長派的單」，完成後派遣費要分潤給班長。"""
    now = _now()
    with _conn() as conn:
        o = conn.execute(
            "SELECT id, claim_rush, no_fee FROM dispatch_orders WHERE id=? AND status IN ('broadcasting','needs_human_review') "
            "AND COALESCE(callback_state,'') != 'calling'",   # #3 AI 正在回撥中的單不給接走/指派(防重複派)
            (order_id,),
        ).fetchone()
        if not o:
            return False
        if o["claim_rush"]:
            as_rush = True   # 衝趟+不計費單:接了一律變衝趟(保排班順位)
        drv = conn.execute("SELECT * FROM drivers WHERE id=? AND is_online=1", (driver_id,)).fetchone()
        if not drv:
            return False
        makeup_status = None
        if as_makeup and not drv["is_admin"]:
            makeup_status = get_leader_makeup_status(driver_id, conn=conn)
            if not makeup_status.get("can"):
                return False
        if as_makeup and conn.execute("SELECT 1 FROM drivers WHERE comp_at IS NOT NULL AND is_online=1 AND state!='下馬' AND carry_order_id IS NULL AND id<>? LIMIT 1", (driver_id,)).fetchone():
            return False   # 🔒 鐵則「空N > 補」:有空車司機在等,補班不准壓過(這單改走正常派車給空N)
        active_rows = conn.execute(
            "SELECT id FROM dispatch_orders WHERE assigned_driver_id=? AND status='dispatched' "
            "ORDER BY COALESCE(fee_at, updated_at, created_at) ASC",
            (driver_id,),
        ).fetchall()
        active_ids = [r["id"] for r in active_rows if r["id"] != order_id]
        carry_id = drv["carry_order_id"]
        carry_stale = False
        if carry_id:
            carry_live = conn.execute(
                "SELECT 1 FROM dispatch_orders WHERE id=? AND assigned_driver_id=? AND status='dispatched'",
                (carry_id, driver_id),
            ).fetchone()
            if carry_live:
                return False  # 已經有揹娃娃，不能再塞
            carry_stale = True  # 有殘留 carry_id 但單已不在 → 搶到後再清
        if active_ids and len(active_ids) >= 2:
            return False
        # ── 原子搶單:只有一個併發呼叫能把 broadcasting/needs_human_review 翻成 dispatched。
        #    修「兩司機同時接溢單→交叉/重複指派、雙記派遣費」:WHERE 帶 status + 查 rowcount,搶輸(0 列)就 return、完全不動司機狀態。──
        claimed_makeup_shift = None
        if as_makeup and not drv["is_admin"]:
            kind = "makeup_previous" if makeup_status["kind"] == "previous" else "makeup_current"
            cur = conn.execute(
                "INSERT OR IGNORE INTO leader_shift_rewards "
                "(shift_start, driver_id, kind, order_id, status, minutes, reason, created_at, issued_at) "
                "VALUES (?,?,?,?, 'issued', 0, ?, ?, ?)",
                (makeup_status["shift_start"], driver_id, kind, order_id, makeup_status["kind"], now, now),
            )
            if cur.rowcount == 0:
                return False
            claimed_makeup_shift = makeup_status["shift_start"]
        lead_at = now if by_leader else None
        won = conn.execute(
            "UPDATE dispatch_orders SET status='dispatched', assigned_driver_id=?, dispatched_by=?, "
            "lead_credit_at=COALESCE(lead_credit_at, ?), fee_at=COALESCE(fee_at, ?), "
            "fee_driver_id=COALESCE(fee_driver_id, ?), updated_at=? "
            "WHERE id=? AND status IN ('broadcasting','needs_human_review') AND COALESCE(callback_state,'') != 'calling'",
            (driver_id, by_leader, lead_at, now, driver_id, now, order_id),
        ).rowcount
        if won == 0:
            if claimed_makeup_shift:
                conn.execute(
                    "DELETE FROM leader_shift_rewards WHERE shift_start=? AND driver_id=? AND order_id=?",
                    (claimed_makeup_shift, driver_id, order_id),
                )
            return False  # 慢了一步、同單已被別人接走 → 這次沒搶到
        # ── 搶到了才改司機狀態 ──
        if as_makeup:
            conn.execute("UPDATE drivers SET makeup_used_at=?, makeup_shift_start=? WHERE id=?", (now, claimed_makeup_shift, driver_id))   # 補班成功即記帳；該班次不再有自動空趟
        if carry_stale:
            conn.execute("UPDATE drivers SET carry_order_id=NULL, carry_rush_return_at=NULL, carry_rush_kind=NULL WHERE id=?", (driver_id,))
        if active_ids:
            # 已有 1 趟 → 新單掛成背娃娃。若這張背娃娃是衝趟/補班，先記住它自己的保順位資訊；
            # 完成第一趟後，背娃娃接續成當前載客時才顯示「衝趟中 排班N」。
            if as_rush or as_makeup:
                conn.execute(
                    "UPDATE drivers SET carry_order_id=?, comp_at=NULL, carry_rush_return_at=?, carry_rush_kind=? WHERE id=?",
                    (order_id, (drv["queue_at"] or drv["rush_return_at"] or now), ('makeup' if as_makeup else 'rush'), driver_id),
                )
            elif drv["rush_return_at"]:
                conn.execute(
                    "UPDATE drivers SET carry_order_id=?, comp_at=NULL, carry_rush_return_at=NULL, carry_rush_kind=NULL WHERE id=?",
                    (order_id, driver_id),
                )
            else:
                conn.execute(
                    "UPDATE drivers SET state='出班', carry_order_id=?, dispatched_at=COALESCE(dispatched_at, ?), comp_at=NULL, carry_rush_return_at=NULL, carry_rush_kind=NULL WHERE id=?",
                    (order_id, now, driver_id),
                )
            conn.execute("DELETE FROM signups WHERE driver_id=? AND order_id<>?", (driver_id, order_id))
        elif as_rush or as_makeup:
            # 衝趟(#5 接走逾5分溢單) / 補班(班長保順位接單)：保留排班順位（不洗成出班）、rush_return_at 當保順位旗標、
            # rush_kind 分「衝趟/補班」給顯示，完成回原順位。⚠️必須排在「出班」分支之前:出班中的班長壓補班也要走這條(修洪爺補班變出班)
            if as_rush and drv["comp_at"]:
                # B 空N接溢單衝趟:保留空N(comp_at 不清)、不消耗空N,溢單當順路快趟;仍是空N排序
                conn.execute(
                    "UPDATE drivers SET state='排班中', dispatched_at=?, "
                    "rush_return_at=COALESCE(queue_at, ?), rush_kind='rush' WHERE id=?",
                    (now, now, driver_id),
                )
            else:
                conn.execute(
                    "UPDATE drivers SET state='排班中', dispatched_at=?, comp_at=NULL, "
                    "rush_return_at=COALESCE(queue_at, ?), rush_kind=? WHERE id=?",
                    (now, now, ('makeup' if as_makeup else 'rush'), driver_id),
                )
        elif drv["state"] == "出班":
            # 出班但手上沒 dispatched 載客單(完成一趟未回程 / 攔馬出去)→ 這張直接變他的載客單,不是背娃娃(修幽靈單:接不到溢單)
            conn.execute("UPDATE drivers SET dispatched_at=COALESCE(dispatched_at, ?), queue_at=NULL, comp_at=NULL WHERE id=?", (now, driver_id))
            conn.execute("DELETE FROM signups WHERE driver_id=? AND order_id<>?", (driver_id, order_id))
        else:
            conn.execute(
                "UPDATE drivers SET state='出班', dispatched_at=?, queue_at=NULL, comp_at=NULL WHERE id=?",
                (now, driver_id),
            )
        conn.execute("UPDATE drivers SET last_active_at=? WHERE id=?", (now, driver_id))  # 出車活動
        if o["no_fee"]:
            conn.execute("UPDATE dispatch_orders SET fee_at=NULL, fee_driver_id=NULL, lead_credit_at=NULL WHERE id=?", (order_id,))   # 不計費單:退掉claim剛記的費、不記流水帳
        else:
            _log_dispatch_fee(conn, order_id, driver_id, now)   # 接到單→記一筆派遣費(只有搶到的人記,不再雙記)
        conn.execute("DELETE FROM signups WHERE order_id=?", (order_id,))
        return True


def create_radio_orders(count: int = 1, by_leader: str | None = None, pickup: str | None = None, note: str | None = None, phone: str | None = None, rush_free: bool = False) -> list[str]:
    """無線電叫車（旁聽期「電話先行」）：班長用無線電報地址，系統廣播「需要 N 台車」。
    地址由無線電口頭傳達；此類單沒有來電號碼，司機端顯示「無來電號碼」。
    by_leader：發起的派車班長 id → 這批單算班長派的（分潤），且不可再派。
    回傳建立的 order_id 清單。"""
    try:
        count = int(count or 1)
    except (TypeError, ValueError):
        count = 1
    count = max(1, min(count, 10))
    now = _now()
    ids = []
    pk = (pickup or "").strip() or "（聽無線電報地址）"
    nt = (note or "").strip() or None
    cnum = normalize_caller_number(phone) if (phone and str(phone).strip()) else None
    _rf = 1 if rush_free else 0   # 衝趟+不計費
    batch_id = "rb-" + uuid.uuid4().hex[:12] if count > 1 else None  # 多台才綁批次（整批一起仲裁）
    with _conn() as conn:
        for _ in range(count):
            oid = str(uuid.uuid4())
            call_id = "radio-" + uuid.uuid4().hex[:10]
            conn.execute(
                "INSERT INTO calls (id,caller_number,started_at,created_at,status) VALUES (?,?,?,?,'completed')",
                (call_id, cnum, now, now),
            )
            # dispatched_by 先記上班長（得標後分潤算他的）；source='radio' → 司機端不顯示再派
            conn.execute(
                "INSERT INTO dispatch_orders (id,call_id,pickup_normalized,status,broadcast_at,created_at,updated_at,batch_id,dispatched_by,note,claim_rush,no_fee,source) "
                "VALUES (?,?,?, 'broadcasting', ?, ?, ?, ?, ?, ?, ?, ?, 'radio')",
                (oid, call_id, pk, now, now, now, batch_id, by_leader, nt, _rf, _rf),
            )
            ids.append(oid)
    return ids


def mark_chase_handled(order_id: str) -> bool:
    """班長確認只是催車時，收掉本次催車提示；下一次同電話再催會重新出現。"""
    now = _now()
    with _conn() as conn:
        cur = conn.execute(
            "UPDATE dispatch_orders SET chase_addon_at=?, updated_at=? "
            "WHERE id=? AND urged_at IS NOT NULL",
            (now, now, order_id),
        )
        return cur.rowcount > 0


def create_addon_dispatch_orders(base_order_id: str, count: int = 1, by_leader: str | None = None,
                                  pickup: str | None = None, note: str | None = None) -> list[str]:
    """同一客人催車後，班長確認是追加派車才建立新廣播單。
    不改原單狀態；新單共用同一個新來電紀錄，count>1 時用 batch_id 整批仲裁。"""
    try:
        count = int(count or 1)
    except (TypeError, ValueError):
        count = 1
    count = max(1, min(count, 10))
    now = _now()
    ids: list[str] = []
    with _conn() as conn:
        base = conn.execute(
            """SELECT o.id, o.status, o.pickup_normalized, o.pickup_lat, o.pickup_lng,
                      c.caller_number
               FROM dispatch_orders o
               LEFT JOIN calls c ON c.id=o.call_id
               WHERE o.id=?""",
            (base_order_id,),
        ).fetchone()
        if not base or base["status"] not in ("dispatched", "broadcasting", "needs_human_review", "pending_leader"):
            return []
        cnum = normalize_caller_number(base["caller_number"])
        pk = (pickup or "").strip() or (base["pickup_normalized"] or "").strip() or "（電話來電·待補地址）"
        nt = (note or "").strip() or "追加派車"
        call_id = "addon-" + uuid.uuid4().hex[:10]
        batch_id = "rb-" + uuid.uuid4().hex[:12] if count > 1 else None
        conn.execute(
            "INSERT INTO calls (id,caller_number,started_at,ended_at,created_at,status) VALUES (?,?,?,?,?,'completed')",
            (call_id, cnum, now, now, now),
        )
        for _ in range(count):
            oid = str(uuid.uuid4())
            conn.execute(
                """INSERT INTO dispatch_orders
                   (id,call_id,pickup_normalized,status,broadcast_at,created_at,updated_at,
                    batch_id,dispatched_by,note,source,pickup_lat,pickup_lng)
                   VALUES (?,?,?, 'broadcasting', ?, ?, ?, ?, ?, ?, 'phone', ?, ?)""",
                (oid, call_id, pk, now, now, now, batch_id, by_leader, nt, base["pickup_lat"], base["pickup_lng"]),
            )
            ids.append(oid)
        msg = f"追加派車已建立{count}台"
        conn.execute(
            "UPDATE dispatch_orders SET chase_addon_at=?, "
            "note=CASE WHEN note IS NULL OR note='' THEN ? "
            "WHEN note LIKE '%追加派車已建立%' THEN note ELSE note || ' · ' || ? END, "
            "updated_at=? WHERE id=?",
            (now, msg, msg, now, base_order_id),
        )
    return ids


def _find_chase_source_order(conn, call_uuid: str):
    """Find an existing order that should absorb this caller's chase call."""
    cur_call = conn.execute(
        "SELECT caller_number, started_at FROM calls WHERE id=?",
        (call_uuid,),
    ).fetchone()
    if not cur_call or not cur_call["caller_number"]:
        return None
    started_at = cur_call["started_at"] or _now()
    try:
        cutoff = (datetime.fromisoformat(str(started_at).replace("Z", "+00:00")) - timedelta(minutes=2)).isoformat()
    except Exception:
        cutoff = started_at
    return conn.execute(
        """SELECT o2.id, o2.status, d.name, o2.pickup_normalized
           FROM dispatch_orders o2
           JOIN calls c3 ON o2.call_id=c3.id
           LEFT JOIN drivers d ON d.id=o2.assigned_driver_id
           WHERE c3.caller_number=?
             AND c3.id<>?
             AND (
               o2.status IN ('dispatched','broadcasting','needs_human_review','pending_leader')
               OR (
                 COALESCE(o2.updated_at,o2.created_at) >= ?
                 AND (
                   o2.assigned_driver_id IS NOT NULL
                   OR o2.status='completed'
                   OR COALESCE(o2.cancel_reason,'')='deleted'
                   OR COALESCE(o2.cancel_reason,'') IN ('noshow','leader_pull_empty','pulled_empty')
                   OR COALESCE(o2.note,'') LIKE '%催車%'
                 )
               )
             )
           ORDER BY CASE WHEN o2.status='dispatched' THEN 0
                         WHEN o2.status IN ('broadcasting','needs_human_review','pending_leader') THEN 1
                         ELSE 2 END,
                    COALESCE(o2.updated_at,o2.created_at) DESC
           LIMIT 1""",
        (cur_call["caller_number"], call_uuid, cutoff),
    ).fetchone()


def create_incoming_call_order(call_uuid: str, num: str | None) -> str | None:
    """市話來電（AI 關閉模式）：記來電號碼 + 自動建一張待班長確認單（地址留白，派車員補地址/選台數/或標無效刪單）。
    同一通 uuid 已建過單就回 None（避免 dialplan 重打導致重複建單）。"""
    call_uuid = (call_uuid or "").strip()
    if not call_uuid:
        return None
    save_call(call_uuid, (num or "").strip() or None)   # 記來電號碼（INSERT OR IGNORE）
    now = _now()
    with _conn() as conn:
        # 掛斷(book=1)順手標通話結束+記秒數;否則無線電/旁聽單一直 active -> 算力 0 秒
        conn.execute(
            "UPDATE calls SET status='completed', ended_at=COALESCE(ended_at,?), "
            "duration_seconds=MAX(1, CAST((julianday(?) - julianday(started_at)) * 86400 AS INTEGER)) "
            "WHERE id=? AND status!='completed'",
            (now, now, call_uuid),
        )
        if conn.execute("SELECT 1 FROM dispatch_orders WHERE call_id=?", (call_uuid,)).fetchone():
            return None
        oid = str(uuid.uuid4())
        _pk = "（電話來電·待補地址）"   # 佔位A:掛斷建單;被催 dispatched 覆蓋成原單地址
        _auto = get_setting("auto_dispatch", "0") == "1" or (get_setting("auto_when_no_leader", "1") == "1" and not leader_on_duty())   # 測試模式;或 #7「無班長時段」建單即自動派出
        # 催車 = 同號碼已有進行中單，或客人來電期間原單剛完成/拉空/取消，避免狀態變更空窗又建一張。
        _act = _find_chase_source_order(conn, call_uuid)
        if _act:
            _mark_existing_chase(conn, _act, now)
            return None
        _note = None
        _h = _noshow_hint(conn, num)   # 放鳥提示併進 note(建單當下算一次、非 feed 熱路徑)
        if _h:
            _note = (_note + " · " + _h) if _note else _h
        conn.execute(
            "INSERT INTO dispatch_orders (id,call_id,pickup_normalized,status,broadcast_at,created_at,updated_at,source,note) "
            "VALUES (?,?,?, ?, ?, ?, ?, 'phone', ?)",
            (oid, call_uuid, _pk, "broadcasting" if _auto else "pending_leader", now if _auto else None, now, now, _note),
        )
    return oid


def _mark_existing_chase(conn, active_order, now: str) -> bool:
    """同一電話已有進行中訂單時，只標記既有單為催車，不再新增第二張待派單。"""
    if not active_order:
        return False
    oid = active_order["id"]
    status = active_order["status"]
    driver_name = (active_order["name"] or "").strip() if "name" in active_order.keys() else ""
    msg = ("🔁催車 · 客人的車=" + driver_name) if status == "dispatched" and driver_name else "🔁催車(車還在調度中)"
    conn.execute(
        "UPDATE dispatch_orders SET urged_at=?, chase_addon_at=NULL, "
        "note=CASE WHEN note IS NULL OR note='' THEN ? "
        "WHEN note LIKE '%催車%' THEN note ELSE note || ' · ' || ? END, "
        "updated_at=? WHERE id=?",
        (now, msg, msg, now, oid),
    )
    return True


def early_chase_order(call_uuid: str, num: str | None) -> str | None:
    """#3 催車加速:來電當下(call-meta / incoming-call book=0)就判斷 ——
    這個號碼若『已有一張進行中的單』(車在路上 dispatched / 調度中) = 催車 → 立刻建催車提示單 + ping 被催司機,
    不等掛斷。純新客(沒進行中的單)→ 回 None,照舊等 *7/掛斷才建(要等 AI 問到地址)。
    與掛斷建單共用同一 call_id → 掛斷那次 create_incoming_call_order 看到已建過就 return None,不重複。"""
    call_uuid = (call_uuid or "").strip()
    num = (num or "").strip()
    if not call_uuid or not num:
        return None
    try:
        save_call(call_uuid, num or None)
    except Exception:
        pass
    now = _now()
    with _conn() as conn:
        if conn.execute("SELECT 1 FROM dispatch_orders WHERE call_id=?", (call_uuid,)).fetchone():
            return None   # 這通已建過單 → 不重複
        oid = str(uuid.uuid4())
        _pk = "（電話來電·待補地址）"   # 佔位B:早建催車;被催 dispatched 覆蓋成原單地址
        _act = _find_chase_source_order(conn, call_uuid)
        if _act:
            _mark_existing_chase(conn, _act, now)
            print(f"[EARLY-CHASE] marked existing order for {num}, skip new order")
            return None
        if not _act:
            _cb40 = (datetime.now() - timedelta(minutes=40)).isoformat()
            _cb = conn.execute(
                "SELECT o2.callback_at FROM dispatch_orders o2 JOIN calls c3 ON o2.call_id=c3.id "
                "WHERE c3.caller_number=(SELECT caller_number FROM calls WHERE id=?) "
                "AND o2.callback_state='noanswer' AND o2.callback_at IS NOT NULL AND o2.callback_at >= ? "
                "ORDER BY o2.callback_at DESC LIMIT 1", (call_uuid, _cb40)).fetchone()
            if not _cb:
                return None   # 純新客(也沒回撥沒接紀錄)→ 不早建,交回一般流程(掛斷才建)
            _note = "⚠️ 客人回撥!剛剛 " + str(_cb[0])[11:19] + " AI回撥過、客人沒接"   # #3 回撥沒接後客人自己打回來 → 班長頁面立刻看到
        _auto = get_setting("auto_dispatch", "0") == "1" or (get_setting("auto_when_no_leader", "1") == "1" and not leader_on_duty())
        conn.execute(
            "INSERT INTO dispatch_orders (id,call_id,pickup_normalized,status,broadcast_at,created_at,updated_at,source,note) "
            "VALUES (?,?,?, ?, ?, ?, ?, 'phone', ?)",
            (oid, call_uuid, _pk, "broadcasting" if _auto else "pending_leader", now if _auto else None, now, now, _note),
        )
    print(f"[EARLY-CHASE] 催車來電即建單 {num} order={oid[:8]}")
    return oid


def clear_test_orders() -> int:
    """後台維護:把所有『待班長確認(pending_leader)』單作廢。回傳清掉幾筆。"""
    with _conn() as conn:
        cur = conn.execute("UPDATE dispatch_orders SET status='cancelled', cancel_reason='cleared', cancelled_by='admin', updated_at=? WHERE status='pending_leader'", (_now(),))
        return cur.rowcount


def cancel_order(order_id: str, by: str | None = None) -> bool:
    """班長 / 管理員 / 客戶端 取消訂單。
    - 廣播中 / 無人報名：直接作廢、清掉報名（未派出、無派遣費）。
    - 已派出（dispatched）：司機跑了空趟 → 進空N補償佇列，且『派遣費自動退回、不算趟次』。"""
    now = _now()
    with _conn() as conn:
        o = conn.execute(
            "SELECT status, assigned_driver_id FROM dispatch_orders WHERE id=?", (order_id,)
        ).fetchone()
        if not o or o["status"] in ("completed", "cancelled"):
            return False
        if o["status"] == "dispatched":
            # 已派出被取消＝司機空趟：退費 + 進空N
            _void_to_comp(conn, order_id, o["assigned_driver_id"])
            return True
        # 廣播中 / 待處理：尚未派出，無派遣費
        cur = conn.execute(
            "UPDATE dispatch_orders SET status='cancelled', cancel_reason='deleted', cancelled_by=?, updated_at=? WHERE id=? AND status IN ('broadcasting','needs_human_review','pending_leader')",
            (by, now, order_id),
        )
        conn.execute("DELETE FROM signups WHERE order_id=?", (order_id,))
        return cur.rowcount > 0


def rebroadcast_order(order_id: str) -> bool:
    """再次廣播：把訂單（含無人報名）重新丟回廣播，全線司機都看得到、可重新報名。"""
    now = _now()
    with _conn() as conn:
        cur = conn.execute(
            "UPDATE dispatch_orders SET status='broadcasting', assigned_driver_id=NULL, "
            "broadcast_at=?, updated_at=? WHERE id=? AND status IN ('broadcasting','needs_human_review')",
            (now, now, order_id),
        )
        return cur.rowcount > 0


# ──────────────────────────────────────────────────────────
# 放鳥（no-show）記憶 + 地標判斷（地標不列入地址黑名單）
# ──────────────────────────────────────────────────────────
_LANDMARK_TERMS = None


def _landmark_terms() -> set:
    """讀 places.json 的 landmarks（地標 POI）名稱+別名集合。只讀一次。
    注意：只取 landmarks，不取 streets（街名會出現在真實門牌裡，不能算地標）。"""
    global _LANDMARK_TERMS
    if _LANDMARK_TERMS is None:
        terms = set()
        try:
            data = json.loads((Path(__file__).parent / "places.json").read_text(encoding="utf-8"))
            lst = data.get("landmarks", []) if isinstance(data, dict) else data  # 兼容新(dict)/舊(list)
            for p in lst:
                if not isinstance(p, dict):
                    continue
                for t in [p.get("name")] + list(p.get("aliases") or []):
                    if t:
                        terms.add(str(t).strip())
        except Exception:
            pass
        _LANDMARK_TERMS = terms
    return _LANDMARK_TERMS


def _is_landmark(pickup: str | None) -> bool:
    """上車點是不是地標（地標不列入放鳥地址黑名單）。含/被含比對。"""
    if not pickup:
        return False
    s = pickup.strip()
    for t in _landmark_terms():
        if t and (t in s or s in t):
            return True
    return False


def _bump_noshow(conn, kind: str, value: str | None):
    if not value:
        return
    conn.execute(
        "INSERT INTO noshow_flags (kind,value,count,last_at) VALUES (?,?,1,?) "
        "ON CONFLICT(kind,value) DO UPDATE SET count=count+1, last_at=excluded.last_at",
        (kind, str(value).strip(), _now()),
    )


def record_noshow(order_id: str):
    """放鳥記憶：該單的來電電話一律標記；上車地址若非地標也標記。"""
    with _conn() as conn:
        o = conn.execute(
            """SELECT o.pickup_normalized, c.caller_number
               FROM dispatch_orders o LEFT JOIN calls c ON o.call_id=c.id WHERE o.id=?""",
            (order_id,),
        ).fetchone()
        if not o:
            return
        _bump_noshow(conn, "phone", o["caller_number"])
        pickup = o["pickup_normalized"]
        if pickup and not _is_landmark(pickup) and "聽無線電" not in pickup:
            _bump_noshow(conn, "address", pickup)


def _noshow_hint(conn, num) -> str:
    """待派單 note 用的放鳥提示:客人先前放鳥過→回「🚫 XX司機去過·沒人」;無→''。吃傳入 conn、不另開連線(避免 feed 熱路徑)。"""
    num = (num or "").strip()
    if not num:
        return ""
    r = conn.execute("SELECT count FROM noshow_flags WHERE kind='phone' AND value=?", (num,)).fetchone()
    if not r or not r["count"]:
        return ""
    dr = conn.execute(
        "SELECT dv.name dn FROM dispatch_orders o2 JOIN calls c2 ON c2.id=o2.call_id "
        "LEFT JOIN drivers dv ON dv.id=o2.assigned_driver_id "
        "WHERE c2.caller_number=? AND o2.cancel_reason='noshow' AND o2.assigned_driver_id IS NOT NULL "
        "ORDER BY o2.updated_at DESC LIMIT 1", (num,)).fetchone()
    if dr and dr["dn"]:
        return "🚫 " + str(dr["dn"]).strip() + "司機去過·沒人"
    return "🚫 客人放鳥過" + str(r["count"]) + "次·沒人"


def noshow_warn_for(caller_number: str | None, pickup: str | None) -> dict | None:
    """查一張單的放鳥警告：電話或非地標地址命中黑名單 → {phone,address,count}；無 → None。"""
    phone_n = 0
    addr_n = 0
    with _conn() as conn:
        if caller_number:
            r = conn.execute("SELECT count FROM noshow_flags WHERE kind='phone' AND value=?",
                             (str(caller_number).strip(),)).fetchone()
            phone_n = r["count"] if r else 0
        if pickup and not _is_landmark(pickup):
            r = conn.execute("SELECT count FROM noshow_flags WHERE kind='address' AND value=?",
                             (str(pickup).strip(),)).fetchone()
            addr_n = r["count"] if r else 0
    if phone_n or addr_n:
        return {"phone": phone_n > 0, "address": addr_n > 0, "count": max(phone_n, addr_n)}
    return None


def leader_board(conn=None) -> list[dict]:
    """班長調度台：廣播中 + 無人報名的單，含完整電話與報名司機名單 + 放鳥警告。"""
    with _use_conn(conn) as conn:
        orders = [dict(r) for r in conn.execute(
            """SELECT o.*, c.caller_number FROM dispatch_orders o
               LEFT JOIN calls c ON o.call_id=c.id
               WHERE o.status IN ('broadcasting','needs_human_review')
               ORDER BY o.created_at""").fetchall()]
        for o in orders:
            sus = conn.execute(
                """SELECT s.driver_id, d.name FROM signups s JOIN drivers d ON s.driver_id=d.id
                   WHERE s.order_id=? ORDER BY s.signup_at""", (o["id"],)).fetchall()
            o["signups"] = [{"id": r["driver_id"], "name": r["name"]} for r in sus]
    for o in orders:
        o["noshow_warn"] = noshow_warn_for(o.get("caller_number"), o.get("pickup_normalized"))
    _apply_landmark_display_to_orders(orders)
    return orders


def leader_chase_alerts(conn=None) -> list[dict]:
    """班長首頁催車提示：進行中單被客人催車時，讓班長看得到。"""
    cutoff = (datetime.now() - timedelta(minutes=30)).isoformat()
    with _use_conn(conn) as conn:
        rows = [dict(r) for r in conn.execute(
            """SELECT o.id, o.status, o.pickup_normalized, o.urged_at,
                      c.caller_number,
                      d.name AS driver_name, d.plate AS driver_plate
               FROM dispatch_orders o
               LEFT JOIN calls c ON o.call_id=c.id
               LEFT JOIN drivers d ON d.id=o.assigned_driver_id
               WHERE o.status IN ('dispatched','broadcasting','pending_leader','needs_human_review')
                 AND o.urged_at IS NOT NULL
                 AND o.urged_at >= ?
                 AND (o.chase_addon_at IS NULL OR o.chase_addon_at < o.urged_at)
               ORDER BY o.urged_at DESC
               LIMIT 8""",
            (cutoff,),
        ).fetchall()]
    return _apply_landmark_display_to_orders(rows)


# ──────────────────────────────────────────────────────────
# 司機管理（後台）
# ──────────────────────────────────────────────────────────
def _driver_role_flags(role: str) -> dict:
    return DRIVER_ROLES[normalize_driver_role(role)]


def _apply_driver_role(conn, driver_id: str, role: str):
    role = normalize_driver_role(role)
    flags = _driver_role_flags(role)
    now = _now()
    if flags["is_leader"]:
        _close_leader_shifts(conn, now, except_driver=driver_id)
        conn.execute("UPDATE drivers SET is_leader=0 WHERE id<>?", (driver_id,))
        _open_leader_shift(conn, driver_id, now)
    else:
        _close_leader_shifts(conn, now, driver_id=driver_id)
    conn.execute(
        "UPDATE drivers SET role=?, is_leader=?, can_dispatch=?, is_admin=? WHERE id=?",
        (role, flags["is_leader"], flags["can_dispatch"], flags["is_admin"], driver_id),
    )


def add_driver(name: str, plate: str | None = None, role: str | None = None,
               card_reader_id: str | None = None, company: str | None = None) -> str:
    """後台新增司機，預設上線、排班中、排到隊伍最後。回傳司機 id。"""
    now = _now()
    with _conn() as conn:
        ids = [r["id"] for r in conn.execute("SELECT id FROM drivers").fetchall()]
        nums = [int(i[1:]) for i in ids if i[:1] == "d" and i[1:].isdigit()]
        did = f"d{(max(nums) + 1) if nums else 1}"
        conn.execute(
            """INSERT INTO drivers
               (id,name,plate,state,is_online,online_since,queue_at,is_leader,
                rating,reassign_count,dispatch_done,created_at,card_reader_id,company,elder_native)
               VALUES (?,?,?, '排班中',1,?,?,0, 5.0,0,0,?,?,?,0)""",
            (did, name, plate, now, now, now, card_reader_id, company),
        )
        _apply_driver_role(conn, did, role or "司機")
    return did


def remove_driver(driver_id: str):
    """後台移除司機（連同其報名紀錄）。"""
    with _conn() as conn:
        conn.execute("DELETE FROM drivers WHERE id=?", (driver_id,))
        conn.execute("DELETE FROM signups WHERE driver_id=?", (driver_id,))


def update_driver_profile(driver_id: str, name: str, plate: str | None = None,
                          card_reader_id: str | None = None, company: str | None = None, phone: str | None = None) -> bool:
    """更新司機代號與車牌。敬老刷卡機登入碼/車行：傳 None 不動、傳字串（含空字串）覆寫。"""
    name = (name or "").strip()
    if not name:
        return False
    plate = (plate or "").strip() or None
    sets = ["name=?", "plate=?"]
    params: list = [name, plate]
    if card_reader_id is not None:           # 原樣存（可能是長 token，不 strip）
        sets.append("card_reader_id=?"); params.append(card_reader_id)
    if company is not None:
        sets.append("company=?"); params.append(company)
    if phone is not None:
        sets.append("phone=?"); params.append(phone)
    params.append(driver_id)
    with _conn() as conn:
        cur = conn.execute(
            f"UPDATE drivers SET {', '.join(sets)} WHERE id=?",
            params,
        )
        return cur.rowcount > 0


# ── 🧓 敬老紀錄（原生，不碰 jinti）──
_ELDER_CATS = ("敬老", "愛心", "其他", "現金")

def save_elder_trip(driver_id, dd):
    """記一趟敬老。回 {ok,id,seq} / {ok:False,error}。dedup:同 client_id 24h→回既有;同 date+fare+category 10分內→疑似重複(除非 confirm_dup)。"""
    import json as _json
    now = _now(); today = now[:10]
    trip_date = (dd.get("trip_date") or today).strip()
    try:
        y, m = int(trip_date[:4]), int(trip_date[5:7])
    except (ValueError, TypeError, IndexError):
        trip_date = today; y, m = int(today[:4]), int(today[5:7])
    category = (dd.get("category") or "").strip()
    if category not in _ELDER_CATS:
        return {"ok": False, "error": "bad_category"}
    try:
        fare = int(dd.get("fare")) if dd.get("fare") not in (None, "") else None
    except (ValueError, TypeError):
        fare = None
    cid = (dd.get("client_id") or "").strip()
    pu = dd.get("pickup") or {}; do = dd.get("dropoff") or {}
    with _conn() as conn:
        if cid:
            ex = conn.execute("SELECT id, seq_in_month FROM elder_trips WHERE client_id=? AND created_at>=datetime(?, '-1 day') ORDER BY created_at DESC LIMIT 1", (cid, now)).fetchone()
            if ex:
                return {"ok": True, "id": ex["id"], "seq": ex["seq_in_month"], "dup": "client"}
        if fare is not None and category and not dd.get("confirm_dup"):
            ex2 = conn.execute("SELECT id FROM elder_trips WHERE driver_id=? AND trip_date=? AND fare=? AND category=? AND status='OK' AND created_at>=datetime(?, '-10 minutes') LIMIT 1", (driver_id, trip_date, fare, category, now)).fetchone()
            if ex2:
                return {"ok": False, "error": "suspected_duplicate"}
        seq = conn.execute("SELECT COALESCE(MAX(seq_in_month),0)+1 nx FROM elder_trips WHERE driver_id=? AND year=? AND month=?", (driver_id, y, m)).fetchone()["nx"]
        tid = "et-" + uuid.uuid4().hex[:16]
        conn.execute(
            "INSERT INTO elder_trips (id,driver_id,year,month,seq_in_month,trip_date,pickup_time,dropoff_time,category,"
            "pickup_address,pickup_place,pickup_lat,pickup_lon,pickup_source,"
            "dropoff_address,dropoff_place,dropoff_lat,dropoff_lon,dropoff_source,"
            "stopovers,fare,note,client_id,status,created_at) "
            "VALUES (?,?,?,?,?,?,?,?,?, ?,?,?,?,?, ?,?,?,?,?, ?,?,?,?,?,?)",
            (tid, driver_id, y, m, seq, trip_date, (dd.get("pickup_time") or None), (dd.get("dropoff_time") or None), category,
             pu.get("address"), pu.get("place"), pu.get("lat"), pu.get("lon"), pu.get("source"),
             do.get("address"), do.get("place"), do.get("lat"), do.get("lon"), do.get("source"),
             _json.dumps(dd.get("stopovers") or [], ensure_ascii=False), fare, (dd.get("note") or None), (cid or None), "OK", now))
    return {"ok": True, "id": tid, "seq": seq}

def get_elder_trips(driver_id, month=None):
    """司機某月(YYYY-MM,預設本月)敬老趟,新到舊(不含 DELETED)。"""
    import json as _json
    mon = (month or _now()[:7])
    try:
        y, m = int(mon[:4]), int(mon[5:7])
    except (ValueError, TypeError, IndexError):
        y, m = int(_now()[:4]), int(_now()[5:7])
    with _conn() as conn:
        rows = [dict(r) for r in conn.execute("SELECT * FROM elder_trips WHERE driver_id=? AND year=? AND month=? AND status!='DELETED' ORDER BY seq_in_month DESC", (driver_id, y, m)).fetchall()]
    for r in rows:
        try: r["stopovers"] = _json.loads(r.get("stopovers") or "[]")
        except Exception: r["stopovers"] = []
    return rows

def update_elder_trip(driver_id, tid, dd):
    """改一趟(限本人本趟):category/fare/note/times。"""
    fields = {}
    if "category" in dd and (dd.get("category") or "").strip() in _ELDER_CATS:
        fields["category"] = dd["category"].strip()
    if "fare" in dd:
        try: fields["fare"] = int(dd["fare"]) if dd.get("fare") not in (None, "") else None
        except (ValueError, TypeError): pass
    for k in ("note", "pickup_time", "dropoff_time"):
        if k in dd: fields[k] = (dd.get(k) or None)
    if not fields: return False
    fields["updated_at"] = _now()
    sets = ", ".join(f"{k}=?" for k in fields)
    with _conn() as conn:
        cur = conn.execute(f"UPDATE elder_trips SET {sets} WHERE id=? AND driver_id=?", (*fields.values(), tid, driver_id))
        return cur.rowcount > 0

def delete_elder_trip(driver_id, tid):
    """軟刪(status=DELETED,限本人)。"""
    with _conn() as conn:
        cur = conn.execute("UPDATE elder_trips SET status='DELETED', updated_at=? WHERE id=? AND driver_id=?", (_now(), tid, driver_id))
        return cur.rowcount > 0


def admin_elder_records(month=None, driver_id=None, limit=500):
    """後台敬老明細：合併原生 elder_trips 與舊 jinti iframe 回寫 trips(type='elderly_card')。"""
    mon = (month or _now()[:7])
    try:
        y, m = int(mon[:4]), int(mon[5:7])
    except (ValueError, TypeError, IndexError):
        y, m = int(_now()[:4]), int(_now()[5:7]); mon = f"{y:04d}-{m:02d}"
    try:
        limit = max(1, min(int(limit or 500), 2000))
    except Exception:
        limit = 500
    params = [y, m]
    where_driver = ""
    if driver_id:
        where_driver = " AND t.driver_id=?"
        params.append(driver_id)
    native_sql = (
        "SELECT 'native' source, t.id, t.driver_id, d.name driver_name, d.plate, "
        "t.trip_date, COALESCE(t.pickup_time, substr(t.created_at,12,5)) pickup_time, t.dropoff_time, "
        "t.category, t.fare, t.pickup_address, t.pickup_place, t.dropoff_address, t.dropoff_place, "
        "t.note, t.client_id, t.status, t.created_at, t.updated_at "
        "FROM elder_trips t LEFT JOIN drivers d ON d.id=t.driver_id "
        "WHERE t.year=? AND t.month=? AND t.status!='DELETED'" + where_driver
    )
    legacy_params = [mon + "%"]
    legacy_where_driver = ""
    if driver_id:
        legacy_where_driver = " AND t.driver_id=?"
        legacy_params.append(driver_id)
    legacy_sql = (
        "SELECT 'jinti' source, t.id, t.driver_id, d.name driver_name, d.plate, "
        "substr(t.created_at,1,10) trip_date, substr(t.created_at,12,5) pickup_time, NULL dropoff_time, "
        "'敬老' category, t.fare, NULL pickup_address, 'jinti iframe' pickup_place, "
        "NULL dropoff_address, NULL dropoff_place, t.order_id note, t.order_id client_id, "
        "'OK' status, t.created_at, NULL updated_at "
        "FROM trips t LEFT JOIN drivers d ON d.id=t.driver_id "
        "WHERE t.type='elderly_card' AND t.created_at LIKE ?" + legacy_where_driver
    )
    with _conn() as conn:
        rows = [dict(r) for r in conn.execute(
            f"SELECT * FROM ({native_sql} UNION ALL {legacy_sql}) ORDER BY created_at DESC LIMIT ?",
            (*params, *legacy_params, limit),
        ).fetchall()]
    return {"month": mon, "items": rows}


def admin_add_elder_record(dd):
    driver_id = (dd.get("driver_id") or "").strip()
    if not driver_id:
        return {"ok": False, "error": "missing driver"}
    trip_date = (dd.get("trip_date") or _now()[:10]).strip()[:10]
    try:
        y, m = int(trip_date[:4]), int(trip_date[5:7])
    except Exception:
        y, m, trip_date = int(_now()[:4]), int(_now()[5:7]), _now()[:10]
    category = (dd.get("category") or "敬老").strip()
    if category not in _ELDER_CATS:
        category = "敬老"
    try:
        fare = int(dd.get("fare") or 0)
    except (TypeError, ValueError):
        fare = 0
    with _conn() as conn:
        if not conn.execute("SELECT 1 FROM drivers WHERE id=?", (driver_id,)).fetchone():
            return {"ok": False, "error": "driver not found"}
        seq = conn.execute(
            "SELECT COALESCE(MAX(seq_in_month),0)+1 nx FROM elder_trips WHERE driver_id=? AND year=? AND month=?",
            (driver_id, y, m),
        ).fetchone()["nx"]
        tid = "et-" + uuid.uuid4().hex[:16]
        conn.execute(
            "INSERT INTO elder_trips (id,driver_id,year,month,seq_in_month,trip_date,pickup_time,dropoff_time,category,"
            "pickup_address,pickup_place,dropoff_address,dropoff_place,fare,note,status,created_at) "
            "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (tid, driver_id, y, m, seq, trip_date, (dd.get("pickup_time") or None), (dd.get("dropoff_time") or None),
             category, (dd.get("pickup_address") or None), (dd.get("pickup_place") or None),
             (dd.get("dropoff_address") or None), (dd.get("dropoff_place") or None),
             fare, (dd.get("note") or "後台補登"), "OK", _now()),
        )
    return {"ok": True, "id": tid}


def admin_update_elder_record(record_id, dd):
    source = (dd.get("source") or "native").strip()
    try:
        fare = int(dd.get("fare")) if dd.get("fare") not in (None, "") else None
    except (TypeError, ValueError):
        fare = None
    now = _now()
    with _conn() as conn:
        if source == "jinti":
            fields = {}
            if fare is not None:
                fields["fare"] = fare
            if not fields:
                return {"ok": False, "error": "jinti records only support fare editing"}
            sets = ", ".join(f"{k}=?" for k in fields)
            cur = conn.execute(f"UPDATE trips SET {sets} WHERE id=? AND type='elderly_card'", (*fields.values(), record_id))
            return {"ok": cur.rowcount > 0}
        fields = {}
        if "category" in dd and (dd.get("category") or "").strip() in _ELDER_CATS:
            fields["category"] = dd["category"].strip()
        if fare is not None:
            fields["fare"] = fare
        for k in ("note", "pickup_time", "dropoff_time", "pickup_address", "pickup_place", "dropoff_address", "dropoff_place"):
            if k in dd:
                fields[k] = (dd.get(k) or None)
        if "trip_date" in dd and (dd.get("trip_date") or "").strip():
            trip_date = dd.get("trip_date").strip()[:10]
            fields["trip_date"] = trip_date
            try:
                fields["year"] = int(trip_date[:4]); fields["month"] = int(trip_date[5:7])
            except Exception:
                pass
        if not fields:
            return {"ok": False, "error": "nothing to update"}
        fields["updated_at"] = now
        sets = ", ".join(f"{k}=?" for k in fields)
        cur = conn.execute(f"UPDATE elder_trips SET {sets} WHERE id=?", (*fields.values(), record_id))
        return {"ok": cur.rowcount > 0}


def admin_delete_elder_record(record_id, source="native"):
    with _conn() as conn:
        if source == "jinti":
            cur = conn.execute("UPDATE trips SET fare=0 WHERE id=? AND type='elderly_card'", (record_id,))
            return {"ok": cur.rowcount > 0, "soft": "fare_zero"}
        cur = conn.execute("UPDATE elder_trips SET status='DELETED', updated_at=? WHERE id=?", (_now(), record_id))
        return {"ok": cur.rowcount > 0}


def get_elder_rates():
    """敬老費率(後台可調;get_setting 預設)。"""
    import json as _json
    def _f(k, dv):
        try: return float(get_setting(k, str(dv)) or dv)
        except (ValueError, TypeError): return dv
    def _i(k, dv):
        try: return int(float(get_setting(k, str(dv)) or dv))
        except (ValueError, TypeError): return dv
    try: admin = _json.loads(get_setting("elder_admin_fees", "[]") or "[]")
    except Exception: admin = []
    return {"subsidy_per_trip": _i("elder_subsidy_per_trip", 50), "min_trips": _i("elder_min_trips", 50),
            "max_trips": _i("elder_max_trips", 100), "fee_pct": _f("elder_fee_pct", 6.0),
            "company_pct": _f("elder_company_pct", 3.2), "easycard_pct": _f("elder_easycard_pct", 2.8),
            "admin_fees": admin if isinstance(admin, list) else []}

def set_elder_rates(dd):
    import json as _json
    keymap = {"subsidy_per_trip":"elder_subsidy_per_trip","min_trips":"elder_min_trips","max_trips":"elder_max_trips",
              "fee_pct":"elder_fee_pct","company_pct":"elder_company_pct","easycard_pct":"elder_easycard_pct"}
    for k, sk in keymap.items():
        if k in dd and dd[k] not in (None, ""):
            set_setting(sk, str(dd[k]))
    if "admin_fees" in dd and isinstance(dd["admin_fees"], list):
        set_setting("elder_admin_fees", _json.dumps(dd["admin_fees"], ensure_ascii=False))

def elder_filing(month=None):
    """月結算(每司機)。⚠️錢:補助=敬老+愛心≥50→min(,100)×$50,否則0;刷卡車資=敬老+愛心+其他(現金不算);
    抽成 fee=round(刷卡×6%),悠遊卡=round(×2.8%),南昌=fee-悠遊卡(不差1);司機月領=刷卡×94%+補助-行政費。金額整數。"""
    mon = (month or _now()[:7])
    try: y, m = int(mon[:4]), int(mon[5:7])
    except (ValueError, TypeError, IndexError):
        y, m = int(_now()[:4]), int(_now()[5:7]); mon = f"{y:04d}-{m:02d}"
    r = get_elder_rates()
    admin_total = sum(int(a.get("amount", 0) or 0) for a in r["admin_fees"])
    with _conn() as conn:
        rows = conn.execute(
            "SELECT did,nm,pl,cat,fare FROM ("
            "SELECT t.driver_id did, d.name nm, d.plate pl, t.category cat, t.fare fare, t.created_at ca "
            "FROM elder_trips t LEFT JOIN drivers d ON d.id=t.driver_id "
            "WHERE t.year=? AND t.month=? AND t.status='OK' "
            "UNION ALL "
            "SELECT t.driver_id did, d.name nm, d.plate pl, '敬老' cat, t.fare fare, t.created_at ca "
            "FROM trips t LEFT JOIN drivers d ON d.id=t.driver_id "
            "WHERE t.type='elderly_card' AND t.created_at LIKE ? AND COALESCE(t.fare,0)>0"
            ") ORDER BY ca",
            (y, m, mon + "%")).fetchall()
    by = {}
    for row in rows:
        did = row["did"]
        b = by.setdefault(did, {"name": row["nm"] or did, "plate": row["pl"] or "", "敬老":0,"愛心":0,"其他":0,"現金":0,"card_fare":0})
        cat = row["cat"]; fare = int(row["fare"] or 0)
        if cat in b and cat in ("敬老","愛心","其他","現金"): b[cat]+=1
        if cat in ("敬老","愛心","其他"): b["card_fare"]+=fare
    drivers = []
    T = {"subsidy_trips":0,"card_trips":0,"cash_trips":0,"card_fare":0,"subsidy":0,"fee":0,"company_net":0,"easycard":0,"card_payout":0,"net":0}
    for did, b in by.items():
        elig = b["敬老"]+b["愛心"]
        subsidy = (min(elig, r["max_trips"]) * r["subsidy_per_trip"]) if elig >= r["min_trips"] else 0
        cf = b["card_fare"]
        fee = round(cf * r["fee_pct"] / 100)
        easycard = round(cf * r["easycard_pct"] / 100)
        company_net = fee - easycard
        card_payout = cf - fee
        net = card_payout + subsidy - admin_total
        ctrips = b["敬老"]+b["愛心"]+b["其他"]
        drivers.append({"driver_id":did,"name":b["name"],"plate":b["plate"],
            "trips":{"敬老":b["敬老"],"愛心":b["愛心"],"其他":b["其他"],"現金":b["現金"],"total":ctrips+b["現金"]},
            "subsidy_trips":elig,"subsidy":subsidy,"card_fare":cf,"fee":fee,"company_net":company_net,
            "easycard":easycard,"card_payout":card_payout,"admin_fee":admin_total,"net":net})
        for k,v in (("subsidy_trips",elig),("card_trips",ctrips),("cash_trips",b["現金"]),("card_fare",cf),
                    ("subsidy",subsidy),("fee",fee),("company_net",company_net),("easycard",easycard),
                    ("card_payout",card_payout),("net",net)):
            T[k]+=v
    drivers.sort(key=lambda x: (-x["subsidy_trips"], -x["card_fare"]))
    return {"month": mon, "rates": r, "admin_total": admin_total, "totals": T, "drivers": drivers}


def elder_export_csv(month=None, kind="swipes"):
    """報政府 CSV(UTF-8 BOM,jinti 欄位)。kind: swipes(刷卡記錄明細,敬老+愛心)/bonus(駕駛承作獎勵金)/trips(全部含現金)。"""
    mon = (month or _now()[:7])
    try: y, m = int(mon[:4]), int(mon[5:7])
    except (ValueError, TypeError, IndexError): y, m = int(_now()[:4]), int(_now()[5:7]); mon = f"{y:04d}-{m:02d}"
    BOM = "\ufeff"
    def esc(v):
        s = "" if v is None else str(v)
        return ('"' + s.replace('"', '""') + '"') if ("," in s or '"' in s or "\n" in s) else s
    def row(cols): return ",".join(esc(c) for c in cols)
    if kind == "bonus":
        f = elder_filing(mon)
        lines = [row(["序號","姓名","車號","載客人次","獎勵金額","備註"])]
        i = 0
        for dr in f["drivers"]:
            if dr["subsidy_trips"] <= 0: continue
            i += 1; lines.append(row([i, dr["name"], dr["plate"], dr["subsidy_trips"], dr["subsidy"], ""]))
        lines.append(row(["合計","","", f["totals"]["subsidy_trips"], f["totals"]["subsidy"], ""]))
        return BOM + "\n".join(lines) + "\n", f"駕駛獎勵金彙總_{mon}.csv"
    cats = ("敬老","愛心") if kind == "swipes" else ("敬老","愛心","其他","現金")
    ph = ",".join("?" * len(cats))
    with _conn() as conn:
        rows = conn.execute(
            "SELECT * FROM ("
            "SELECT t.trip_date td, t.pickup_time pt, t.dropoff_time dt, substr(t.created_at,12,5) ct, "
            "d.name nm, d.plate pl, t.category cat, t.pickup_address pa, t.pickup_place pp, "
            "t.dropoff_address da, t.dropoff_place dp, t.fare fare, t.created_at ca "
            "FROM elder_trips t LEFT JOIN drivers d ON d.id=t.driver_id "
            f"WHERE t.year=? AND t.month=? AND t.status='OK' AND t.category IN ({ph}) "
            "UNION ALL "
            "SELECT substr(t.created_at,1,10) td, substr(t.created_at,12,5) pt, NULL dt, substr(t.created_at,12,5) ct, "
            "d.name nm, d.plate pl, '敬老' cat, NULL pa, 'jinti iframe' pp, NULL da, NULL dp, t.fare fare, t.created_at ca "
            "FROM trips t LEFT JOIN drivers d ON d.id=t.driver_id "
            "WHERE t.type='elderly_card' AND t.created_at LIKE ? AND COALESCE(t.fare,0)>0"
            ") ORDER BY td, ca",
            (y, m, *cats, mon + "%")).fetchall()
    lines = [row(["序號","日期","上車時間","下車時間","駕駛姓名","車號","卡別","上車地點","下車地點","車資"])]
    for i, r in enumerate(rows, 1):
        pu = r["pp"] or r["pa"] or ""; do = r["dp"] or r["da"] or ""
        lines.append(row([i, r["td"], (r["pt"] or r["ct"] or ""), (r["dt"] or r["ct"] or ""), r["nm"], r["pl"], r["cat"], pu, do, r["fare"]]))
    nm = "刷卡記錄明細" if kind == "swipes" else "乘車記錄"
    return BOM + "\n".join(lines) + "\n", f"{nm}_{mon}.csv"


def set_permission(driver_id: str, field: str, value: bool) -> bool:
    """設定司機權限。field: can_dispatch / is_admin / nav_enabled / can_ai_train。"""
    if field not in ("can_dispatch", "is_admin", "nav_enabled", "can_ai_train"):
        return False
    with _conn() as conn:
        conn.execute(f"UPDATE drivers SET {field}=? WHERE id=?", (1 if value else 0, driver_id))
        conn.execute(
            """UPDATE drivers
               SET role = CASE
                   WHEN is_leader=1 THEN '班長'
                   WHEN is_admin=1 AND can_dispatch=1 THEN '工程師'
                   WHEN is_admin=1 THEN '股東'
                   ELSE '司機'
               END
               WHERE id=?""",
            (driver_id,),
        )
    return True


def set_driver_role(driver_id: str, role: str | None) -> bool:
    role = normalize_driver_role(role)
    with _conn() as conn:
        cur = conn.execute("SELECT id FROM drivers WHERE id=?", (driver_id,)).fetchone()
        if not cur:
            return False
        _apply_driver_role(conn, driver_id, role)
    return True


# ──────────────────────────────────────────────────────────
# 資料庫瀏覽（後台：直接看後端資料庫內容）
# ──────────────────────────────────────────────────────────
def list_tables() -> list[dict]:
    """列出所有資料表 + 筆數。"""
    with _conn() as conn:
        names = [r["name"] for r in conn.execute(
            "SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%' ORDER BY name"
        ).fetchall()]
        out = []
        for n in names:
            cnt = conn.execute(f'SELECT COUNT(*) c FROM "{n}"').fetchone()["c"]
            out.append({"name": n, "count": cnt})
    return out


def dump_table(name: str, limit: int = 200, offset: int = 0) -> dict:
    """讀取單一資料表（唯讀，最新在前，可分頁）。表名以白名單驗證避免注入。"""
    limit = max(1, min(int(limit or 200), 1000))
    offset = max(0, int(offset or 0))
    with _conn() as conn:
        valid = {r["name"] for r in conn.execute(
            "SELECT name FROM sqlite_master WHERE type='table'").fetchall()}
        if name not in valid:
            return {"error": "查無此資料表", "columns": [], "rows": [], "total": 0}
        cols = [c["name"] for c in conn.execute(f'PRAGMA table_info("{name}")').fetchall()]
        total = conn.execute(f'SELECT COUNT(*) c FROM "{name}"').fetchone()["c"]
        # 最新在前：依 rowid 倒序（等同寫入順序的反向）
        rows = [dict(r) for r in conn.execute(
            f'SELECT * FROM "{name}" ORDER BY rowid DESC LIMIT ? OFFSET ?',
            (limit, offset)).fetchall()]
    return {"name": name, "columns": cols, "rows": rows,
            "limit": limit, "offset": offset, "total": total}


# ──────────────────────────────────────────────────────────
# AI 算力追蹤器（後台結算用）
# ──────────────────────────────────────────────────────────
def get_ai_billing_settings() -> dict:
    """AI 通話處理費基準。預設：10 秒 = 1 元。"""
    try:
        unit_seconds = int(get_setting("ai_billing_unit_seconds", "10") or 10)
    except (TypeError, ValueError):
        unit_seconds = 10
    try:
        unit_price = float(get_setting("ai_billing_unit_price", "1") or 1)
    except (TypeError, ValueError):
        unit_price = 1.0
    try:
        default_completed_seconds = int(get_setting("ai_default_completed_seconds", "20") or 20)
    except (TypeError, ValueError):
        default_completed_seconds = 20
    return {
        "unit_seconds": max(1, unit_seconds),
        "unit_price": max(0, unit_price),
        "default_completed_seconds": max(1, default_completed_seconds),
    }


def set_ai_billing_settings(unit_seconds: int, unit_price: float, default_completed_seconds: int = 20):
    set_setting("ai_billing_unit_seconds", str(max(1, int(unit_seconds))))
    set_setting("ai_billing_unit_price", str(max(0, float(unit_price))))
    set_setting("ai_default_completed_seconds", str(max(1, int(default_completed_seconds))))


def _parse_dt(s: str | None) -> datetime | None:
    if not s:
        return None
    try:
        return datetime.fromisoformat(str(s).replace("Z", "+00:00").replace(" ", "T"))
    except ValueError:
        return None


def _month_bounds(month: str | None = None) -> tuple[datetime, datetime]:
    """month: YYYY-MM；預設本月。回傳 [start, end)。"""
    now = datetime.now()
    if month:
        try:
            y, m = [int(x) for x in month[:7].split("-")]
            start = datetime(y, m, 1)
        except (ValueError, TypeError):
            start = datetime(now.year, now.month, 1)
    else:
        start = datetime(now.year, now.month, 1)
    end = datetime(start.year + (1 if start.month == 12 else 0),
                   1 if start.month == 12 else start.month + 1, 1)
    return start, end


def ai_usage_summary(month: str | None = None, limit: int = 80, day: str | None = None) -> dict:
    """依通話秒數建立「算力追蹤器」資料，不直接暴露第三方帳單。

    目前先以 calls 表為主：
    - 有 duration_seconds：直接採用。
    - 沒有秒數但有 started_at/ended_at：用時間差推估。
    - demo/舊資料若 completed 但時間差為 0：用 default_completed_seconds 補估。
    """
    cfg = get_ai_billing_settings()
    if day:
        try:
            _dy, _dm, _dd = [int(x) for x in str(day)[:10].split("-")]
            start = datetime(_dy, _dm, _dd); end = start + timedelta(days=1)
        except (ValueError, TypeError):
            start, end = _month_bounds(month); day = None
    else:
        start, end = _month_bounds(month)
    now = datetime.now()
    with _conn() as conn:
        rows = [dict(r) for r in conn.execute(
            """SELECT c.id, c.caller_number, c.started_at, c.ended_at, c.status,
                      c.duration_seconds, COALESCE(c.ai_mode,'dispatch') ai_mode,
                      COALESCE(c.billing_status,'billable') billing_status,
                      o.id order_id, o.status order_status, o.pickup_normalized,
                      o.assigned_driver_id, dr.name driver_name, dr.plate driver_plate
               FROM calls c
               LEFT JOIN dispatch_orders o ON o.id=(SELECT o2.id FROM dispatch_orders o2 WHERE o2.call_id=c.id ORDER BY o2.created_at DESC, o2.id DESC LIMIT 1)
               LEFT JOIN drivers dr ON dr.id=o.assigned_driver_id
               WHERE c.started_at>=? AND c.started_at<?
               ORDER BY c.started_at DESC""",
            (start.isoformat(), end.isoformat()),
        ).fetchall()]

    total_seconds = 0
    billable_seconds = 0
    estimated_count = 0
    billed_count = 0
    completed = active = invalid = listen = dispatch = 0
    latest_started: datetime | None = None
    enriched = []

    for r in rows:
        st = _parse_dt(r.get("started_at"))
        en = _parse_dt(r.get("ended_at"))
        if st and (latest_started is None or st > latest_started):
            latest_started = st
        dur = r.get("duration_seconds")
        estimated = False
        try:
            dur = int(dur) if dur is not None else 0
        except (TypeError, ValueError):
            dur = 0
        if dur <= 0 and st:
            if en:
                dur = max(0, int((en - st).total_seconds()))
                estimated = True
            else:
                # 尚未結束或舊髒資料不進計費，避免「開始時間到現在」把金額灌爆。
                dur = 0
        if dur <= 0 and r.get("status") == "completed":
            dur = cfg["default_completed_seconds"]
            estimated = True
        dur = max(0, dur)
        _cap = int(get_setting("max_billable_seconds", "180") or "180")   # 單通計費上限(秒):擋 FXO 漏掛斷把死時間算進去灌爆帳;0=不限
        if _cap > 0 and dur > _cap:
            dur, estimated = _cap, True

        mode = r.get("ai_mode") or "dispatch"
        bstat = r.get("billing_status") or "billable"
        is_billable = r.get("status") == "completed" and bstat == "billable" and dur > 0
        amount = (dur / cfg["unit_seconds"] * cfg["unit_price"]) if is_billable else 0

        total_seconds += dur
        if is_billable:
            billable_seconds += dur
            billed_count += 1
        if estimated:
            estimated_count += 1
        if r.get("status") == "completed":
            completed += 1
        elif r.get("status") == "active":
            active += 1
        if mode == "listen":
            listen += 1
        else:
            dispatch += 1
        if not r.get("order_id"):
            invalid += 1

        rr = dict(r)
        rr.update({
            "duration_seconds": dur,
            "estimated": estimated,
            "billable": is_billable,
            "amount": round(amount, 2),
        })
        enriched.append(rr)

    billable_amount = billable_seconds / cfg["unit_seconds"] * cfg["unit_price"]
    if day:
        projected_amount = billable_amount
    else:
        has_future_full_month_rows = bool(latest_started and latest_started > now + timedelta(hours=1))
        total_days = max(1, (end - start).days)
        elapsed_days = total_days if has_future_full_month_rows else max(1, (min(now, end) - start).days + 1)
        projected_amount = billable_amount / elapsed_days * total_days

    return {
        "month": (str(day) if day else start.strftime("%Y-%m")),
        "settings": cfg,
        "summary": {
            "total_calls": len(rows),
            "billable_calls": billed_count,
            "completed_calls": completed,
            "active_calls": active,
            "invalid_or_no_order": invalid,
            "listen_calls": listen,
            "dispatch_calls": dispatch,
            "total_seconds": total_seconds,
            "billable_seconds": billable_seconds,
            "avg_seconds": round(total_seconds / len(rows), 1) if rows else 0,
            "billable_amount": round(billable_amount),
            "projected_amount": round(projected_amount),
            "estimated_count": estimated_count,
        },
        "rows": enriched[:max(1, min(int(limit or 80), 300))],
    }


# ──────────────────────────────────────────────────────────
# 即時定位
# ──────────────────────────────────────────────────────────
def update_location(driver_id: str, lat: float, lng: float):
    """司機端回報 GPS 座標。"""
    with _conn() as conn:
        conn.execute(
            "UPDATE drivers SET lat=?, lng=?, loc_at=? WHERE id=?",
            (lat, lng, _now(), driver_id),
        )


# ──────────────────────────────────────────────────────────
# 司機動作
# ──────────────────────────────────────────────────────────
def signup(order_id: str, driver_id: str) -> str:
    """回傳 "" = 報名成功;非空字串 = 失敗原因(給錯誤回報顯示真因,不再一律「真異常」)。"""
    with _conn() as conn:
        o = conn.execute("SELECT status, callback_state FROM dispatch_orders WHERE id=?", (order_id,)).fetchone()
        if not o:
            return "訂單不存在"
        if o["status"] != "broadcasting":
            _m = {"dispatched": "已被別人接走", "completed": "已完成", "cancelled": "已流標/取消", "needs_human_review": "已轉溢單池", "pending_leader": "待班長開放"}.get(o["status"], o["status"])
            return "沒搶到(訂單" + _m + ")"
        if (o["callback_state"] or "") == "calling":
            return "AI回撥中,暫不開放報名"   # #3 AI 正在回撥客人(沒車通知)→ 正常擋,不是bug
        d = conn.execute("SELECT state, carry_order_id, is_online FROM drivers WHERE id=?", (driver_id,)).fetchone()
        if not d:
            return "查無此司機"
        if not d["is_online"]:
            return "司機不在線(連線中斷?)"
        if d["state"] == "下馬":
            return "司機已下馬"
        if d["carry_order_id"]:
            return "已滿2趟(背娃娃),不能再報名"   # E2：手上已有背娃娃→任何狀態都不能再報名
        conn.execute(
            "INSERT OR IGNORE INTO signups (order_id,driver_id,signup_at) VALUES (?,?,?)",
            (order_id, driver_id, _now()),
        )
        return ""


def cancel_signup(order_id: str, driver_id: str):
    with _conn() as conn:
        conn.execute("DELETE FROM signups WHERE order_id=? AND driver_id=?", (order_id, driver_id))


def order_still_open(order_id):
    """訂單還在廣播中/溢單池中 = 司機本來應該接得到 → 接單/報名失敗才算真異常、值得記錄。"""
    with _conn() as conn:
        r = conn.execute("SELECT status FROM dispatch_orders WHERE id=?", (order_id or "",)).fetchone()
    return bool(r and r["status"] in ("broadcasting", "needs_human_review"))


def _seconds_since(ts) -> float | None:
    if not ts:
        return None
    try:
        return max(0.0, (datetime.now() - datetime.fromisoformat(str(ts).replace(" ", "T"))).total_seconds())
    except Exception:
        return None


def _json_dumps_limited(obj, limit=9000) -> str | None:
    if obj is None:
        return None
    try:
        s = json.dumps(obj, ensure_ascii=False, default=str)
    except Exception:
        s = json.dumps({"raw": str(obj)}, ensure_ascii=False)
    return s[:limit]


def dispatch_error_context(driver_id, order_id=None, action=None, reason=None, conn=None) -> dict:
    """收集 signup/claim 失敗當下的可追蹤快照。只讀資料，失敗也不能影響主流程。"""
    ctx = {"action": action, "reason": reason, "at": _now()}
    try:
        with _use_conn(conn) as conn:
            drv = conn.execute(
                "SELECT id,name,plate,state,is_online,carry_order_id,comp_at,queue_at,rush_return_at,"
                "rush_kind,dispatched_at,last_active_at FROM drivers WHERE id=?",
                (driver_id or "",),
            ).fetchone()
            ctx["driver"] = dict(drv) if drv else None
            if drv:
                active = [dict(r) for r in conn.execute(
                    "SELECT id,status,pickup_normalized,created_at,updated_at FROM dispatch_orders "
                    "WHERE assigned_driver_id=? AND status='dispatched' ORDER BY COALESCE(fee_at,updated_at,created_at)",
                    (driver_id,),
                ).fetchall()]
                ctx["driver_active_orders"] = active
                ctx["driver_active_count"] = len(active)

            order = None
            if order_id:
                order = conn.execute(
                    "SELECT o.id,o.call_id,o.status,o.pickup_normalized,o.destination_normalized,o.assigned_driver_id,"
                    "o.broadcast_at,o.overflow_at,o.created_at,o.updated_at,o.callback_state,o.callback_mode,"
                    "o.batch_id,o.source,o.claim_rush,o.no_fee,o.cancel_reason,c.caller_number "
                    "FROM dispatch_orders o LEFT JOIN calls c ON c.id=o.call_id WHERE o.id=?",
                    (order_id,),
                ).fetchone()
            ctx["order"] = dict(order) if order else None
            if order:
                ctx["broadcast_age_sec"] = _seconds_since(order["broadcast_at"])
                ctx["overflow_age_sec"] = _seconds_since(order["overflow_at"])
                signups = [dict(r) for r in conn.execute(
                    "SELECT s.driver_id,d.name,d.plate,s.signup_at FROM signups s "
                    "LEFT JOIN drivers d ON d.id=s.driver_id WHERE s.order_id=? ORDER BY s.signup_at",
                    (order_id,),
                ).fetchall()]
                ctx["signups"] = signups
                ctx["signups_count"] = len(signups)
                round_ids = [order_id]
                if order["batch_id"]:
                    round_ids.append(order["batch_id"])
                qm = ",".join("?" * len(round_ids))
                rounds = [dict(r) for r in conn.execute(
                    f"SELECT round_id,needed,filled,winners,participants,decided_at FROM round_results "
                    f"WHERE round_id IN ({qm}) ORDER BY decided_at DESC LIMIT 3",
                    round_ids,
                ).fetchall()]
                ctx["recent_rounds"] = rounds
    except Exception as e:
        ctx["context_error"] = str(e)
    return ctx


def diagnose_claim_failure(order_id, driver_id) -> str:
    ctx = dispatch_error_context(driver_id, order_id, action="claim")
    o, d = ctx.get("order"), ctx.get("driver")
    if not o:
        return "訂單不存在"
    if o.get("callback_state") == "calling":
        return "AI 回撥中，暫不開放接走"
    if o.get("status") not in ("broadcasting", "needs_human_review"):
        status_map = {"dispatched": "已被別人接走", "completed": "已完成", "cancelled": "已取消", "pending_leader": "待班長確認"}
        return "訂單" + status_map.get(o.get("status"), str(o.get("status")))
    if not d:
        return "查無此司機"
    if not d.get("is_online"):
        return "司機不在線"
    if d.get("state") == "下馬":
        return "司機已下馬"
    if d.get("carry_order_id"):
        return "已滿 2 趟（背娃娃），不能再接"
    if int(ctx.get("driver_active_count") or 0) >= 2:
        return "已有 2 張進行中訂單"
    return "原子鎖未搶到或狀態瞬間變動"


def log_dispatch_action(action, driver_id, order_id=None, ok=False, reason=None, context=None):
    """所有 signup/claim 嘗試都留流水，方便抓「按了但沒送到/送到時已轉態」的灰色地帶。"""
    try:
        if context is None:
            context = dispatch_error_context(driver_id, order_id, action=action, reason=reason)
        with _conn() as conn:
            conn.execute(
                "INSERT INTO dispatch_action_logs (action,driver_id,order_id,ok,reason,context_json,created_at) "
                "VALUES (?,?,?,?,?,?,?)",
                (action, driver_id, order_id, 1 if ok else 0, reason, _json_dumps_limited(context), _now()),
            )
            conn.execute(
                "DELETE FROM dispatch_action_logs WHERE created_at < ?",
                ((datetime.now() - timedelta(days=45)).isoformat(),),
            )
        return True
    except Exception:
        return False


def try_late_signup_claim(order_id: str, driver_id: str) -> dict:
    """報名 POST 慢半拍，訂單剛轉溢單池時，給短暫寬限直接派給該司機。"""
    try:
        grace = int(get_setting("signup_overflow_grace_sec", "12") or "12")
    except Exception:
        grace = 12
    age = None
    with _conn() as conn:
        o = conn.execute(
            "SELECT status, overflow_at, callback_state FROM dispatch_orders WHERE id=?",
            (order_id,),
        ).fetchone()
        if not o or o["status"] != "needs_human_review":
            return {"ok": False, "reason": "訂單不是剛轉溢單池"}
        if (o["callback_state"] or "") == "calling":
            return {"ok": False, "reason": "AI 回撥中"}
        age = _seconds_since(o["overflow_at"])
    if age is None or age > grace:
        return {"ok": False, "reason": f"已轉溢單池超過寬限({grace}秒)", "age_sec": age, "grace_sec": grace}
    ok = assign_order(order_id, driver_id, as_rush=False)
    return {"ok": bool(ok), "reason": "報名慢半拍，已用寬限補派" if ok else diagnose_claim_failure(order_id, driver_id),
            "age_sec": age, "grace_sec": grace}


def log_error_report(driver_id, kind, order_id=None, reason=None, detail=None, context=None):
    """記錄司機端錯誤/問題回報(接單失敗、報名失敗、手動回報)給後台『錯誤回報』看。"""
    try:
        now = _now()
        if context is None and order_id:
            context = dispatch_error_context(driver_id, order_id, action=kind, reason=reason)
        ctx_json = _json_dumps_limited(context)
        with _conn() as conn:
            if order_id:
                old = conn.execute(
                    "SELECT id FROM error_reports WHERE driver_id=? AND kind=? AND order_id=? AND resolved=0 LIMIT 1",
                    (driver_id, kind, order_id),
                ).fetchone()
                if old:
                    conn.execute(
                        "UPDATE error_reports SET occurrences=COALESCE(occurrences,1)+1,last_at=?,reason=?,detail=?,context_json=? "
                        "WHERE id=?",
                        (now, reason, detail, ctx_json, old["id"]),
                    )
                    return False   # 同司機同單同類型已有未處理紀錄 → 不重複洗版
            d = conn.execute("SELECT name, plate FROM drivers WHERE id=?", (driver_id or "",)).fetchone()
            conn.execute(
                "INSERT INTO error_reports (driver_id, driver_name, plate, kind, order_id, reason, detail, created_at, first_at, last_at, occurrences, context_json) "
                "VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
                (driver_id, (d["name"] if d else None), (d["plate"] if d else None),
                 kind, order_id, reason, detail, now, now, now, 1, ctx_json),
            )
        return True
    except Exception:
        return False


def get_error_reports(limit=200, include_resolved=False):
    with _conn() as conn:
        q = ("SELECT id, driver_id, driver_name, plate, kind, order_id, reason, detail, created_at, resolved, "
             "COALESCE(first_at, created_at) AS first_at, COALESCE(last_at, created_at) AS last_at, "
             "COALESCE(occurrences, 1) AS occurrences, context_json "
             "FROM error_reports " + ("" if include_resolved else "WHERE resolved=0 ") +
             "ORDER BY id DESC LIMIT ?")
        return [dict(r) for r in conn.execute(q, (limit,)).fetchall()]


def resolve_error_report(rid):
    with _conn() as conn:
        conn.execute("UPDATE error_reports SET resolved=1 WHERE id=?", (rid,))
    return True


def get_noshow_phone_stats(limit=50):
    """後台追蹤：哪些電話最常乘客未到，含司機按乘客未到與班長主動拉空N。"""
    try:
        limit = max(1, min(int(limit or 50), 200))
    except Exception:
        limit = 50
    with _conn() as conn:
        rows = conn.execute(
            """
            SELECT
              c.caller_number AS phone,
              COUNT(*) AS count,
              MAX(COALESCE(o.updated_at,o.created_at)) AS last_at,
              GROUP_CONCAT(DISTINCT COALESCE(d.name,d.plate,o.assigned_driver_id)) AS drivers,
              GROUP_CONCAT(DISTINCT o.pickup_normalized) AS pickups
            FROM dispatch_orders o
            LEFT JOIN calls c ON c.id=o.call_id
            LEFT JOIN drivers d ON d.id=o.assigned_driver_id
            WHERE o.cancel_reason='noshow'
              AND c.caller_number IS NOT NULL
              AND trim(c.caller_number) <> ''
            GROUP BY c.caller_number
            ORDER BY count DESC, last_at DESC
            LIMIT ?
            """,
            (limit,),
        ).fetchall()
    out = []
    for r in rows:
        d = dict(r)
        d["drivers"] = [x for x in str(d.get("drivers") or "").split(",") if x][:8]
        d["pickups"] = [x for x in str(d.get("pickups") or "").split(",") if x][:5]
        out.append(d)
    return out


def set_online(driver_id: str, online: bool):
    """上線/下線（上班/收工）。
    - 上線：is_online=1、進排班佇列最尾（queue_at=now）、清掉舊狀態、記上線時間。
    - 下線（收工）：is_online=0 → 從上線名單消失、不算空車、地圖不顯示、不被派單；清空佇列與報名。"""
    now = _now()
    with _conn() as conn:
        if online:
            cur = conn.execute("SELECT is_online FROM drivers WHERE id=?", (driver_id,)).fetchone()
            if cur and cur["is_online"]:
                pass   # 已在線(App 重連 / 誤觸上線)→ 什麼都不動:保留出班/揹娃娃/衝趟 + 排班順位 + 手上的單 + 閒置計時(修:出班司機被洗回排班中並丟順位/清單)
            else:
                # 真的從下馬/離線回來上班 → 進排班佇列最尾(全新順位)
                conn.execute(
                    "UPDATE drivers SET is_online=1, online_since=?, last_active_at=?, state='排班中', "
                    "queue_at=?, comp_at=NULL, dispatched_at=NULL, carry_order_id=NULL, carry_rush_return_at=NULL, "
                    "carry_rush_kind=NULL, rush_return_at=NULL, rush_kind=NULL, makeup_used_at=NULL, makeup_shift_start=NULL WHERE id=?",   # 上線不再重置帳本，只清顯示旗標
                    (now, now, now, driver_id),
                )
        else:
            conn.execute(
                "UPDATE drivers SET is_online=0, state='下馬', "
                "queue_at=NULL, comp_at=NULL, dispatched_at=NULL, carry_order_id=NULL, carry_rush_return_at=NULL, carry_rush_kind=NULL, rush_return_at=NULL, rush_kind=NULL, makeup_shift_start=NULL WHERE id=?",
                (driver_id,),
            )
            conn.execute("DELETE FROM signups WHERE driver_id=?", (driver_id,))


def set_mount(driver_id: str, mounted: bool):
    """上馬/下馬。下馬保留 queue_at（順位不變），只是暫停。"""
    with _conn() as conn:
        if mounted:
            conn.execute("UPDATE drivers SET state='排班中' WHERE id=? AND state='下馬'", (driver_id,))
        else:
            conn.execute("UPDATE drivers SET state='下馬' WHERE id=? AND state='排班中'", (driver_id,))


def depart_street_hail(driver_id: str) -> str | None:
    """攔馬：路招自己載客出車。原本的班（空N/排班N）一律抽掉，變出班。
    回來時要壓回程，會重新排到最尾。"""
    now = _now()
    with _conn() as conn:
        active = conn.execute(
            "SELECT id FROM dispatch_orders WHERE assigned_driver_id=? AND status='dispatched' "
            "ORDER BY COALESCE(fee_at, updated_at, created_at) ASC LIMIT 1",
            (driver_id,),
        ).fetchone()
        if active:
            return active["id"]
        cur = conn.execute(
            "UPDATE drivers SET state='出班', dispatched_at=?, last_active_at=?, queue_at=NULL, comp_at=NULL "
            "WHERE id=? AND state IN ('排班中','下馬')",
            (now, now, driver_id),
        )
        if cur.rowcount <= 0:
            return None
        oid = str(uuid.uuid4())
        call_id = "street-" + uuid.uuid4().hex[:10]
        conn.execute(
            "INSERT INTO calls (id,caller_number,started_at,created_at,status) VALUES (?,?,?,?,'completed')",
            (call_id, None, now, now),
        )
        conn.execute(
            "INSERT INTO dispatch_orders (id,call_id,pickup_normalized,status,assigned_driver_id,"
            "broadcast_at,created_at,updated_at,source) "
            "VALUES (?,?,?, 'dispatched', ?, ?, ?, ?, 'street_hail')",
            (oid, call_id, "攔馬", driver_id, now, now, now),
        )
        return oid


def force_street_hail(driver_id: str):
    """壓表載客『強制上工』：不論原本排班/下馬/離線，一律上線 + 出班(載客中)。
    用來堵『用下馬/離線規避』——只要錶在載客，系統就強制顯示載客中並計攔馬。
    （有公司派遣的單獨處理，不會走到這。）"""
    now = _now()
    with _conn() as conn:
        conn.execute(
            "UPDATE drivers SET is_online=1, state='出班', "
            "online_since=COALESCE(online_since,?), dispatched_at=?, "
            "queue_at=NULL, comp_at=NULL, carry_order_id=NULL, carry_rush_return_at=NULL, carry_rush_kind=NULL, last_active_at=? WHERE id=?",
            (now, now, now, driver_id),
        )


def set_comp(driver_id: str):
    """班長拉空車：
    - 若司機目前正在跑公司派遣任務 → 任務自動結束（空趟作廢）：退派遣費、公司派遣趟次 -1、
      班長分潤一併取消，並把司機排進空N補償佇列（最高順位＝空1）。
    - 若司機目前沒有進行中的任務 → 只把司機拉進空N補償佇列。
    兩種情況都維持/轉排班中。"""
    now = _now()
    noshow_order_id = None
    with _conn() as conn:
        drv = conn.execute("SELECT carry_order_id, rush_kind, makeup_shift_start FROM drivers WHERE id=?", (driver_id,)).fetchone()
        carry_id = drv["carry_order_id"] if drv else None
        makeup_empty = bool(drv and drv["rush_kind"] == "makeup")
        makeup_shift = (drv["makeup_shift_start"] if makeup_empty else None)
        # 找司機目前進行中的公司派遣單 → 用 _void_to_comp 收尾（退費 + 排空N）
        active = conn.execute(
            "SELECT id FROM dispatch_orders WHERE assigned_driver_id=? AND status='dispatched' "
            "AND (? IS NULL OR id<>?) ORDER BY COALESCE(fee_at, updated_at, created_at) ASC LIMIT 1",
            (driver_id, carry_id, carry_id),
        ).fetchone()
        if active:
            _void_to_comp(conn, active["id"], driver_id)
            conn.execute(
                "UPDATE dispatch_orders SET cancel_reason='noshow', cancelled_by=COALESCE(cancelled_by,'leader_pull_comp'), updated_at=? WHERE id=?",
                (now, active["id"]),
            )
            noshow_order_id = active["id"]
        else:
            conn.execute(
                "UPDATE drivers SET state='排班中', comp_at=?, queue_at=COALESCE(queue_at,?), "
                "dispatched_at=NULL, carry_order_id=NULL, carry_rush_return_at=NULL, carry_rush_kind=NULL, "
                "rush_return_at=NULL, rush_kind=?, makeup_shift_start=? WHERE id=? AND is_online=1",
                (now, now, ("makeup" if makeup_empty else None), makeup_shift, driver_id),
            )
    if noshow_order_id:
        record_noshow(noshow_order_id)


def assign_direct(driver_id: str, by_leader: str | None = None) -> str | None:
    """班長直接指派一張任務給指定司機（跳過廣播/報名）。算公司派遣（派遣費＋班長分潤）。
    回傳 order_id；司機已在揹娃娃或不在線則回 None。"""
    ids = create_radio_orders(1)
    if not ids:
        return None
    oid = ids[0]
    if assign_order(oid, driver_id, by_leader=by_leader):
        return oid
    # 指派失敗（司機已揹娃娃/不在線）→ 作廢剛建的單，避免留孤兒廣播單
    with _conn() as conn:
        conn.execute("UPDATE dispatch_orders SET status='cancelled', cancel_reason='assign_failed', cancelled_by='system', updated_at=? WHERE id=?", (_now(), oid))
    return None


def assign_rush(driver_id: str, by_leader: str | None = None) -> str | None:
    """班長壓衝趟：直接指派一張任務給司機，但【保留排班順位】（衝趟不洗班）。
    司機顯示載客中（出班），完成載客後 queue_at 還原成原順位。
    派遣費依 rush_charges_fee() 設定（老闆未定案，先預設收）。
    #3 載客中也可壓衝趟：載客中→排到排班最後一位、排班中→保留原順位，兩者都顯示「衝趟」；不在線回 None。"""
    now = _now()
    charge = rush_charges_fee()
    with _conn() as conn:
        drv = conn.execute("SELECT state, queue_at, rush_return_at, carry_order_id FROM drivers WHERE id=? AND is_online=1", (driver_id,)).fetchone()
        if not drv:
            return None
        if drv["carry_order_id"]:
            return None
        active_now = conn.execute(
            "SELECT id FROM dispatch_orders WHERE assigned_driver_id=? AND status='dispatched' ORDER BY COALESCE(fee_at, updated_at, created_at) ASC LIMIT 1",
            (driver_id,),
        ).fetchone()
        # #3 載客中(出班)也可壓衝趟 → 不再擋（下面 state 設回排班中：載客中原位已清→自動排到最後、顯示衝趟）
        oid = str(uuid.uuid4())
        call_id = "rush-" + uuid.uuid4().hex[:10]
        conn.execute(
            "INSERT INTO calls (id,caller_number,started_at,created_at,status) VALUES (?,?,?,?,'completed')",
            (call_id, None, now, now),
        )
        # 衝趟單：建立即派出（dispatched），source='rush'
        conn.execute(
            "INSERT INTO dispatch_orders (id,call_id,pickup_normalized,status,assigned_driver_id,"
            "broadcast_at,created_at,updated_at,dispatched_by,source) "
            "VALUES (?,?,?, 'dispatched', ?, ?, ?, ?, ?, 'rush')",
            (oid, call_id, "（衝趟·聽無線電報地址）", driver_id, now, now, now, by_leader),
        )
        if active_now:
            # 已載客中壓衝趟：先掛成背娃娃；第一趟完成後再接續為「衝趟中 排班N」。
            conn.execute(
                "UPDATE drivers SET carry_order_id=?, carry_rush_return_at=?, carry_rush_kind='rush', last_active_at=? WHERE id=?",
                (oid, (drv["queue_at"] or drv["rush_return_at"] or now), now, driver_id),
            )
        else:
            # 指派但【維持排班順位】：state 保持「排班中」、不清 queue_at；rush_return_at 當「衝趟中」旗標。
            # （衝趟是快趟、會有下一通，所以不洗成出班；地圖標紅、名單顯示「衝趟中 排班N」，完成時清旗標即回原順位）
            conn.execute(
                "UPDATE drivers SET state='排班中', dispatched_at=?, last_active_at=?, "
                "comp_at=NULL, rush_return_at=COALESCE(queue_at, ?), rush_kind='rush', makeup_shift_start=NULL WHERE id=?",
                (now, now, now, driver_id),
            )
        # 派遣費 / 班長分潤：依設定鎖定（先預設收；老闆定案後關閉設定即不收）
        if charge:
            lead_at = now if by_leader else None
            conn.execute(
                "UPDATE dispatch_orders SET fee_at=?, fee_driver_id=?, lead_credit_at=?, updated_at=? WHERE id=?",
                (now, driver_id, lead_at, now, oid),
            )
            _log_dispatch_fee(conn, oid, driver_id, now)   # 衝趟接到單→記一筆派遣費(漏這條會少算)
        return oid


def log_trip(driver_id: str, ttype: str, order_id: str | None = None, fare: int = 0) -> str:
    """記一趟（dispatch / street_hail）+ 車資。回傳趟 id（給之後補車資用）。"""
    tid = str(uuid.uuid4())
    with _conn() as conn:
        conn.execute(
            "INSERT INTO trips (id,driver_id,type,order_id,fare,created_at) VALUES (?,?,?,?,?,?)",
            (tid, driver_id, ttype, order_id, int(fare or 0), _now()),
        )
    return tid


def log_elderly_trip(driver_id: str, fare: int = 0, jinti_trip_id: str | None = None) -> str | None:
    """敬老刷卡趟：iframe(jinti)登記後，把金額回寫成一筆 trips(type='elderly_card')，
    讓 driver_stats 的本日/本月車資自動把它加進去。
    用 jinti_trip_id 存進 order_id 做去重（同一筆 jinti 趟只記一次，避免 postMessage 重送重複計）。"""
    fare = int(fare or 0)
    with _conn() as conn:
        if jinti_trip_id:
            dup = conn.execute(
                "SELECT id FROM trips WHERE driver_id=? AND type='elderly_card' AND order_id=? LIMIT 1",
                (driver_id, jinti_trip_id)).fetchone()
            if dup:
                return dup["id"]   # 已記過，直接回傳、不重複
        tid = str(uuid.uuid4())
        conn.execute(
            "INSERT INTO trips (id,driver_id,type,order_id,fare,created_at) VALUES (?,?,?,?,?,?)",
            (tid, driver_id, "elderly_card", jinti_trip_id, fare, _now()),
        )
    return tid


def set_trip_fare(trip_id: str, fare: int):
    """補/更新某一趟的車資（攔馬：壓表先計趟，列印再把車資補進同一趟）。"""
    with _conn() as conn:
        conn.execute("UPDATE trips SET fare=? WHERE id=?", (int(fare or 0), trip_id))


def start_carry(driver_id: str, fare: int = 0) -> bool:
    """揹娃娃接續：結束目前這趟（記本趟車資），把揹的下一張單轉為當前載客。
    目前這趟若是公司派遣→記 dispatch（計派遣費）；若是攔馬路招→記 street_hail（不計）。"""
    now = _now()
    with _conn() as conn:
        drv = conn.execute("SELECT carry_order_id, carry_rush_return_at, carry_rush_kind FROM drivers WHERE id=?", (driver_id,)).fetchone()
        carry = drv["carry_order_id"] if drv else None
        if not carry:
            return False
        # 目前正在跑的公司派遣單（排除揹的那張）
        cur = conn.execute(
            "SELECT id, source FROM dispatch_orders WHERE assigned_driver_id=? AND status='dispatched' AND id!=? "
            "ORDER BY COALESCE(fee_at, updated_at, created_at) ASC LIMIT 1",
            (driver_id, carry),
        ).fetchone()
        active_id = cur["id"] if cur else None
        if active_id:
            conn.execute("UPDATE dispatch_orders SET status='completed', updated_at=? WHERE id=?", (now, active_id))
            if cur["source"] == "street_hail":
                ttype, oid = "street_hail", active_id
            else:
                conn.execute("UPDATE drivers SET dispatch_done=COALESCE(dispatch_done,0)+1 WHERE id=?", (driver_id,))
                ttype, oid = "dispatch", active_id
        else:
            ttype, oid = "street_hail", None
        # 揹的單轉為當前載客。若這張揹娃娃原本是衝趟/補班，接續後保留排班順位。
        if drv["carry_rush_return_at"]:
            conn.execute(
                "UPDATE drivers SET carry_order_id=NULL, carry_rush_return_at=NULL, carry_rush_kind=NULL, "
                "dispatched_at=?, state='排班中', rush_return_at=?, rush_kind=? WHERE id=?",
                (now, drv["carry_rush_return_at"], (drv["carry_rush_kind"] or "rush"), driver_id),
            )
        else:
            conn.execute(
                "UPDATE drivers SET carry_order_id=NULL, carry_rush_return_at=NULL, carry_rush_kind=NULL, dispatched_at=?, state='出班' WHERE id=?",
                (now, driver_id),
            )
    log_trip(driver_id, ttype, oid, fare)
    return True


def return_to_queue(driver_id: str, fare: int = 0, log: bool = True):
    """回程：記一趟 street_hail（不計派遣費）。
    一壓回程一律排到最尾班（清補償、清出班時間，queue_at=現在）。
    例外：若身上有衝趟標記(rush_return_at)，還原成原排班順位（衝趟不洗班）。
    log=False：只改狀態回排班、不記帳（給綠線下車用，車資等列印再補）。"""
    now = _now()
    with _conn() as conn:
        d = conn.execute("SELECT rush_return_at FROM drivers WHERE id=?", (driver_id,)).fetchone()
        qat = (d["rush_return_at"] if d and d["rush_return_at"] else now)
        conn.execute(
            "UPDATE drivers SET state='排班中', queue_at=?, comp_at=NULL, dispatched_at=NULL, "
            "carry_order_id=NULL, carry_rush_return_at=NULL, carry_rush_kind=NULL, rush_return_at=NULL, rush_kind=NULL, makeup_shift_start=NULL, last_active_at=? WHERE id=?",
            (qat, now, driver_id),
        )
    if log:
        log_trip(driver_id, "street_hail", None, fare)


def complete_order(order_id: str, driver_id: str, fare: int = 0,
                   dropoff_lat: float | None = None, dropoff_lng: float | None = None,
                   dropoff_address: str | None = None) -> bool:
    """完成公司派遣單。記一趟 dispatch（計派遣費）+ 車資 + 下車點經緯度與反查地址。
    完成後有揹娃娃單則接續，否則回排班最後。"""
    now = _now()
    with _conn() as conn:
        order = conn.execute(
            "SELECT source FROM dispatch_orders WHERE id=? AND assigned_driver_id=? AND status='dispatched'",
            (order_id, driver_id),
        ).fetchone()
        if not order:
            return False
        is_street_hail = order["source"] == "street_hail"
        cur = conn.execute(
            "UPDATE dispatch_orders SET status='completed', updated_at=?, "
            "dropoff_lat=?, dropoff_lng=?, dropoff_address=?, dropoff_at=? "
            "WHERE id=? AND assigned_driver_id=? AND status='dispatched'",
            (now, dropoff_lat, dropoff_lng, dropoff_address, now, order_id, driver_id),
        )
        if cur.rowcount == 0:
            return False
        # 完成派遣趟：累計履約分子 + 記出車活動
        if is_street_hail:
            conn.execute("UPDATE drivers SET last_active_at=? WHERE id=?", (now, driver_id))
        else:
            conn.execute("UPDATE drivers SET dispatch_done=COALESCE(dispatch_done,0)+1, last_active_at=? WHERE id=?",
                         (now, driver_id))
        drv = conn.execute("SELECT carry_order_id, rush_return_at, carry_rush_return_at, carry_rush_kind FROM drivers WHERE id=?", (driver_id,)).fetchone()
        carry = drv["carry_order_id"] if drv else None
        rush_ret = drv["rush_return_at"] if drv else None
        if carry:
            if drv["carry_rush_return_at"]:
                # 完成當前 → 背娃娃若是衝趟/補班，接手後顯示「衝趟中 排班N」並保留該順位。
                conn.execute(
                    "UPDATE drivers SET state='排班中', carry_order_id=NULL, dispatched_at=?, "
                    "queue_at=?, rush_return_at=?, rush_kind=?, carry_rush_return_at=NULL, carry_rush_kind=NULL, makeup_shift_start=NULL WHERE id=?",
                    (now, drv["carry_rush_return_at"], drv["carry_rush_return_at"], (drv["carry_rush_kind"] or "rush"), driver_id),
                )
            else:
                # 完成當前 → 一般背娃娃接手變當前載客單，司機轉一般「出班」。
                conn.execute(
                    "UPDATE drivers SET state='出班', carry_order_id=NULL, dispatched_at=?, "
                    "queue_at=NULL, rush_return_at=NULL, rush_kind=NULL, carry_rush_return_at=NULL, carry_rush_kind=NULL, makeup_shift_start=NULL WHERE id=?",
                    (now, driver_id),
                )
        elif rush_ret:
            # 衝趟完成：還原原排班順位（不排到最尾），清掉衝趟標記
            conn.execute(
                "UPDATE drivers SET state='排班中', queue_at=?, dispatched_at=NULL, carry_rush_return_at=NULL, carry_rush_kind=NULL, rush_return_at=NULL, rush_kind=NULL, makeup_shift_start=NULL WHERE id=?",
                (rush_ret, driver_id),
            )
        else:
            conn.execute(
                "UPDATE drivers SET state='排班中', queue_at=?, dispatched_at=NULL, carry_rush_return_at=NULL, carry_rush_kind=NULL WHERE id=?",
                (now, driver_id),
            )
    log_trip(driver_id, "street_hail" if is_street_hail else "dispatch", order_id, fare)
    return True


def complete_active_orders(driver_id):
    """司機下線/被踢時,把名下還在 dispatched 的單自動完成(防殭屍單;系統完成、fare=0)。回完成張數。"""
    with _conn() as conn:
        oids = [r["id"] for r in conn.execute(
            "SELECT id FROM dispatch_orders WHERE assigned_driver_id=? AND status='dispatched' "
            "ORDER BY COALESCE(fee_at, updated_at, created_at) ASC", (driver_id,)).fetchall()]
    n = 0
    for oid in oids:
        if complete_order(oid, driver_id, 0):
            n += 1
    return n


def driver_is_carrying(driver_id):
    """載客中?(出班 / 背娃娃 / 名下有 dispatched 單)→ 用於擋下馬。"""
    with _conn() as conn:
        r = conn.execute("SELECT state, carry_order_id FROM drivers WHERE id=?", (driver_id,)).fetchone()
        if not r:
            return False
        if r["state"] == "出班" or r["carry_order_id"]:
            return True
        return conn.execute("SELECT COUNT(*) c FROM dispatch_orders WHERE assigned_driver_id=? AND status='dispatched'", (driver_id,)).fetchone()["c"] > 0


def driver_stats(driver_id: str, conn=None) -> dict:
    """記帳統計：今日/本月車資、本月公司派遣趟、攔馬趟、本月派遣費。"""
    if conn is None:                       # 連線洩漏修法:整個函式跑在同一條會自動關的連線(避免 _use_conn(None) 第一個 with 後關掉、後面 get_driver(conn) 用到已關連線)
        with _conn() as _c:
            return driver_stats(driver_id, conn=_c)
    today = datetime.now().strftime("%Y-%m-%d")
    month = datetime.now().strftime("%Y-%m")
    with _use_conn(conn) as conn:
        rows = [dict(r) for r in conn.execute(
            "SELECT type,fare,created_at FROM trips WHERE driver_id=?", (driver_id,)).fetchall()]
        # 派遣費趟數：改用流水帳 dispatch_fee_log —— 每次接單記一筆(空趟才標退)→ 再派重得標也各算一筆
        fee_rows = [dict(r) for r in conn.execute(
            "SELECT at AS fee_at FROM dispatch_fee_log WHERE driver_id=? AND voided_at IS NULL", (driver_id,)).fetchall()]
    today_income = sum(r["fare"] for r in rows if (r["created_at"] or "")[:10] == today)   # 車資（完成記帳）
    month_income = sum(r["fare"] for r in rows if (r["created_at"] or "")[:7] == month)
    today_trips = sum(1 for r in rows if (r["created_at"] or "")[:10] == today)
    month_street = sum(1 for r in rows if (r["created_at"] or "")[:7] == month and r["type"] == "street_hail")
    # 本月敬老刷卡趟（金額已在上面的 today_income/month_income 一併計入，這裡只多回一個趟數參考）
    month_elderly = sum(1 for r in rows if (r["created_at"] or "")[:7] == month and r["type"] == "elderly_card")
    # 本月公司派遣趟（要收派遣費的）= 派出即計
    month_dispatch = sum(1 for r in fee_rows if (r["fee_at"] or "")[:7] == month)
    # 本日趟數（#5 個人頁）：本日公司派遣趟、本日攔馬趟
    today_dispatch = sum(1 for r in fee_rows if (r["fee_at"] or "")[:10] == today)
    today_street = sum(1 for r in rows if (r["created_at"] or "")[:10] == today and r["type"] == "street_hail")

    # 履約率 + 評價（派遣分數權重用）
    d = get_driver(driver_id, conn=conn) or {}
    rating = round(float(d.get("rating") or 5.0), 1)
    reassign = int(d.get("reassign_count") or 0)
    # 履約率 = 完成派遣趟 /（完成派遣趟 + 再派次數），用歷史累計欄位。
    done_dispatch = int(d.get("dispatch_done") or 0)
    denom = done_dispatch + reassign
    fulfillment = round(done_dispatch / denom * 100) if denom > 0 else 100

    # 派車班長分潤：只要「派出+有人接單」就計（lead_credit_at 在派出當下鎖定），
    # 之後司機再派 / 是否完成 都不影響、不退錢。每趟分潤 2 元。
    with _use_conn(conn) as conn:
        lead_rows = conn.execute(
            "SELECT status, lead_credit_at FROM dispatch_orders WHERE dispatched_by=? AND lead_credit_at IS NOT NULL",
            (driver_id,)).fetchall()
    lead_dispatched = sum(1 for r in lead_rows if (r["lead_credit_at"] or "")[:7] == month)
    lead_completed = sum(1 for r in lead_rows if r["status"] == "completed" and (r["lead_credit_at"] or "")[:7] == month)

    return {
        "today_income": today_income,
        "month_income": month_income,
        "today_trips": today_trips,
        "month_dispatch": month_dispatch,
        "month_street": month_street,
        "month_elderly": month_elderly,    # 本月敬老刷卡趟數（金額已含在 month_income）
        "today_dispatch": today_dispatch,
        "today_street": today_street,
        "month_fee": month_dispatch * DISPATCH_FEE,
        "rating": rating,                  # 乘客評價 1~5
        "fulfillment": fulfillment,        # 履約率 %
        "reassign_count": reassign,
        "lead_dispatched": lead_dispatched,                          # 本月以班長身分派出且有人接單的趟數（即計、不退）
        "lead_completed": lead_completed,                            # 其中已完成的趟數（參考用）
        "lead_commission": lead_dispatched * LEADER_COMMISSION,      # 本月派單分潤（派出即計 × 2，再派也算）
        "dispatch_mode": get_dispatch_mode(),  # 目前派車模式 + 四項權重
        "dispatch_modes": DISPATCH_MODES,       # 全部可選模式（未來切換用）
    }


def driver_stats_batch(driver_ids: list[str] | set[str] | tuple[str, ...], conn=None) -> dict[str, dict]:
    """Batch version for admin feed; avoids scanning trip/fee tables once per driver."""
    ids = [str(x) for x in dict.fromkeys(driver_ids or []) if x]
    if not ids:
        return {}
    today = datetime.now().strftime("%Y-%m-%d")
    month = datetime.now().strftime("%Y-%m")
    mode = get_dispatch_mode()
    qm = ",".join("?" * len(ids))
    stats = {
        driver_id: {
            "today_income": 0,
            "month_income": 0,
            "today_trips": 0,
            "month_dispatch": 0,
            "month_street": 0,
            "month_elderly": 0,
            "today_dispatch": 0,
            "today_street": 0,
            "month_fee": 0,
            "rating": 5.0,
            "fulfillment": 100,
            "reassign_count": 0,
            "lead_dispatched": 0,
            "lead_completed": 0,
            "lead_commission": 0,
            "dispatch_mode": mode,
            "dispatch_modes": DISPATCH_MODES,
        }
        for driver_id in ids
    }
    with _use_conn(conn) as conn:
        for r in conn.execute(
            f"SELECT id, rating, reassign_count, dispatch_done FROM drivers WHERE id IN ({qm})",
            ids,
        ).fetchall():
            d = stats.get(r["id"])
            if not d:
                continue
            rating = round(float(r["rating"] or 5.0), 1)
            reassign = int(r["reassign_count"] or 0)
            done_dispatch = int(r["dispatch_done"] or 0)
            denom = done_dispatch + reassign
            d.update({
                "rating": rating,
                "reassign_count": reassign,
                "fulfillment": round(done_dispatch / denom * 100) if denom > 0 else 100,
            })

        trip_params = [today, today, today, *ids, month]
        for r in conn.execute(
            f"""SELECT driver_id,
                       COALESCE(SUM(CASE WHEN substr(created_at,1,10)=? THEN COALESCE(fare,0) ELSE 0 END),0) AS today_income,
                       COALESCE(SUM(COALESCE(fare,0)),0) AS month_income,
                       COALESCE(SUM(CASE WHEN substr(created_at,1,10)=? THEN 1 ELSE 0 END),0) AS today_trips,
                       COALESCE(SUM(CASE WHEN type='street_hail' THEN 1 ELSE 0 END),0) AS month_street,
                       COALESCE(SUM(CASE WHEN type='elderly_card' THEN 1 ELSE 0 END),0) AS month_elderly,
                       COALESCE(SUM(CASE WHEN substr(created_at,1,10)=? AND type='street_hail' THEN 1 ELSE 0 END),0) AS today_street
                FROM trips
                WHERE driver_id IN ({qm}) AND substr(created_at,1,7)=?
                GROUP BY driver_id""",
            trip_params,
        ).fetchall():
            d = stats.get(r["driver_id"])
            if not d:
                continue
            d.update({
                "today_income": int(r["today_income"] or 0),
                "month_income": int(r["month_income"] or 0),
                "today_trips": int(r["today_trips"] or 0),
                "month_street": int(r["month_street"] or 0),
                "month_elderly": int(r["month_elderly"] or 0),
                "today_street": int(r["today_street"] or 0),
            })

        fee_params = [today, *ids, month]
        for r in conn.execute(
            f"""SELECT driver_id,
                       COALESCE(SUM(CASE WHEN substr(at,1,10)=? THEN 1 ELSE 0 END),0) AS today_dispatch,
                       COUNT(*) AS month_dispatch
                FROM dispatch_fee_log
                WHERE driver_id IN ({qm}) AND voided_at IS NULL AND substr(at,1,7)=?
                GROUP BY driver_id""",
            fee_params,
        ).fetchall():
            d = stats.get(r["driver_id"])
            if not d:
                continue
            month_dispatch = int(r["month_dispatch"] or 0)
            d.update({
                "today_dispatch": int(r["today_dispatch"] or 0),
                "month_dispatch": month_dispatch,
                "month_fee": month_dispatch * DISPATCH_FEE,
            })

        lead_params = [*ids, month]
        for r in conn.execute(
            f"""SELECT dispatched_by AS driver_id,
                       COALESCE(SUM(CASE WHEN status='completed' THEN 1 ELSE 0 END),0) AS lead_completed,
                       COUNT(*) AS lead_dispatched
                FROM dispatch_orders
                WHERE dispatched_by IN ({qm}) AND lead_credit_at IS NOT NULL AND substr(lead_credit_at,1,7)=?
                GROUP BY dispatched_by""",
            lead_params,
        ).fetchall():
            d = stats.get(r["driver_id"])
            if not d:
                continue
            lead_dispatched = int(r["lead_dispatched"] or 0)
            d.update({
                "lead_dispatched": lead_dispatched,
                "lead_completed": int(r["lead_completed"] or 0),
                "lead_commission": lead_dispatched * LEADER_COMMISSION,
            })
    return stats


# ──────────────────────────────────────────────────────────
# 支出（後台拆帳用）
# ──────────────────────────────────────────────────────────
def add_expense(item: str, amount: int, category: str = "", spent_at: str = "", note: str = "") -> str:
    eid = str(uuid.uuid4())
    if not spent_at:
        spent_at = datetime.now().strftime("%Y-%m-%d")
    with _conn() as conn:
        conn.execute(
            "INSERT INTO expenses (id,item,category,amount,spent_at,note,created_at) VALUES (?,?,?,?,?,?,?)",
            (eid, item, category, int(amount or 0), spent_at, note, _now()),
        )
    return eid


def list_expenses(month: str | None = None) -> list[dict]:
    """列出支出；month='YYYY-MM' 則只列該月，否則全部（新到舊）。"""
    with _conn() as conn:
        rows = [dict(r) for r in conn.execute(
            "SELECT * FROM expenses ORDER BY spent_at DESC, created_at DESC").fetchall()]
    if month:
        rows = [r for r in rows if (r.get("spent_at") or "")[:7] == month]
    return rows


def delete_expense(eid: str):
    with _conn() as conn:
        conn.execute("DELETE FROM expenses WHERE id=?", (eid,))


def company_stats() -> dict:
    """後台營收總覽：今日/本月 車資總額、公司派遣趟、攔馬趟、應收派遣費，含各司機明細。"""
    today = datetime.now().strftime("%Y-%m-%d")
    month = datetime.now().strftime("%Y-%m")
    with _conn() as conn:
        trips = [dict(r) for r in conn.execute(
            "SELECT driver_id,type,fare,created_at FROM trips").fetchall()]
        drivers = [dict(r) for r in conn.execute(
            "SELECT id,name FROM drivers ORDER BY id").fetchall()]
        # 派遣費事件：改用流水帳 dispatch_fee_log（每次接單一筆、空趟才退）→ 與司機端 driver_stats 一致
        fee_events = [dict(r) for r in conn.execute(
            "SELECT at AS fee_at, driver_id AS fee_driver_id FROM dispatch_fee_log WHERE voided_at IS NULL").fetchall()]
        # 班長分潤：每張班長派的單算一次（lead_credit_at 鎖定，再派/完成不影響）
        lead_rows = [dict(r) for r in conn.execute(
            "SELECT lead_credit_at, dispatched_by FROM dispatch_orders WHERE lead_credit_at IS NOT NULL").fetchall()]
        # 派出趟分類(以 fee_at 為準,每單一次;管理員+班長+系統自動+司機自接 = 總派出趟)
        #   管理員=dispatched_by→is_admin1 / 班長=is_admin0&can_dispatch1 / 系統自動仲裁=by NULL&有lead / 司機自接溢單衝趟=by NULL&無lead
        cat_rows = [dict(r) for r in conn.execute(
            "SELECT o.fee_at AS fee_at, CASE "
            "WHEN o.dispatched_by IS NOT NULL AND o.dispatched_by<>'' AND COALESCE(d.is_admin,0)=1 THEN 'admin' "
            "WHEN o.dispatched_by IS NOT NULL AND o.dispatched_by<>'' THEN 'leader' "
            "WHEN o.lead_credit_at IS NOT NULL THEN 'auto' ELSE 'self' END AS cat "
            "FROM dispatch_orders o LEFT JOIN drivers d ON d.id=o.dispatched_by WHERE o.fee_at IS NOT NULL").fetchall()]
        cancels = [dict(r) for r in conn.execute(
            "SELECT cancel_reason AS cr, created_at FROM dispatch_orders WHERE status='cancelled'").fetchall()]
        _isub = conn.execute(
            "WITH inv AS (SELECT o.id, c.caller_number num, COALESCE(c.duration_seconds,0) dur, c.started_at st, "
            "(o.pickup_normalized LIKE '%待補%' OR o.pickup_normalized LIKE '%待確認%' OR o.pickup_normalized IS NULL) noaddr "
            "FROM dispatch_orders o JOIN calls c ON o.call_id=c.id "
            "WHERE o.status='cancelled' AND o.cancel_reason='invalid' AND substr(o.created_at,1,10)=?), "
            "cat AS (SELECT CASE "
            "WHEN EXISTS(SELECT 1 FROM dispatch_orders o JOIN calls c0 ON o.call_id=c0.id WHERE c0.caller_number=inv.num AND o.id<>inv.id AND o.created_at<inv.st AND (o.status IN ('dispatched','broadcasting','needs_human_review','pending_leader') OR o.updated_at>inv.st)) THEN 'repeat' "
            "WHEN dur<=5 THEN 'hangup' WHEN noaddr THEN 'noaddr' ELSE 'other' END k FROM inv) "
            "SELECT COALESCE(SUM(k='repeat'),0), COALESCE(SUM(k='hangup'),0), COALESCE(SUM(k='noaddr'),0), COALESCE(SUM(k='other'),0) FROM cat",
            (today,)).fetchone()
        _chase_n = conn.execute(
            "SELECT COUNT(*) FROM calls c1 WHERE substr(c1.started_at,1,10)=? AND c1.caller_number IS NOT NULL AND c1.caller_number<>'' "
            "AND EXISTS(SELECT 1 FROM dispatch_orders o JOIN calls c0 ON o.call_id=c0.id WHERE c0.caller_number=c1.caller_number AND c0.id<>c1.id AND o.created_at<c1.started_at AND (o.status IN ('dispatched','broadcasting','needs_human_review','pending_leader') OR o.updated_at>c1.started_at))",
            (today,)).fetchone()[0]
        _chased = conn.execute(
            "SELECT drv, COUNT(*) n FROM (SELECT (SELECT d.name FROM dispatch_orders o JOIN calls c3 ON o.call_id=c3.id JOIN drivers d ON d.id=o.assigned_driver_id "
            "WHERE c3.caller_number=c1.caller_number AND o.assigned_driver_id IS NOT NULL AND o.created_at<c1.started_at AND (o.status='dispatched' OR o.updated_at>c1.started_at) ORDER BY o.created_at DESC LIMIT 1) drv "
            "FROM calls c1 WHERE substr(c1.started_at,1,10)=? AND c1.caller_number IS NOT NULL AND c1.caller_number<>'' "
            "AND EXISTS(SELECT 1 FROM dispatch_orders o JOIN calls c0 ON o.call_id=c0.id WHERE c0.caller_number=c1.caller_number AND c0.id<>c1.id AND o.created_at<c1.started_at AND (o.status IN ('dispatched','broadcasting','needs_human_review','pending_leader') OR o.updated_at>c1.started_at))) "
            "WHERE drv IS NOT NULL GROUP BY drv ORDER BY n DESC LIMIT 10",
            (today,)).fetchall()
        _mvalid = conn.execute(
            "SELECT COUNT(*) FROM calls c WHERE substr(c.started_at,1,7)=? "
            "AND EXISTS(SELECT 1 FROM dispatch_orders o WHERE o.call_id=c.id)", (month,)).fetchone()[0]   # 本月有效電話=有建單(distinct call)
        _mchase = conn.execute(
            "SELECT COUNT(*) FROM calls c1 WHERE substr(c1.started_at,1,7)=? AND c1.caller_number IS NOT NULL AND c1.caller_number<>'' "
            "AND EXISTS(SELECT 1 FROM dispatch_orders o JOIN calls c0 ON o.call_id=c0.id WHERE c0.caller_number=c1.caller_number AND c0.id<>c1.id AND o.created_at<c1.started_at AND (o.status IN ('dispatched','broadcasting','needs_human_review','pending_leader') OR o.updated_at>c1.started_at))",
            (month,)).fetchone()[0]   # 本月催車電話(客人已有進行中單又打來)
        _mcalls = conn.execute(
            "SELECT COUNT(*) FROM calls c WHERE substr(c.started_at,1,7)=? AND COALESCE(c.ai_mode,'dispatch')<>'listen'", (month,)).fetchone()[0]   # 本月來電總量(不重複·非旁聽)
        _mdup = conn.execute(
            "SELECT COUNT(*) FROM (SELECT c.id FROM calls c JOIN dispatch_orders o ON o.call_id=c.id WHERE substr(c.started_at,1,7)=? GROUP BY c.id HAVING COUNT(o.id)>1)", (month,)).fetchone()[0]   # 一通建>1張單的電話數
        _mpart = conn.execute(
            "SELECT SUM(CASE WHEN lo.st='completed' THEN 1 ELSE 0 END), "
            "SUM(CASE WHEN lo.st IN ('dispatched','broadcasting','needs_human_review','pending_leader') THEN 1 ELSE 0 END), "
            "SUM(CASE WHEN lo.st='cancelled' AND lo.cr='invalid' THEN 1 ELSE 0 END), "
            "SUM(CASE WHEN lo.st='cancelled' AND lo.cr='overflow_expired' THEN 1 ELSE 0 END), "
            "SUM(CASE WHEN lo.st='cancelled' AND lo.cr='deleted' THEN 1 ELSE 0 END), "
            "SUM(CASE WHEN lo.st='cancelled' AND (lo.cr IS NULL OR lo.cr NOT IN ('invalid','overflow_expired','deleted')) THEN 1 ELSE 0 END), "
            "COUNT(lo.oid) FROM calls c "
            "LEFT JOIN (SELECT o.id oid, o.call_id, o.status st, o.cancel_reason cr FROM dispatch_orders o WHERE o.id=(SELECT o2.id FROM dispatch_orders o2 WHERE o2.call_id=o.call_id ORDER BY o2.created_at DESC, o2.id DESC LIMIT 1)) lo ON lo.call_id=c.id "
            "WHERE substr(c.started_at,1,7)=? AND COALESCE(c.ai_mode,'dispatch')<>'listen'", (month,)).fetchone()   # 通級:每通看最新一張單依下場拆(完成/服務中/建單壓無效/推掉系統/推掉人工/其他取消/有效電話總) → 各格加總=有效電話

    def inc(rs):     # 車資總額（完成時記帳）
        return sum(r["fare"] for r in rs)
    def street(rs):  # 攔馬趟（完成時記帳）
        return sum(1 for r in rs if r["type"] == "street_hail")

    def fee_block(key):  # key=10→今日, 7→本月
        per = today if key == 10 else month
        disp = sum(1 for r in fee_events if (r["fee_at"] or "")[:key] == per)         # 派遣費筆數(流水帳,每次接單)
        lead = sum(1 for r in lead_rows if (r["lead_credit_at"] or "")[:key] == per)  # 班長派的單數(per 單)
        fee = disp * DISPATCH_FEE
        comm = lead * LEADER_COMMISSION
        cr = [r for r in cat_rows if (r["fee_at"] or "")[:key] == per]                # 派出趟分類(每單一次)
        _bc = lambda t: sum(1 for r in cr if r["cat"] == t)
        return {"dispatch": disp, "fee": fee, "lead_orders": lead,
                "lead_commission": comm, "company_net": fee - comm,
                "dispatch_total": len(cr), "by_admin": _bc("admin"), "by_leader": _bc("leader"),
                "by_auto": _bc("auto"), "by_self": _bc("self")}

    today_trips = [r for r in trips if (r["created_at"] or "")[:10] == today]
    month_trips = [r for r in trips if (r["created_at"] or "")[:7] == month]
    def cancel_blk(key):
        per = today if key == 10 else month
        cs = [r for r in cancels if (r["created_at"] or "")[:key] == per]
        def c(reason): return sum(1 for r in cs if (r["cr"] or "other") == reason)
        known = ("invalid", "deleted", "overflow_expired", "cleared", "assign_failed")
        return {"invalid": c("invalid"), "deleted": c("deleted"), "expired": c("overflow_expired"),
                "cleared": c("cleared"), "assign_failed": c("assign_failed"),
                "other": sum(1 for r in cs if (r["cr"] or "other") not in known), "total": len(cs)}
    today_blk = {**fee_block(10), "income": inc(today_trips), "street": street(today_trips), "cancel": cancel_blk(10)}
    month_blk = {**fee_block(7), "income": inc(month_trips), "street": street(month_trips), "cancel": cancel_blk(7)}
    today_blk["cancel"]["sub"] = {"repeat": (_isub[0] if _isub else 0), "hangup": (_isub[1] if _isub else 0), "noaddr": (_isub[2] if _isub else 0), "other": (_isub[3] if _isub else 0)}   # 無效細分:催車重複/掛斷<=5s/無地址/其他
    today_blk["chase"] = _chase_n   # 今日催車來電數(40分內同號重撥)
    today_blk["chased_drivers"] = [{"name": r[0], "n": r[1]} for r in _chased]   # 被催車的司機(聚合)
    month_blk["valid_calls"] = _mvalid   # 本月有效電話(有建單)
    month_blk["chase"] = _mchase         # 本月催車電話
    _p = _mpart or (0, 0, 0, 0, 0, 0, 0)
    month_blk["calls_total"] = _mcalls                       # 本月來電(不重複·非旁聽)
    month_blk["no_order"] = _mcalls - _mvalid                # 無建單/無效(= calls_total - valid_calls,保證加得起來)
    month_blk["dup_calls"] = _mdup                           # 一通多單的電話數
    month_blk["ord_done"] = _p[0] or 0                       # 完成
    month_blk["ord_serving"] = _p[1] or 0                    # 服務中(已派出/廣播/溢單/待班長)
    month_blk["ord_invalid"] = _p[2] or 0                    # 建單壓無效
    month_blk["ord_rej_sys"] = _p[3] or 0                    # 推掉·系統過期清
    month_blk["ord_rej_man"] = _p[4] or 0                    # 推掉·人工刪
    month_blk["ord_rejected"] = (_p[3] or 0) + (_p[4] or 0)  # 推掉合計(call-based 統一基準)
    month_blk["ord_cancel_other"] = _p[5] or 0               # 其他取消(回撥/未標)
    month_blk["ord_total"] = _p[6] or 0                      # 有效電話對應的單總數
    month_blk["redispatch"] = month_blk["dispatch"] - month_blk["dispatch_total"]  # 再派=派遣趟(事件)-總派出趟(單)

    per_driver = []
    for d in drivers:
        did = d["id"]
        mt = [r for r in month_trips if r["driver_id"] == did]
        tt = [r for r in today_trips if r["driver_id"] == did]
        # 本月被收派遣費的趟數（流水帳，每次接單算一筆，含再派重得標；空趟退）
        m_disp = sum(1 for r in fee_events if r["fee_driver_id"] == did and (r["fee_at"] or "")[:7] == month)
        per_driver.append({
            "id": did, "name": d["name"],
            "today_income": inc(tt), "today_trips": len(tt),
            "month_income": inc(mt), "month_dispatch": m_disp,
            "month_street": street(mt), "month_fee": m_disp * DISPATCH_FEE,
        })

    # ── 車行收支結算（基本月費 + 派遣費淨收 − 本月支出） ──
    base_fee = get_base_fee()
    car_count = len(drivers)
    base_income = base_fee * car_count
    expense_rows = list_expenses(month)
    expense_month = sum(int(r.get("amount") or 0) for r in expense_rows)
    dispatch_net = month_blk.get("company_net", month_blk.get("fee", 0))  # 派遣費扣掉班長抽成後
    company_income = base_income + dispatch_net          # 車行本月總收入
    net_profit = company_income - expense_month          # 本月淨利

    # 老闆（股東）拆帳：依各自比例分本月淨利
    partners = get_partners()
    total_share = sum(p["share"] for p in partners) or 1
    partner_split = [{
        "name": p["name"], "share": p["share"],
        "amount": round(net_profit * p["share"] / total_share),
    } for p in partners]

    settlement = {
        "base_fee": base_fee, "car_count": car_count, "base_income": base_income,
        "dispatch_fee": month_blk.get("fee", 0),
        "lead_commission": month_blk.get("lead_commission", 0),
        "dispatch_net": dispatch_net,
        "company_income": company_income,
        "expense_month": expense_month,
        "net_profit": net_profit,
        "partners": partner_split,
        "total_share": total_share,
    }
    return {"today": today_blk, "month": month_blk, "per_driver": per_driver,
            "settlement": settlement, "expenses": expense_rows}


def _log_dispatch_fee(conn, order_id, driver_id, at):
    """派遣費流水帳：每次有人接到單就記一筆（之後空趟才由 _void_dispatch_fee 標退）。"""
    if driver_id:
        conn.execute("INSERT INTO dispatch_fee_log (order_id, driver_id, at) VALUES (?,?,?)", (order_id, driver_id, at))


def _void_dispatch_fee(conn, order_id, driver_id, at):
    """空趟退派遣費：把該司機在該單『未退』的流水帳標退（通常一筆）。再派/完成不呼叫＝不退。"""
    if driver_id:
        conn.execute("UPDATE dispatch_fee_log SET voided_at=? WHERE order_id=? AND driver_id=? AND voided_at IS NULL", (at, order_id, driver_id))


def _void_to_comp(conn, order_id: str, driver_id: str | None):
    """空趟作廢的共用邏輯：
    - 訂單設 cancelled，並『退派遣費』：清掉 fee_at/fee_driver_id/lead_credit_at
      → 該趟不再計入公司派遣費、不算司機趟次、班長分潤也一併取消。
    - 司機（若有）進空N補償佇列（最高優先），順位保留。
    - 清掉這張單的報名。"""
    now = _now()
    conn.execute(
        "UPDATE dispatch_orders SET status='cancelled', "
        "fee_at=NULL, fee_driver_id=NULL, lead_credit_at=NULL, updated_at=? WHERE id=?",
        (now, order_id),
    )
    _void_dispatch_fee(conn, order_id, driver_id, now)   # 空趟→標退這位司機在這單的派遣費流水帳
    if driver_id:
        drv = conn.execute(
            "SELECT carry_order_id, rush_kind, makeup_shift_start, carry_rush_kind FROM drivers WHERE id=?",
            (driver_id,),
        ).fetchone()
        carry_id = drv["carry_order_id"] if drv else None
        makeup_empty = bool(drv and ((drv["rush_kind"] == "makeup") or (carry_id == order_id and drv["carry_rush_kind"] == "makeup")))
        makeup_shift = (drv["makeup_shift_start"] if (drv and makeup_empty) else None)
        remaining = conn.execute(
            "SELECT id FROM dispatch_orders WHERE assigned_driver_id=? AND status='dispatched' AND id<>? "
            "ORDER BY COALESCE(fee_at, updated_at, created_at) ASC",
            (driver_id, order_id),
        ).fetchall()
        if remaining:
            if carry_id == order_id:
                conn.execute(
                    "UPDATE drivers SET state='出班', carry_order_id=NULL, carry_rush_return_at=NULL, carry_rush_kind=NULL, dispatched_at=COALESCE(dispatched_at, ?), "
                    "last_active_at=? WHERE id=?",
                    (now, now, driver_id),
                )
            else:
                conn.execute(
                    "UPDATE drivers SET state='出班', carry_order_id=NULL, carry_rush_return_at=NULL, carry_rush_kind=NULL, dispatched_at=?, "
                    "last_active_at=? WHERE id=?",
                    (now, now, driver_id),
                )
        else:
            conn.execute(
                "UPDATE drivers SET state='排班中', comp_at=?, queue_at=COALESCE(queue_at,?), "
                "dispatched_at=NULL, carry_order_id=NULL, carry_rush_return_at=NULL, carry_rush_kind=NULL, "
                "rush_return_at=NULL, rush_kind=?, makeup_shift_start=?, last_active_at=? WHERE id=?",
                (now, now, ("makeup" if makeup_empty else None), makeup_shift, now, driver_id),
            )
    conn.execute("DELETE FROM signups WHERE order_id=?", (order_id,))


def report_no_show(order_id: str, driver_id: str) -> bool:
    """空趟/放鳥：客人沒到。司機進入空N補償佇列（最高優先），訂單作廢、派遣費退回（不算趟次）。
    並把該客人放鳥記憶起來（電話一律記、上車地址非地標也記）→ 下次來電班長看得到 ⚠️。"""
    ok = False
    with _conn() as conn:
        cur = conn.execute(
            "SELECT id FROM dispatch_orders WHERE id=? AND assigned_driver_id=?",
            (order_id, driver_id),
        ).fetchone()
        if cur:
            _void_to_comp(conn, order_id, driver_id)
            conn.execute("UPDATE dispatch_orders SET cancel_reason='noshow' WHERE id=?", (order_id,))   # 標=放鳥,供下次來電查哪位司機去過
            ok = True
    if ok:
        record_noshow(order_id)
    return ok


def fill_pending_address(call_id: str, pickup: str | None = None, confidence: int | None = None, transcript: str | None = None) -> bool:
    """旁聽收尾：補上車地址 + 存 AI 信心/逐字稿（校正 QA 用）。
    pickup=None（抽不到地址）→ 只存信心/逐字稿、不動 pickup（保留「待補地址」，靠低信心進校正清單，逐字稿給後台看）。
    只動未完成的單；同一通多次補→取最後一次。回 True=有補到現有單；False=沒對應單。"""
    if not call_id:
        return False
    with _conn() as conn:
        if pickup:
            cur = conn.execute(
                "UPDATE dispatch_orders SET pickup_normalized=?, ai_confidence=?, ai_transcript=?, updated_at=? "
                "WHERE call_id=? AND status NOT IN ('completed','cancelled')",
                (pickup, confidence, transcript, _now(), call_id),
            )
            if cur.rowcount:
                _upsert_landmark_candidate(conn, pickup, address=pickup, call_id=call_id, source="listen_ai")
        else:
            cur = conn.execute(
                "UPDATE dispatch_orders SET ai_confidence=?, ai_transcript=?, updated_at=? "
                "WHERE call_id=? AND status NOT IN ('completed','cancelled')",
                (confidence, transcript, _now(), call_id),
            )
        # D1 愛心/無障礙車偵測：逐字稿有相關字 → 訂單 note 標「♿ 需愛心車」（司機接單卡顯示；不重複標、不蓋掉原備註）
        if transcript and any(k in transcript for k in _LOVE_CAR_KW):
            conn.execute(
                "UPDATE dispatch_orders SET note = CASE "
                "WHEN note IS NULL OR note='' THEN '♿ 需愛心車' "
                "WHEN note LIKE '%愛心%' OR note LIKE '%無障礙%' THEN note "
                "ELSE '♿ 需愛心車 · ' || note END "
                "WHERE call_id=? AND status NOT IN ('completed','cancelled')",
                (call_id,),
            )
        # D1b 敬老偵測:逐字稿有敬老相關字 → 訂單 note 標「🧓 敬老」(不重複、不蓋原備註)
        if transcript and any(k in transcript for k in _ELDER_KW):
            conn.execute(
                "UPDATE dispatch_orders SET note = CASE "
                "WHEN note IS NULL OR note='' THEN '🧓 敬老' "
                "WHEN note LIKE '%敬老%' THEN note "
                "ELSE '🧓 敬老 · ' || note END "
                "WHERE call_id=? AND status NOT IN ('completed','cancelled')",
                (call_id,),
            )
        return cur.rowcount > 0


_LOVE_CAR_KW = ("愛心", "無障礙", "輪椅", "殘障", "行動不便", "身障", "坐輪椅", "復康")   # D1 愛心/無障礙車偵測關鍵字
_ELDER_KW = ("敬老", "敬老卡", "老人卡", "敬老票")   # 敬老偵測關鍵字


def cancel_short_call(call_id: str) -> bool:
    """E1 通話 < 5 秒 = 無效單（誤撥／秒掛）→ 作廢該通還沒補到地址的待確認單（標 cancelled 留痕、不硬刪）。
    只動還沒派出去的單（pending_leader/broadcasting/needs_human_review），已派/已完成的不碰。"""
    if not call_id:
        return False
    with _conn() as conn:
        cur = conn.execute(
            "UPDATE dispatch_orders SET status='cancelled', note=COALESCE(NULLIF(note,''),'')||' ⏱通話<5秒·無效單', updated_at=? "
            "WHERE call_id=? AND status IN ('pending_leader','broadcasting','needs_human_review')",
            (_now(), call_id),
        )
        return cur.rowcount > 0


# ── 🎯 旁聽辨識 QA + 教 AI（2026-06-25）─────────────────────────────────────
def flag_order_inaccurate(order_id: str, on: bool = True) -> bool:
    """班長按「辨識不準」→ 標記該單進待校正清單（可取消）。"""
    if not order_id:
        return False
    with _conn() as conn:
        cur = conn.execute(
            "UPDATE dispatch_orders SET flagged_inaccurate=?, updated_at=? WHERE id=?",
            (1 if on else 0, _now(), order_id),
        )
        if on:   # #2 辨識不準：地址不可靠 → 提示司機「以無線電為主」(只在 note 空白時填,不蓋客人備註)
            conn.execute(
                "UPDATE dispatch_orders SET note='以無線電為主' WHERE id=? AND (note IS NULL OR note='')",
                (order_id,),
            )
        return cur.rowcount > 0


def get_qa_review_list(limit: int = 100) -> list:
    """待校正清單：班長標記 or AI 信心低於門檻（qa_conf_threshold，預設60）、且尚未校正過的旁聽單。
    附逐字稿、AI 猜的地址、信心、來電號碼，給後台人工校正。"""
    thr = int(get_setting("qa_conf_threshold", "60") or "60")
    with _conn() as conn:
        rows = conn.execute(
            "SELECT o.id, o.call_id, o.pickup_normalized, o.ai_confidence, o.ai_transcript, "
            "o.flagged_inaccurate, o.created_at, c.caller_number "
            "FROM dispatch_orders o LEFT JOIN calls c ON c.id=o.call_id "
            "WHERE (o.flagged_inaccurate=1 OR (o.ai_confidence IS NOT NULL AND o.ai_confidence < ?)) "
            "AND o.id NOT IN (SELECT order_id FROM extraction_corrections) "
            "ORDER BY o.created_at DESC LIMIT ?",
            (thr, limit),
        ).fetchall()
        return [dict(r) for r in rows]


def get_mobile_ai_review_list(limit: int = 30, offset: int = 0, day: str | None = None,
                              q: str = "", max_limit: int = 31,
                              include_cancelled: bool = True,
                              include_call_only: bool = True,
                              order_by_call_time: bool = False,
                              call_only_chase_only: bool = False) -> list[dict]:
    """AI 校正列表：預設今日，列出該日已建單來電。
    後台可看全狀態並照來電時間排；手機端可濾掉取消/無效與純通話紀錄。"""
    try:
        limit = max(1, min(int(limit or 30), max(1, int(max_limit or 31))))
    except (TypeError, ValueError):
        limit = 30
    try:
        offset = max(0, int(offset or 0))
    except (TypeError, ValueError):
        offset = 0
    day = (day or datetime.now().date().isoformat())[:10]
    q = (q or "").strip()
    thr = int(get_setting("qa_conf_threshold", "60") or "60")
    where = ["substr(COALESCE(c.started_at,o.created_at),1,10)=?"]
    params: list = [day]
    call_where = ["substr(c.started_at,1,10)=?", "o0.id IS NULL"]
    call_params: list = [day]
    if not include_cancelled:
        where.append("o.status NOT IN ('cancelled','invalid')")
        where.append("COALESCE(o.cancel_reason,'') NOT IN ('invalid','deleted')")
    if q:
        like = f"%{q}%"
        where.append(
            "(o.pickup_normalized LIKE ? OR c.caller_number LIKE ? OR d.name LIKE ? OR o.id LIKE ?)"
        )
        params.extend([like, like, like, like])
        call_where.append("(c.caller_number LIKE ? OR c.id LIKE ? OR c.transcript_text LIKE ?)")
        call_params.extend([like, like, like])
    chase_match_sql = (
        "c2.caller_number=c.caller_number AND o2.urged_at IS NOT NULL "
        "AND ABS(strftime('%s', replace(o2.urged_at,'T',' ')) - "
        "strftime('%s', replace(COALESCE(c.started_at,c.created_at),'T',' '))) <= 900"
    )
    if include_call_only and call_only_chase_only:
        call_where.append(
            "EXISTS (SELECT 1 FROM dispatch_orders o2 JOIN calls c2 ON c2.id=o2.call_id "
            f"WHERE {chase_match_sql})"
        )
    sql_params = [thr] + params
    order_sql = "7 DESC, 5 DESC" if order_by_call_time else "19 ASC, 7 DESC, 5 DESC"
    order_select = f"""SELECT o.id, o.call_id, o.pickup_normalized, o.status, o.created_at, o.updated_at,
                       COALESCE(c.started_at,o.created_at) AS call_started_at,
                       o.ai_confidence, substr(o.ai_transcript,1,520) AS ai_transcript,
                       o.flagged_inaccurate, c.caller_number, d.name AS driver_name,
                       ec.correct_address, ec.created_at AS corrected_at,
                       ec.corrected_by, ec.corrected_by_name, ec.corrected_via,
                       (SELECT COUNT(1) FROM call_recordings cr WHERE cr.call_id=o.call_id) AS recording_count,
                       CASE
                         WHEN ec.id IS NULL AND COALESCE(o.flagged_inaccurate,0)=1 THEN 0
                         WHEN ec.id IS NULL AND (o.pickup_normalized IS NULL OR o.pickup_normalized='' OR o.pickup_normalized LIKE '%待補%' OR o.pickup_normalized LIKE '%待確認%') THEN 1
                         WHEN ec.id IS NULL AND o.ai_confidence IS NOT NULL AND o.ai_confidence < ? THEN 2
                         WHEN ec.id IS NULL THEN 3
                         ELSE 4
                       END AS review_rank,
                       o.urged_at AS chase_urged_at, o.chase_addon_at, o.note AS order_note
                FROM dispatch_orders o
                LEFT JOIN calls c ON c.id=o.call_id
                LEFT JOIN drivers d ON d.id=o.assigned_driver_id
                LEFT JOIN extraction_corrections ec ON ec.order_id=o.id
                WHERE {" AND ".join(where)}"""
    selects = [order_select]
    if include_call_only:
        selects.append(
            f"""SELECT 'call:' || c.id AS id, c.id AS call_id, '' AS pickup_normalized,
                       'call_only' AS status, c.started_at AS created_at, c.ended_at AS updated_at,
                       c.started_at AS call_started_at,
                       NULL AS ai_confidence,
                       substr(COALESCE(NULLIF(c.transcript_text,''), (SELECT group_concat(cr.transcript, ' ') FROM call_recordings cr WHERE cr.call_id=c.id), ''),1,520) AS ai_transcript,
                       0 AS flagged_inaccurate, c.caller_number,
                       (SELECT d2.name FROM dispatch_orders o2 JOIN calls c2 ON c2.id=o2.call_id
                        LEFT JOIN drivers d2 ON d2.id=o2.assigned_driver_id
                        WHERE {chase_match_sql}
                        ORDER BY o2.urged_at DESC LIMIT 1) AS driver_name,
                       ec.correct_address, ec.created_at AS corrected_at,
                       ec.corrected_by, ec.corrected_by_name, ec.corrected_via,
                       (SELECT COUNT(1) FROM call_recordings cr WHERE cr.call_id=c.id) AS recording_count,
                       CASE WHEN ec.id IS NULL THEN 5 ELSE 6 END AS review_rank,
                       (SELECT o2.urged_at FROM dispatch_orders o2 JOIN calls c2 ON c2.id=o2.call_id
                        WHERE {chase_match_sql}
                        ORDER BY o2.urged_at DESC LIMIT 1) AS chase_urged_at,
                       (SELECT o2.chase_addon_at FROM dispatch_orders o2 JOIN calls c2 ON c2.id=o2.call_id
                        WHERE {chase_match_sql}
                        ORDER BY o2.urged_at DESC LIMIT 1) AS chase_addon_at,
                       (SELECT o2.note FROM dispatch_orders o2 JOIN calls c2 ON c2.id=o2.call_id
                        WHERE {chase_match_sql}
                        ORDER BY o2.urged_at DESC LIMIT 1) AS order_note
                FROM calls c
                LEFT JOIN dispatch_orders o0 ON o0.call_id=c.id
                LEFT JOIN extraction_corrections ec ON ec.order_id=('call:' || c.id)
                WHERE {" AND ".join(call_where)}"""
        )
        sql_params.extend(call_params)
    sql_params.extend([limit, offset])
    with _conn() as conn:
        rows = conn.execute(
            f"""{" UNION ALL ".join(selects)}
                ORDER BY {order_sql}
                LIMIT ? OFFSET ?""",
            sql_params,
        ).fetchall()
        landmarks = get_landmarks_for_ai(2500)
        out = []
        for r in rows:
            d = dict(r)
            _apply_landmark_display_to_order(d, landmarks)
            note = str(d.get("order_note") or "")
            chase = bool(d.get("chase_urged_at")) or ("催車" in note)
            d["is_chase_call"] = chase
            if chase:
                d["chase_label"] = "催車電話"
            out.append(d)
        return out


def add_correction(order_id: str, correct_address: str,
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
            "SELECT call_id, ai_transcript, pickup_normalized FROM dispatch_orders WHERE id=?", (order_id,)
        ).fetchone()
        call_id = (o["call_id"] if o else None)
        transcript = (o["ai_transcript"] if o else "") or ""
        ai_guess = (o["pickup_normalized"] if o else "") or ""
        if not o and order_id.startswith("call:"):
            call_id = order_id[5:]
            c = conn.execute("SELECT transcript_text FROM calls WHERE id=?", (call_id,)).fetchone()
            rec = conn.execute("SELECT group_concat(transcript, ' ') AS tr FROM call_recordings WHERE call_id=?", (call_id,)).fetchone()
            transcript = ((c["transcript_text"] if c else "") or (rec["tr"] if rec else "") or "").strip()
            ai_guess = ""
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
        _upsert_landmark_candidate(
            conn, correct_address, address=correct_address,
            call_id=call_id, source=via or "qa",
        )
    return True


def learn_pickup_correction(order_id: str, correct_address: str,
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
            "SELECT call_id, ai_transcript, pickup_normalized FROM dispatch_orders WHERE id=?", (order_id,)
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
        _upsert_landmark_candidate(
            conn, correct_address, address=correct_address,
            call_id=o["call_id"], source=via or "manual_edit",
        )
    return True



# ----------------------------------------------------------------------
# Landmark library: admin-maintained aliases/address replacements for AI.
# ----------------------------------------------------------------------
LANDMARK_AUDIO_CUTOFF = "2026-07-03T14:00:00"


def _split_landmark_aliases(text):
    if not text:
        return []
    parts = re.split(r"[,，、\n\r]+", str(text))
    out = []
    for p in parts:
        v = p.strip()
        if v and v not in out:
            out.append(v)
    return out


@lru_cache(maxsize=131072)
def _landmark_key_cached(s: str) -> str:
    return re.sub(r"[\s,，、。．.・:;；()（）\[\]{}<>\"'`~!！?？-]+", "", s).lower()


def _landmark_key(text):
    # 熱路徑:地址修正清單每請求呼叫 ~百萬次(訂單×地標×別名),同字串重複率極高 → lru_cache 免重跑 regex
    return _landmark_key_cached(str(text or ""))


_LANDMARK_POI_WORDS = (
    "醫院", "診所", "牙醫", "藥局", "銀行", "郵局", "超商", "7-11", "全家",
    "市場", "夜市", "國小", "國中", "高中", "大學", "學校", "飯店", "酒店",
    "旅館", "民宿", "餐廳", "小吃", "麵", "牛排", "燒烤", "咖啡", "店",
    "廟", "宮", "府", "教會", "公園", "車站", "火車站", "客運", "機場",
    "大樓", "社區", "新村", "廣場", "百貨", "賣場", "門口", "停車場",
    "派出所", "分局", "法院", "地院", "地檢", "園區",
)
_LANDMARK_NOISE_WORDS = (
    "喂", "你好", "謝謝", "好的", "哪裡", "要車", "一台", "兩台", "幾台",
    "麻煩", "請問", "電話", "撥電話", "愛心卡", "司機", "地址",
)
_STREET_ADDRESS_RE = re.compile(r"(路|街|巷|弄|段).{0,12}([0-9０-９一二三四五六七八九十百]+)(號|之|樓|$)")


def _ts_key(ts):
    return (ts or "").replace(" ", "T")


def _landmark_candidate_name(text):
    raw = str(text or "").strip()
    if not raw:
        return None
    parts = [raw] + [p.strip() for p in re.split(r"[,，、。；;／/]+", raw) if p.strip()]
    for s in parts:
        s = re.sub(r"^(上車|到|在|去|來|請到|請去)", "", s).strip()
        s = re.sub(r"(門口|前面|旁邊|對面)$", r"\1", s).strip()
        key = _landmark_key(s)
        if len(key) < 2 or len(key) > 28:
            continue
        if _STREET_ADDRESS_RE.search(s):
            continue
        has_poi = any(w.lower() in s.lower() for w in _LANDMARK_POI_WORDS)
        has_noise = any(w in s for w in _LANDMARK_NOISE_WORDS)
        if has_noise and not has_poi:
            continue
        if has_noise and len(key) > 12:
            continue
        if has_poi or ("路" not in s and "街" not in s and len(key) <= 8):
            return s[:80]
    return None


def _landmark_terms_from_row(row):
    terms = [row["name"]]
    terms.extend(_split_landmark_aliases(row["aliases"] if "aliases" in row.keys() else ""))
    return [t for t in terms if len(_landmark_key(t)) >= 2]


def _find_landmark_by_key(conn, name):
    key = _landmark_key(name)
    if not key:
        return None
    rows = conn.execute("SELECT * FROM landmarks").fetchall()
    for r in rows:
        for term in _landmark_terms_from_row(r):
            tkey = _landmark_key(term)
            if tkey == key:
                return r
    return None


def _merge_landmark_aliases(existing, extra):
    seen = set()
    out = []
    values = []
    if existing:
        values.append(existing)
    if isinstance(extra, (list, tuple, set)):
        values.extend(extra)
    elif extra:
        values.append(extra)
    for value in values:
        for alias in _split_landmark_aliases(value):
            key = _landmark_key(alias)
            if key and key not in seen:
                seen.add(key)
                out.append(alias)
    return "，".join(out)


def _float_or_none(value):
    try:
        if value is None or value == "":
            return None
        return float(value)
    except (TypeError, ValueError):
        return None


def import_landmark(name, address=None, aliases=None, lat=None, lng=None, area=None,
                    import_source="import", external_id=None, note=None):
    name = str(name or "").strip()
    if not name:
        return {"ok": False, "reason": "empty_name"}
    address = str(address or "").strip()
    area = str(area or "").strip()
    import_source = str(import_source or "import").strip()
    external_id = str(external_id or "").strip()
    note = str(note or "").strip()
    lat = _float_or_none(lat)
    lng = _float_or_none(lng)
    aliases_text = _merge_landmark_aliases("", aliases)
    now = _now()
    with _conn() as conn:
        row = None
        if external_id:
            row = conn.execute(
                "SELECT * FROM landmarks WHERE import_source=? AND external_id=? LIMIT 1",
                (import_source, external_id),
            ).fetchone()
        if not row:
            row = _find_landmark_by_key(conn, name)
        if row:
            merged_aliases = _merge_landmark_aliases(row["aliases"], aliases_text)
            conn.execute(
                "UPDATE landmarks SET active=1, aliases=?, "
                "address=CASE WHEN COALESCE(address,'')='' THEN ? ELSE address END, "
                "lat=COALESCE(lat, ?), lng=COALESCE(lng, ?), "
                "area=CASE WHEN COALESCE(area,'')='' THEN ? ELSE area END, "
                "external_id=CASE WHEN COALESCE(external_id,'')='' THEN ? ELSE external_id END, "
                "import_source=COALESCE(import_source, ?), "
                "note=CASE WHEN COALESCE(note,'')='' THEN ? ELSE note END, "
                "updated_at=? WHERE id=?",
                (merged_aliases, address, lat, lng, area, external_id, import_source, note, now, row["id"]),
            )
            _clear_landmark_ai_cache()
            return {"ok": True, "id": row["id"], "created": False, "updated": True}
        cur = conn.execute(
            "INSERT INTO landmarks (name, aliases, address, lat, lng, area, external_id, "
            "active, note, auto_created, import_source, created_at, updated_at) "
            "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (name, aliases_text, address, lat, lng, area, external_id,
             1, note, 0, import_source, now, now),
        )
        _clear_landmark_ai_cache()
        return {"ok": True, "id": int(cur.lastrowid), "created": True, "updated": False}


def _latest_recording_for_call(conn, call_id):
    if not call_id:
        return None
    return conn.execute(
        "SELECT id, created_at FROM call_recordings WHERE call_id=? "
        "AND replace(COALESCE(created_at, ''), ' ', 'T') >= ? "
        "ORDER BY id DESC LIMIT 1",
        (call_id, LANDMARK_AUDIO_CUTOFF),
    ).fetchone()


def _mark_landmark_audio_seen(conn, lid, rec, now=None):
    if not lid or not rec:
        return
    now = now or _now()
    rec_at = rec["created_at"] or now
    conn.execute(
        "UPDATE landmarks SET latest_audio_at=?, latest_audio_recording_id=?, "
        "updated_at=? WHERE id=?",
        (rec_at, rec["id"], now, lid),
    )


def _upsert_landmark_candidate(conn, text, address=None, call_id=None, source="ai"):
    name = _landmark_candidate_name(text)
    if not name:
        return None
    now = _now()
    rec = _latest_recording_for_call(conn, call_id)
    existing = _find_landmark_by_key(conn, name)
    note = f"新啟用 {now[:10]} {source}"
    if existing:
        lid = existing["id"]
        new_addr = (address or "").strip()
        conn.execute(
            "UPDATE landmarks SET active=1, "
            "address=CASE WHEN COALESCE(address,'')='' THEN ? ELSE address END, "
            "auto_created=CASE WHEN COALESCE(auto_created,0)=1 THEN 1 ELSE auto_created END, "
            "import_source=COALESCE(import_source, ?), updated_at=? "
            "WHERE id=?",
            (new_addr, source, now, lid),
        )
        _mark_landmark_audio_seen(conn, lid, rec, now)
        _clear_landmark_ai_cache()
        return lid
    cur = conn.execute(
        "INSERT INTO landmarks (name, aliases, address, active, note, auto_created, import_source, "
        "latest_audio_at, latest_audio_recording_id, review_hidden_at, created_at, updated_at) "
        "VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
        (
            name, "", (address or "").strip(), 1, note, 1, source,
            rec["created_at"] if rec else None, rec["id"] if rec else None,
            None, now, now,
        ),
    )
    _clear_landmark_ai_cache()
    return int(cur.lastrowid)


def _refresh_landmarks_for_recording(conn, call_id, transcript, created_at, recording_id):
    if not call_id or _ts_key(created_at) < LANDMARK_AUDIO_CUTOFF:
        return
    rows = conn.execute(
        "SELECT o.pickup_normalized, o.destination_normalized, o.ai_transcript, c.transcript_text "
        "FROM calls c LEFT JOIN dispatch_orders o ON o.call_id=c.id WHERE c.id=?",
        (call_id,),
    ).fetchall()
    hay = _landmark_key(" ".join(
        [transcript or ""] + [
            " ".join(str(v or "") for v in r) for r in rows
        ]
    ))
    if not hay:
        return
    rec = {"id": recording_id, "created_at": created_at}
    for lm in conn.execute("SELECT * FROM landmarks WHERE active=1").fetchall():
        if any(_landmark_key(t) in hay for t in _landmark_terms_from_row(lm)):
            _mark_landmark_audio_seen(conn, lm["id"], rec)


def list_landmarks(active_only=False, include_hidden=False):
    with _conn() as conn:
        where = []
        if active_only:
            where.append("active=1")
        if not include_hidden:
            where.append(
                "active=1 AND (review_hidden_at IS NULL OR "
                "(latest_audio_at IS NOT NULL AND replace(latest_audio_at, ' ', 'T') > replace(review_hidden_at, ' ', 'T')))"
            )
        where_sql = ("WHERE " + " AND ".join(where)) if where else ""
        rows = conn.execute(
            f"SELECT * FROM landmarks {where_sql} ORDER BY "
            "CASE WHEN COALESCE(auto_created,0)=1 THEN 0 ELSE 1 END, "
            "COALESCE(latest_audio_at, updated_at, created_at) DESC, id DESC"
        ).fetchall()
    out = []
    for r in rows:
        d = dict(r)
        latest = _ts_key(d.get("latest_audio_at"))
        hidden = _ts_key(d.get("review_hidden_at"))
        d["needs_review"] = bool(d.get("active")) and (not hidden or (latest and latest > hidden))
        d["new_label"] = "新啟用" if d.get("auto_created") else ("有新錄音" if latest else "")
        out.append(d)
    return out


def save_landmark(name, address=None, aliases=None, active=True, note=None, lid=None):
    name = (name or "").strip()
    address = (address or "").strip()
    aliases = (aliases or "").strip()
    note = (note or "").strip()
    if not name:
        return None
    now = _now()
    with _conn() as conn:
        if lid:
            cur = conn.execute(
                "UPDATE landmarks SET name=?, aliases=?, address=?, active=?, note=?, "
                "review_hidden_at=NULL, updated_at=? WHERE id=?",
                (name, aliases, address, 1 if active else 0, note, now, int(lid)),
            )
            if cur.rowcount > 0:
                _clear_landmark_ai_cache()
            return int(lid) if cur.rowcount > 0 else None
        cur = conn.execute(
            "INSERT INTO landmarks (name, aliases, address, active, note, created_at, updated_at) "
            "VALUES (?,?,?,?,?,?,?)",
            (name, aliases, address, 1 if active else 0, note, now, now),
        )
        _clear_landmark_ai_cache()
        return int(cur.lastrowid)


def delete_landmark(lid):
    with _conn() as conn:
        ok = conn.execute("DELETE FROM landmarks WHERE id=?", (int(lid),)).rowcount > 0
        if ok:
            _clear_landmark_ai_cache()
        return ok



def get_landmark_audio_refs(lid, limit=12):
    try:
        lid = int(lid)
    except (TypeError, ValueError):
        return []
    try:
        limit = max(1, min(int(limit or 12), 30))
    except (TypeError, ValueError):
        limit = 12
    with _conn() as conn:
        lm = conn.execute("SELECT id, name, aliases, review_hidden_at FROM landmarks WHERE id=?", (lid,)).fetchone()
        if not lm:
            return []
        since = max(LANDMARK_AUDIO_CUTOFF, _ts_key(lm["review_hidden_at"] or ""))
        terms = [lm["name"]] + _split_landmark_aliases(lm["aliases"])
        terms = [t.strip() for t in terms if t and len(_landmark_key(t)) >= 2]
        if not terms:
            return []

        found = {}
        for term in terms[:10]:
            like = f"%{term}%"
            rows = conn.execute(
                """
                SELECT
                    cr.id AS recording_id,
                    o.id AS order_id,
                    cr.call_id AS call_id,
                    cr.created_at AS created_at,
                    o.status AS status,
                    o.pickup_normalized AS pickup,
                    o.destination_normalized AS destination,
                    substr(COALESCE(cr.transcript, o.ai_transcript, c.transcript_text, ''), 1, 260) AS transcript,
                    1 AS recording_count,
                    cr.created_at AS recording_at
                FROM call_recordings cr
                LEFT JOIN dispatch_orders o ON o.call_id=cr.call_id
                LEFT JOIN calls c ON c.id=cr.call_id
                WHERE cr.call_id IS NOT NULL
                  AND cr.landmark_reviewed_at IS NULL
                  AND replace(COALESCE(cr.created_at, ''), ' ', 'T') >= ?
                  AND (
                    o.pickup_normalized=? OR o.destination_normalized=? OR o.dropoff_address=?
                    OR o.pickup_normalized LIKE ? OR o.destination_normalized LIKE ?
                    OR o.ai_transcript LIKE ? OR c.transcript_text LIKE ? OR cr.transcript LIKE ?
                  )
                ORDER BY cr.created_at DESC, cr.id DESC
                LIMIT ?
                """,
                (since, term, term, term, like, like, like, like, like, limit * 4),
            ).fetchall()
            for r in rows:
                rid = r["recording_id"]
                if rid and rid not in found:
                    d = dict(r)
                    d["matched_term"] = term
                    found[rid] = d
                if len(found) >= limit:
                    break
            if len(found) >= limit:
                break

        return list(found.values())[:limit]


def get_recording(recording_id) -> dict | None:
    try:
        rid = int(recording_id)
    except (TypeError, ValueError):
        return None
    with _conn() as conn:
        r = conn.execute(
            "SELECT id, call_id, wav_file, transcript, created_at, landmark_reviewed_at "
            "FROM call_recordings WHERE id=?",
            (rid,),
        ).fetchone()
        return dict(r) if r else None


def mark_landmark_recording_reviewed(recording_id, reviewed_by: str | None = None) -> bool:
    try:
        rid = int(recording_id)
    except (TypeError, ValueError):
        return False
    reviewed_by = (reviewed_by or "").strip() or None
    with _conn() as conn:
        cur = conn.execute(
            "UPDATE call_recordings SET landmark_reviewed_at=?, landmark_reviewed_by=? "
            "WHERE id=? AND landmark_reviewed_at IS NULL",
            (_now(), reviewed_by, rid),
        )
        return cur.rowcount > 0


def hide_landmark_until_new_audio(lid, reviewed_by: str | None = None) -> bool:
    try:
        lid = int(lid)
    except (TypeError, ValueError):
        return False
    reviewed_by = (reviewed_by or "").strip() or None
    with _conn() as conn:
        cur = conn.execute(
            "UPDATE landmarks SET review_hidden_at=?, review_hidden_by=?, updated_at=? "
            "WHERE id=? AND active=1",
            (_now(), reviewed_by, _now(), lid),
        )
        ok = cur.rowcount > 0
        if ok:
            _clear_landmark_ai_cache()
        return ok


def update_landmark_address(lid, address: str) -> bool:
    try:
        lid = int(lid)
    except (TypeError, ValueError):
        return False
    address = (address or "").strip()
    if not address:
        return False
    with _conn() as conn:
        cur = conn.execute(
            "UPDATE landmarks SET address=?, active=1, review_hidden_at=NULL, updated_at=? WHERE id=?",
            (address, _now(), lid),
        )
        ok = cur.rowcount > 0
        if ok:
            _clear_landmark_ai_cache()
        return ok


def get_recording_order_context(recording_id) -> dict | None:
    try:
        rid = int(recording_id)
    except (TypeError, ValueError):
        return None
    with _conn() as conn:
        r = conn.execute(
            """
            SELECT cr.id AS recording_id, cr.call_id, cr.transcript AS recording_transcript,
                   cr.created_at AS recording_at, o.id AS order_id, o.pickup_normalized,
                   o.ai_transcript, o.status
            FROM call_recordings cr
            LEFT JOIN dispatch_orders o ON o.call_id=cr.call_id
            WHERE cr.id=?
            ORDER BY o.created_at DESC
            LIMIT 1
            """,
            (rid,),
        ).fetchone()
        return dict(r) if r else None


_LANDMARK_AI_CACHE = {"ts": 0.0, "limit": 0, "rows": []}


def _clear_landmark_ai_cache():
    _LANDMARK_AI_CACHE["ts"] = 0.0
    _LANDMARK_AI_CACHE["limit"] = 0
    _LANDMARK_AI_CACHE["rows"] = []


def get_landmarks_for_ai(limit=120):
    try:
        limit = int(limit or 120)
    except (TypeError, ValueError):
        limit = 120
    limit = max(1, min(limit, 3000))
    now_ts = datetime.now().timestamp()
    cached = _LANDMARK_AI_CACHE
    if cached["rows"] and cached["limit"] >= limit and now_ts - float(cached["ts"] or 0) <= 30:
        return [dict(x) for x in cached["rows"][:limit]]
    with _conn() as conn:
        rows = conn.execute(
            "SELECT id, name, aliases, address, lat, lng, area, import_source "
            "FROM landmarks WHERE active=1 ORDER BY id DESC LIMIT ?",
            (limit,),
        ).fetchall()
    out = []
    for r in rows:
        d = dict(r)
        d["aliases_list"] = _split_landmark_aliases(d.get("aliases"))
        d["target"] = (d.get("name") or "").strip()
        d["display"] = d["target"]
        d["system_address"] = (d.get("address") or "").strip()
        out.append(d)
    _LANDMARK_AI_CACHE["ts"] = now_ts
    _LANDMARK_AI_CACHE["limit"] = limit
    _LANDMARK_AI_CACHE["rows"] = [dict(x) for x in out]
    return out


_ADDRESS_HINT_RE = re.compile(r"[路街巷弄段號]|[0-9０-９一二三四五六七八九十]+[-之]?[0-9０-９]*")
_POI_HINTS = ("國小", "國中", "高中", "大學", "學校", "市場", "醫院", "診所", "超商", "7-11", "全家", "萊爾富", "OK", "車站", "火車站", "派出所", "分局", "廟", "宮", "店", "銀行")


def _looks_like_specific_address(text) -> bool:
    return bool(_ADDRESS_HINT_RE.search(str(text or "")))


def _landmark_term_is_specific(term) -> bool:
    s = str(term or "")
    return len(_landmark_key(s)) >= 4 or any(h.lower() in s.lower() for h in _POI_HINTS)


def resolve_landmark_text(*texts):
    raw = " ".join(str(t or "") for t in texts)
    return _resolve_landmark_text_from_landmarks(raw, get_landmarks_for_ai(2500))


def _resolve_landmark_text_from_landmarks(raw, landmarks):
    hay = _landmark_key(raw)
    if not hay:
        return None
    address_like = _looks_like_specific_address(raw)
    best = None
    for lm in landmarks or []:
        terms = [lm.get("name") or ""] + (lm.get("aliases_list") or [])
        for term in terms:
            key = _landmark_key(term)
            if len(key) < 2:
                continue
            if address_like and len(key) <= 3 and not _landmark_term_is_specific(term):
                continue
            if key == hay or key in hay:
                score = len(key)
                if not best or score > best["score"]:
                    best = {
                        "id": lm.get("id"),
                        "name": lm.get("name") or "",
                        "term": term,
                        "target": lm.get("name") or "",
                        "address": lm.get("address") or "",
                        "lat": lm.get("lat"),
                        "lng": lm.get("lng"),
                        "area": lm.get("area") or "",
                        "score": score,
                    }
        addr = lm.get("address") or lm.get("system_address") or ""
        addr_key = _landmark_key(addr)
        # 地標的地址欄位是給系統用；若 AI/Google 回完整地址，畫面仍優先顯示地標名。
        # 至少 8 個 key 字元才反查，避免只聽到「707號」這種短片段時亂配。
        if addr_key and len(addr_key) >= 8:
            if addr_key == hay or addr_key in hay or (len(hay) >= 8 and hay in addr_key):
                source = str(lm.get("import_source") or "").lower()
                local_bonus = 0 if source.startswith("osm") else 3000
                if source in ("manual_seed", "open_signup", "edit_pickup", "driver_ai", "listen_ai", "landmark_audio", "ai_order"):
                    local_bonus = 5000
                score = 10000 + local_bonus + min(len(addr_key), len(hay))
                if not best or score > best["score"]:
                    best = {
                        "id": lm.get("id"),
                        "name": lm.get("name") or "",
                        "term": addr,
                        "target": lm.get("name") or "",
                        "address": lm.get("address") or "",
                        "lat": lm.get("lat"),
                        "lng": lm.get("lng"),
                        "area": lm.get("area") or "",
                        "score": score,
                    }
    return best


_LMDISP_CACHE: dict = {}
_LMDISP_TTL = 60.0


def landmark_display_text(text, landmarks=None):
    s = str(text or "").strip()
    if not s:
        return s
    # 結果快取:同一段地址文字 60 秒內只比對一次(地址修正清單 800 單每 5 秒重算,文字幾乎全重複;
    # 一次全量比對 ~4 秒 → 快取後只算新出現的字串。地標庫改動最多 60 秒後生效,顯示性質可接受)
    _now = _time.monotonic()
    _c = _LMDISP_CACHE.get(s)
    if _c and _now - _c[0] < _LMDISP_TTL:
        return _c[1]
    hit = _resolve_landmark_text_from_landmarks(s, landmarks or get_landmarks_for_ai(2500))
    out = hit["target"] if (hit and hit.get("target")) else s
    if len(_LMDISP_CACHE) > 20000:
        _cut = _now - _LMDISP_TTL
        for _k in [k for k, v in list(_LMDISP_CACHE.items()) if v[0] < _cut][:10000]:
            _LMDISP_CACHE.pop(_k, None)
    _LMDISP_CACHE[s] = (_now, out)
    return out


def _apply_landmark_display_to_order(o: dict, landmarks=None) -> dict:
    if not isinstance(o, dict):
        return o
    landmarks = landmarks or get_landmarks_for_ai(2500)
    for key in ("pickup_normalized", "destination_normalized", "correct_address"):
        raw = str(o.get(key) or "").strip()
        if not raw:
            continue
        shown = landmark_display_text(raw, landmarks)
        if shown and shown != raw:
            o[f"{key}_system_address"] = raw
            o[key] = shown
    return o


def _apply_landmark_display_to_orders(rows: list[dict], landmarks=None) -> list[dict]:
    landmarks = landmarks or get_landmarks_for_ai(2500)
    for o in rows or []:
        _apply_landmark_display_to_order(o, landmarks)
    return rows


def get_recent_corrections(limit: int = 20) -> list:
    """最近的人工校正範例 → 旁聽抽取時餵回 prompt 當 few-shot（教 AABB）。"""
    with _conn() as conn:
        rows = conn.execute(
            "SELECT transcript, ai_guess, correct_address FROM extraction_corrections "
            "ORDER BY id DESC LIMIT ?",
            (limit,),
        ).fetchall()
        return [dict(r) for r in rows]


def _corr_category(ai_guess: str, correct: str):
    """把一筆校正分級：AI 猜的 vs 人工改的差多少。回 (類別, 相似度0~1)。
    missed=沒抽到 / exact=完全正確 / near=幾乎正確 / minor=路對細節差 / major=差很多。"""
    import difflib
    ai = (ai_guess or "").strip()
    corr = (correct or "").strip()
    if not ai:
        return ("missed", 0.0)
    if ai == corr:
        return ("exact", 1.0)
    r = difflib.SequenceMatcher(None, ai, corr).ratio()
    if r >= 0.85:
        return ("near", r)
    if r >= 0.5:
        return ("minor", r)
    return ("major", r)


def get_correction_accuracy(limit: int = 200, days: int = 0) -> dict:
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


def add_recording(call_id: str, wav_file: str, transcript: str = ""):
    """錄音綁單：每段話 WAV 檔名對 call_id（校正清單可播該通）。"""
    if not call_id or not wav_file:
        return
    with _conn() as conn:
        now = _now()
        cur = conn.execute(
            "INSERT INTO call_recordings (call_id, wav_file, transcript, created_at) VALUES (?,?,?,?)",
            (call_id, wav_file, transcript or "", now),
        )
        _refresh_landmarks_for_recording(conn, call_id, transcript or "", now, int(cur.lastrowid))


def get_recordings(call_id: str) -> list:
    """取某通電話的所有錄音片段（依序）。"""
    if not call_id:
        return []
    with _conn() as conn:
        rows = conn.execute(
            "SELECT wav_file, transcript FROM call_recordings WHERE call_id=? ORDER BY id ASC",
            (call_id,),
        ).fetchall()
        return [dict(r) for r in rows]


def delete_qa_order(order_id: str) -> bool:
    """後台校正頁「刪單」：垃圾/測試單直接刪掉（連該通錄音索引、校正紀錄一起清）。不可復原。"""
    if not order_id:
        return False
    with _conn() as conn:
        o = conn.execute("SELECT call_id FROM dispatch_orders WHERE id=?", (order_id,)).fetchone()
        if not o:
            return False
        cid = o["call_id"]
        conn.execute("DELETE FROM dispatch_orders WHERE id=?", (order_id,))
        conn.execute("DELETE FROM dispatch_fee_log WHERE order_id=?", (order_id,))   # 連派遣費流水帳一起清,免留幽靈費用(會被 driver_stats/company_stats 誤算錢)
        conn.execute("DELETE FROM extraction_corrections WHERE order_id=?", (order_id,))
        if cid:
            conn.execute("DELETE FROM call_recordings WHERE call_id=?", (cid,))
    return True


def clear_qa_review() -> int:
    """一鍵清空待校正清單(複用 delete_qa_order 逐筆刪;不動 calls/算力)。回傳清掉幾筆。"""
    ids = [r["id"] for r in get_qa_review_list(limit=9999)]
    n = 0
    for _oid in ids:
        if delete_qa_order(_oid):
            n += 1
    return n


def reassign_order(order_id: str, driver_id: str) -> bool:
    """再派：司機接了又退回，訂單重新廣播（丟回派車池）。司機回排班佇列最後（不補償）。
    所有來源皆可再派（含 radio；radio 單再派後司機端會提醒「在無線電上喊一聲」，讓班長/同事知道重新開放）。
    ★ LINE 客人改上車點造成的再派（pickup_changed>0）= 免費：退派遣費、不罰履約率、清旗標（非司機的錯）。"""
    now = _now()
    with _conn() as conn:
        prev = conn.execute(
            "SELECT COALESCE(pickup_changed,0) pc FROM dispatch_orders WHERE id=? AND assigned_driver_id=?",
            (order_id, driver_id)).fetchone()
        free = bool(prev and (prev["pc"] or 0) > 0)   # 客人改點 → 免費再派
        cur = conn.execute(
            "UPDATE dispatch_orders SET status='broadcasting', assigned_driver_id=NULL, broadcast_at=?, updated_at=? WHERE id=? AND assigned_driver_id=?",
            (now, now, order_id, driver_id),
        )
        if cur.rowcount == 0:
            return False
        if free:
            # 免費再派（客人改點）：不罰履約率、退派遣費、清 pickup_changed 旗標
            conn.execute(
                "UPDATE drivers SET state='排班中', queue_at=?, dispatched_at=NULL, carry_order_id=NULL, carry_rush_return_at=NULL, carry_rush_kind=NULL, rush_return_at=NULL, rush_kind=NULL, makeup_shift_start=NULL WHERE id=?",
                (now, driver_id),
            )
            _void_dispatch_fee(conn, order_id, driver_id, now)
            conn.execute("UPDATE dispatch_orders SET pickup_changed=0, updated_at=? WHERE id=?", (now, order_id))
        else:
            # 一般再派：拉低履約率、派遣費不退
            conn.execute(
                "UPDATE drivers SET state='排班中', queue_at=?, dispatched_at=NULL, carry_order_id=NULL, carry_rush_return_at=NULL, carry_rush_kind=NULL, rush_return_at=NULL, rush_kind=NULL, makeup_shift_start=NULL, "
                "reassign_count=COALESCE(reassign_count,0)+1 WHERE id=?",
                (now, driver_id),
            )
        return True


# ──────────────────────────────────────────────────────────
# 查詢
# ──────────────────────────────────────────────────────────
def get_driver(driver_id: str, conn=None) -> dict | None:
    with _use_conn(conn) as conn:
        r = conn.execute("SELECT * FROM drivers WHERE id=?", (driver_id,)).fetchone()
    return dict(r) if r else None


def list_all_drivers(conn=None) -> list[dict]:
    """全部司機(含未上線),供後台『司機管理 / 權限』用 —— 不過濾 is_online、不算排班順位。"""
    with _use_conn(conn) as conn:
        return [dict(r) for r in conn.execute("SELECT * FROM drivers ORDER BY name").fetchall()]


def list_drivers(conn=None) -> list[dict]:
    """回傳所有司機 + 計算後的順位標籤。"""
    with _use_conn(conn) as conn:
        rows = [dict(r) for r in conn.execute("SELECT * FROM drivers WHERE is_online=1").fetchall()]
    # 計算各層順位
    # 背娃娃(手上 2 趟)最優先歸類：不管底層狀態(衝趟中=排班中 / 一般=出班)，只要有 carry 一律顯示「背娃娃N」。
    carry = sorted([d for d in rows if d.get("carry_order_id")], key=lambda d: d["dispatched_at"] or "")
    _cids = {d["id"] for d in carry}
    comp = sorted([d for d in rows if d["id"] not in _cids and d["comp_at"]], key=lambda d: d["comp_at"])   # B 有 comp_at 一律空N(含空N接溢單衝趟中)
    idle_all = sorted([d for d in rows if d["id"] not in _cids and not d["comp_at"] and d["state"] in ("排班中", "下馬")], key=lambda d: d["queue_at"] or "")
    idle_rank = {d["id"]: i for i, d in enumerate(idle_all, 1)}
    cur_shift = _current_leader_shift_key()
    makeup = sorted(
        [d for d in idle_all if d.get("rush_return_at") and d.get("rush_kind") == "makeup"],
        key=lambda d: (0 if d.get("makeup_shift_start") and d.get("makeup_shift_start") < cur_shift else 1, d["queue_at"] or ""),
    )
    makeup_ids = {d["id"] for d in makeup}
    idle = [d for d in idle_all if d["id"] not in makeup_ids]
    out = sorted([d for d in rows if d["id"] not in _cids and not d["comp_at"] and d["state"] == "出班"], key=lambda d: d["dispatched_at"] or "")
    for i, d in enumerate(comp, 1):
        d["pos_label"] = f"補班空{i}" if d.get("rush_kind") == "makeup" else f"空{i}"
        d["pos_tier"] = "comp"
    for d in makeup:
        rk = idle_rank.get(d["id"], 0)
        prefix = "前班補班" if d.get("makeup_shift_start") and d.get("makeup_shift_start") < cur_shift else "當班補班"
        d["pos_label"] = f"{prefix} 排班{rk}"; d["pos_tier"] = "rush"
    for d in idle:
        i = idle_rank.get(d["id"], 0)
        if d.get("rush_return_at") and d["state"] == "排班中":   # 衝趟中／補班中：維持排班順位
            d["pos_label"] = f"衝趟中 排班{i}"; d["pos_tier"] = "rush"
        else:
            d["pos_label"] = f"排班{i}"; d["pos_tier"] = "idle"
    for i, d in enumerate(out, 1):
        d["pos_label"] = f"出班{i}"; d["pos_tier"] = "out"
    for i, d in enumerate(carry, 1):
        d["pos_label"] = f"背娃娃{i}"; d["pos_tier"] = "carry"
    # #8 上線名單顯示「該狀態更新時間」：依層別取對應時間戳（空→comp_at、出班/背娃娃→dispatched_at、其餘→queue_at）
    for d in comp + makeup + idle + out + carry:
        t = d.get("pos_tier")
        d["state_at"] = d.get("comp_at") if t == "comp" else (d.get("dispatched_at") if t in ("out", "carry") else d.get("queue_at"))
    # 依 空 > 補班 > 排班(含衝趟) > 出班 > 背娃娃 排序輸出；衝趟不抬高層級。
    return comp + makeup + idle + out + carry


def counts(conn=None) -> dict:
    with _use_conn(conn) as conn:
        rows = [dict(r) for r in conn.execute("SELECT state, comp_at FROM drivers WHERE is_online=1").fetchall()]
    idle = sum(1 for d in rows if d["state"] == "排班中")   # 空車（下馬不算）
    queueing = sum(1 for d in rows if d["state"] in ("排班中", "下馬"))
    return {"idle": idle, "queue": queueing, "online": len(rows)}


def get_active_order(driver_id: str, conn=None) -> dict | None:
    """司機目前正在執行的派單（dispatched 且非揹娃娃）。"""
    with _use_conn(conn) as conn:
        drv = conn.execute("SELECT carry_order_id FROM drivers WHERE id=?", (driver_id,)).fetchone()
        carry = drv["carry_order_id"] if drv else None
        r = conn.execute(
            """SELECT o.*, c.caller_number FROM dispatch_orders o
               LEFT JOIN calls c ON o.call_id=c.id
               WHERE o.assigned_driver_id=? AND o.status='dispatched'
               ORDER BY COALESCE(o.fee_at, o.updated_at, o.created_at) ASC""",
            (driver_id,),
        ).fetchall()
    rows = [dict(x) for x in r]
    # 排除揹娃娃那張（那是待接續，不是當前主動）
    active = [o for o in rows if o["id"] != carry]
    return _apply_landmark_display_to_order(active[0]) if active else None


def get_carry_order(driver_id: str, conn=None) -> dict | None:
    with _use_conn(conn) as conn:
        drv = conn.execute("SELECT carry_order_id FROM drivers WHERE id=?", (driver_id,)).fetchone()
        carry = drv["carry_order_id"] if drv else None
        if not carry:
            return None
        r = conn.execute(
            """SELECT o.*, c.caller_number FROM dispatch_orders o
               LEFT JOIN calls c ON o.call_id=c.id WHERE o.id=?""", (carry,)
        ).fetchone()
    return _apply_landmark_display_to_order(dict(r)) if r else None


def active_driver_status_board(drivers: list[dict] | None = None, conn=None) -> list[dict]:
    """管理員手機端出車看板：目前已出車/背娃娃司機與名下派遣單。"""
    with _use_conn(conn) as conn:
        if drivers is None:
            drivers = list_drivers(conn=conn)
        rows = conn.execute(
            """SELECT o.id, o.call_id, o.assigned_driver_id, o.pickup_normalized,
                      o.destination_normalized, o.status, o.source, o.note,
                      o.created_at, o.updated_at, o.fee_at,
                      c.caller_number, c.started_at AS call_started_at
               FROM dispatch_orders o
               LEFT JOIN calls c ON c.id=o.call_id
               WHERE o.status='dispatched' AND o.assigned_driver_id IS NOT NULL
               ORDER BY COALESCE(o.fee_at, o.updated_at, o.created_at) ASC"""
        ).fetchall()
    by_driver: dict[str, list[dict]] = {}
    landmarks = get_landmarks_for_ai(2500)
    for r in rows:
        o = dict(r)
        _apply_landmark_display_to_order(o, landmarks)
        by_driver.setdefault(o.get("assigned_driver_id"), []).append(o)

    out: list[dict] = []
    for d in drivers or []:
        did = d.get("id")
        orders = []
        for o in by_driver.get(did, []):
            od = dict(o)
            od["is_carry"] = bool(d.get("carry_order_id") and d.get("carry_order_id") == od.get("id"))
            orders.append(od)
        if not orders and not (d.get("state") == "出班" or d.get("carry_order_id")):
            continue
        out.append({
            "driver_id": did,
            "name": d.get("name"),
            "plate": d.get("plate"),
            "state": d.get("state"),
            "pos_label": d.get("pos_label"),
            "pos_tier": d.get("pos_tier"),
            "state_at": d.get("state_at"),
            "dispatched_at": d.get("dispatched_at"),
            "carry_order_id": d.get("carry_order_id"),
            "orders": orders,
        })
    return out


# ── 🚗 539go 外部支援司機（承接溢單）──────────────────────────────
GO_BASE_FEE = 500
GO_PER_CLAIM = 15
GO_OPEN_SEC = 120
GO_COOLDOWN_SEC = 60
GO_HEARTBEAT_STALE_SEC = 120

def get_go_open_sec() -> int:
    try:
        return max(0, int(float(get_setting("go_open_sec", str(GO_OPEN_SEC)) or GO_OPEN_SEC)))
    except (TypeError, ValueError):
        return GO_OPEN_SEC


def get_go_cooldown_sec() -> int:
    try:
        return max(0, int(float(get_setting("go_cooldown_sec", str(GO_COOLDOWN_SEC)) or GO_COOLDOWN_SEC)))
    except (TypeError, ValueError):
        return GO_COOLDOWN_SEC


def get_go_heartbeat_stale_sec() -> int:
    try:
        return max(0, int(float(get_setting("go_heartbeat_stale_sec", str(GO_HEARTBEAT_STALE_SEC)) or GO_HEARTBEAT_STALE_SEC)))
    except (TypeError, ValueError):
        return GO_HEARTBEAT_STALE_SEC


def _norm_contact_phone(phone: str | None) -> str:
    d = "".join(ch for ch in str(phone or "") if ch.isdigit())
    if d.startswith("886"):
        d = d[3:]
    return d[-9:] if len(d) >= 9 else d


def _external_conflicts(conn, plate: str | None = None, phone: str | None = None,
                        exclude_external_id: str | None = None) -> str | None:
    p = _norm_plate(plate or "")
    pn = _norm_contact_phone(phone)
    args = []
    where = []
    if p:
        where.append("plate_norm=?")
        args.append(p)
    if pn:
        where.append("phone_norm=?")
        args.append(pn)
    if not where:
        return None
    q = "SELECT id,name,plate,phone FROM external_drivers WHERE (" + " OR ".join(where) + ")"
    if exclude_external_id:
        q += " AND id<>?"
        args.append(exclude_external_id)
    r = conn.execute(q, args).fetchone()
    if not r:
        return None
    if p and _norm_plate(r["plate"] or "") == p:
        return f"車牌已存在於外部司機：{r['name']}"
    if pn and _norm_contact_phone(r["phone"]) == pn:
        return f"手機已存在於外部司機：{r['name']}"
    return f"外部司機資料重複：{r['name']}"


def _internal_conflicts(conn, plate: str | None = None, phone: str | None = None,
                        exclude_driver_id: str | None = None) -> str | None:
    p = _norm_plate(plate or "")
    pn = _norm_contact_phone(phone)
    rows = conn.execute("SELECT id,name,plate,phone FROM drivers").fetchall()
    for r in rows:
        if exclude_driver_id and r["id"] == exclude_driver_id:
            continue
        if p and _norm_plate(r["plate"] or "") == p:
            return f"車牌已存在於內部司機：{r['name']}"
        if pn and _norm_contact_phone(r["phone"]) == pn:
            return f"手機已存在於內部司機：{r['name']}"
    return None

def _go_month(month: str | None = None) -> str:
    m = (month or _now()[:7]).strip()
    return m if re.match(r"^\d{4}-\d{2}$", m) else _now()[:7]


def _go_claimlog(conn, order_id: str, gid: str, result: str, reason: str | None, at: str):
    conn.execute(
        "INSERT INTO go_claim_log (order_id, external_driver_id, result, reason, at) VALUES (?,?,?,?,?)",
        (order_id, gid, result, reason, at),
    )


def _go_event(conn, order_id: str | None, gid: str, kind: str, detail: str | None, at: str):
    conn.execute(
        "INSERT INTO go_events (order_id, external_driver_id, kind, detail, at) VALUES (?,?,?,?,?)",
        (order_id, gid, kind, detail, at),
    )


def _go_log_fee(conn, order_id: str, gid: str, at: str):
    conn.execute(
        "INSERT INTO go_fees (order_id, external_driver_id, amount, at) VALUES (?,?,?,?)",
        (order_id, gid, GO_PER_CLAIM, at),
    )


def _fuzzy_pickup(addr: str | None) -> str:
    if not addr:
        return "上車地點待派遣台告知"
    s = str(addr).strip()
    if not s or "待補" in s or "聽無線電" in s or "電話來電" in s:
        return "上車地點待派遣台告知"
    m = re.search(r"^(.*?(?:路|街|大道)(?:[一二三四五六七八九十百\d]+段)?)", s)
    base = (m.group(1) if m else s).strip(" ，,。")
    return (base or "上車地點") + "附近"


def _go_order_view(o: dict, gid: str) -> dict:
    mine = o.get("status") == "dispatched" and o.get("external_taker_id") == gid
    source = o.get("source") or ""
    num = o.pop("_caller", None)
    is_call = bool(num) and source != "rush"
    has_phone = bool(num) and is_call
    out = {
        "id": o.get("id"),
        "status": o.get("status"),
        "source": source,
        "payment_type": o.get("payment_type") or "cash",
        "tip": o.get("tip") or 0,
        "call_at": o.get("call_at"),
        "overflow_at": o.get("overflow_at"),
        "go_claimed_at": o.get("go_claimed_at"),
        "pickup": (o.get("pickup_normalized") or "").strip() or "上車地點待派遣台告知",
        "pickup_full": True,
        "destination": o.get("destination_normalized") if mine else None,
        "note": o.get("note") if mine else None,
        "fare_label": "照表收費",
        "is_mine": bool(mine),
        "has_phone": has_phone,
        "phone": None,
        "phone_full": False,
    }
    if has_phone:
        out["phone"] = str(num) if mine else _mask_phone_num(num)
        out["phone_full"] = bool(mine)
    return out


def go_get_driver(gid: str, conn=None) -> dict | None:
    with _use_conn(conn) as conn:
        r = conn.execute("SELECT * FROM external_drivers WHERE id=?", (gid,)).fetchone()
    return dict(r) if r else None


def go_auth_login(plate: str, password: str) -> dict | None:
    p = _norm_plate(plate)
    if not p:
        return None
    with _conn() as conn:
        r = conn.execute("SELECT * FROM external_drivers WHERE plate_norm=?", (p,)).fetchone()
        if not r:
            return None
        d = dict(r)
        ph = d.get("password_hash")
        if not ph:
            if (password or "") != DEFAULT_PASSWORD:
                return None
            conn.execute("UPDATE external_drivers SET password_hash=?, updated_at=? WHERE id=?",
                         (_hash_pw(DEFAULT_PASSWORD), _now(), d["id"]))
            d["password_hash"] = "set"
            return d
        if not _verify_pw(password or "", ph):
            return None
        conn.execute("UPDATE external_drivers SET last_login_at=?, updated_at=? WHERE id=?",
                     (_now(), _now(), d["id"]))
        return d


def go_add_driver(name: str, phone: str | None, plate: str | None, vehicle: str | None = None,
                  code: str | None = None, review_status: str = "pending", card_reader_id: str | None = None) -> dict:
    name = (name or "").strip()
    p = _norm_plate(plate or "")
    phone = (phone or "").strip() or None
    if not name:
        return {"ok": False, "error": "請輸入姓名"}
    if not p or not _valid_plate(p):
        return {"ok": False, "error": "車牌格式須為 ABC-1234"}
    if review_status not in ("pending", "approved", "suspended", "rejected"):
        review_status = "pending"
    pn = _norm_contact_phone(phone)
    now = _now()
    with _conn() as conn:
        conflict = _internal_conflicts(conn, plate=p, phone=phone)
        if conflict:
            return {"ok": False, "error": conflict}
        conflict = _external_conflicts(conn, plate=p, phone=phone)
        if conflict:
            return {"ok": False, "error": conflict}
        gid = "gx-" + uuid.uuid4().hex[:12]
        conn.execute(
            """INSERT INTO external_drivers
               (id,name,code,card_reader_id,phone,phone_norm,plate,plate_norm,vehicle,password_hash,
                review_status,billing_status,agreed_terms,created_at,updated_at)
               VALUES (?,?,?,?,?,?,?,?,?,?,?,'normal',1,?,?)""",
            (gid, name, (code or "").strip() or None, (card_reader_id or "").strip() or None, phone, pn, p, p, (vehicle or "").strip() or None,
             _hash_pw(DEFAULT_PASSWORD), review_status, now, now),
        )
    return {"ok": True, "id": gid}


def go_set_review(gid: str, status: str) -> bool:
    if status not in ("pending", "approved", "suspended", "rejected"):
        return False
    with _conn() as conn:
        return conn.execute(
            "UPDATE external_drivers SET review_status=?, updated_at=? WHERE id=?",
            (status, _now(), gid),
        ).rowcount > 0


def go_set_billing(gid: str, status: str) -> bool:
    if status not in ("normal", "owing", "blocked"):
        return False
    with _conn() as conn:
        return conn.execute(
            "UPDATE external_drivers SET billing_status=?, updated_at=? WHERE id=?",
            (status, _now(), gid),
        ).rowcount > 0


def go_register_device(gid: str, device_token: str, ua: str | None = None):
    now = _now()
    with _conn() as conn:
        conn.execute("UPDATE go_devices SET is_active=0 WHERE external_driver_id=?", (gid,))
        conn.execute(
            "INSERT INTO go_devices (id, external_driver_id, device_token, user_agent, is_active, login_at, last_seen_at, created_at) "
            "VALUES (?,?,?, ?,1,?,?,?)",
            ("gd-" + uuid.uuid4().hex[:12], gid, device_token, (ua or "")[:500], now, now, now),
        )
        conn.execute(
            "UPDATE external_drivers SET active_device=?, last_login_at=?, last_seen_at=?, updated_at=? WHERE id=?",
            (device_token, now, now, now, gid),
        )


def go_active_device(gid: str) -> str | None:
    with _conn() as conn:
        r = conn.execute("SELECT active_device FROM external_drivers WHERE id=?", (gid,)).fetchone()
    return r["active_device"] if r else None


def go_driver_by_token(token: str | None) -> dict | None:
    if not token:
        return None
    with _conn() as conn:
        r = conn.execute("SELECT * FROM external_drivers WHERE active_device=?", (token,)).fetchone()
    return dict(r) if r else None


def go_device_is_active(gid: str, token: str | None) -> bool:
    if not gid or not token:
        return False
    with _conn() as conn:
        r = conn.execute("SELECT active_device FROM external_drivers WHERE id=?", (gid,)).fetchone()
    return bool(r and r["active_device"] == token)


def go_touch_device(gid: str, token: str | None = None):
    now = _now()
    with _conn() as conn:
        conn.execute("UPDATE external_drivers SET last_seen_at=?, updated_at=? WHERE id=?", (now, now, gid))
        if token:
            conn.execute("UPDATE go_devices SET last_seen_at=? WHERE external_driver_id=? AND device_token=?",
                         (now, gid, token))
        else:
            conn.execute("UPDATE go_devices SET last_seen_at=? WHERE external_driver_id=? AND is_active=1",
                         (now, gid))


def go_heartbeat(gid: str, token: str | None = None) -> bool:
    if not go_get_driver(gid):
        return False
    go_touch_device(gid, token)
    return True


def go_my_billing(gid: str, month: str | None = None, conn=None) -> dict:
    mon = _go_month(month)
    with _use_conn(conn) as conn:
        r = conn.execute(
            "SELECT COUNT(*) c, COALESCE(SUM(amount),0) amt FROM go_fees "
            "WHERE external_driver_id=? AND voided_at IS NULL AND substr(at,1,7)=?",
            (gid, mon),
        ).fetchone()
    claims = int(r["c"] if r else 0)
    variable = int(r["amt"] if r else 0)
    return {"month": mon, "claims": claims, "base_fee": GO_BASE_FEE,
            "per_claim": GO_PER_CLAIM, "claim_fee": variable,
            "due": GO_BASE_FEE + variable}


def go_list_drivers(month: str | None = None) -> list[dict]:
    mon = _go_month(month)
    stale = get_go_heartbeat_stale_sec()
    now = datetime.now()
    with _conn() as conn:
        rows = [dict(r) for r in conn.execute(
            "SELECT * FROM external_drivers ORDER BY created_at DESC").fetchall()]
        for d in rows:
            bill = go_my_billing(d["id"], mon, conn=conn)
            d.update({"month": mon, "month_claims": bill["claims"], "month_due": bill["due"]})
            try:
                d["online"] = bool(d.get("last_seen_at")) and (
                    now - datetime.fromisoformat(d["last_seen_at"])
                ).total_seconds() <= stale
            except Exception:
                d["online"] = False
            d.pop("password_hash", None)
    return rows


def go_month_fees(month: str | None = None) -> dict:
    mon = _go_month(month)
    items = go_list_drivers(mon)
    total_due = sum(int(x.get("month_due") or 0) for x in items)
    total_claims = sum(int(x.get("month_claims") or 0) for x in items)
    return {"ok": True, "month": mon, "items": items,
            "total_due": total_due, "total_claims": total_claims}


def get_go_orders(external_driver_id: str, conn=None) -> list[dict]:
    cutoff = (datetime.now() - timedelta(seconds=get_go_open_sec())).isoformat()
    with _use_conn(conn) as conn:
        rows = [dict(r) for r in conn.execute(
            """SELECT o.*, c.started_at AS call_at, c.caller_number AS _caller
               FROM dispatch_orders o LEFT JOIN calls c ON o.call_id=c.id
               WHERE (o.status='needs_human_review' AND o.assigned_driver_id IS NULL
                      AND o.overflow_at IS NOT NULL AND o.overflow_at <= ?
                      AND COALESCE(o.callback_state,'') = ''
                      AND o.callback_at IS NULL
                      AND o.callback_queued_at IS NULL)
                  OR (o.status='dispatched' AND o.external_taker_id=?)
               ORDER BY o.overflow_at ASC""",
            (cutoff, external_driver_id),
        ).fetchall()]
    return [_go_order_view(o, external_driver_id) for o in rows]


def go_active_order(gid: str, conn=None) -> dict | None:
    with _use_conn(conn) as conn:
        r = conn.execute(
            """SELECT o.*, c.started_at AS call_at, c.caller_number AS _caller
               FROM dispatch_orders o LEFT JOIN calls c ON o.call_id=c.id
               WHERE o.status='dispatched' AND o.external_taker_id=?
               ORDER BY o.go_claimed_at DESC LIMIT 1""",
            (gid,),
        ).fetchone()
    return _go_order_view(dict(r), gid) if r else None


def go_claim_order(order_id: str, gid: str, conn=None) -> dict:
    now = _now()
    with _conn() as conn:
        d = conn.execute("SELECT * FROM external_drivers WHERE id=?", (gid,)).fetchone()
        if not d or d["review_status"] != "approved":
            _go_claimlog(conn, order_id, gid, "ineligible", "not_approved", now)
            return {"ok": False, "reason": "未審核或已停權"}
        if d["billing_status"] != "normal":
            _go_claimlog(conn, order_id, gid, "ineligible", "billing", now)
            return {"ok": False, "reason": "帳務異常，請洽車行"}
        busy = conn.execute(
            "SELECT COUNT(*) FROM dispatch_orders WHERE external_taker_id=? AND status='dispatched'",
            (gid,),
        ).fetchone()
        if busy and busy[0] >= 2:
            _go_claimlog(conn, order_id, gid, "ineligible", "carry_full", now)
            return {"ok": False, "reason": "手上已有 2 趟(載客+背娃娃),完成一趟才能再接"}
        cooldown = get_go_cooldown_sec()
        if cooldown and d["last_claim_at"]:
            try:
                left = cooldown - (datetime.now() - datetime.fromisoformat(d["last_claim_at"])).total_seconds()
                if left > 0:
                    _go_claimlog(conn, order_id, gid, "ineligible", "cooldown", now)
                    return {"ok": False, "reason": f"剛接過單，請 {int(left)+1} 秒後再接"}
            except Exception:
                pass
        cutoff = (datetime.now() - timedelta(seconds=get_go_open_sec())).isoformat()
        cur = conn.execute(
            "UPDATE dispatch_orders SET status='dispatched', assigned_driver_id=?, "
            "taker_type='external', external_taker_id=?, go_claimed_at=?, updated_at=? "
            "WHERE id=? AND assigned_driver_id IS NULL AND status='needs_human_review' "
            "AND overflow_at IS NOT NULL AND overflow_at <= ?",
            (gid, gid, now, now, order_id, cutoff),
        )
        if cur.rowcount != 1:
            _go_claimlog(conn, order_id, gid, "lost", None, now)
            return {"ok": False, "reason": "已被接走或尚未開放"}
        _go_log_fee(conn, order_id, gid, now)
        conn.execute("UPDATE external_drivers SET last_claim_at=?, last_seen_at=?, updated_at=? WHERE id=?",
                     (now, now, now, gid))
        _go_claimlog(conn, order_id, gid, "win", None, now)
        _go_event(conn, order_id, gid, "claim_win", None, now)
        row = conn.execute(
            """SELECT o.*, c.started_at AS call_at, c.caller_number AS _caller
               FROM dispatch_orders o LEFT JOIN calls c ON o.call_id=c.id WHERE o.id=?""",
            (order_id,),
        ).fetchone()
    item = _go_order_view(dict(row), gid) if row else {}
    return {"ok": True, "win": True, "order": item, "phone": item.get("phone"),
            "pickup": item.get("pickup")}


def go_void_fee_by_order(order_id: str, gid: str, reason: str, conn=None) -> bool:
    now = _now()
    with _use_conn(conn) as conn:
        cur = conn.execute(
            "UPDATE go_fees SET voided_at=?, void_reason=? "
            "WHERE order_id=? AND external_driver_id=? AND voided_at IS NULL",
            (now, reason, order_id, gid),
        )
        return cur.rowcount > 0


def go_void_fee(fee_id: int, reason: str | None = None) -> bool:
    with _conn() as conn:
        cur = conn.execute(
            "UPDATE go_fees SET voided_at=?, void_reason=? WHERE id=? AND voided_at IS NULL",
            (_now(), (reason or "後台作廢").strip(), fee_id),
        )
        return cur.rowcount > 0


def go_complete(order_id: str, gid: str) -> dict:
    now = _now()
    with _conn() as conn:
        cur = conn.execute(
            "UPDATE dispatch_orders SET status='completed', dropoff_at=?, updated_at=? "
            "WHERE id=? AND external_taker_id=? AND status='dispatched'",
            (now, now, order_id, gid),
        )
        if cur.rowcount != 1:
            return {"ok": False, "error": "找不到進行中的單"}
        _go_event(conn, order_id, gid, "complete", None, now)
    return {"ok": True}


def go_return(order_id: str, gid: str, reason: str = "") -> dict:
    """再派：退回派車池(needs_human_review)但『仍收 $15 派遣費』(不作廢 fee)、不需理由。"""
    now = _now()
    with _conn() as conn:
        cur = conn.execute(
            "UPDATE dispatch_orders SET status='needs_human_review', assigned_driver_id=NULL, "
            "taker_type=NULL, external_taker_id=NULL, go_claimed_at=NULL, "
            "overflow_at=COALESCE(overflow_at, ?), updated_at=? "
            "WHERE id=? AND external_taker_id=? AND status='dispatched'",
            (now, now, order_id, gid),
        )
        if cur.rowcount != 1:
            return {"ok": False, "error": "找不到你的載客單"}
        # 再派仍收派遣費:不呼叫 go_void_fee_by_order;不累計退回率。
        _go_event(conn, order_id, gid, "redispatch", (reason or "").strip() or None, now)
    return {"ok": True}

def go_no_car(order_id: str, gid: str, reason: str) -> dict:
    reason = (reason or "").strip()
    if not reason:
        return {"ok": False, "error": "請填空車原因"}
    now = _now()
    with _conn() as conn:
        cur = conn.execute(
            "UPDATE dispatch_orders SET status='cancelled', assigned_driver_id=NULL, "
            "taker_type=NULL, external_taker_id=NULL, go_claimed_at=NULL, updated_at=? "
            "WHERE id=? AND external_taker_id=? AND status='dispatched'",
            (now, order_id, gid),
        )
        if cur.rowcount != 1:
            return {"ok": False, "error": "找不到進行中的單"}
        go_void_fee_by_order(order_id, gid, "空車：" + reason, conn=conn)
        conn.execute("UPDATE external_drivers SET no_car_count=COALESCE(no_car_count,0)+1, updated_at=? WHERE id=?",
                     (now, gid))
        _go_event(conn, order_id, gid, "no_car", reason, now)
    return {"ok": True}


def go_log_dial(order_id: str, gid: str) -> dict:
    with _conn() as conn:
        ok = conn.execute(
            "SELECT 1 FROM dispatch_orders WHERE id=? AND external_taker_id=? AND status='dispatched'",
            (order_id, gid),
        ).fetchone()
        if not ok:
            return {"ok": False, "error": "not_active"}
        _go_event(conn, order_id, gid, "dial", None, _now())
    return {"ok": True}


def go_report(order_id: str, gid: str, text: str) -> dict:
    text = (text or "").strip()
    if not text:
        return {"ok": False, "error": "請輸入內容"}
    with _conn() as conn:
        _go_event(conn, order_id, gid, "report", text[:1000], _now())
    return {"ok": True}


def go_claims(month: str | None = None) -> dict:
    mon = _go_month(month)
    with _conn() as conn:
        rows = [dict(r) for r in conn.execute(
            """SELECT l.*, e.name, e.plate, o.pickup_normalized
               FROM go_claim_log l
               LEFT JOIN external_drivers e ON e.id=l.external_driver_id
               LEFT JOIN dispatch_orders o ON o.id=l.order_id
               WHERE substr(l.at,1,7)=?
               ORDER BY l.at DESC LIMIT 300""",
            (mon,),
        ).fetchall()]
    return {"ok": True, "month": mon, "items": rows}


def go_returns(month: str | None = None) -> dict:
    mon = _go_month(month)
    with _conn() as conn:
        rows = [dict(r) for r in conn.execute(
            """SELECT ev.*, e.name, e.plate, o.pickup_normalized
               FROM go_events ev
               LEFT JOIN external_drivers e ON e.id=ev.external_driver_id
               LEFT JOIN dispatch_orders o ON o.id=ev.order_id
               WHERE ev.kind IN ('return','no_car') AND substr(ev.at,1,7)=?
               ORDER BY ev.at DESC LIMIT 300""",
            (mon,),
        ).fetchall()]
    return {"ok": True, "month": mon, "items": rows}


# ── 🚗 539go 區塊結束 ──────────────────────────────


def get_broadcasting_orders(driver_id: str, conn=None, apply_landmarks: bool = True) -> list[dict]:
    """目前廣播中、司機可報名的訂單（含是否已報名）。"""
    with _use_conn(conn) as conn:
        orders = [dict(r) for r in conn.execute(
            """SELECT o.*, c.caller_number FROM dispatch_orders o
               LEFT JOIN calls c ON o.call_id=c.id
               WHERE o.status='broadcasting' ORDER BY o.broadcast_at""").fetchall()]
        mine = {r["order_id"] for r in conn.execute(
            "SELECT order_id FROM signups WHERE driver_id=?", (driver_id,)).fetchall()}
    if apply_landmarks:
        _apply_landmark_display_to_orders(orders)
    for o in orders:
        o["signed_up"] = o["id"] in mine
    return orders


def _mask_phone_num(num) -> str:
    """0917901991 → 0917-***-991（留前 4 後 3，中間遮罩）。#1 花蓮本地市話先補區碼03 再遮罩,顯示一致。"""
    d = "".join(c for c in str(num or "") if c.isdigit())
    if re.fullmatch(r"8\d{5,7}", d):   # 花蓮本地市話(8開頭)→ 補03 再遮罩
        d = "03" + d
    if len(d) < 7:
        return "***"
    return d[:4] + "-***-" + d[-3:]


def get_overflow_orders(viewer_id=None, conn=None, is_admin=False, apply_landmarks: bool = True) -> list[dict]:
    """溢單池（#7 改版）：流標未承接（needs_human_review）+ 已被承接但司機還在跑（dispatched）。
    帶來電時間(call_at)與承接者(taker_name)。電話顯示：有來電號碼的單(AI/LINE 派車)→ has_phone=True、露遮罩電話 + 上車地址;
    接走那張單的本人(viewer == assigned_driver)→ 顯示全碼(phone_full=True);其餘人一律遮罩。"""
    with _use_conn(conn) as conn:
        rows = [dict(r) for r in conn.execute(
            """SELECT o.*, o.overflow_at AS pool_at,
                      c.started_at AS call_at, c.caller_number AS _caller, d.name AS taker_name
               FROM dispatch_orders o
               LEFT JOIN calls c ON o.call_id=c.id
               LEFT JOIN drivers d ON o.assigned_driver_id=d.id
               WHERE o.overflow_at IS NOT NULL
                 AND o.status IN ('needs_human_review','dispatched')
               ORDER BY CASE WHEN o.status='needs_human_review' THEN 0 ELSE 1 END,
                        o.overflow_at""").fetchall()]
        _ext_map = {r["id"]: dict(r) for r in conn.execute("SELECT id,name,code FROM external_drivers")}
        _unmask_row = conn.execute("SELECT value FROM settings WHERE key='overflow_unmask'").fetchone()
        _unmask = bool(_unmask_row and _unmask_row["value"] == "1")
    now = datetime.now()
    for o in rows:                       # #4 進池超過 5 分鐘且還沒人承接 → red（前端變紅、#5 接走算衝趟）
        o["red"] = False
        o["pool_kind"] = "overflow"
        o["is_external"] = (o.get("taker_type") == "external")   # 🚗 539go 外部支援司機接走
        if o["is_external"] and o.get("external_taker_id"):
            _er = _ext_map.get(o.get("external_taker_id"))
            o["taker_name"] = (_er.get("name") if _er else None) or "支援車輛"
            o["taker_code"] = (_er.get("code") if _er else None)
        if o.get("status") == "needs_human_review" and not o.get("taker_name") and o.get("overflow_at"):
            try:
                o["red"] = (now - datetime.fromisoformat(o["overflow_at"])).total_seconds() >= 300
            except Exception:
                pass
        # 有真實來電號碼就顯示；衝趟補位單沒有客人來電，不露。
        num = o.pop("_caller", None)
        _src = o.get("source") or ""
        _call = bool(num) and _src != "rush"
        o["is_call_order"] = _call
        o["can_callback"] = bool(num) and _src in ("ai", "line", "phone")
        o["has_phone"] = _call
        if o["has_phone"]:
            is_taker = bool(viewer_id) and o.get("assigned_driver_id") == viewer_id
            o["phone"] = str(num) if (is_taker or _unmask or is_admin) else _mask_phone_num(num)
            o["phone_full"] = is_taker or _unmask or is_admin
        else:
            o["phone"] = None
            o["phone_full"] = False
    return _apply_landmark_display_to_orders(rows) if apply_landmarks else rows


def overflow_is_red(order_id: str, conn=None) -> bool:
    """溢單在池中是否已超過 5 分鐘（接走算衝趟）。"""
    with _use_conn(conn) as conn:
        r = conn.execute("SELECT overflow_at FROM dispatch_orders WHERE id=?", (order_id,)).fetchone()
    if not r or not r["overflow_at"]:
        return False
    try:
        return (datetime.now() - datetime.fromisoformat(r["overflow_at"])).total_seconds() >= 300
    except Exception:
        return False


def my_queue_position(driver_id: str, conn=None) -> dict:
    """司機自己的順位標籤（空N/排班N/出班N）。"""
    for d in list_drivers(conn=conn):
        if d["id"] == driver_id:
            return {"label": d.get("pos_label"), "tier": d.get("pos_tier"), "state": d["state"]}
    return {"label": None, "tier": None, "state": None}


def get_recent_round(driver_id: str, window_sec: int = 25, conn=None) -> dict | None:
    """最近 window_sec 秒內剛仲裁出來的派車回合 → 依「這位司機」算出該看到什麼（全線上都收得到）：
      win   得標本人      → 您得標，請前往載客
      empty 流標(0台成局)  → 此次任務無人報名，徵求勇士一名（全線）
      short 缺車且我沒報名 → 此次任務缺少M台車，請踴躍報名（只給沒報名的人）
      done  其他          → 報名結束 — XX 得標
    沒有回 None。"""
    cutoff = (datetime.now() - timedelta(seconds=window_sec)).isoformat()
    with _use_conn(conn) as conn:
        r = conn.execute(
            "SELECT * FROM round_results WHERE decided_at >= ? ORDER BY decided_at DESC LIMIT 1",
            (cutoff,)).fetchone()
    if not r:
        return None
    try:
        winners = json.loads(r["winners"] or "[]")
        parts = json.loads(r["participants"] or "[]")
    except Exception:
        winners, parts = [], []
    needed, filled = r["needed"], r["filled"]
    missing = max(0, needed - filled)
    win = next((w for w in winners if w.get("id") == driver_id), None)
    # #6 報名但沒搶到（空趟）的名單：參與者扣掉得標者，再查名字
    winner_ids = {w.get("id") for w in winners}
    loser_ids = [p for p in parts if p not in winner_ids]
    loser_names = []
    if loser_ids:
        with _use_conn(conn) as conn:
            qm = ",".join("?" * len(loser_ids))
            loser_names = [row["name"] for row in conn.execute(
                f"SELECT name FROM drivers WHERE id IN ({qm})", loser_ids).fetchall()]
    out = {
        "round_id": r["round_id"],
        "decided_at": r["decided_at"],
        "missing": missing,
        "winner_names": [(w.get("name") or "").strip() for w in winners],
        "loser_names": loser_names,   # #6 報名但沒搶到（空趟）
        "signed_up": driver_id in parts,   # 這位司機有沒有壓「報名」→ 前端決定要不要出語音
    }
    if win:
        out["kind"] = "win"; out["pickup"] = win.get("pickup")
    elif filled == 0:
        out["kind"] = "empty"                       # 流標：全線徵求勇士
    elif driver_id in parts:
        out["kind"] = "done"                        # 有報名沒得標（超額）
    elif missing > 0:
        out["kind"] = "short"                       # 沒報名 + 還缺車 → 徵求
    else:
        out["kind"] = "done"                        # 沒報名、已滿 → 只報結果
    return out


def get_orders(limit: int = 100, apply_landmarks: bool = True) -> list[dict]:
    with _conn() as conn:
        rows = conn.execute(
            """SELECT o.id,o.call_id,o.pickup_normalized,o.destination_normalized,o.status,o.created_at,o.updated_at,
                      o.source,o.ai_confidence,substr(o.ai_transcript,1,360) AS ai_transcript,o.flagged_inaccurate,o.pickup_changed,
                      o.assigned_driver_id, c.caller_number, d.name as driver_name,
                      o.dropoff_address, o.dropoff_lat, o.dropoff_lng, o.dropoff_at,
                      ec.ai_guess AS correction_ai_guess,
                      ec.correct_address AS correction_correct_address,
                      substr(ec.transcript,1,360) AS correction_transcript,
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
    out = [dict(r) for r in rows]
    return _apply_landmark_display_to_orders(out) if apply_landmarks else out


# ──────────────────────────────────────────────────────────
# 預約
# ──────────────────────────────────────────────────────────
def list_reservations(status: str | None = None, conn=None) -> list[dict]:
    with _use_conn(conn) as conn:
        if status:
            rows = conn.execute("SELECT * FROM reservations WHERE status=? ORDER BY reserve_at", (status,)).fetchall()
        else:
            rows = conn.execute("SELECT * FROM reservations ORDER BY reserve_at").fetchall()
    return [dict(r) for r in rows]


def active_reservations(conn=None) -> list[dict]:
    """預約表要顯示的：待派(pending) + 派車中(dispatching) + 剛轉溢單(overflow)。已得標(assigned)就不列。"""
    with _use_conn(conn) as conn:
        return [dict(r) for r in conn.execute(
            "SELECT * FROM reservations WHERE status IN ('pending','dispatching','overflow') ORDER BY reserve_at").fetchall()]


def add_reservation(name: str, address: str, reserve_at: str,
                    lat=None, lng=None, tip: int = 0,
                    line_user_id: str | None = None, phone: str | None = None) -> str:
    rid = str(uuid.uuid4())
    with _conn() as conn:
        conn.execute(
            "INSERT INTO reservations (id,name,address,reserve_at,status,created_at,lat,lng,tip,line_user_id,phone) "
            "VALUES (?,?,?,?,'pending',?,?,?,?,?,?)",
            (rid, name, address, reserve_at, _now(), lat, lng, int(tip or 0), line_user_id, phone),
        )
    return rid


def delete_reservation(rid: str):
    with _conn() as conn:
        conn.execute("DELETE FROM reservations WHERE id=?", (rid,))


def line_reservations(line_user_id: str, conn=None) -> list[dict]:
    """某 LINE 客人進行中的預約（pending/dispatching），給客人自己看/取消用。"""
    with _use_conn(conn) as conn:
        return [dict(r) for r in conn.execute(
            "SELECT * FROM reservations WHERE line_user_id=? AND status IN ('pending','dispatching') ORDER BY reserve_at",
            (line_user_id,)).fetchall()]


def cancel_reservation(rid: str, line_user_id: str | None = None) -> bool:
    """客人取消預約：只能取消還沒派車的（pending）；已在派車中不給取消（請改打電話）。可綁 line_user_id 防取消到別人的。"""
    with _conn() as conn:
        q = "UPDATE reservations SET status='cancelled' WHERE id=? AND status='pending'"
        args = [rid]
        if line_user_id:
            q += " AND line_user_id=?"
            args.append(line_user_id)
        return conn.execute(q, args).rowcount > 0


# ──────────────────────────────────────────────────────────
# LINE 叫車
# ──────────────────────────────────────────────────────────

def register_line_user(line_user_id: str, name: str, phone: str):
    with _conn() as conn:
        conn.execute(
            "INSERT OR REPLACE INTO line_users (line_user_id,name,phone) VALUES (?,?,?)",
            (line_user_id, name, phone))


def get_line_user(line_user_id: str) -> dict | None:
    with _conn() as conn:
        r = conn.execute(
            "SELECT * FROM line_users WHERE line_user_id=?", (line_user_id,)).fetchone()
    return dict(r) if r else None


def create_line_order(pickup: str, lat: float | None, lng: float | None,
                      phone: str | None, name: str | None,
                      payment_type: str, line_user_id: str | None = None) -> str:
    """LINE / Demo 叫車：直接廣播，source='line'。"""
    now = _now()
    order_id = str(uuid.uuid4())
    call_id = "line-" + uuid.uuid4().hex[:10]
    ptype = payment_type if payment_type in ("cash", "card") else "cash"
    caller = phone or name or "LINE用戶"
    with _conn() as conn:
        conn.execute(
            "INSERT INTO calls (id,caller_number,started_at,created_at,status) VALUES (?,?,?,?,'completed')",
            (call_id, caller, now, now))
        conn.execute(
            """INSERT INTO dispatch_orders
               (id,call_id,pickup_normalized,status,broadcast_at,created_at,updated_at,
                source,payment_type,line_user_id,pickup_lat,pickup_lng)
               VALUES (?,?,?,'broadcasting',?,?,?,'line',?,?,?,?)""",
            (order_id, call_id, pickup, now, now, now, ptype, line_user_id, lat, lng))
    return order_id


def get_order_with_driver(order_id: str) -> dict | None:
    """訂單狀態 + 派到的司機資訊（車牌、手機、座標），給 LINE / Demo 輪詢用。"""
    with _conn() as conn:
        r = conn.execute(
            """SELECT o.id, o.status, o.pickup_normalized, o.payment_type,
                      o.pickup_lat, o.pickup_lng,
                      d.name  AS driver_name,
                      d.plate AS plate,
                      d.phone AS driver_phone,
                      d.lat   AS driver_lat,
                      d.lng   AS driver_lng
               FROM dispatch_orders o
               LEFT JOIN drivers d ON o.assigned_driver_id = d.id
               WHERE o.id = ?""",
            (order_id,)).fetchone()
    return dict(r) if r else None


def get_pending_line_pushes() -> list[dict]:
    """已派出但尚未推播通知的 LINE 訂單，給背景 sweep 用。"""
    with _conn() as conn:
        rows = conn.execute(
            """SELECT o.id, o.line_user_id, o.pickup_normalized, o.payment_type,
                      o.pickup_lat, o.pickup_lng,
                      d.name  AS driver_name,
                      d.plate AS plate,
                      d.phone AS driver_phone,
                      d.lat   AS driver_lat,
                      d.lng   AS driver_lng
               FROM dispatch_orders o
               LEFT JOIN drivers d ON o.assigned_driver_id = d.id
               WHERE o.source = 'line'
                 AND o.line_user_id IS NOT NULL
                 AND o.line_notified_at IS NULL
                 AND o.status = 'dispatched'""").fetchall()
    return [dict(r) for r in rows]


def mark_line_notified(order_id: str):
    with _conn() as conn:
        conn.execute("UPDATE dispatch_orders SET line_notified_at=? WHERE id=?",
                     (_now(), order_id))


def _norm_phone(p) -> str:
    d = "".join(ch for ch in (p or "") if ch.isdigit())
    if d.startswith("886"):
        d = d[3:]
    return d[-9:] if len(d) >= 9 else d


def set_pending_verify(line_user_id: str, phone: str):
    """客人在 LINE 輸入要驗證的手機 → 存待驗證(verified 歸 0)。"""
    with _conn() as conn:
        conn.execute(
            "INSERT INTO line_users (line_user_id,verify_phone,verify_norm,verified) VALUES (?,?,?,0) "
            "ON CONFLICT(line_user_id) DO UPDATE SET verify_phone=excluded.verify_phone, "
            "verify_norm=excluded.verify_norm, verified=0",
            (line_user_id, phone, _norm_phone(phone)))


def try_verify_by_caller(num: str):
    """市話來電號碼 → 找待驗證名單比對(末9碼)。對上 → 標記 verified=1、phone 設為驗證號 → 回 line_user_id;否則 None。"""
    norm = _norm_phone(num)
    if not norm or len(norm) < 8:
        return None
    with _conn() as conn:
        r = conn.execute(
            "SELECT line_user_id, verify_phone FROM line_users "
            "WHERE verified=0 AND verify_norm=? ORDER BY rowid DESC LIMIT 1", (norm,)).fetchone()
        if not r:
            return None
        conn.execute("UPDATE line_users SET verified=1, phone=COALESCE(verify_phone, phone) "
                     "WHERE line_user_id=?", (r["line_user_id"],))
    return r["line_user_id"]


def is_line_verified(line_user_id: str) -> bool:
    with _conn() as conn:
        r = conn.execute("SELECT verified FROM line_users WHERE line_user_id=?", (line_user_id,)).fetchone()
    return bool(r and r["verified"])


def get_order_line_user_id(order_id):
    """查訂單綁的 LINE 客人 id(給『完成載客 / 客人未到』推播用)。"""
    with _conn() as conn:
        r = conn.execute("SELECT line_user_id FROM dispatch_orders WHERE id=?", (order_id,)).fetchone()
    return (r["line_user_id"] if r else None)


def get_active_line_order(line_user_id):
    """該客人目前還在跑的 LINE 訂單(廣播/已派/待派)。"""
    with _conn() as conn:
        r = conn.execute(
            "SELECT id, status, payment_type FROM dispatch_orders "
            "WHERE line_user_id=? AND status IN ('broadcasting','dispatched','needs_human_review') "
            "ORDER BY created_at DESC LIMIT 1", (line_user_id,)).fetchone()
    return dict(r) if r else None


def cancel_line_order(order_id):
    now = _now()
    with _conn() as conn:
        o = conn.execute("SELECT assigned_driver_id, status FROM dispatch_orders WHERE id=?",
                         (order_id,)).fetchone()
        if not o or o["status"] in ("completed", "cancelled"):
            return False
        if o["assigned_driver_id"]:   # 已派車被客人取消 → 司機進空N補償佇列(空1)、退派遣費(同放鳥待遇)
            _void_to_comp(conn, order_id, o["assigned_driver_id"])
        else:                          # 還沒派車 → 直接作廢
            conn.execute("UPDATE dispatch_orders SET status='cancelled', updated_at=? WHERE id=?", (now, order_id))
    return True


def update_line_order_payment(order_id, pay):
    pay = pay if pay in ("cash", "card") else "cash"
    with _conn() as conn:
        conn.execute("UPDATE dispatch_orders SET payment_type=? WHERE id=? "
                     "AND status IN ('broadcasting','dispatched','needs_human_review')", (pay, order_id))


def update_line_order_pickup(order_id, lat, lng, addr):
    """客人改上車點。進行中會同步司機端；已結束單也允許修正歷史與 AI 學習樣本。"""
    with _conn() as conn:
        cur = conn.execute("UPDATE dispatch_orders SET pickup_normalized=?, "
                     "pickup_lat=COALESCE(?, pickup_lat), pickup_lng=COALESCE(?, pickup_lng), updated_at=?, "
                     "pickup_changed=CASE WHEN status='dispatched' THEN COALESCE(pickup_changed,0)+1 ELSE pickup_changed END "
                     "WHERE id=?",
                     (addr, lat, lng, _now(), order_id))
        return cur.rowcount > 0


def update_order_pickup_coords(order_id, lat=None, lng=None):
    if lat is None or lng is None:
        return False
    with _conn() as conn:
        cur = conn.execute(
            "UPDATE dispatch_orders SET pickup_lat=COALESCE(?, pickup_lat), "
            "pickup_lng=COALESCE(?, pickup_lng), updated_at=? WHERE id=?",
            (lat, lng, _now(), order_id),
        )
        return cur.rowcount > 0


def update_order_note(order_id, note, line_user_id=None):
    """LINE 客人叫車後加備註（限自己的單、進行中狀態）。"""
    with _conn() as conn:
        if line_user_id:
            conn.execute("UPDATE dispatch_orders SET note=?, updated_at=? WHERE id=? AND line_user_id=?"
                         " AND status IN ('broadcasting','dispatched','needs_human_review')",
                         (note, _now(), order_id, line_user_id))
        else:
            conn.execute("UPDATE dispatch_orders SET note=?, updated_at=? WHERE id=?",
                         (note, _now(), order_id))


def bump_usage(kind, n=1):
    """記一次 Google API 呼叫。kind: map_load / geocode_driver / geocode_customer。同時記每日+每小時。"""
    _ts = _now(); day = _ts[:10]; hour = _ts[11:13]
    with _conn() as conn:
        conn.execute("INSERT INTO api_usage(kind,day,count) VALUES(?,?,?) "
                     "ON CONFLICT(kind,day) DO UPDATE SET count=count+excluded.count", (kind, day, n))
        conn.execute("INSERT INTO api_usage_hourly(kind,day,hour,count) VALUES(?,?,?,?) "
                     "ON CONFLICT(kind,day,hour) DO UPDATE SET count=count+excluded.count", (kind, day, hour, n))


def get_usage_hourly(day):
    """某日各類型每小時用量。回 {kind: {hh: count}}。"""
    with _conn() as conn:
        rows = conn.execute("SELECT kind, hour, count FROM api_usage_hourly WHERE day=?", (day,)).fetchall()
    out = {}
    for r in rows:
        out.setdefault(r["kind"], {})[r["hour"]] = r["count"]
    return out


def get_usage_summary():
    """各 kind 的今日次數 + 累計次數,給後台顯示。"""
    today = _now()[:10]
    with _conn() as conn:
        rows = conn.execute(
            "SELECT kind, SUM(count) tot, SUM(CASE WHEN day=? THEN count ELSE 0 END) today "
            "FROM api_usage GROUP BY kind", (today,)).fetchall()
    return {r["kind"]: {"today": r["today"] or 0, "total": r["tot"] or 0} for r in rows}


def get_usage_month(month=None):
    # 指定月份(YYYY-MM,預設本月)各 kind 用量次數;免費額度按月重算用。
    mon = month or _now()[:7]
    with _conn() as conn:
        rows = conn.execute(
            "SELECT kind, SUM(count) c FROM api_usage WHERE day LIKE ? GROUP BY kind",
            (mon + "%",)).fetchall()
    return {r["kind"]: (r["c"] or 0) for r in rows}

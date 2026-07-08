"""API 用量/成本記帳：每次 STT/LLM/TTS 呼叫記一筆(用量+估算成本)，後台成本頁讀彙總。
定價為估算(依 OpenAI 公告價，可在 PRICING 調整)；精確帳單以 OpenAI 後台為準。
記帳全程不可影響主流程 → log() 自帶 try/except，呼叫端再包一層。"""
import os
import sqlite3
from datetime import datetime
from pathlib import Path

DB_PATH = os.getenv("TAXI_DB", str(Path(__file__).parent / "taxi.db"))

# ── 定價(USD)；key 對應 log() 的計量單位，可調 ──
#   stt: 按音檔秒數 audio_sec(whisper-1 / gpt-4o-transcribe ≈ $0.006/分)
#   llm: 按 token(in_tok/out_tok)
#   tts: 按輸入字數 chars(gpt-4o-mini-tts ≈ $0.015/分 ≈ 每字 ~$0.000055；中文約 275 字/分)
PRICING = {
    "gpt-4o-transcribe":      {"audio_sec": 0.006 / 60},
    "gpt-4o-mini-transcribe": {"audio_sec": 0.003 / 60},
    "whisper-1":              {"audio_sec": 0.006 / 60},
    "gpt-4o-mini":            {"in_tok": 0.15 / 1_000_000, "out_tok": 0.60 / 1_000_000},
    "gpt-4o":                 {"in_tok": 2.50 / 1_000_000, "out_tok": 10.0 / 1_000_000},
    "gpt-4o-mini-tts":        {"chars": 0.015 / 275},
    "tts-1":                  {"chars": 15.0 / 1_000_000},
}

_DDL = (
    "CREATE TABLE IF NOT EXISTS api_cost_log("
    "id INTEGER PRIMARY KEY AUTOINCREMENT, at TEXT NOT NULL, kind TEXT NOT NULL, model TEXT NOT NULL,"
    "in_tok INTEGER DEFAULT 0, out_tok INTEGER DEFAULT 0, audio_sec REAL DEFAULT 0, chars INTEGER DEFAULT 0,"
    "cost_usd REAL DEFAULT 0, call_id TEXT);"
    "CREATE INDEX IF NOT EXISTS idx_api_cost_log_at ON api_cost_log(at);"
)
_ready = False


def _connect():
    global _ready
    c = sqlite3.connect(DB_PATH, timeout=5)
    if not _ready:
        c.executescript(_DDL)
        c.commit()
        _ready = True
    return c


def _cost(model, **units):
    rates = PRICING.get(model, {})
    return round(sum(units.get(k, 0) * r for k, r in rates.items()), 8)


def log(kind, model, in_tok=0, out_tok=0, audio_sec=0.0, chars=0, call_id=None):
    """記一筆 API 用量(估算成本)。失敗只印訊息、不拋(絕不影響派車/通話)。"""
    try:
        cost = _cost(model, in_tok=in_tok, out_tok=out_tok, audio_sec=audio_sec, chars=chars)
        c = _connect()
        try:
            c.execute(
                "INSERT INTO api_cost_log(at,kind,model,in_tok,out_tok,audio_sec,chars,cost_usd,call_id)"
                " VALUES(?,?,?,?,?,?,?,?,?)",
                (datetime.now().isoformat(timespec="seconds"), kind, model,
                 int(in_tok or 0), int(out_tok or 0), float(audio_sec or 0), int(chars or 0), cost, call_id),
            )
            c.commit()
        finally:
            c.close()
        return cost
    except Exception as e:
        print(f"[usage_log] 記帳失敗(略過): {type(e).__name__}: {e}")
        return 0.0


def summary(usd_to_twd=31.5):
    """後台成本頁：今日/本月總額 + STT/LLM/TTS 分項 + 筆數 + 近 20 筆。"""
    today = datetime.now().strftime("%Y-%m-%d")
    month = datetime.now().strftime("%Y-%m")
    out = {"usd_to_twd": usd_to_twd, "today": {}, "month": {}, "recent": [], "pricing": PRICING}
    try:
        c = _connect()
        c.row_factory = sqlite3.Row
        try:
            for label, like in (("today", today), ("month", month)):
                rows = c.execute(
                    "SELECT kind, COUNT(*) n, COALESCE(SUM(cost_usd),0) cost FROM api_cost_log "
                    "WHERE at LIKE ? GROUP BY kind",
                    (like + "%",),
                ).fetchall()
                by = {r["kind"]: {"calls": r["n"], "usd": round(r["cost"], 6)} for r in rows}
                total = round(sum(v["usd"] for v in by.values()), 6)
                out[label] = {
                    "total_usd": total, "total_twd": round(total * usd_to_twd, 2),
                    "calls": sum(v["calls"] for v in by.values()), "by_kind": by,
                }
            out["recent"] = [dict(r) for r in c.execute(
                "SELECT at,kind,model,in_tok,out_tok,audio_sec,chars,cost_usd "
                "FROM api_cost_log ORDER BY id DESC LIMIT 20"
            ).fetchall()]
        finally:
            c.close()
    except Exception as e:
        out["error"] = f"{type(e).__name__}: {e}"
    return out


def breakdown(day=None, days=14, usd_to_twd=31.5):
    """每日 + 選定日每時段的『來電量 vs API 成本』。來電量取自 calls 表(api_cost_log.call_id 全 NULL 不能用),成本取自 api_cost_log。"""
    from datetime import datetime, timedelta
    today = datetime.now().strftime("%Y-%m-%d")
    day = (day or today)[:10]
    cutoff = (datetime.now() - timedelta(days=days - 1)).strftime("%Y-%m-%d")
    out = {"day": day, "usd_to_twd": usd_to_twd, "by_day": [], "by_hour": []}
    try:
        c = _connect(); c.row_factory = sqlite3.Row
        try:
            calls_d = {r["d"]: r["n"] for r in c.execute(
                "SELECT substr(started_at,1,10) d, COUNT(*) n FROM calls WHERE started_at>=? GROUP BY d",
                (cutoff,)).fetchall()}
            cost_d = {}
            for r in c.execute(
                "SELECT substr(at,1,10) d, kind, COUNT(*) n, COALESCE(SUM(cost_usd),0) cost "
                "FROM api_cost_log WHERE at>=? GROUP BY d, kind", (cutoff,)).fetchall():
                e = cost_d.setdefault(r["d"], {"usd":0.0,"n":0,"stt":0.0,"llm":0.0,"tts":0.0})
                e["usd"]+=r["cost"]; e["n"]+=r["n"]; e[r["kind"]]=e.get(r["kind"],0.0)+r["cost"]
            for d in sorted(set(list(calls_d)+list(cost_d)), reverse=True):
                cc=cost_d.get(d,{}); usd=round(cc.get("usd",0.0),5)
                out["by_day"].append({"date":d,"calls":calls_d.get(d,0),"usd":usd,"twd":round(usd*usd_to_twd,2),
                    "stt":round(cc.get("stt",0.0),5),"llm":round(cc.get("llm",0.0),5),"tts":round(cc.get("tts",0.0),5),"api":cc.get("n",0)})
            ch={r["h"]:r["n"] for r in c.execute(
                "SELECT substr(started_at,12,2) h, COUNT(*) n FROM calls WHERE started_at LIKE ? GROUP BY h",(day+"%",)).fetchall()}
            kh={}
            for r in c.execute(
                "SELECT substr(at,12,2) h, COALESCE(SUM(cost_usd),0) cost, COUNT(*) n FROM api_cost_log WHERE at LIKE ? GROUP BY h",(day+"%",)).fetchall():
                kh[r["h"]]={"usd":r["cost"],"n":r["n"]}
            for hh in range(24):
                h="%02d"%hh; k=kh.get(h,{}); usd=round(k.get("usd",0.0),5)
                out["by_hour"].append({"hour":h,"calls":ch.get(h,0),"usd":usd,"twd":round(usd*usd_to_twd,2),"api":k.get("n",0)})
        finally:
            c.close()
    except Exception as e:
        out["error"]=f"{type(e).__name__}: {e}"
    return out

"""Radio monitor: AG03 (USB) -> low-latency audio + live STT subtitles
   + correction dictionary (錯->對, persists) + 修正 button + training-sample capture.
Run: venv/bin/python -m uvicorn radio_ws:app --host 0.0.0.0 --port 8001
"""
import asyncio
import io
import json
import os
import time
import wave
from pathlib import Path

import numpy as np
from fastapi import FastAPI, WebSocket, Request
from fastapi.responses import HTMLResponse
from dotenv import load_dotenv

load_dotenv()
import stt  # noqa: E402
import google.generativeai as genai

GEMINI_OK = bool(os.getenv("GEMINI_API_KEY"))
_GEM = None
if GEMINI_OK:
    try:
        genai.configure(api_key=os.getenv("GEMINI_API_KEY"))
        _GEM = genai.GenerativeModel("gemini-2.5-flash")
    except Exception as _e:
        print("[gemini] setup failed: %s" % _e, flush=True)
        GEMINI_OK = False

GEMINI_PROMPT = (
    "你是台灣花蓮計程車車隊的無線電聽打員。請逐字轉錄這段無線電通話。"
    "規則:只寫你「確實聽到」的字;聽不清楚的地方寫(聽不清);"
    "絕對不要猜測、不要自行補字。可能是國語、也可能夾雜台語(台語就用相近的國字寫)。"
    "內容多半是:車號、地址(街/路/巷/弄/號)、上車地點、簡短回覆。"
    "用繁體中文,只輸出轉錄文字,不要加任何說明。整段都聽不出內容就只回:(無)"
)

app = FastAPI()
subs = set()
stt_q = None

SR = 16000
CMD = [
    "ffmpeg", "-fflags", "nobuffer", "-f", "alsa", "-i", "plughw:CARD=AG06AG03,DEV=0",
    "-ac", "1", "-ar", "16000", "-f", "s16le", "-flush_packets", "1", "-",
]
THRESH = 550.0
SILENCE_END_MS = 700
MAX_SEG_S = 15
MIN_SEG_S = 0.8
RADIO_PROMPT = "繁體中文。"

# ---- correction dictionary + training-sample store ----
HERE = Path(__file__).parent
CORR_FILE = HERE / "corrections.json"
ADDR_FILE = HERE / "known_addresses.json"   # 確認過的正確地址(地址簿,累積給自動對地址/微調用)
SAMPLE_DIR = HERE / "corrections"
SAMPLE_DIR.mkdir(exist_ok=True)
try:
    CORRECTIONS = json.loads(CORR_FILE.read_text(encoding="utf-8")) if CORR_FILE.exists() else {}
except Exception:
    CORRECTIONS = {}
# 地址簿 = 字典裡所有正解(去重)。每次啟動都從字典重建 →
# 打錯又改過的舊答案(南埔九妹)自動清掉、地址簿功能上線前修的也自動補回來。
KNOWN_ADDR = list(dict.fromkeys(CORRECTIONS.values()))
try:
    ADDR_FILE.write_text(json.dumps(KNOWN_ADDR, ensure_ascii=False, indent=1), encoding="utf-8")
except Exception:
    pass
print("[init] corrections=%d, address book=%d" % (len(CORRECTIONS), len(KNOWN_ADDR)), flush=True)
recent = {}     # id -> {"wav": bytes, "text": str}
_id = 0


def apply_corrections(text):
    for wrong, right in CORRECTIONS.items():
        if wrong and wrong in text:
            text = text.replace(wrong, right)
    return text


# 把地址簿塞進 Gemini 提示當「候選清單」:聽到接近的發音 → 直接對到正解(草莓→巢吧),
# 但限制成「只有非常接近才用」,避免它把不相干的也硬湊進清單。
_GHINT_A = "\n\n【本車隊常叫車的地點/店名】(參考):"
_GHINT_B = ("。規則:只有當你聽到的發音和上面某個『非常接近』時,才用清單裡的正確寫法;"
            "發音不接近就照你聽到的寫,千萬不要硬湊到清單裡。")


def build_gemini_prompt():
    if KNOWN_ADDR:
        return GEMINI_PROMPT + _GHINT_A + "、".join(KNOWN_ADDR[-200:]) + _GHINT_B
    return GEMINI_PROMPT


def push(q, item):
    if q.full():
        try:
            q.get_nowait()
        except Exception:
            pass
    try:
        q.put_nowait(item)
    except Exception:
        pass


async def gemini_transcribe(wav_bytes):
    try:
        resp = await _GEM.generate_content_async(
            [build_gemini_prompt(), {"mime_type": "audio/wav", "data": wav_bytes}]
        )
        return (resp.text or "").strip()
    except Exception as e:
        print("[gemini] ERROR %s" % e, flush=True)
        return ""


async def capture():
    while True:
        proc = await asyncio.create_subprocess_exec(
            *CMD, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.DEVNULL
        )
        buf = b""
        try:
            while True:
                data = await proc.stdout.read(4096)
                if not data:
                    break
                buf += data
                while len(buf) >= 1600:
                    chunk, buf = buf[:1600], buf[1600:]
                    for q in list(subs):
                        push(q, chunk)
                    try:
                        stt_q.put_nowait(chunk)
                    except Exception:
                        pass
        finally:
            try:
                proc.kill()
            except Exception:
                pass
        await asyncio.sleep(2)


def to_wav(samples):
    b = io.BytesIO()
    w = wave.open(b, "wb")
    w.setnchannels(1)
    w.setsampwidth(2)
    w.setframerate(SR)
    w.writeframes(samples.astype(np.int16).tobytes())
    w.close()
    return b.getvalue()


async def do_transcribe(samples):
    global _id
    if samples.size < int(SR * MIN_SEG_S):
        return
    mx = float(np.abs(samples).max()) if samples.size else 0.0
    if mx > 50:
        g = min(22000.0 / mx, 8.0)
        samples = np.clip(samples.astype(np.float32) * g, -32768, 32767)
    wav = to_wav(samples.astype(np.int16))
    if GEMINI_OK:
        text = await gemini_transcribe(wav)
    else:
        text = await stt.transcribe_wav_bytes(wav, prompt=RADIO_PROMPT, temperature=0, model="whisper-1")
    print("[%s] %.1fs -> %r" % ("gem" if GEMINI_OK else "w1", samples.size / SR, text), flush=True)
    _clean = text.strip("滴嗶聲噪。，、！？!?.()（） ~- 　")
    if not _clean or _clean in ("繁體中文", "繁体中文", "無", "聽不清"):
        return
    text = apply_corrections(text)
    _id += 1
    rid = _id
    recent[rid] = {"wav": wav, "text": text}
    if len(recent) > 60:
        for k in list(recent.keys())[:-60]:
            recent.pop(k, None)
    msg = json.dumps({"id": rid, "t": time.strftime("%H:%M:%S"), "text": text}, ensure_ascii=False)
    for q in list(subs):
        push(q, msg)


async def stt_worker():
    seg, nseg, speaking, silence_ms = [], 0, False, 0.0
    while True:
        chunk = await stt_q.get()
        a = np.frombuffer(chunk, dtype=np.int16)
        if not a.size:
            continue
        rms = float(np.sqrt((a.astype(np.float32) ** 2).mean()))
        dur_ms = a.size * 1000.0 / SR
        if rms > THRESH:
            speaking, silence_ms = True, 0.0
            seg.append(a)
            nseg += a.size
        elif speaking:
            seg.append(a)
            nseg += a.size
            silence_ms += dur_ms
            if silence_ms > SILENCE_END_MS:
                asyncio.create_task(do_transcribe(np.concatenate(seg)))
                seg, nseg, speaking, silence_ms = [], 0, False, 0.0
        if speaking and nseg > SR * MAX_SEG_S:
            asyncio.create_task(do_transcribe(np.concatenate(seg)))
            seg, nseg, speaking, silence_ms = [], 0, False, 0.0


@app.on_event("startup")
async def _start():
    global stt_q
    stt_q = asyncio.Queue(maxsize=400)
    asyncio.create_task(capture())
    asyncio.create_task(stt_worker())


@app.websocket("/ws")
async def ws_audio(ws: WebSocket):
    await ws.accept()
    q = asyncio.Queue(maxsize=16)
    subs.add(q)
    try:
        while True:
            item = await q.get()
            if isinstance(item, bytes):
                await ws.send_bytes(item)
            else:
                await ws.send_text(item)
    except Exception:
        pass
    finally:
        subs.discard(q)


@app.post("/api/correct")
async def api_correct(request: Request):
    global CORRECTIONS, KNOWN_ADDR
    b = await request.json()
    rid = b.get("id")
    right = (b.get("right") or "").strip()
    if not right:
        return {"ok": False}
    rec = recent.get(rid)
    wrong = (rec or {}).get("text", "")
    # 1) dictionary 錯->對 (persist) — 整行原文 -> 正確地址(完全相同的原文再出現時自動換)
    if wrong and wrong != right:
        CORRECTIONS[wrong] = right
        try:
            CORR_FILE.write_text(json.dumps(CORRECTIONS, ensure_ascii=False, indent=1), encoding="utf-8")
        except Exception as e:
            print("[correct] dict save failed: %s" % e, flush=True)
    # 2) training sample (audio + 正確地址) — 微調的本錢
    if rec and rec.get("wav"):
        try:
            fn = "%d_%s.wav" % (rid, time.strftime("%Y%m%d_%H%M%S"))
            (SAMPLE_DIR / fn).write_bytes(rec["wav"])
            with open(SAMPLE_DIR / "labels.jsonl", "a", encoding="utf-8") as f:
                f.write(json.dumps({"audio": fn, "text": right, "wrong": wrong}, ensure_ascii=False) + "\n")
        except Exception as e:
            print("[correct] sample save failed: %s" % e, flush=True)
    # 3) address book = 目前字典裡所有正解(去重) → 餵給 Gemini 當候選清單。
    #    從字典重算:打錯字再改掉的舊答案會自動從清單消失,不再累積垃圾。
    vals = list(dict.fromkeys(CORRECTIONS.values()))
    if right not in vals:
        vals.append(right)
    if vals != KNOWN_ADDR:
        KNOWN_ADDR = vals
        try:
            ADDR_FILE.write_text(json.dumps(KNOWN_ADDR, ensure_ascii=False, indent=1), encoding="utf-8")
        except Exception as e:
            print("[correct] addr save failed: %s" % e, flush=True)
    print("[correct] %r -> %r (dict=%d, addr=%d)" % (wrong, right, len(CORRECTIONS), len(KNOWN_ADDR)), flush=True)
    return {"ok": True}


PLAYER = """<!doctype html><html><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>南昌無線電</title>
<style>
 *{box-sizing:border-box}
 body{font-family:sans-serif;background:#0d1f33;color:#fff;text-align:center;margin:0;padding:16px}
 h2{margin:6px 0 12px}
 button.play{font-size:23px;padding:13px 34px;border:none;border-radius:14px;background:#10a05a;color:#fff}
 #s{margin:12px 0;font-size:14px;color:#9fb0c4}
 #log{max-width:600px;margin:8px auto;text-align:left}
 .row{position:relative;background:#13314f;border-radius:12px;padding:11px 70px 11px 14px;margin:8px 0}
 .row .tm{font-size:12px;color:#7fa0c0;margin-bottom:3px}
 .row .tx{font-size:19px;line-height:1.45}
 .fix{position:absolute;right:8px;top:9px;font-size:13px;color:#9fb0c4;cursor:pointer;background:#0d2238;border:1px solid #2a4a6a;border-radius:9px;padding:3px 9px}
 .empty{color:#5f7795;font-size:14px;margin-top:18px}
</style></head><body>
<h2>📻 南昌 無線電監聽</h2>
<button id="b" class="play">▶ 開始收聽</button>
<div id="s">點按鈕開始 · 地址不對 → 點「✏️ 改地址」只打正確地址</div>
<div id="log"><div class="empty" id="emp">— 等待無線電通話 —</div></div>
<script>
let ctx,ws,nextT=0,on=false;const SR=16000;
document.getElementById("b").onclick=function(){on?stop():start();};
function start(){
 ctx=new (window.AudioContext||window.webkitAudioContext)({sampleRate:SR});
 const pr=location.protocol==="https:"?"wss":"ws";
 ws=new WebSocket(pr+"://"+location.host+"/ws");
 ws.binaryType="arraybuffer";nextT=0;
 ws.onopen=function(){setS("🔴 收聽中…");document.getElementById("b").textContent="⏸ 停止";on=true;};
 ws.onclose=function(){setS("已斷線");};
 ws.onmessage=function(e){
  if(typeof e.data==="string"){
   try{const d=JSON.parse(e.data);addLine(d.id,d.t,d.text);}catch(err){}
   return;
  }
  const i16=new Int16Array(e.data),f=new Float32Array(i16.length);
  for(let i=0;i<i16.length;i++)f[i]=i16[i]/32768;
  const b=ctx.createBuffer(1,f.length,SR);b.getChannelData(0).set(f);
  const s=ctx.createBufferSource();s.buffer=b;s.connect(ctx.destination);
  const now=ctx.currentTime;
  if(nextT<now+0.1)nextT=now+0.15;
  if(nextT>now+0.6)nextT=now+0.2;
  s.start(nextT);nextT+=b.duration;
 };
}
function addLine(id,t,text){
 const log=document.getElementById("log");
 const emp=document.getElementById("emp");if(emp)emp.remove();
 const r=document.createElement("div");r.className="row";
 const tm=document.createElement("div");tm.className="tm";tm.textContent=t;
 const tx=document.createElement("div");tx.className="tx";tx.textContent=text;
 const fx=document.createElement("div");fx.className="fix";fx.textContent="✏️ 改地址";
 fx.onclick=function(){
  const right=prompt("正確地址?(只打地址就好,例:文化七街38之3)","");
  if(right!==null && right.trim()!==""){
   const a=right.trim();
   fetch("/api/correct",{method:"POST",headers:{"Content-Type":"application/json"},body:JSON.stringify({id:id,right:a})})
    .then(function(res){return res.json();})
    .then(function(d){if(d.ok){tx.textContent="📍 "+a;fx.textContent="✓ 已記住";fx.style.color="#10a05a";fx.style.borderColor="#10a05a";}});
  }
 };
 r.appendChild(fx);r.appendChild(tm);r.appendChild(tx);
 log.insertBefore(r,log.firstChild);
 while(log.children.length>40)log.removeChild(log.lastChild);
}
function stop(){try{ws.close();}catch(e){}try{ctx.close();}catch(e){}on=false;document.getElementById("b").textContent="▶ 開始收聽";setS("已停止");}
function setS(t){document.getElementById("s").textContent=t;}
</script></body></html>"""


@app.get("/")
async def index():
    return HTMLResponse(PLAYER)

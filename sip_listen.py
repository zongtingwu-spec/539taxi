#!/usr/bin/env python3
"""南昌車行 · 來電收聽:把 SIP 通話聲音(Asterisk)分接到手機網頁。純收聽、零音效卡。

  市話來電 → Asterisk → ChanSpy 唯讀監聽 → AudioSocket(:8093)→ 本程式 → MP3 → 網頁(:8001)
  完全不動 *7 接通流程;沒通話時是靜音。

跑: cd ~/539taxi && venv/bin/python -m uvicorn sip_listen:app --host 0.0.0.0 --port 8001
"""
import asyncio
import subprocess
import uuid
from pathlib import Path

from fastapi import FastAPI
from fastapi.responses import StreamingResponse, HTMLResponse

HERE = Path(__file__).parent
PAGE = HERE / "radio_listen.html"

AS_HOST, AS_PORT = "127.0.0.1", 8093      # AudioSocket(Asterisk 連進來;只收本機,隔離)
SPY_EXTEN = "s@spy-sip"                    # originate 進這個 dialplan 跑 ChanSpy
K_HANGUP, K_AUDIO = 0x00, 0x10
FRAME = 320                               # 8k*20ms*2bytes(slin)
SILENCE = b"\x00" * FRAME
# 8k slin 進 → 22.05k MP3 出(瀏覽器相容)
FFMPEG = ["ffmpeg", "-hide_banner", "-loglevel", "error",
          "-f", "s16le", "-ar", "8000", "-ac", "1", "-i", "pipe:0",
          "-ar", "22050", "-ac", "1", "-b:a", "48k", "-flush_packets", "1", "-f", "mp3", "pipe:1"]

app = FastAPI(title="南昌來電收聽")
subs = set()
_q = asyncio.Queue(maxsize=400)           # AudioSocket / 靜音 → ffmpeg
_ff = None
_connected = False
_last_real = 0.0
_as_ready = asyncio.Event()               # AudioSocket server 開始監聽後才讓 keeper originate


async def read_frame(reader):
    hdr = await reader.readexactly(3)
    ln = (hdr[1] << 8) | hdr[2]
    return hdr[0], (await reader.readexactly(ln) if ln else b"")


async def as_handle(reader, writer):
    """Asterisk 的 ChanSpy 經 AudioSocket 連進來,把通話聲音丟進 queue。"""
    global _connected, _last_real
    if _connected:                        # 只收一條,避免雙重餵聲音
        writer.close()
        return
    _connected = True
    loop = asyncio.get_event_loop()
    print("[as] ChanSpy 連上", flush=True)
    try:
        while True:
            kind, payload = await read_frame(reader)
            if kind == K_HANGUP:
                break
            if kind == K_AUDIO and payload:
                _last_real = loop.time()
                try:
                    _q.put_nowait(payload)
                except asyncio.QueueFull:
                    pass
    except (asyncio.IncompleteReadError, ConnectionError, OSError):
        pass
    finally:
        _connected = False
        try:
            writer.close()
        except Exception:
            pass
        print("[as] 斷線", flush=True)


async def run_as_server():
    srv = await asyncio.start_server(as_handle, AS_HOST, AS_PORT)
    _as_ready.set()
    print(f"[as] AudioSocket 等 Asterisk 連 {AS_HOST}:{AS_PORT}", flush=True)
    async with srv:
        await srv.serve_forever()


async def watchdog():
    """沒通話(沒真聲音)時餵靜音,讓 MP3 串流不中斷。"""
    loop = asyncio.get_event_loop()
    while True:
        await asyncio.sleep(0.02)
        if loop.time() - _last_real > 0.12:
            try:
                _q.put_nowait(SILENCE)
            except asyncio.QueueFull:
                pass


async def start_ffmpeg():
    global _ff
    _ff = await asyncio.create_subprocess_exec(
        *FFMPEG, stdin=asyncio.subprocess.PIPE,
        stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.DEVNULL)


async def ff_writer():
    while True:
        chunk = await _q.get()
        if _ff is None:
            continue
        try:
            _ff.stdin.write(chunk)
            await _ff.stdin.drain()
        except Exception:
            pass


async def ff_reader():
    """ffmpeg 的 MP3 輸出 → 廣播給所有網頁收聽者;ffmpeg 掛了自動重啟。"""
    while True:
        if _ff is None:
            await start_ffmpeg()
        chunk = await _ff.stdout.read(1024)
        if not chunk:
            await asyncio.sleep(0.3)
            await start_ffmpeg()
            continue
        for q in list(subs):
            if q.full():
                try:
                    q.get_nowait()
                except Exception:
                    pass
            try:
                q.put_nowait(chunk)
            except Exception:
                pass


def _hangup_orphan_spies():
    """掛掉殘留的舊 spy 監聽通道(AudioSocket→:8093),避免重啟/重連累積洩漏。
       只清本程式的 :8093 spy,不碰 AI 的 :8090 或真正的 PJSIP 中繼。"""
    try:
        out = subprocess.run(["sudo", "asterisk", "-rx", "core show channels concise"],
                             capture_output=True, text=True, timeout=10).stdout
    except Exception:
        return
    for line in out.splitlines():
        name = line.split("!", 1)[0]
        if name.startswith(f"AudioSocket/{AS_HOST}:{AS_PORT}"):
            try:
                subprocess.run(["sudo", "asterisk", "-rx", f"channel request hangup {name}"],
                               timeout=10, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
                print(f"[keeper] 清掉殘留 spy {name[-12:]}", flush=True)
            except Exception:
                pass


async def keeper():
    """確保 Asterisk 的 ChanSpy→AudioSocket 一直連著(斷了 5 秒內重新 originate)。"""
    await _as_ready.wait()                 # 等 AudioSocket server 真的在聽,免得首發被拒
    while True:
        if not _connected:
            _hangup_orphan_spies()         # 先清殘留舊通道(防洩漏),再開新的
            u = str(uuid.uuid4())
            cmd = f"channel originate AudioSocket/127.0.0.1:{AS_PORT}/{u} extension {SPY_EXTEN}"
            try:
                subprocess.run(["sudo", "asterisk", "-rx", cmd], timeout=10,
                               stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
                print(f"[keeper] originate spy {u[:8]}", flush=True)
            except Exception as e:
                print(f"[keeper] fail: {e}", flush=True)
        await asyncio.sleep(5)


@app.on_event("startup")
async def _startup():
    await start_ffmpeg()
    for coro in (run_as_server(), watchdog(), ff_writer(), ff_reader(), keeper()):
        asyncio.create_task(coro)
    print(f"[sip_listen] up. AudioSocket :{AS_PORT}  web :8001", flush=True)


@app.get("/")
async def page():
    return HTMLResponse(PAGE.read_text(encoding="utf-8"))


@app.get("/healthz")
async def healthz():
    return {"ok": True, "spy_connected": _connected, "listeners": len(subs)}


@app.get("/radio.mp3")
async def radio_mp3():
    q = asyncio.Queue(maxsize=16)
    subs.add(q)

    async def gen():
        try:
            while True:
                yield await q.get()
        finally:
            subs.discard(q)

    return StreamingResponse(gen(), media_type="audio/mpeg")

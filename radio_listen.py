#!/usr/bin/env python3
"""南昌車行 · 無線電收聽:AG03 擷取 → MP3 串流 → 手機網頁(純收聽、無 PTT、$0 不燒 API)。

用途:司機下車聊天/吃飯/上廁所時,不用帶手扒雞,打開網頁就能聽派遣地址。
跑:  cd ~/539taxi && venv/bin/python -m uvicorn radio_listen:app --host 0.0.0.0 --port 8001
裝置:預設自動挑 AG03(沒插則退回內建麥,方便先測管線);可用環境變數 RADIO_DEV 指定。
     音量增益用 RADIO_GAIN(預設 2)。
"""
import asyncio
import os
import subprocess
from pathlib import Path

from fastapi import FastAPI
from fastapi.responses import StreamingResponse, HTMLResponse

HERE = Path(__file__).parent
PAGE = HERE / "radio_listen.html"
GAIN = os.getenv("RADIO_GAIN", "2")


def pick_device() -> str:
    """有指定就用指定;否則有 AG03 用 AG03,沒插就退回內建麥(先測管線用)。"""
    if os.getenv("RADIO_DEV"):
        return os.environ["RADIO_DEV"]
    try:
        out = subprocess.run(["arecord", "-L"], capture_output=True, text=True, timeout=5).stdout
    except Exception:
        out = ""
    if "AG06AG03" in out:
        return "plughw:CARD=AG06AG03,DEV=0"
    return "plughw:CARD=PCH,DEV=0"


DEV = pick_device()
# 22050/mono/40k MP3:語音夠清楚、手機流量小(~40kbps)。-af volume 調增益。
CMD = [
    "ffmpeg", "-hide_banner", "-loglevel", "error", "-fflags", "nobuffer",
    "-f", "alsa", "-i", DEV,
    "-ac", "1", "-ar", "22050", "-b:a", "40k", "-af", f"volume={GAIN}",
    "-flush_packets", "1", "-f", "mp3", "-",
]

app = FastAPI(title="南昌無線電收聽")
subs = set()          # 每個收聽者一個 queue,單一 ffmpeg 廣播


async def capture():
    """單一 ffmpeg 擷取裝置 → MP3 → 廣播給所有收聽者;斷了/沒裝置 2 秒後自動重啟。"""
    while True:
        proc = await asyncio.create_subprocess_exec(
            *CMD, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.DEVNULL)
        try:
            while True:
                chunk = await proc.stdout.read(1024)
                if not chunk:
                    break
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
        finally:
            try:
                proc.kill()
            except Exception:
                pass
        await asyncio.sleep(2)


@app.on_event("startup")
async def _startup():
    asyncio.create_task(capture())
    print(f"[radio_listen] 擷取裝置 = {DEV}  增益 = {GAIN}", flush=True)


@app.get("/")
async def page():
    return HTMLResponse(PAGE.read_text(encoding="utf-8"))


@app.get("/healthz")
async def healthz():
    return {"ok": True, "device": DEV, "gain": GAIN, "listeners": len(subs)}


@app.get("/radio.mp3")
async def radio_mp3():
    q = asyncio.Queue(maxsize=8)
    subs.add(q)

    async def gen():
        try:
            while True:
                yield await q.get()
        finally:
            subs.discard(q)

    return StreamingResponse(gen(), media_type="audio/mpeg")

#!/usr/bin/env python3
"""合成進線問候語 → 8k mulaw → 放進 Asterisk sounds(刪舊 .wav 免得挑到錯格式)。"""
import asyncio
import os
import subprocess

from dotenv import load_dotenv

load_dotenv()
from tts import synthesize_mulaw  # noqa: E402

MSG = "您好，南昌車行，請稍候。"
SND = "/usr/share/asterisk/sounds/custom"   # Asterisk 實際找音檔的家（不是 /var/lib）
DEST = SND + "/nanchang-greeting.ulaw"


async def main():
    print("TTS 合成中…", flush=True)
    mulaw = await synthesize_mulaw(MSG)
    os.makedirs(SND, exist_ok=True)
    with open(DEST, "wb") as f:
        f.write(mulaw)
    subprocess.run(["chown", "asterisk:asterisk", DEST])
    subprocess.run(["chmod", "644", DEST])
    old = SND + "/nanchang-greeting.wav"
    if os.path.exists(old):
        os.remove(old)
        print("已刪舊 .wav", flush=True)
    print(f"OK → {DEST}  ({len(mulaw)} bytes, ~{len(mulaw)/8000:.1f}s)", flush=True)


if __name__ == "__main__":
    asyncio.run(main())

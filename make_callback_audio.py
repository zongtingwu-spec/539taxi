#!/usr/bin/env python3
"""合成「回撥:無車」語音 → 8k mulaw → 放進 Asterisk sounds。一次性,之後每通回撥重用、$0。"""
import asyncio
import os
import subprocess

from dotenv import load_dotenv

load_dotenv()
from tts import synthesize_mulaw  # noqa: E402

MSG = "您好，南昌車行目前無車可前往，請您另外找車。"
SND_DIR = "/usr/share/asterisk/sounds/custom"   # Asterisk 實際找音檔的家（不是 /var/lib）
DEST = SND_DIR + "/callback-nocar.ulaw"


async def main():
    print("TTS 合成中…", flush=True)
    mulaw = await synthesize_mulaw(MSG)        # 8kHz mulaw raw,Asterisk 直接播不轉碼
    os.makedirs(SND_DIR, exist_ok=True)
    with open(DEST, "wb") as f:
        f.write(mulaw)
    subprocess.run(["chown", "asterisk:asterisk", DEST])
    subprocess.run(["chmod", "644", DEST])
    print(f"OK → {DEST}  ({len(mulaw)} bytes, ~{len(mulaw)/8000:.1f}s)", flush=True)


if __name__ == "__main__":
    asyncio.run(main())

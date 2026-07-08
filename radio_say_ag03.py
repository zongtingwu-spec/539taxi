#!/usr/bin/env python3
"""TTS 一句話 → 播到 AG03 輸出 → 無線電發射(壓 PTT)。
用法: sudo venv/bin/python radio_say_ag03.py ["要說的話"]
不給參數就放預設招呼語。
"""
import asyncio
import glob
import os
import subprocess
import sys
import tempfile
import time

import serial
from dotenv import load_dotenv
load_dotenv()
from tts import synthesize_wav  # noqa: E402

AG_DEV = "plughw:CARD=AG06AG03,DEV=0"
DEFAULT = "南昌車行,請問您哪裡要車?"


def find_ftdi():
    p = glob.glob("/dev/serial/by-id/*FTDI*") or glob.glob("/dev/ttyUSB*")
    return p[0] if p else None


async def main():
    text = sys.argv[1] if len(sys.argv) > 1 else DEFAULT
    ftdi = find_ftdi()
    if not ftdi:
        print("找不到 FTDI"); return
    print(f"TTS 合成中: {text}", flush=True)
    wav = await synthesize_wav(text)
    tmp = tempfile.mktemp(suffix=".wav")
    open(tmp, "wb").write(wav)
    ser = serial.Serial(ftdi); ser.rts = False; time.sleep(0.3)
    print(">>> PTT ON + 放語音 —— 手扒機聽! <<<", flush=True)
    ser.rts = True
    time.sleep(0.35)               # 前導,等發射穩定再出聲
    subprocess.run(["aplay", "-q", "-D", AG_DEV, tmp])
    time.sleep(0.2)
    ser.rts = False
    print("PTT OFF —— 結束", flush=True)
    ser.close(); os.remove(tmp)


if __name__ == "__main__":
    asyncio.run(main())

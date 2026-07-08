#!/usr/bin/env python3
"""TTS 招呼語合成一次 → 連放 5 次到無線電(每次壓放 PTT),中間留間隔讓人調 AG03 音量。"""
import asyncio
import glob
import os
import subprocess
import tempfile
import time

import serial
from dotenv import load_dotenv
load_dotenv()
from tts import synthesize_wav  # noqa: E402

AG_DEV = "plughw:CARD=AG06AG03,DEV=0"
TEXT = "南昌車行,請問您哪裡要車?"
N = 5


def find_ftdi():
    p = glob.glob("/dev/serial/by-id/*FTDI*") or glob.glob("/dev/ttyUSB*")
    return p[0] if p else None


async def main():
    ftdi = find_ftdi()
    if not ftdi:
        print("找不到 FTDI"); return
    print("TTS 合成中…", flush=True)
    wav = await synthesize_wav(TEXT)
    tmp = tempfile.mktemp(suffix=".wav")
    open(tmp, "wb").write(wav)
    ser = serial.Serial(ftdi); ser.rts = False; time.sleep(0.3)
    for i in range(1, N + 1):
        print(f">>> 第 {i}/{N} 次 —— 聽 ＋ 轉 AG03 音量 <<<", flush=True)
        ser.rts = True
        time.sleep(0.35)
        subprocess.run(["aplay", "-q", "-D", AG_DEV, tmp])
        time.sleep(0.2)
        ser.rts = False
        time.sleep(1.6)        # 間隔,讓你轉音量再聽下一次
    ser.close(); os.remove(tmp)
    print("放完 5 次", flush=True)


if __name__ == "__main__":
    asyncio.run(main())

#!/usr/bin/env python3
"""把測試音播到 AG03 輸出 → 無線電 MIC,同時用 FTDI RTS 壓 PTT。
證明「電腦聲音 → AG03 → 無線電發射 → 手扒機聽得到」整條 TX 鏈路。
用法(要 sudo,serial port 權限):
  sudo python3 radio_tx_ag03.py            # 播 6 秒嗶嗶聲
  sudo python3 radio_tx_ag03.py 10         # 播 10 秒
"""
import glob, math, os, struct, subprocess, sys, tempfile, time, wave
import serial

SR = 16000
AG_DEV = "plughw:CARD=AG06AG03,DEV=0"

def find_ftdi():
    p = glob.glob("/dev/serial/by-id/*FTDI*") or glob.glob("/dev/ttyUSB*")
    return p[0] if p else None

def make_tone_wav(path, secs=6, freq=1000):
    n = int(SR * secs)
    on_n, period_n = int(SR * 0.4), int(SR * 0.6)   # 0.4 秒響 / 0.2 秒停
    frames = bytearray()
    for i in range(n):
        v = int(12000 * math.sin(2 * math.pi * freq * i / SR)) if (i % period_n) < on_n else 0
        frames += struct.pack("<h", v)
    w = wave.open(path, "wb"); w.setnchannels(1); w.setsampwidth(2); w.setframerate(SR)
    w.writeframes(bytes(frames)); w.close()

secs = int(sys.argv[1]) if len(sys.argv) > 1 else 6
ftdi = find_ftdi()
if not ftdi:
    print("找不到 FTDI(插上了嗎?)"); sys.exit(1)
print(f"FTDI: {ftdi}")

tmp = tempfile.mktemp(suffix=".wav")
make_tone_wav(tmp, secs)

ser = serial.Serial(ftdi)
ser.rts = False
time.sleep(0.5)
print(f">>> PTT ON + 播測試音 {secs} 秒 —— 手扒機聽! <<<", flush=True)
ser.rts = True            # PTT 壓下去(發射)
time.sleep(0.3)           # 前導:等無線電發射穩定再出聲,不咬頭
subprocess.run(["aplay", "-q", "-D", AG_DEV, tmp])
time.sleep(0.2)
ser.rts = False           # 放開 PTT(停止發射)
print("PTT OFF —— 結束", flush=True)
ser.close()
os.remove(tmp)

#!/usr/bin/env python3
"""把 FTDI RTS 固定在 on/off 並保持 port 開著（讓人用電表量 transistor C-E）。
用法: sudo venv/bin/python radio_rts_hold.py on|off
"""
import sys
import glob
import time
import serial


def find():
    p = glob.glob("/dev/serial/by-id/*FTDI*") or glob.glob("/dev/ttyUSB*")
    return p[0] if p else None


state = (sys.argv[1].lower() if len(sys.argv) > 1 else "off")
port = find()
if not port:
    print("找不到 FTDI"); sys.exit(1)
ser = serial.Serial(port)
ser.rts = (state == "on")
print(f"FTDI = {port}", flush=True)
print(f">>> RTS = {'ON（軟體要壓 PTT＝發射）' if state == 'on' else 'OFF（軟體要放 PTT＝不發射）'} <<<", flush=True)
print("port 保持開著。量完跟 Claude 說,他會切換另一個狀態。", flush=True)
while True:
    time.sleep(3600)

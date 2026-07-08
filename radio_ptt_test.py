#!/usr/bin/env python3
import serial, time, glob, sys
ports = glob.glob("/dev/serial/by-id/*FTDI*") or glob.glob("/dev/ttyUSB*")
if not ports:
    print("ERR: 找不到 FTDI(插上電腦了嗎?)", flush=True); sys.exit(1)
print(f"FTDI: {ports[0]}", flush=True)
try:
    ser = serial.Serial(ports[0])
except Exception as e:
    print(f"ERR: 開啟失敗 {e}(跳錶橋接還佔著?)", flush=True); sys.exit(1)
ser.rts = True
print(">>> RTS=ON —— 無線電應該發射中!看發射燈!(維持 25 秒) <<<", flush=True)
time.sleep(25)
ser.rts = False
print("RTS=OFF —— 停止發射", flush=True)
ser.close()

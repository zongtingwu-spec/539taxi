#!/usr/bin/env python3
import serial, time, glob, sys
ports = glob.glob("/dev/serial/by-id/*FTDI*") or glob.glob("/dev/ttyUSB*")
if not ports:
    print("ERR: 找不到 FTDI(插在 Mac 上嗎?)", flush=True); sys.exit(1)
print(f"FTDI: {ports[0]}", flush=True)
try:
    ser = serial.Serial(ports[0])
except Exception as e:
    print(f"ERR: 開啟失敗 {e}", flush=True); sys.exit(1)
ser.rts = False; print("① RTS=OFF → 連續發射應該「熄掉」(5秒)", flush=True); time.sleep(5)
ser.rts = True;  print("② RTS=ON  → 「發射中」!看燈(4秒)", flush=True); time.sleep(4)
ser.rts = False; print("③ RTS=OFF → 又熄。之後 hold 住不發射", flush=True); time.sleep(300)
ser.close()

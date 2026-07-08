#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
radiotest.py — V71 無線電橋接「硬體」測試(Windows;AG03 + USB序列 + V71)
不需要 Asterisk / Mac / HT813。純驗接線是否正確:
  1) PTT 發射(USB序列 RTS/DTR 控)  2) AG03 -> V71 音訊   3) V71 -> AG03 收音
支援 USB 轉序列模組:FTDI / CP2102(你的 USB-TTL6)/ CH340 / Prolific。
用法:
  python radiotest.py            # 互動選單
  python radiotest.py --detect   # 只偵測裝置就離開(快速檢查)
"""
import sys
import time
import numpy as np

# Windows 主控台常是 cp950(Big5),emoji/特殊字會讓 print 崩潰 → 容錯不崩
try:
    sys.stdout.reconfigure(errors="replace")
except Exception:
    pass

SR = 48000  # AG03 原生取樣率


# ---------- 裝置偵測 ----------
def find_ag03_out():
    import sounddevice as sd
    out = []
    for i, d in enumerate(sd.query_devices()):
        low = d["name"].lower()
        if d["max_output_channels"] > 0 and ("ag0" in low or "ag 0" in low
                                             or "ag06" in low or "ag03" in low or "yamaha" in low):
            out.append((i, d["name"]))
    return out


def find_ag03_in():
    import sounddevice as sd
    out = []
    for i, d in enumerate(sd.query_devices()):
        low = d["name"].lower()
        if d["max_input_channels"] > 0 and ("ag0" in low or "ag 0" in low
                                            or "ag06" in low or "ag03" in low or "yamaha" in low):
            out.append((i, d["name"]))
    return out


def find_serial():
    """USB 轉序列模組:FTDI / CP2102(USB-TTL6)/ CH340 / Prolific 都認。"""
    import serial.tools.list_ports as lp
    KNOWN_VID = {0x0403, 0x10C4, 0x1A86, 0x067B}  # FTDI / SiLabs CP210x / CH340 / Prolific
    KEYS = ("ftdi", "ft232", "usb serial", "usb-serial", "cp210", "cp2102",
            "silicon labs", "uart bridge", "ch340", "ch341", "prolific")
    out = []
    for p in lp.comports():
        desc = ((p.description or "") + " " + (getattr(p, "manufacturer", "") or "")).lower()
        if getattr(p, "vid", None) in KNOWN_VID or any(k in desc for k in KEYS):
            out.append((p.device, p.description))
    return out


# ---------- PTT(RTS+DTR 都拉;invert 處理「高/低觸發」極性不一致) ----------
class PTT:
    def __init__(self, port, invert=False):  # 麵包板已加反相電晶體電路 → 極性回正常(發射=rts True)
        import serial
        self.invert = invert
        self.ser = serial.Serial()
        self.ser.port = port
        self.ser.rts = False  # 開埠前先設待機,避免 pyserial 預設 assert 造成開頭瞬間發射
        self.ser.dtr = False
        self.ser.open()
        self.off()

    def _set(self, transmit):
        # transmit=True 代表要發射。CP2102/FTDI 的 RTS 在 pin 上是高還是低觸發不一定,
        # invert=True 時把輸出反過來,不必改線、不必改程式就能對齊。
        level = (not transmit) if self.invert else transmit
        self.ser.rts = level
        self.ser.dtr = level

    def on(self):
        self._set(True)

    def off(self):
        self._set(False)

    def flip(self):
        self.invert = not self.invert
        self.off()
        return self.invert

    def close(self):
        try:
            self.off()
            self.ser.close()
        except Exception:
            pass


# ---------- 音訊 ----------
def _tone(freq, secs, vol=0.3):
    t = np.linspace(0, secs, int(SR * secs), False)
    return (np.sin(2 * np.pi * freq * t) * vol).astype(np.float32)


def play_beeps(dev):
    import sounddevice as sd
    seq = []
    for f in (800, 1200, 1600):
        seq.append(_tone(f, 0.25))
        seq.append(np.zeros(int(SR * 0.15), np.float32))
    sw = np.linspace(0, 1.0, SR, False)
    seq.append((np.sin(2 * np.pi * (500 + 1500 * sw) * sw) * 0.3).astype(np.float32))
    sd.play(np.concatenate(seq), samplerate=SR, device=dev)
    sd.wait()


def rx_meter(dev, secs=6):
    import sounddevice as sd
    print(f"  對著 V71 講話({secs} 秒)...數字/長條會跟著跳:")
    peak = [0.0]

    def cb(indata, frames, t, status):
        lvl = float(np.abs(indata).max())
        peak[0] = max(peak[0], lvl)
        bar = "#" * min(40, int(lvl * 200))
        print(f"   {int(lvl*1000):4d} |{bar:<40}|", end="\r")

    with sd.InputStream(device=dev, channels=1, samplerate=SR, callback=cb):
        time.sleep(secs)
    print(f"\n  收音峰值 = {int(peak[0]*1000)}  (有講話應該明顯比待機高)")


# ---------- 選裝置 ----------
def pick(cands, what):
    if not cands:
        return None
    if len(cands) == 1:
        return cands[0][0]
    print(f"  有多個 {what},選哪個?")
    for n, (idv, nm) in enumerate(cands):
        print(f"    [{n}] {idv}  {nm}")
    try:
        return cands[int(input("  編號> ").strip())][0]
    except Exception:
        return cands[0][0]


def detect():
    ago, agi, ser = find_ag03_out(), find_ag03_in(), find_serial()
    print("偵測結果:")
    print("  AG03 輸出:", ago if ago else "[X] 沒找到(AG03 插了嗎?Yamaha 驅動裝了嗎?)")
    print("  AG03 輸入:", agi if agi else "(沒找到輸入 -> 收音測試會略過)")
    print("  USB序列 :", ser if ser else "[X] 沒找到(模組插了嗎?看裝置管理員多了哪個 COM;"
                                        "CP2102 若顯示驚嘆號要裝 SiLabs CP210x 驅動)")
    return ago, agi, ser


# ---------- 主程式 ----------
def main():
    print("=" * 48)
    print("  V71 無線電橋接 硬體測試(不需 Mac/Asterisk)")
    print("=" * 48)
    ago, agi, ser = detect()
    ag_out = pick(ago, "AG03 輸出")
    ag_in = pick(agi, "AG03 輸入")
    ser_port = pick(ser, "USB序列")
    ptt = None
    if ser_port:
        try:
            ptt = PTT(ser_port)
            print(f"  USB序列 開啟 OK:{ser_port}(已設為不發射)")
            print("  ⚠ 看一下 V71:如果『現在就一直在發射』(TX 燈亮)→ 選單按 5 翻轉極性")
        except Exception as e:
            print("  [!] USB序列 開啟失敗:", e)

    while True:
        inv = ptt.invert if ptt else False
        print("\n--- 選測試 ---")
        print("  1) PTT 發射 3 秒(看 V71 的 TX 燈會不會亮)")
        print("  2) 音訊:發射 + 播嗶聲(旁邊拿一支手持機聽)")
        print("  3) 收音:對 V71 講話,看 AG03 收到多大聲")
        print("  4) 重新偵測裝置")
        print(f"  5) 翻轉 PTT 極性(目前 invert={inv};一開就狂發射或按1沒反應就按這個)")
        print("  q) 離開")
        c = input("> ").strip().lower()
        if c == "q":
            break
        elif c == "1":
            if not ptt:
                print("  沒有 USB序列,不能測 PTT")
                continue
            print("  發射中 3 秒... 看 V71 TX 燈")
            ptt.on()
            time.sleep(3)
            ptt.off()
            print("  放開。TX 燈剛剛有亮嗎?(沒亮→按 5 翻極性再試,或查 PTT 接線/腳位)")
        elif c == "2":
            if ag_out is None:
                print("  沒有 AG03 輸出,不能播音訊")
                continue
            print("  發射 + 播 800/1200/1600Hz 嗶聲 + 掃頻... 旁邊手持機聽")
            if ptt:
                ptt.on()
                time.sleep(0.3)
            try:
                play_beeps(ag_out)
            except Exception as e:
                print("  播放失敗:", e)
            if ptt:
                time.sleep(0.3)
                ptt.off()
            print("  完成。手持機有聽到嗶聲嗎?(有=AG03→V71 音訊通)")
        elif c == "3":
            if ag_in is None:
                print("  沒有 AG03 輸入(RX 線沒接/沒抓到)")
                continue
            try:
                rx_meter(ag_in)
            except Exception as e:
                print("  收音失敗:", e)
        elif c == "4":
            ago, agi, ser = detect()
            ag_out = pick(ago, "AG03 輸出")
            ag_in = pick(agi, "AG03 輸入")
            sp = pick(ser, "USB序列")
            if sp and not ptt:
                try:
                    ptt = PTT(sp)
                    print("  USB序列 開啟 OK:", sp)
                except Exception as e:
                    print("  USB序列 開啟失敗:", e)
        elif c == "5":
            if not ptt:
                print("  沒有 USB序列,不能翻極性")
                continue
            nv = ptt.flip()
            print(f"  已翻轉 → invert={nv}(已重設為不發射)。再按 1 測一次看看。")
        else:
            print("  ?")

    if ptt:
        ptt.close()
    print("結束。")


if __name__ == "__main__":
    if "--detect" in sys.argv:
        detect()
    else:
        main()

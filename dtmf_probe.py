#!/usr/bin/env python3
"""獨立 RX-only *7 偵測實機測試:AG03 收音 → dtmf_detect → 印偵測結果 + 電平(校準用)。
⚠️ 只收音(ffmpeg 收 AG03),完全不開序列埠/不壓 PTT/不碰 Asterisk → 絕不會發射、不干擾線上。
跑: ~/539taxi/venv/bin/python dtmf_probe.py     停: Ctrl-C
環境變數: AG_DEV(裝置,預設 plughw:CARD=AG06AG03,DEV=0)、DUR(秒數上限,0=無限)。"""
import os
import subprocess
import time
import numpy as np
from dtmf_detect import DTMFDetector, Star7Matcher

AG_DEV = os.getenv("AG_DEV", "plughw:CARD=AG06AG03,DEV=0")
SR = 16000
READ = 640                       # 320 樣本 × 2 bytes = 20ms（同 radio_bridge READ_AG）
DUR = float(os.getenv("DUR", "0"))
VERBOSE = os.getenv("VERBOSE", "1") != "0"   # 大聲片段印每頻能量 + 擋下原因(校準用)
VTHR = float(os.getenv("VTHR", "2500"))      # rms 超過此值才印診斷


def rms(b):
    a = np.frombuffer(b, np.int16)
    return float(np.sqrt(np.mean(a.astype(np.float32) ** 2))) if a.size else 0.0


def main():
    print(f"[probe] 開 AG03={AG_DEV} (RX-only,不發射)", flush=True)
    ff = subprocess.Popen(
        ["ffmpeg", "-loglevel", "error", "-fflags", "nobuffer", "-f", "alsa", "-i", AG_DEV,
         "-ac", "1", "-ar", str(SR), "-f", "s16le", "-flush_packets", "1", "-"],
        stdout=subprocess.PIPE, stderr=subprocess.PIPE)
    det = DTMFDetector(sr=SR)
    m = Star7Matcher()
    t0 = stat = vstat = time.monotonic()
    rmax = 0.0
    pkmax = 0
    clip1s = 0
    nkeys = fires = 0
    try:
        while True:
            data = ff.stdout.read(READ)
            if not data or len(data) < READ:
                err = ff.stderr.read(400) if ff.stderr else b""
                print(f"[probe] 讀不到音訊,ffmpeg 開裝置失敗? err={err[:300]!r}", flush=True)
                break
            r = rms(data)
            rmax = max(rmax, r)
            _a16 = np.frombuffer(data, np.int16)
            if _a16.size:
                pkmax = max(pkmax, int(np.abs(_a16).max()))
                clip1s += int((np.abs(_a16) >= 32000).sum())
            ch = det.process(data)
            if ch:
                nkeys += 1
                rp, cp, _ = det.last_peaks
                print(f"[KEY] 偵到 '{ch}'  row_peak={rp:.2e} col_peak={cp:.2e}", flush=True)
                if m.feed(ch):
                    fires += 1
                    print(f"  🎯🎯🎯 偵測到 *7!(第 {fires} 次)🎯🎯🎯", flush=True)
            now = time.monotonic()
            if VERBOSE and r > VTHR and now - vstat >= 0.12:
                vstat = now
                rows, cols, cand = det.last_rowcol
                rowstr = "/".join(f"{x:.1e}" for x in rows) if rows is not None else "-"
                colstr = "/".join(f"{x:.1e}" for x in cols) if cols is not None else "-"
                g = det.last_guard_all
                gstr = "/".join(f"{x:.1e}" for x in g) if g is not None else "-"
                print(f"[dbg] rms={r:.0f} cand='{cand}' rej={det.last_reject or 'OK'} "
                      f"row[697/770/852/941={rowstr}] col[1209/1336/1477={colstr}] "
                      f"guard[500/1050/1900={gstr}]", flush=True)
            if now - stat >= 1.0:
                clipmark = "  ⚠️削波!" if clip1s > 0 else ""
                print(f"[lvl] rms1s_max={rmax:.0f} 峰值={pkmax}/32767 削波樣本={clip1s}{clipmark} keys={nkeys} *7={fires}", flush=True)
                stat = now
                rmax = 0.0
                pkmax = 0
                clip1s = 0
            if DUR and now - t0 >= DUR:
                print(f"[probe] 到時 {DUR:.0f}s 結束。keys={nkeys} *7={fires}", flush=True)
                break
    except KeyboardInterrupt:
        print("\n[probe] 停止。", flush=True)
    finally:
        try:
            ff.kill()
        except Exception:
            pass


if __name__ == "__main__":
    main()

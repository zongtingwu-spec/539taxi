#!/usr/bin/env python3
"""離線驗證全雙工修法的核心邏輯:① skip 新舊行為對比(證明客人聽得到班長)② 側音混音數學
③ DTMF 偵測沒被破壞。不需硬體。"""
import numpy as np

ok = 0; fail = 0
def chk(name, cond):
    global ok, fail
    print(f"[{'PASS' if cond else 'FAIL'}] {name}")
    ok += 1 if cond else 0; fail += 0 if cond else 1

# ── ① skip 邏輯:新舊對比 ─────────────────────────────────
def skip_old(rx_to_conf, ptt_on, rx_muted, drv):   # 昨晚版(單頻半雙工)
    return (not rx_to_conf) or ptt_on or rx_muted or (not drv)
def skip_new(rx_to_conf, drv):                      # 全雙工版
    return (not rx_to_conf) or (not drv)

# 情境 A:客人講話中(B 在發 ptt_on=True)+ 班長同時在 A 講話(drv=True)
chk("舊版:客人講話時 班長被丟掉(重現 bug)", skip_old(True, True, False, True) is True)
chk("新版:客人講話時 班長照樣轉發(客人聽得到班長)", skip_new(True, True) is False)
# 情境 B:班長沒講話(純靜電 drv=False)→ 兩版都該擋(不污染)
chk("班長沒講話 → 新版仍擋雜訊", skip_new(True, False) is True)
# 情境 C:剛放開 PTT 400ms 內(rx_muted=True)+ 班長在講(drv=True)
chk("舊版:放開PTT後400ms 班長被靜音(bug)", skip_old(True, False, True, True) is True)
chk("新版:不受 rx_resume 影響 → 班長轉得出去", skip_new(True, True) is False)

# ── ② 側音混音:conf(客人) + sidetone(班長) ──────────────
def mix(conf16, side16):
    a = np.frombuffer(conf16, np.int16).astype(np.int32)
    b = np.frombuffer(side16, np.int16).astype(np.int32)
    return np.clip(a + b, -32768, 32767).astype(np.int16).tobytes()

t = np.arange(320)
loud_a = (12000*np.sin(2*np.pi*440*t/16000)).astype(np.int16).tobytes()   # 客人
loud_b = (12000*np.sin(2*np.pi*700*t/16000)).astype(np.int16).tobytes()   # 班長
silence = np.zeros(320, np.int16).tobytes()

m = np.frombuffer(mix(loud_a, loud_b), np.int16)
chk("混音不溢位(clip 在 ±32767 內)", m.max() <= 32767 and m.min() >= -32768)
chk("兩人同時講 → 兩頻率都在(峰值>單一)", int(np.abs(m).max()) > 12000)
# 手感關鍵:客人靜音時,班長側音仍原封傳出(→ 班長聽得到自己)
ms = np.frombuffer(mix(silence, loud_b), np.int16)
chk("客人靜音時 班長側音完整保留(手感)", np.array_equal(ms, np.frombuffer(loud_b, np.int16)))

# ── ③ DTMF 偵測沒被破壞(dtmf_detect 未動) ────────────────
try:
    from dtmf_detect import DTMFDetector, Star7Matcher
    import struct, math
    def tone(ch_pos, ms):
        fr = {'*':(941,1209),'7':(852,1209)}[ch_pos]
        n = int(16000*ms/1000)
        return b"".join(struct.pack("<h", int(6000*math.sin(2*math.pi*fr[0]*i/16000)+6000*math.sin(2*math.pi*fr[1]*i/16000))) for i in range(n))
    det = DTMFDetector(sr=16000); m7 = Star7Matcher(key="7")
    seq = tone('*',120)+b"\x00"*int(16000*0.06)*2+tone('7',120)
    fired = False
    for i in range(0, len(seq)-640, 640):
        k = det.process(seq[i:i+640])
        if k and m7.feed(k): fired = True
    chk("DTMF *7 仍偵測得到(偵測器沒破)", fired)
except Exception as e:
    chk(f"DTMF 測試例外: {e}", False)

print(f"\n===== {ok} PASS / {fail} FAIL =====")
raise SystemExit(1 if fail else 0)

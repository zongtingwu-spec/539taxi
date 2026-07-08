#!/usr/bin/env python3
"""離線驗證 dtmf_detect:合成 DTMF(乾淨/雜訊/twist/語音/其他鍵/靜音),
確認 *7 穩定偵到、且不誤觸。模擬 radio_bridge 以 320 樣本(20ms@16k)一幀餵入。"""
import numpy as np
from dtmf_detect import DTMFDetector, Star7Matcher, DTMF_ROW, DTMF_COL, DTMF_CHARS

SR = 16000
FRAME = 320  # 20ms @16k = radio_bridge 的 READ_AG 換算樣本數

_pos = {}
for r, row in enumerate(DTMF_CHARS):
    for c, ch in enumerate(row):
        _pos[ch] = (DTMF_ROW[r], DTMF_COL[c])


def tone(ch, ms, amp=6000.0, twist_db=0.0, sr=SR):
    n = int(sr * ms / 1000)
    t = np.arange(n) / sr
    fr, fc = _pos[ch]
    col_gain = 10 ** (twist_db / 20.0)   # twist:col 相對 row 的增益
    sig = amp * np.sin(2 * np.pi * fr * t) + amp * col_gain * np.sin(2 * np.pi * fc * t)
    return sig


def silence(ms, sr=SR):
    return np.zeros(int(sr * ms / 1000))


def add_noise(sig, snr_db):
    p_sig = np.mean(sig ** 2) if np.any(sig) else 1.0
    p_n = p_sig / (10 ** (snr_db / 10.0)) if p_sig else (6000.0 ** 2) / (10 ** (snr_db / 10.0))
    return sig + np.random.RandomState(0).normal(0, np.sqrt(p_n), len(sig))


def speech_like(ms, sr=SR):
    """模擬人聲:兩三個會飄動的共振峰(含掃過 DTMF 頻段)+ 雜訊。壓力測試誤觸。"""
    n = int(sr * ms / 1000); t = np.arange(n) / sr
    rs = np.random.RandomState(1)
    f1 = 500 + 300 * np.sin(2 * np.pi * 3 * t)      # 飄動共振峰,掃過 697~852
    f2 = 1200 + 400 * np.sin(2 * np.pi * 2 * t)     # 掃過 1209~1477
    sig = 6000 * np.sin(2 * np.pi * np.cumsum(f1) / sr) + 4000 * np.sin(2 * np.pi * np.cumsum(f2) / sr)
    sig += rs.normal(0, 1500, n)
    return sig


def run(stream, **kw):
    """把整段音訊切 320 樣本餵偵測器,回傳(偵到的按鍵序列, 是否 fire *7)。"""
    det = DTMFDetector(sr=SR, **kw)
    m = Star7Matcher()
    pcm = np.clip(stream, -32767, 32767).astype(np.int16).tobytes()
    keys = []
    fired = False
    for i in range(0, len(pcm) - FRAME * 2 + 1, FRAME * 2):
        ch = det.process(pcm[i:i + FRAME * 2])
        if ch:
            keys.append(ch)
            if m.feed(ch):
                fired = True
    return keys, fired


def seq(*parts):
    return np.concatenate(parts)


def main():
    results = []

    def check(name, keys, fired, want_fire, want_keys=None):
        ok = (fired == want_fire)
        if want_keys is not None:
            ok = ok and (keys == want_keys)
        results.append((ok, name, keys, fired))
        print(f"[{'PASS' if ok else 'FAIL'}] {name}: keys={keys} fire={fired} (want_fire={want_fire})")

    # 1) 乾淨 *7
    s = seq(tone('*', 120), silence(60), tone('7', 120), silence(60))
    k, f = run(s); check("乾淨 *7", k, f, True, ['*', '7'])

    # 2) 加雜訊 *7 (SNR 10dB,FM 路徑常見)
    s = seq(tone('*', 120), silence(60), tone('7', 120), silence(60))
    k, f = run(add_noise(s, 10)); check("雜訊 *7 (SNR10dB)", k, f, True)

    # 3) 更差雜訊 SNR 6dB
    k, f = run(add_noise(seq(tone('*', 140), silence(60), tone('7', 140), silence(60)), 6))
    check("雜訊 *7 (SNR6dB)", k, f, True)

    # 4) twist(col 比 row 弱 6dB,FM 去加重常見)
    s = seq(tone('*', 130, twist_db=-6), silence(60), tone('7', 130, twist_db=-6), silence(60))
    k, f = run(s); check("twist -6dB *7", k, f, True)

    # 5) 模擬語音(掃過 DTMF 頻段)→ 不該 fire、不該冒出 *7
    k, f = run(speech_like(1500)); check("模擬語音(不該誤觸)", k, f, False)

    # 6) 純靜音+底噪 → 無鍵
    k, f = run(add_noise(silence(1000), 3)); check("靜音底噪(無鍵)", k, f, False)

    # 7) 別的鍵(5、3)→ 不該 fire *7
    s = seq(tone('5', 120), silence(60), tone('3', 120), silence(60))
    k, f = run(s); check("按 5、3(不該 fire *7)", k, f, False)

    # 8) *接了別的鍵再7(*9 7)→ 不該 fire(避免 *x7 誤判)
    s = seq(tone('*', 120), silence(60), tone('9', 120), silence(60), tone('7', 120), silence(60))
    k, f = run(s); check("* 9 7(中間插鍵不該 fire)", k, f, False)

    # 9) 連按兩次 *7 → 應 fire 兩次(去彈跳不該吃掉第二次)
    s = seq(tone('*', 120), silence(60), tone('7', 120), silence(120),
            tone('*', 120), silence(60), tone('7', 120), silence(60))
    det = DTMFDetector(sr=SR); m = Star7Matcher()
    pcm = np.clip(s, -32767, 32767).astype(np.int16).tobytes()
    fires = 0
    for i in range(0, len(pcm) - FRAME * 2 + 1, FRAME * 2):
        ch = det.process(pcm[i:i + FRAME * 2])
        if ch and m.feed(ch):
            fires += 1
    ok = (fires == 2)
    results.append((ok, "連按兩次 *7", fires, None))
    print(f"[{'PASS' if ok else 'FAIL'}] 連按兩次 *7: fire 次數={fires} (want 2)")

    n_pass = sum(1 for r in results if r[0])
    print(f"\n===== {n_pass}/{len(results)} PASS =====")
    return n_pass == len(results)


if __name__ == "__main__":
    import sys
    sys.exit(0 if main() else 1)

#!/usr/bin/env python3
"""無線電 RX 上的 DTMF 偵測（給 radio_bridge.py 用,偵測班長按的 *7）。

背景:AG03 全面取代 EC-510B 後,班長的 *7 是「車機→中繼台→車行 V71→AG03 in」的
類比 FM 音訊 → Asterisk 看不到 → 只能在 radio_bridge 對 AG03 RX 音訊做偵測。

輸入:16kHz / 單聲道 / int16 LE 的 PCM bytes,一次餵 radio_bridge 的一個 RX chunk。
輸出:process() 每偵到一個「新確認」的按鍵回傳該字元(否則 None);
     Star7Matcher 監看序列,看到 * 緊接 7(時間窗內)就 fire 一次。

設計為 FM/中繼台惡劣路徑做穩健化:
  - 滑動窗 + Hamming 窗降頻譜洩漏(相鄰 DTMF 列頻只差 ~73Hz)
  - 需 row/col 各自明顯高於同組其他頻 + 絕對能量門檻(濾靜音/雜訊)
  - 去彈跳:同鍵連續 N 幀才算一次;要先「放開(靜音/換鍵)」才會再觸發
純 numpy,無 scipy 依賴(配合 radio_bridge)。
"""
import math
import numpy as np

DTMF_ROW = (697.0, 770.0, 852.0, 941.0)
DTMF_COL = (1209.0, 1336.0, 1477.0)   # 只認標準手麥鍵盤 0-9/*/#；捨棄 A-D 欄(1633Hz)降誤觸
DTMF_CHARS = (
    ('1', '2', '3'),
    ('4', '5', '6'),
    ('7', '8', '9'),
    ('*', '0', '#'),
)


def _dft_power(win, freqs, sr):
    """在指定頻率上算單點 DFT 功率(等同 goertzel,向量化)。win 已加窗。"""
    n = len(win)
    idx = np.arange(n)
    out = np.empty(len(freqs))
    for i, f in enumerate(freqs):
        c = np.exp(-2j * np.pi * f * idx / sr)
        out[i] = abs(np.dot(win, c)) ** 2
    return out


class DTMFDetector:
    GUARD_FREQS = (500.0, 1050.0, 1900.0)   # 非 DTMF 的守衛頻:純音近乎零、語音/雜訊會高

    def __init__(self, sr=16000, win=512, confirm_frames=3,
                 abs_floor=1.0e9, peak_ratio=2.0, energy_frac=0.30, guard_frac=0.25):
        """
        win           偵測窗長度(樣本);512@16k≈32ms → 頻率解析 ~31Hz,列頻分得開
        confirm_frames 同一鍵連續幾幀才確認(去彈跳;DTMF 規範 min 40ms)
        abs_floor     row+col 尖峰能量絕對下限(濾靜音/純雜訊;隨音量校準)
        peak_ratio    同組內「最強/次強」需 > 此倍數(確保是單一純音、非雜訊/語音)
        energy_frac   row 尖峰 + col 尖峰需佔總能量的比例下限(語音寬頻→比例低→擋掉)
        """
        self.sr = sr
        self.win = win
        self.confirm_frames = confirm_frames
        self.abs_floor = abs_floor
        self.peak_ratio = peak_ratio
        self.energy_frac = energy_frac
        self.guard_frac = guard_frac
        self.buf = np.zeros(0, dtype=np.float64)
        self.hamming = np.hamming(win)
        self.last = None       # 上一幀判定的字元(None=無)
        self.run = 0           # 同字元連續幀數
        self.emitted = None    # 已觸發過、尚未放開的字元(避免同一次按鍵重複觸發)
        self.last_peaks = (0.0, 0.0, 0.0)   # (row_peak, col_peak, total) 除錯/校準
        self.last_guard = 0.0
        self.last_guard_all = None
        self.last_reject = ""
        self.last_rowcol = (None, None, None)

    def _decode_window(self):
        w = self.buf[-self.win:] * self.hamming
        row_p = _dft_power(w, DTMF_ROW, self.sr)
        col_p = _dft_power(w, DTMF_COL, self.sr)
        guard = _dft_power(w, DTMFDetector.GUARD_FREQS, self.sr)
        ri = int(np.argmax(row_p)); ci = int(np.argmax(col_p))
        row_peak = row_p[ri]; col_peak = col_p[ci]
        total = row_p.sum() + col_p.sum()
        cand = DTMF_CHARS[ri][ci]
        self.last_peaks = (row_peak, col_peak, total)     # 除錯/校準
        self.last_guard = float(guard.max())
        self.last_guard_all = guard
        self.last_rowcol = (row_p, col_p, cand)
        # 絕對能量:太小 = 靜音/微弱雜訊 → 無鍵
        if row_peak < self.abs_floor or col_peak < self.abs_floor:
            self.last_reject = "floor"; return None
        # 同組單一純音:最強要明顯高於次強(語音/雜訊在同組會多峰)
        def dominant(p, k):
            s = np.sort(p)[::-1]
            return s[0] > self.peak_ratio * max(s[1], 1.0)
        if not dominant(row_p, ri) or not dominant(col_p, ci):
            self.last_reject = "not_pure"; return None
        # 守衛頻:非 DTMF 頻率若能量可觀 = 寬頻語音/雜訊(非兩個純音)→ 擋
        if guard.max() > self.guard_frac * min(row_peak, col_peak):
            self.last_reject = "guard"; return None
        # 集中度:row+col 兩尖峰要佔總能量夠高比例(寬頻語音 → 低)
        if (row_peak + col_peak) < self.energy_frac * total:
            self.last_reject = "energy"; return None
        self.last_reject = ""
        return cand

    def process(self, pcm_bytes):
        """餵一個 RX chunk(int16 LE bytes)。回傳「本次新確認」的按鍵字元或 None。"""
        samples = np.frombuffer(pcm_bytes, dtype=np.int16).astype(np.float64)
        self.buf = np.concatenate([self.buf, samples])[-(self.win * 2):]
        if len(self.buf) < self.win:
            return None
        ch = self._decode_window()
        if ch == self.last:
            self.run += 1
        else:
            self.last = ch
            self.run = 1
        if ch is None:
            self.emitted = None          # 放開 → 允許下次再觸發
            return None
        if self.run >= self.confirm_frames and ch != self.emitted:
            self.emitted = ch            # 這次按鍵已觸發,壓住直到放開/換鍵
            return ch
        return None


class Star7Matcher:
    """監看確認的按鍵序列,看到 * 緊接 7(max_gap_keys 內)→ 回傳 True 一次。"""
    def __init__(self):
        self.armed = False

    def feed(self, ch):
        if ch is None:
            return False
        if ch == '*':
            self.armed = True
            return False
        if ch == '7' and self.armed:
            self.armed = False
            return True
        # 中間插了別的鍵 → 取消 arm(避免 *x7 誤判)
        self.armed = False
        return False

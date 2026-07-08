#!/usr/bin/env python3
"""Radio bridge: Asterisk 會議室(AudioSocket) <-> AG03 音訊 + FTDI 壓 PTT。
取代 EC-510B:
  會議室聲音(AI/客人)→ AG03 輸出 → 無線電 MIC,並自動壓 PTT 發射(半雙工)
  無線電收到的(司機)→ AG03 輸入 → 會議室
AudioSocket = slin 8kHz / 20ms;AG03 = 16kHz(ffmpeg 收 / aplay 播)。
跑:sudo python3 radio_bridge.py     (serial 權限要 sudo)
※ 第一版,接上 AG03 後要實測微調(音量、VAD 門檻、AG03 routing 別讓 input 迴授到 output)。
"""
import asyncio
import glob
import socket
import struct
import subprocess
import time

import os

import numpy as np
import serial
from audio_utils import resample
from dtmf_detect import DTMFDetector, Star7Matcher   # STAR7_BRIDGE:*key 偵測(接/掛 toggle)

K_HANGUP, K_UUID, K_DTMF, K_AUDIO, K_ERR = 0x00, 0x01, 0x03, 0x10, 0xFF
SR_AS, SR_AG = 8000, 16000
FRAME_AS = 320                 # 8k * 20ms * 2 bytes
READ_AG = FRAME_AS * SR_AG // SR_AS   # 640 bytes（16k 20ms）
AG_DEV = "plughw:CARD=AG06AG03,DEV=0"
HOST, PORT = "0.0.0.0", 8091

# 自適應 VOX：門檻 = max(VOX_MIN, 估計底噪 × VOX_MARGIN)。
# 避免手機端底噪一直把 PTT 壓著不放。底噪只在「沒發射」時更新。
VOX_MIN = 450.0              # 門檻絕對下限
VOX_MARGIN = 2.0            # 門檻 = 估計底噪 × 此倍數
NOISE_EMA = 0.02           # 非發射時，底噪估計的更新速度（越大追越快）
TX_HANG_MS = 1800          # FULLDUPLEX:拉長→通話換氣不掉發射、不咬字(EC-510B 是持續發)
LEAD_MS = 200              # 壓 PTT 後等一下再出聲（不咬頭）
LOG_EVERY = 1.0           # 每秒印一次 RMS 統計，方便調門檻
TX_MAX_MS = 180000        # FULLDUPLEX:通話期持續發(通話本身 2~3 分上限);180s 純過熱失控保底
COOLDOWN_MS = 1500        # 強制放開後，這段時間內不准再壓 PTT（冷卻 + 斷迴授）
RX_MUTE_AFTER_TX_MS = 400 # 放開 PTT 後這段時間不轉收（丟掉 AG03 繞回的尾音，防迴授）
RX_TO_CONF = True         # ?? AG03/V71 ?????? RX ???????????????????
RX_GATE = 450.0           # FULLDUPLEX:調低→班長較小聲也轉得出去(待機底噪仍 <10);現場再微調
DRIVER_HANG_MS = 1200     # 司機停頓這麼久才算「放開 PTT」（拉長 → 換氣時不抖、轉發不斷續）
AI_CTRL_ADDR = ("127.0.0.1", 8092)   # 通知 asterisk_handler「司機 PTT 狀態」的 UDP
STAR_KEY = os.getenv("STAR_KEY", "5")           # *key 話筒開關:測試期 *5(EC-510B 無感);正式切 *7 → STAR_KEY=7
STAR7_ADDR = ("127.0.0.1", 8095)                # 通知 star7_ctl(接/掛 toggle)


def find_ftdi():
    p = glob.glob("/dev/serial/by-id/*FTDI*") or glob.glob("/dev/ttyUSB*")
    return p[0] if p else None


class PTT:
    def __init__(self):
        self.ser, self.on = None, False
        self._next_open = 0.0
        self._open()

    def _open(self):
        self._next_open = time.monotonic() + 3.0      # 最快 3 秒再試一次（USB 鬆脫時別狂試）
        port = find_ftdi()
        if not port:
            self.ser = None
            return
        try:
            self.ser = serial.Serial(port); self.ser.rts = False
            print(f"[ptt] {port}", flush=True)
        except Exception as e:
            print(f"[ptt] open fail: {e}", flush=True)
            self.ser = None

    def set(self, on):
        # FTDI 曾鬆脫 → ser=None;節流重開（USB 插回來就自癒）
        if self.ser is None and time.monotonic() >= self._next_open:
            self._open()
        if self.ser and on != self.on:
            try:
                self.ser.rts = bool(on)
            except OSError as e:
                print(f"[ptt] RTS I/O 失敗(FTDI 鬆脫?): {e} — 關閉等重開", flush=True)
                try:
                    self.ser.close()
                except Exception:
                    pass
                self.ser = None
                self._next_open = time.monotonic() + 3.0
                self.on = on
                return
        self.on = on


def rms(pcm: bytes) -> float:
    a = np.frombuffer(pcm, dtype=np.int16)
    return float(np.sqrt(np.mean(a.astype(np.float32) ** 2))) if a.size else 0.0


async def read_frame(reader):
    hdr = await reader.readexactly(3)
    ln = (hdr[1] << 8) | hdr[2]
    payload = await reader.readexactly(ln) if ln else b""
    return hdr[0], payload


def frame(kind, payload=b""):
    return bytes([kind]) + struct.pack(">H", len(payload)) + payload


async def handle(reader, writer):
    print(f"[conf] Asterisk 連上 {writer.get_extra_info('peername')}", flush=True)
    ptt = PTT()
    aplay = subprocess.Popen(
        ["aplay", "-q", "-D", AG_DEV, "-f", "S16_LE", "-r", str(SR_AG), "-c", "1", "-"],
        stdin=subprocess.PIPE)
    ffmpeg = subprocess.Popen(
        ["ffmpeg", "-loglevel", "quiet", "-fflags", "nobuffer", "-f", "alsa", "-i", AG_DEV,
         "-ac", "1", "-ar", str(SR_AG), "-f", "s16le", "-flush_packets", "1", "-"],
        stdout=subprocess.PIPE)
    last_voice = [0.0]
    noise_floor = [200.0]
    ptt_since = [0.0]
    cooldown_until = [0.0]
    rx_resume_at = [0.0]
    ctrl_sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)   # 通知 AI handler 司機 PTT 狀態
    dtmf = DTMFDetector(sr=SR_AG)
    star7 = Star7Matcher(key=STAR_KEY)
    loop_buf = bytearray()                       # STAR7_LOOP:A→B 轉發緩衝(手感)

    async def tx_task():
        """會議室(AI/客人)聲音 → 自適應 VOX 判斷發射 → 播到 AG03 → 無線電。"""
        nonlocal aplay                               # STAR7_FIX:aplay 可重生
        stat_t = time.monotonic()
        rmin, rmax, rsum, rn = 1e9, 0.0, 0.0, 0
        try:
            while True:
                kind, payload = await read_frame(reader)
                if kind == K_HANGUP:
                    break
                if kind != K_AUDIO or not payload:
                    continue
                out16 = resample(payload, SR_AS, SR_AG)
                if len(loop_buf) >= len(out16):  # STAR7_LOOP:混入 A→B 轉發音
                    _lb = bytes(loop_buf[:len(out16)]); del loop_buf[:len(out16)]
                    _mx = (np.frombuffer(out16, np.int16).astype(np.int32)
                           + np.frombuffer(_lb, np.int16).astype(np.int32))
                    out16 = np.clip(_mx, -32768, 32767).astype(np.int16).tobytes()
                r = rms(out16)
                # 非發射時更新底噪估計（追蹤安靜時段的雜訊位準）
                if not ptt.on:
                    noise_floor[0] = (1 - NOISE_EMA) * noise_floor[0] + NOISE_EMA * r
                thr = max(VOX_MIN, noise_floor[0] * VOX_MARGIN)
                # 每秒統計，方便調門檻
                rmin = min(rmin, r); rmax = max(rmax, r); rsum += r; rn += 1
                now = time.monotonic()
                if now - stat_t >= LOG_EVERY:
                    print(f"[rms] min={rmin:.0f} avg={rsum/max(rn,1):.0f} max={rmax:.0f} "
                          f"floor={noise_floor[0]:.0f} thr={thr:.0f} ptt={'ON' if ptt.on else 'off'}",
                          flush=True)
                    stat_t = now; rmin, rmax, rsum, rn = 1e9, 0.0, 0.0, 0
                if r > thr and now >= cooldown_until[0]:
                    if not ptt.on:
                        ptt.set(True)
                        ptt_since[0] = now
                        print(f"[ptt] ON  rms={r:.0f} thr={thr:.0f}", flush=True)
                        await asyncio.sleep(LEAD_MS / 1000.0)
                    last_voice[0] = time.monotonic()
                if ptt.on:
                    try:
                        aplay.stdin.write(out16); aplay.stdin.flush()
                    except Exception:
                        try:
                            aplay.kill()
                        except Exception:
                            pass
                        aplay = subprocess.Popen(
                            ["aplay", "-q", "-D", AG_DEV, "-f", "S16_LE", "-r", str(SR_AG), "-c", "1", "-"],
                            stdin=subprocess.PIPE)   # STAR7_FIX:重生
                        print("[tx ] aplay 重生", flush=True)
        except asyncio.IncompleteReadError:
            pass

    async def hang_task():
        """靜音放開 PTT;另含「連續發射硬上限」保護（過熱/迴授防護）。"""
        while True:
            await asyncio.sleep(0.1)
            if not ptt.on:
                continue
            now = time.monotonic()
            if (now - ptt_since[0]) * 1000 > TX_MAX_MS:
                ptt.set(False)
                cooldown_until[0] = now + COOLDOWN_MS / 1000.0
                rx_resume_at[0] = now + RX_MUTE_AFTER_TX_MS / 1000.0
                print(f"[ptt] off (連續發射 >{TX_MAX_MS}ms 保護! 冷卻 {COOLDOWN_MS}ms)", flush=True)
            elif (now - last_voice[0]) * 1000 > TX_HANG_MS:
                ptt.set(False)
                rx_resume_at[0] = now + RX_MUTE_AFTER_TX_MS / 1000.0
                print("[ptt] off (hang)", flush=True)

    async def rx_task():
        """無線電 RX → 會議室;含 RX 閘(只轉真訊號、濾靜電)+ 司機 PTT 偵測(通知 AI 旁聽)。"""
        loop = asyncio.get_event_loop()
        buf = b""
        stat_t = time.monotonic()
        rxmax, fwd = 0.0, 0
        driver_until = 0.0
        driver_on = False
        while True:
            data = await loop.run_in_executor(None, ffmpeg.stdout.read, READ_AG)
            if not data:
                break
            r = rms(data)
            rxmax = max(rxmax, r)
            now = time.monotonic()
            _k = dtmf.process(data)                      # STAR7_BRIDGE:*key 話筒開關
            if _k is not None:
                print(f"[dtmf] key '{_k}'", flush=True)
                if _k in ("*", STAR_KEY):          # STAR7_FIX:半雙工容錯,單鍵即通知(ctl 只在響鈴時接)
                    try:
                        ctrl_sock.sendto(b"key" + _k.encode(), STAR7_ADDR)
                    except Exception:
                        pass
                if star7.feed(_k):
                    try:
                        ctrl_sock.sendto(b"star7", STAR7_ADDR)
                        print(f"[dtmf] *{STAR_KEY} → 通知 star7_ctl(接/掛)", flush=True)
                    except Exception:
                        pass
            # 司機 PTT 偵測:無線電收到夠大聲 = 司機在講話 → 開閘 + 續開一段(換氣不斷)
            if r > RX_GATE:
                driver_until = now + DRIVER_HANG_MS / 1000.0
            drv = now < driver_until
            if RX_TO_CONF and drv != driver_on:        # 司機 PTT 狀態變化 → 通知 AI（RX 關時不啟用旁聽）
                driver_on = drv
                try:
                    ctrl_sock.sendto(b"1" if drv else b"0", AI_CTRL_ADDR)
                except Exception:
                    pass
                print(f"[rx ] 司機 {'壓PTT → AI 旁聽' if drv else '放PTT → AI 接手'}", flush=True)
            # 只在「司機在講話」時把無線電送進會議室 → 平時不污染 AI 辨識
            skip = (not RX_TO_CONF) or (not drv)   # FULLDUPLEX:雙頻可邊收邊發,移除 ptt.on/rx_resume 半雙工 gating → 客人聽得到班長 + 手感側音不斷
            if now - stat_t >= 1.0:
                print(f"[rx ] max={rxmax:.0f} fwd={fwd} drv={'Y' if drv else 'n'} "
                      f"skip={'Y' if skip else 'n'} ptt={'ON' if ptt.on else 'off'}", flush=True)
                stat_t = now; rxmax, fwd = 0.0, 0
            if skip:
                buf = b""
                continue
            buf += data
            while len(buf) >= READ_AG:
                blk, buf = buf[:READ_AG], buf[READ_AG:]
                writer.write(frame(K_AUDIO, resample(blk, SR_AG, SR_AS)))
                fwd += 1
                loop_buf.extend(blk)             # STAR7_LOOP(extend=方法呼叫,避免 += 觸發區域變數陷阱)
                if len(loop_buf) > SR_AG * 2:
                    del loop_buf[:len(loop_buf) - SR_AG * 2]
            try:
                await writer.drain()
            except Exception:
                break

    try:
        await asyncio.gather(tx_task(), hang_task(), rx_task())
    finally:
        ptt.set(False)
        for p in (aplay, ffmpeg):
            try:
                p.kill()
            except Exception:
                pass
        writer.close()
        print("[conf] 斷線", flush=True)


async def main():
    srv = await asyncio.start_server(handle, HOST, PORT)
    print(f"[bridge] AudioSocket 等 Asterisk 連 {HOST}:{PORT}", flush=True)
    async with srv:
        await srv.serve_forever()


if __name__ == "__main__":
    asyncio.run(main())

"""Asterisk AudioSocket handler —— stream_handler.py 的「本地電話」版。

架構（規格書 §商用部署）：
    中華電信類比市話(PSTN) → Grandstream HT813 FXO → SIP/RTP → Asterisk(本地)
        → AudioSocket(TCP, slin 8k) → 本程式（AI 接聽 + 派車）

和 Twilio 版（stream_handler.py）唯一的差別是「音訊進出的管道」：
    Twilio     ：WebSocket，mulaw 8k，20ms/包，base64
    AudioSocket：TCP，slin(16-bit 線性 PCM) 8k，20ms/包，二進位

VAD、STT、對話(CallSession)、TTS、建單(save_order) 全部沿用既有模組，
這支只負責「收 AudioSocket 音訊 → 跑同一套對話 → 把 TTS 送回去」。

跑法（本機/ Mac 都可）：
    python asterisk_handler.py
    # 監聽 0.0.0.0:8090，Asterisk 的 dialplan 用 AudioSocket(uuid,<本機IP>:8090) 連進來
環境變數：
    AUDIOSOCKET_HOST（預設 0.0.0.0）、AUDIOSOCKET_PORT（預設 8090）
    SAVE_AUDIO=1 → 把每段客人語音 + 辨識結果存到 recordings/（準度比對用）
"""
import asyncio
import audioop
import os
import struct
import time
import uuid as _uuid
from collections import deque
from dataclasses import dataclass, field

import numpy as np
from dotenv import load_dotenv

load_dotenv()   # standalone 跑時要自己載 .env（OPENAI_API_KEY 等）

from stt import transcribe_wav_bytes
from tts import synthesize_mulaw
from dialogue import CallSession
import database as db

# ── AudioSocket 協定（res_audiosocket / app_audiosocket）──────────────────
# 每個訊息 = [1 byte 種類][2 byte 長度(big-endian)][payload]
KIND_HANGUP = 0x00   # 掛斷（長度 0）
KIND_UUID   = 0x01   # 16 byte 通話 UUID（連線一開始送一次）
KIND_DTMF   = 0x03   # 1 byte 按鍵
KIND_AUDIO  = 0x10   # slin：16-bit 線性 PCM、8kHz、單聲道、little-endian
KIND_ERROR  = 0xFF

SR = 8000
FRAME_BYTES = 320            # 20ms @ 8k、16-bit = 160 sample * 2 = 320 byte

# ── VAD 參數（原封不動沿用 stream_handler 的實機調校值）────────────────────
_LOUD_THRESHOLD = 1500
_START_WINDOW_FRAMES = 10    # 200ms
_END_WINDOW_FRAMES = 25
_START_LOUD_RATIO = 0.35
_END_SILENCE_MS = 600
_MIN_UTTERANCE_MS = 400
_MAX_UTTERANCE_MS = 3000
_FRAME_MS = 20
_DEBUG_EVERY_N_FRAMES = 10

_REMOTE_WAIT_SEC = 7.0
GREETING = "南昌車行，請問您哪裡要車？"

# 司機 PTT 旁聽：radio_bridge.py 偵測到司機壓 PTT 會 UDP 通知 → AI 立刻閉嘴 + 停辨識
_DRIVER = {"on": False}
_STATE = {"cur": None}      # 目前這通的 ConnState（給 PTT 放開後「接手重講」用）
AI_CTRL_PORT = 8092

# ── 存真實通話音檔（SAVE_AUDIO=1 才開；給 STT 準度比對/微調用）──────────────
_SAVE_AUDIO = os.getenv("SAVE_AUDIO", "0") == "1"
_REC_DIR = os.path.join(os.path.dirname(__file__), "recordings")


def _save_clip(wav_bytes: bytes, transcript: str, call_id: str = ""):
    try:
        os.makedirs(_REC_DIR, exist_ok=True)
        ts = time.strftime("%Y%m%d_%H%M%S") + f"_{int(time.time() * 1000) % 1000:03d}"
        fname = f"{ts}.wav"
        with open(os.path.join(_REC_DIR, fname), "wb") as f:
            f.write(wav_bytes)
        with open(os.path.join(_REC_DIR, "whisper.tsv"), "a", encoding="utf-8") as f:
            f.write(f"{fname}\t{call_id}\t{transcript}\n")
        if call_id:
            try:
                db.add_recording(call_id, fname, transcript)   # 綁 call_id → 校正清單可播該通
            except Exception as e:
                print(f"[REC] add_recording 失敗: {e}")
        print(f"[REC] 存檔 {fname} call={call_id[:8]} stt={transcript!r}")
    except Exception as e:
        print(f"[REC] 存檔失敗: {e}")


# ── slin 小工具（線性 PCM 直接算，不經 mulaw）──────────────────────────────
def _rms_slin(pcm: bytes) -> float:
    if not pcm:
        return 0.0
    s = np.frombuffer(pcm, dtype="<i2")
    if len(s) == 0:
        return 0.0
    return float(np.sqrt(np.mean(s.astype(np.float64) ** 2)))


def _wav_slin(pcm: bytes) -> bytes:
    """把 slin 8k 包成 WAV 給 Whisper（資料本身已是 16-bit 線性，不用轉）。"""
    n = len(pcm)
    riff = 36 + n
    return (b"RIFF" + struct.pack("<I", riff) + b"WAVE"
            + b"fmt " + struct.pack("<IHHIIHH", 16, 1, 1, SR, SR * 2, 2, 16)
            + b"data" + struct.pack("<I", n) + pcm)


async def _tts_slin(text: str) -> bytes:
    """沿用既有 TTS（產 mulaw 8k）→ 轉成 AudioSocket 要的 slin 8k。"""
    mulaw = await synthesize_mulaw(text)        # OpenAI TTS，溫柔女聲（與 Twilio 版同一把聲音）
    return audioop.ulaw2lin(mulaw, 2)


_TTS_CACHE = {}   # text -> slin；固定句子（招呼語/罐頭回覆）快取，省每通的 TTS 延遲


async def _tts_slin_cached(text: str) -> bytes:
    if text in _TTS_CACHE:
        return _TTS_CACHE[text]
    slin = await _tts_slin(text)
    if len(_TTS_CACHE) < 100:       # 動態回覆（含地址）不讓快取無限長
        _TTS_CACHE[text] = slin
    return slin


def _frame(kind: int, payload: bytes = b"") -> bytes:
    return bytes([kind]) + len(payload).to_bytes(2, "big") + payload


@dataclass
class ConnState:
    call_sid: str = ""
    session: object = None
    writer: object = None
    audio_buffer: bytearray = field(default_factory=bytearray)
    is_speaking: bool = False
    utterance_ms: int = 0
    silence_run: int = 0
    processing: bool = False
    bot_speaking: bool = False
    bot_speaking_since: float = 0.0
    closed: bool = False
    listen_mode: bool = False   # 旁聽模式（phone_mode=listen）：AI 不出聲、只 STT→建待確認單給班長
    manual_assist: bool = False # AI 模式中無線電 PTT 插話後：AI 不再出聲，只聽內容建單
    order_saved: bool = False   # 避免旁聽/人工協助收尾重複建單
    listen_lines: list = field(default_factory=list)   # 旁聽/人工協助：收集逐句 STT，掛斷時整段抽地址
    full_audio: bytearray = field(default_factory=bytearray)   # 旁聽：整通連續錄音（不經 VAD/不丟包）→ 掛斷時完整轉寫
    idle_frames: int = 0
    pending_deadline: float = 0.0
    interrupted: str = ""        # 被司機 PTT 打斷、還沒講完的話（放開後重講）
    loud_window: deque = field(default_factory=lambda: deque(maxlen=_END_WINDOW_FRAMES))
    energy_window: deque = field(default_factory=lambda: deque(maxlen=75))


# ── 送音訊回 Asterisk（slin，20ms/包，實時節奏）──────────────────────────────
async def _send_audio(state: ConnState, slin: bytes) -> bool:
    """送完整段回 True；被司機 PTT/掛斷打斷回 False。"""
    writer = state.writer
    start = time.monotonic()
    idx = 0
    for off in range(0, len(slin), FRAME_BYTES):
        if state.closed or _DRIVER["on"]:   # 司機壓 PTT → AI 立刻閉嘴（不要蓋過司機）
            return False
        chunk = slin[off:off + FRAME_BYTES]
        if len(chunk) < FRAME_BYTES:
            chunk = chunk + b"\x00" * (FRAME_BYTES - len(chunk))
        try:
            writer.write(_frame(KIND_AUDIO, chunk))
            await writer.drain()
        except Exception:
            state.closed = True
            return
        idx += 1
        nxt = start + idx * 0.020
        delay = nxt - time.monotonic()
        if delay > 0:
            await asyncio.sleep(delay)
    return True


async def _say(state: ConnState, text: str):
    """AI 講話：TTS → 送回 Asterisk。送的期間 bot_speaking=True，避免把自己的聲音當客人。
    若無線電 PTT 已插話，這通改由人工說話，AI 只聽不講。"""
    if state.listen_mode or state.manual_assist:
        return                                   # 旁聽/人工協助：AI 完全不出聲
    state.bot_speaking = True
    state.bot_speaking_since = time.monotonic()
    try:
        slin = await _tts_slin_cached(text)
        state.interrupted = text                 # 先假設可能被打斷
        done = await _send_audio(state, slin)
        if done:
            state.interrupted = ""               # 完整講完 → 不用重講
    except Exception as e:
        print(f"[TTS] _say failed: {type(e).__name__}: {str(e)[:160]}")
    finally:
        # AudioSocket 沒有 Twilio 的 mark 回報；因為是實時節奏送完，送完即約等於播完。
        state.bot_speaking = False


async def _resume_say(state: ConnState):
    """司機放開 PTT → 把剛剛被打斷的那句重講一次（接手繼續）。"""
    await asyncio.sleep(0.5)     # 等司機尾音/squelch 收乾淨；若立刻又壓 PTT 就放棄
    if state and not state.closed and not state.manual_assist and not _DRIVER["on"] and state.interrupted:
        txt = state.interrupted
        print(f"[AS] 接手 → 重講被打斷的話: {txt!r}")
        await _say(state, txt)


async def _wait_for_accept(order_id: str) -> bool:
    await asyncio.sleep(_REMOTE_WAIT_SEC)
    try:
        db.arbitrate(order_id)
    except Exception as e:
        print(f"[REMOTE] arbitrate error: {e}")
    return db.order_accepted(order_id)


async def _handle_utterance(state: ConnState, slin_utterance: bytes):
    """一段話講完：能量閘 → STT → 對話 → TTS。對應 stream_handler._handle_utterance。"""
    t0 = time.time()
    try:
        utter_rms = _rms_slin(slin_utterance)
        if utter_rms < 700:     # 整段太安靜/雜訊 → 不送 STT，避免幻聽假地址
            print(f"[VAD] utterance too quiet (rms={utter_rms:.0f}), skip")
            return
        wav = _wav_slin(slin_utterance)
        transcript = await transcribe_wav_bytes(wav)
        if _SAVE_AUDIO:
            _save_clip(wav, transcript, state.call_sid or "")
        if not transcript:
            if not (state.listen_mode or state.manual_assist):
                await _say(state, "抱歉，沒聽清楚，請再說一次。")
            return

        if state.listen_mode:
            # 旁聽模式：只收集整通對話（不逐句問答、不出聲、不自動派）；掛斷時整段 LLM 抽地址 → 補進班長待確認單
            state.listen_lines.append(transcript)
            return
        if state.manual_assist:
            # AI 模式被無線電接手後仍吃 STT，讓班長/客人說出的地址可被建單。
            state.listen_lines.append(transcript)
        response_text, is_terminal, order_data = await state.session.process_input(transcript)
        order_id = None
        if order_data:
            order_data["auto"] = True   # mode4(ai)=全自動：AI 接聽建單→直接廣播(B4 save_order 認此旗標;B4 未做前自動忽略=維持 pending_leader)
            order_id = db.save_order(state.session.call_sid, order_data)
            state.order_saved = True
            db.offer_to_next_driver(order_id)
            print(f"[DISPATCH] order={order_id} pickup={order_data.get('pickup')!r}")
        print(f"[TURN] total {time.time()-t0:.2f}s")

        # 地址只講一半（沒回話）→ 不出聲，設 1.2 秒靜默後自動派的計時
        if response_text is None:
            state.pending_deadline = time.monotonic() + 1.2
            return
        state.pending_deadline = 0.0
        await _say(state, response_text)

        # 偏遠聚落：說完「廣播中」後線上等司機接（約 7 秒）→ 回報結果再掛
        if order_data and order_data.get("_await_broadcast") and order_id:
            accepted = await _wait_for_accept(order_id)
            if accepted:
                await _say(state, "好的，司機接單了，司機會打給您確認，請務必保留手機暢通，謝謝。")
            else:
                await _say(state, "不好意思，目前附近沒有司機方便過去，建議您另外找車行，謝謝。")
            await asyncio.sleep(0.5)
            await _hangup(state)
            return

        if is_terminal:
            await asyncio.sleep(0.8)
            await _hangup(state)
    except Exception as e:
        print(f"[TURN] ERROR {type(e).__name__}: {str(e)[:200]}")
        try:
            if not state.closed:
                await _say(state, "抱歉，系統忙線，請再說一次。")
        except Exception:
            pass
    finally:
        state.processing = False


async def _finalize_pending(state: ConnState):
    """地址只講一半、靜默到期 → 用累積到的地址直接派車。"""
    try:
        result = state.session.finalize_pending() if state.session else None
        if not result:
            return
        response_text, is_terminal, order_data = result
        if order_data:
            order_data["auto"] = True   # mode4(ai) 靜默收尾也直接廣播
            order_id = db.save_order(state.session.call_sid, order_data)
            state.order_saved = True
            db.offer_to_next_driver(order_id)
            print(f"[DISPATCH] order={order_id} (靜默收尾)")
        if response_text:
            await _say(state, response_text)
        if is_terminal:
            await asyncio.sleep(0.8)
            await _hangup(state)
    finally:
        state.processing = False
        state.pending_deadline = 0.0


async def _hangup(state: ConnState):
    state.closed = True
    try:
        state.writer.write(_frame(KIND_HANGUP))
        await state.writer.drain()
    except Exception:
        pass
    try:
        state.writer.close()
    except Exception:
        pass


def _on_audio(state: ConnState, payload: bytes):
    """每個 slin 音訊包：能量 VAD（自動校準門檻），講完一段就丟去 STT。
    對應 stream_handler 的 media 事件處理。"""
    # 旁聽模式（phone_mode=listen）：整通「連續錄音、不經 VAD、不逐句 STT」→ 永不丟包。
    # （舊做法在 STT 處理期間 processing=True 會 return 丟棄音訊 → 錄音斷斷續續、辨識拼不回來。）
    # 掛斷時再把整通完整音檔一次轉寫 + 抽地址（見 handle_conn 收尾）。
    if state.listen_mode:
        if state.session is not None and len(state.full_audio) < SR * 2 * 300:   # 上限 ~5 分鐘，防爆記憶體
            state.full_audio.extend(payload)
        return
    # 看門狗：bot_speaking 卡超過 20 秒 → 強制解聾
    if (state.bot_speaking and state.bot_speaking_since
            and time.monotonic() - state.bot_speaking_since > 20.0):
        print("[AS] bot_speaking 卡超過 20s，強制解除")
        state.bot_speaking = False
    if state.processing or state.bot_speaking or not state.session:
        return

    frame_ms = max(1, int(len(payload) / 2 * 1000 / SR))   # 通常 20ms
    energy = _rms_slin(payload)
    state.energy_window.append(energy)
    if len(state.energy_window) >= 25:
        e = sorted(state.energy_window)
        lo = e[len(e) // 4]
        hi = e[int(len(e) * 0.85)]
        loud_threshold = min(4000.0, max(1200.0, lo + max(600.0, 0.45 * (hi - lo))))
    else:
        loud_threshold = float(_LOUD_THRESHOLD)
    is_loud = energy > loud_threshold
    state.loud_window.append(is_loud)

    if not state.is_speaking:
        if state.pending_deadline and time.monotonic() >= state.pending_deadline:
            state.processing = True
            state.pending_deadline = 0.0
            asyncio.create_task(_finalize_pending(state))
            return
        state.idle_frames += 1
        recent = list(state.loud_window)[-_START_WINDOW_FRAMES:]
        if len(recent) >= _START_WINDOW_FRAMES:
            ratio = sum(recent) / len(recent)
            if ratio >= _START_LOUD_RATIO:
                state.is_speaking = True
                state.utterance_ms = 0
                state.silence_run = 0
                state.idle_frames = 0
                state.pending_deadline = 0.0
                state.audio_buffer.extend(payload)
                print(f"[VAD] speech started (ratio={ratio:.2f}, energy={energy:.0f})")
                return
        state.audio_buffer.extend(payload)
        if len(state.audio_buffer) > FRAME_BYTES * 30:   # 預留 ~600ms 前置音
            del state.audio_buffer[:len(state.audio_buffer) - FRAME_BYTES * 30]
    else:
        state.audio_buffer.extend(payload)
        state.utterance_ms += frame_ms
        if is_loud:
            state.silence_run = max(0, state.silence_run - 1)
        else:
            state.silence_run += 1
        silence_ms = state.silence_run * frame_ms

        end_by_silence = silence_ms >= _END_SILENCE_MS and state.utterance_ms >= _MIN_UTTERANCE_MS
        end_by_length = state.utterance_ms >= _MAX_UTTERANCE_MS
        if end_by_silence or end_by_length:
            why = "silence" if end_by_silence else "maxlen"
            print(f"[VAD] speech ended ({why}, len={state.utterance_ms}ms, sil={silence_ms}ms)")
            state.processing = True
            utterance = bytes(state.audio_buffer)
            state.audio_buffer.clear()
            state.is_speaking = False
            state.utterance_ms = 0
            state.silence_run = 0
            state.loud_window.clear()
            asyncio.create_task(_handle_utterance(state, utterance))


async def _read_frame(reader: asyncio.StreamReader):
    hdr = await reader.readexactly(3)
    kind = hdr[0]
    ln = int.from_bytes(hdr[1:3], "big")
    payload = await reader.readexactly(ln) if ln else b""
    return kind, payload


async def handle_conn(reader: asyncio.StreamReader, writer: asyncio.StreamWriter):
    """一條 TCP 連線 = 一通電話。"""
    state = ConnState()
    state.writer = writer
    _STATE["cur"] = state
    peer = writer.get_extra_info("peername")
    print(f"[AS] 連線進來 {peer}")
    try:
        while not state.closed:
            try:
                kind, payload = await _read_frame(reader)
            except (asyncio.IncompleteReadError, ConnectionError):
                break

            if kind == KIND_UUID:
                # 用「帶連字號的標準 UUID 字串」當 call_sid（= dialplan 的 ${AS_UUID}），
                # 這樣 main.py 的 /call-meta 記的那筆 calls(來電號碼) 對得上這通 → 訂單帶得到電話。
                try:
                    state.call_sid = str(_uuid.UUID(bytes=payload)) if payload and len(payload) == 16 else str(_uuid.uuid4())
                except Exception:
                    state.call_sid = payload.hex() if payload else str(_uuid.uuid4())
                state.session = CallSession(state.call_sid)
                try:
                    db.save_call(state.call_sid, None)   # TODO: 來電號碼（見 README §caller-id）
                except Exception as e:
                    print(f"[AS] save_call 失敗（不影響通話）: {e}")
                try:
                    state.listen_mode = (db.get_setting("phone_mode", "radio") == "listen")
                except Exception:
                    state.listen_mode = False
                print(f"[AS] 通話開始 call={state.call_sid} mode={'旁聽（不出聲）' if state.listen_mode else 'AI接聽'}")
                if not state.listen_mode:
                    asyncio.create_task(_say(state, GREETING))
            elif kind == KIND_AUDIO:
                if state.session is None:
                    # 沒先收到 UUID 就來音訊 → 補建一個 session
                    state.call_sid = str(_uuid.uuid4())
                    state.session = CallSession(state.call_sid)
                    try:
                        state.listen_mode = (db.get_setting("phone_mode", "radio") == "listen")
                    except Exception:
                        state.listen_mode = False
                    if not state.listen_mode:
                        asyncio.create_task(_say(state, GREETING))
                _on_audio(state, payload)
            elif kind == KIND_HANGUP:
                print(f"[AS] 對方掛斷 call={state.call_sid}")
                break
            elif kind == KIND_ERROR:
                print(f"[AS] AudioSocket 錯誤 call={state.call_sid}")
                break
            # KIND_DTMF 先略過
    except Exception as e:
        print(f"[AS] error: {type(e).__name__}: {e}")
    finally:
        state.closed = True
        if _STATE["cur"] is state:
            _STATE["cur"] = None
        if state.call_sid:
            print(f"[AS] 通話結束 call={state.call_sid}")
        if state.listen_mode and state.full_audio and not state.order_saved:
            _call_sec = len(state.full_audio) / (SR * 2)   # slin 8k/16-bit：每秒 SR*2 bytes ≈ 通話秒數
            if _call_sec < 5.0:
                # E1 通話 < 5 秒 = 無效單（誤撥／秒掛）→ 直接作廢 placeholder、不轉寫不建單。
                try:
                    _voided = db.cancel_short_call(state.call_sid or "")
                    print(f"[AS][旁聽] 通話僅 {_call_sec:.1f}s (<5s) → 作廢無效單 call={state.call_sid}（作廢到單={_voided}）")
                except Exception as e:
                    print(f"[AS][旁聽] 作廢短單失敗: {type(e).__name__}: {e}")
            else:
                # 旁聽收尾：整通「完整連續錄音」一次轉寫（取代碎片 listen_lines，避免斷音/幻聽）→ 存完整錄音 + LLM 抽地址。
                try:
                    from dialogue import extract_pickup_from_chat
                    full_pcm = bytes(state.full_audio)
                    full_transcript = ""
                    if _rms_slin(full_pcm) >= 150:   # 整通有聲音才轉寫（純靜音/雜訊略過）
                        full_wav = _wav_slin(full_pcm)
                        try:
                            from stt import transcribe_call_audio
                            full_transcript = (await transcribe_call_audio(full_wav)) or ""
                        except Exception as e:
                            print(f"[AS][旁聽] 完整轉寫失敗: {type(e).__name__}: {e}")
                        if _SAVE_AUDIO:
                            try:
                                _save_clip(full_wav, full_transcript, state.call_sid or "")   # 整通完整錄音一份 → 校正頁播完整、不再斷
                            except Exception as e:
                                print(f"[AS][旁聽] 存完整錄音失敗: {e}")
                    pickup, conf = (await extract_pickup_from_chat(full_transcript)) if full_transcript else (None, 0)
                    if pickup is None:
                        conf = 0   # 抽不到地址 = 最該被教 → 信心 0，連逐字稿存上待確認單，進後台校正清單
                    filled = db.fill_pending_address(state.call_sid, pickup, confidence=conf, transcript=full_transcript)
                    if pickup and not filled:
                        db.save_order(state.call_sid, {"pickup": pickup, "transcript": [full_transcript]})
                    print(f"[AS][旁聽] 完整收尾 pickup={pickup!r} conf={conf} 逐字稿長={len(full_transcript)}（填到現有單={filled}）")
                except Exception as e:
                    print(f"[AS][旁聽] 收尾失敗: {type(e).__name__}: {e}")
        elif state.manual_assist and state.listen_lines and not state.order_saved:
            # AI 模式被無線電 PTT 接手（manual_assist，非旁聽）：維持原碎片 listen_lines 路徑。
            try:
                from dialogue import extract_pickup_from_chat
                full = " ".join(state.listen_lines)
                pickup, conf = await extract_pickup_from_chat(full)
                if pickup:
                    order_id = db.save_order(state.call_sid, {"pickup": pickup, "transcript": state.listen_lines, "auto": True})
                    state.order_saved = True
                    db.offer_to_next_driver(order_id)
                    print(f"[AS][人工協助] 收尾建單 order={order_id} pickup={pickup!r} conf={conf}")
                else:
                    print(f"[AS][人工協助] 收尾未抽到地址 transcript={full!r}")
            except Exception as e:
                print(f"[AS][人工協助] 收尾抽取失敗: {type(e).__name__}: {e}")
        try:
            writer.close()
        except Exception:
            pass


async def main():
    host = os.getenv("AUDIOSOCKET_HOST", "0.0.0.0")
    port = int(os.getenv("AUDIOSOCKET_PORT", "8090"))
    try:
        await _tts_slin_cached(GREETING)   # 開機就先合成招呼語 → 每通電話招呼即時、不必等 TTS
        print("[AS] 招呼語已預先快取")
    except Exception as e:
        print("[AS] 招呼語預快取失敗（不影響運作）: %s" % e)
    server = await asyncio.start_server(handle_conn, host, port)
    print(f"[AS] AudioSocket AI 服務啟動，監聽 {host}:{port}")
    print(f"[AS] Asterisk dialplan 用：AudioSocket(<uuid>,<本機IP>:{port})")
    # 司機 PTT 控制通道（radio_bridge 用 UDP 通知司機壓/放 PTT → AI 旁聽/接手）
    class _CtrlProto(asyncio.DatagramProtocol):
        def datagram_received(self, data, addr):
            on = data[:1] == b"1"
            if on != _DRIVER["on"]:
                _DRIVER["on"] = on
                cur = _STATE["cur"]
                if on and cur is not None and not cur.closed:
                    cur.manual_assist = True
                    cur.interrupted = ""
                    cur.pending_deadline = 0.0
                print(f"[AS] 司機 PTT → {'人工插話（AI 閉嘴只建單）' if on else '人工放開（AI 繼續旁聽建單）'}")
                if not on and cur is not None and not cur.manual_assist:   # 理論上只給未接手的舊流程保底
                    asyncio.ensure_future(_resume_say(cur))
    try:
        loop = asyncio.get_event_loop()
        await loop.create_datagram_endpoint(_CtrlProto, local_addr=("127.0.0.1", AI_CTRL_PORT))
        print(f"[AS] 司機 PTT 控制通道 UDP {AI_CTRL_PORT}")
    except Exception as e:
        print(f"[AS] PTT 控制通道啟動失敗（不影響通話）: {e}")
    async with server:
        await server.serve_forever()


if __name__ == "__main__":
    try:
        asyncio.run(main())
    except KeyboardInterrupt:
        print("\n[AS] 收到 Ctrl-C，結束。")

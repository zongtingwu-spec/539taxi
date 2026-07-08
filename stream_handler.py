"""Twilio Media Streams WebSocket handler.

Flow:
- Receive mulaw 8kHz audio chunks from Twilio (~20ms per chunk).
- Energy-based VAD: detect when caller starts speaking and when they stop.
- When utterance ends, transcribe with Whisper -> Claude -> TTS -> send mulaw back.
"""
import asyncio
import base64
import json
import os
import time
from collections import deque
from dataclasses import dataclass, field
from audio_utils import rms_energy, make_wav
from stt import transcribe_wav_bytes
from tts import synthesize_mulaw
from database import save_order, offer_to_next_driver, arbitrate, order_accepted

# 偏遠聚落「線上等司機接單」的等待秒數（預設 7，之後依實際微調）
_REMOTE_WAIT_SEC = 7.0

# ── 存真實通話音檔（給 STT 準度比對用；預設關，設環境變數 SAVE_AUDIO=1 才開）──
# 每段客人講話的 WAV 連同 Whisper 當下的辨識結果存到 recordings/，之後可拿同一批音檔
# 餵 Gemini/Google 做「真實對照表」。不開就完全不寫檔，不影響正式運作。
_SAVE_AUDIO = os.getenv("SAVE_AUDIO", "0") == "1"
_REC_DIR = os.path.join(os.path.dirname(__file__), "recordings")


def _save_clip(wav_bytes: bytes, transcript: str):
    """把一段通話 WAV + Whisper 辨識結果存檔（SAVE_AUDIO=1 才會呼叫）。"""
    try:
        os.makedirs(_REC_DIR, exist_ok=True)
        ts = time.strftime("%Y%m%d_%H%M%S") + f"_{int(time.time() * 1000) % 1000:03d}"
        with open(os.path.join(_REC_DIR, f"{ts}.wav"), "wb") as f:
            f.write(wav_bytes)
        with open(os.path.join(_REC_DIR, "whisper.tsv"), "a", encoding="utf-8") as f:
            f.write(f"{ts}.wav\t{transcript}\n")
        print(f"[REC] 存檔 {ts}.wav  whisper={transcript!r}")
    except Exception as e:
        print(f"[REC] 存檔失敗: {e}")

# VAD：開始用「比例」偵測，結束改用「連續安靜時間（hangover）」。
# 起音 ≥35% 大聲就算開口；結束要「真的安靜一段」才收，而不是看最近一段的大聲比例——
# 因為門檻自動拉高後，正常語句字縫的能量會掉到門檻下，比例會中途崩到 30% 以下 → 半句被切
#（實機看到「廣豐一街」只錄到「廣豐一」500ms 就斷）。改看連續安靜就不會被字縫小停頓騙到。
_LOUD_THRESHOLD = 1500      # 動態門檻的「預設值」（資料不足時用；之後自動校準）
_START_WINDOW_FRAMES = 10   # 200ms
_END_WINDOW_FRAMES = 25     # loud_window 長度（起音偵測 + debug 用）
_START_LOUD_RATIO = 0.35
# 結束條件：安靜累積到 _END_SILENCE_MS（漏桶式）才算講完。
# 600：450 太短——客人講「文化五街七巷 … 一弄一號」這種長地址，成分間自然停 ~460ms 就被切成半截。
# 600 容得下成分間停頓；速度主要靠下面 MAX 砍到 3000 來救，不靠縮這個門檻。
_END_SILENCE_MS = 600
_MIN_UTTERANCE_MS = 400     # 太短的（<0.4s）當雜音，不送辨識
# 3000（原 4500）：保險絲。吵雜線路湊不到安靜時最多 3 秒就收（實機「光復街28號」客人 1.5 秒講完、
# 卻被拖到 4.5 秒 MAX 才切 → 整通超慢）。短地址都在前 2 秒內，3 秒夠；清晰線路本來就靠 hangover 提早收。
_MAX_UTTERANCE_MS = 3000
_FRAME_MS = 20
_DEBUG_EVERY_N_FRAMES = 10


@dataclass
class StreamState:
    stream_sid: str = ""
    call_sid: str = ""
    session: object = None
    audio_buffer: bytearray = field(default_factory=bytearray)
    is_speaking: bool = False
    utterance_ms: int = 0
    silence_run: int = 0  # 講話中「連續安靜」的 frame 數，達到 hangover 就判定講完
    processing: bool = False
    bot_speaking: bool = False
    bot_speaking_since: float = 0.0  # 開始說話的時間，看門狗用：mark 沒回來就強制解聾
    closed: bool = False
    idle_frames: int = 0  # frame counter while not speaking, for debug log
    pending_deadline: float = 0.0  # 地址只講到一半時，靜默到這個時間就用累積的派車（monotonic）
    # Rolling window of "is_loud" booleans (True if frame energy > 動態門檻)
    loud_window: deque = field(default_factory=lambda: deque(maxlen=_END_WINDOW_FRAMES))
    # 近 1.5 秒的能量取樣，用來「自動校準」這通電話的門檻（大聲線路自動拉高、安靜線路自動降低）
    energy_window: deque = field(default_factory=lambda: deque(maxlen=75))


async def _send_audio(websocket, state: StreamState, mulaw_audio: bytes):
    """Stream mulaw audio back to Twilio in 20ms chunks at real-time pace."""
    chunk_size = 160  # 20ms of mulaw 8kHz = 160 bytes
    start = time.monotonic()
    chunk_idx = 0
    for i in range(0, len(mulaw_audio), chunk_size):
        if state.closed:
            return
        chunk = mulaw_audio[i : i + chunk_size]
        msg = {
            "event": "media",
            "streamSid": state.stream_sid,
            "media": {"payload": base64.b64encode(chunk).decode("ascii")},
        }
        await websocket.send_text(json.dumps(msg))
        chunk_idx += 1
        # Absolute-time pacing to avoid drift
        next_send = start + chunk_idx * 0.020
        delay = next_send - time.monotonic()
        if delay > 0:
            await asyncio.sleep(delay)
    mark = {
        "event": "mark",
        "streamSid": state.stream_sid,
        "mark": {"name": f"tts-end-{int(time.time()*1000)}"},
    }
    await websocket.send_text(json.dumps(mark))


async def _say(websocket, state: StreamState, text: str):
    state.bot_speaking = True
    state.bot_speaking_since = time.monotonic()
    try:
        audio = await synthesize_mulaw(text)
        await _send_audio(websocket, state, audio)
    except Exception as e:
        # TTS 失敗時，千萬別卡在 bot_speaking=True → 否則整通電話從此變聾，聽不到客人
        print(f"[TTS] _say failed: {type(e).__name__}: {str(e)[:160]}")
        state.bot_speaking = False
    # 正常情況 bot_speaking 由 Twilio 回送的 mark 設回 False（見 media 事件處理）


async def handle_stream(websocket, sessions: dict):
    """Main WebSocket handler — one per call."""
    state = StreamState()

    try:
        while not state.closed:
            raw = await websocket.receive_text()
            data = json.loads(raw)
            event = data.get("event")

            if event == "start":
                state.stream_sid = data["start"]["streamSid"]
                state.call_sid = data["start"]["callSid"]
                state.session = sessions.get(state.call_sid)
                print(f"[WS] start stream={state.stream_sid} call={state.call_sid}")
                asyncio.create_task(_say(
                    websocket, state,
                    "南昌車行，請問您哪裡要車？"
                ))

            elif event == "media":
                # 看門狗：bot_speaking 卡超過 20 秒（mark 沒回來/TTS 卡住）→ 強制解聾，
                # 避免「第一通正常、之後整通聽不到客人」這種卡死。20s 遠長於任何正常語句。
                if (state.bot_speaking and state.bot_speaking_since
                        and time.monotonic() - state.bot_speaking_since > 20.0):
                    print("[WS] bot_speaking 卡超過 20s，強制解除（mark 遺失？）")
                    state.bot_speaking = False
                if state.processing or state.bot_speaking or not state.session:
                    continue

                payload = base64.b64decode(data["media"]["payload"])
                energy = rms_energy(payload)
                # 自動校準門檻：看近 1.5 秒的能量分佈，門檻坐在「安靜(25百分位)」和「人聲(85百分位)」之間。
                # 大聲線路 → lo/hi 都高 → 門檻自動拉高，把背景濾掉、停頓才算靜音、句子收得了尾；
                # 安靜線路 → 門檻自動降低。max(600,…) 保證門檻一定高過底噪一截，避免把背景誤判成講話（誤啟動）。
                state.energy_window.append(energy)
                if len(state.energy_window) >= 25:
                    e = sorted(state.energy_window)
                    lo = e[len(e) // 4]            # 25 百分位 ≈ 安靜/字間空檔
                    hi = e[int(len(e) * 0.85)]     # 85 百分位 ≈ 人聲音量
                    loud_threshold = min(4000.0, max(1200.0, lo + max(600.0, 0.45 * (hi - lo))))
                else:
                    loud_threshold = float(_LOUD_THRESHOLD)  # 資料不足時用預設 1500
                is_loud = energy > loud_threshold
                state.loud_window.append(is_loud)

                if not state.is_speaking:
                    # 地址只講一半、靜默到期 → 用累積的地址直接派車
                    if state.pending_deadline and time.monotonic() >= state.pending_deadline:
                        state.processing = True
                        state.pending_deadline = 0.0
                        asyncio.create_task(_finalize_pending(websocket, state))
                        continue
                    state.idle_frames += 1
                    if state.idle_frames % 50 == 0:  # every 1s while idle
                        recent_avg = sum(list(state.loud_window)[-10:]) / max(1, min(10, len(state.loud_window)))
                        print(f"[VAD] idle energy={energy:.0f} loud_ratio_recent={recent_avg:.2f}")

                    # Start: ≥35% loud frames in recent 200ms
                    recent = list(state.loud_window)[-_START_WINDOW_FRAMES:]
                    if len(recent) >= _START_WINDOW_FRAMES:
                        ratio = sum(recent) / len(recent)
                        if ratio >= _START_LOUD_RATIO:
                            state.is_speaking = True
                            state.utterance_ms = 0
                            state.silence_run = 0
                            state.idle_frames = 0
                            state.pending_deadline = 0.0   # 客人又開口了 → 取消「2 秒自動派」計時
                            # Keep recent audio so we don't cut off the first word
                            state.audio_buffer.extend(payload)
                            print(f"[VAD] speech started (ratio={ratio:.2f}, energy={energy:.0f})")
                            continue
                    # Keep a rolling pre-buffer of recent audio so first syllable isn't lost
                    state.audio_buffer.extend(payload)
                    # Cap pre-buffer at ~600ms (4800 bytes mulaw)
                    if len(state.audio_buffer) > 4800:
                        del state.audio_buffer[:len(state.audio_buffer) - 4800]
                else:
                    state.audio_buffer.extend(payload)
                    state.utterance_ms += _FRAME_MS

                    # 安靜計時（漏桶式 hangover）：安靜 +1、大聲 -1（不歸零）、最低 0。
                    # 純歸零的問題：吵線路上零星雜訊每次都把計數打回 0 → 永遠湊不到 600ms →
                    # 整句拖到 4.5 秒 MAX 才收（實機「中正路兩百號」就這樣）。改成漏桶：
                    # 講話時大聲多→計數壓在 0（不會誤切字縫）；客人停了之後就算有零星雜訊，
                    # 安靜多於雜訊→計數仍會累積到門檻收尾，吵線路也能正常斷句。
                    if is_loud:
                        state.silence_run = max(0, state.silence_run - 1)
                    else:
                        state.silence_run += 1
                    silence_ms = state.silence_run * _FRAME_MS

                    if state.utterance_ms % (_FRAME_MS * _DEBUG_EVERY_N_FRAMES) == 0:
                        ratio = (sum(state.loud_window) / len(state.loud_window)) if state.loud_window else 0.0
                        print(f"[VAD] speaking loud_ratio={ratio:.2f} sil={silence_ms}ms total_ms={state.utterance_ms} thr={loud_threshold:.0f}")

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
                        asyncio.create_task(
                            _handle_utterance(websocket, state, utterance)
                        )

            elif event == "mark":
                name = data.get("mark", {}).get("name", "")
                if name.startswith("tts-end-"):
                    state.bot_speaking = False
                    print(f"[WS] tts playback done")

            elif event == "stop":
                print(f"[WS] stop stream={state.stream_sid}")
                state.closed = True
                break

    except Exception as e:
        print(f"[WS] error: {e}")
    finally:
        state.closed = True
        # 清掉這通的 session，避免一直累積（過去 /voice 建了從不刪）
        if state.call_sid:
            sessions.pop(state.call_sid, None)
        try:
            await websocket.close()
        except Exception:
            pass


async def _wait_for_accept(order_id: str) -> bool:
    """偏遠聚落線上等司機：等廣播窗（讓司機報名），再仲裁、看有沒有人得標。"""
    await asyncio.sleep(_REMOTE_WAIT_SEC)   # 給司機 ~7 秒報名
    try:
        arbitrate(order_id)                 # 在報名者中選得標（若還沒被 feed sweep 選掉）
    except Exception as e:
        print(f"[REMOTE] arbitrate error: {e}")
    return order_accepted(order_id)


async def _handle_utterance(websocket, state: StreamState, mulaw_utterance: bytes):
    """Transcribe, run dialogue, speak response."""
    t0 = time.time()
    try:
        # 能量閘：擷取到的整段若幾乎是靜音/雜訊（真人語音 RMS≥1700，靜音~0、線路雜訊~150），
        # 就不要送 Whisper——否則模型會「幻聽」吐出假地址。直接安靜略過、繼續聽，不出聲打斷客人。
        # 門檻 700：真人語音仍有 2.5 倍餘裕，但連中等響度的雜訊（RMS~500）也擋掉，避免幻聽假單。
        utter_rms = rms_energy(mulaw_utterance)
        if utter_rms < 700:
            print(f"[VAD] utterance too quiet (rms={utter_rms:.0f}), skip transcribe")
            return

        wav = make_wav(mulaw_utterance)
        transcript = await transcribe_wav_bytes(wav)
        if _SAVE_AUDIO:                       # 存真實音檔（含 Whisper 結果）給準度比對用
            _save_clip(wav, transcript)
        if not transcript:
            await _say(websocket, state, "抱歉，沒聽清楚，請再說一次。")
            return

        response_text, is_terminal, order_data = await state.session.process_input(transcript)
        order_id = None
        if order_data:
            order_id = save_order(state.session.call_sid, order_data)
            offer_to_next_driver(order_id)
            print(f"[DISPATCH] order={order_id} pickup={order_data.get('pickup')!r}")
        print(f"[TURN] total {time.time()-t0:.2f}s")

        # 地址只講到一半（沒回話）→ 不出聲，設 1.2 秒靜默後自動派的計時，繼續聽客人補講
        # （從 2 秒縮短：客人講完路名後乾等太久會以為當機、一直重講）
        if response_text is None:
            state.pending_deadline = time.monotonic() + 1.2
            return
        state.pending_deadline = 0.0
        await _say(websocket, state, response_text)

        # 偏遠聚落：說完「線上廣播中，請稍等」後，線上等司機接單（約 7 秒）→ 回報結果再掛
        if order_data and order_data.get("_await_broadcast") and order_id:
            accepted = await _wait_for_accept(order_id)
            if accepted:
                await _say(websocket, state,
                           "好的，司機接單了，司機會打給您確認，請務必保留手機暢通，謝謝。")
            else:
                await _say(websocket, state,
                           "不好意思，目前附近沒有司機方便過去，建議您另外找車行，謝謝。")
            await asyncio.sleep(0.8)
            state.closed = True
            try:
                await websocket.close()
            except Exception:
                pass
            return

        if is_terminal:
            await asyncio.sleep(1.0)
            state.closed = True
            try:
                await websocket.close()
            except Exception:
                pass
    except Exception as e:
        # 對話/TTS 任何例外都記下原因（過去是靜默吞掉 → 客人覺得「突然聽不到」），盡量請客人再說一次
        print(f"[TURN] ERROR {type(e).__name__}: {str(e)[:200]}")
        try:
            if not state.closed:
                await _say(websocket, state, "抱歉，系統忙線，請再說一次。")
        except Exception:
            pass
    finally:
        state.processing = False


async def _finalize_pending(websocket, state: StreamState):
    """地址只講一半、靜默 2 秒 → 用累積到的地址直接派車。"""
    try:
        result = state.session.finalize_pending() if state.session else None
        if not result:
            return
        response_text, is_terminal, order_data = result
        if order_data:
            order_id = save_order(state.session.call_sid, order_data)
            offer_to_next_driver(order_id)
            print(f"[DISPATCH] order={order_id} (2 秒靜默收尾)")
        if response_text:
            await _say(websocket, state, response_text)
        if is_terminal:
            await asyncio.sleep(1.0)
            state.closed = True
            try:
                await websocket.close()
            except Exception:
                pass
    finally:
        state.processing = False
        state.pending_deadline = 0.0

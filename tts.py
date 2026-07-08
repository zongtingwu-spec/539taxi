"""TTS via OpenAI -> mulaw 8kHz for Twilio Media Streams."""
import time
from openai import AsyncOpenAI
from audio_utils import linear16_to_mulaw, resample

_openai = AsyncOpenAI(timeout=15.0, max_retries=2)

# 客人聽到的 AI 聲音。明確女聲只有 shimmer / nova / coral（ballad/verse/sage 偏中性或男）。
# 指令詞控制語氣：軟、嬌、溫柔的年輕女聲，自然有生氣（「很像 AI」多半是太平、太慢造成）。
_VOICE = "nova"
_GENTLE = (
    "Speak Traditional Chinese in a soft, gentle, sweet and tender young woman's voice — "
    "warm, caring, a little delicate and coquettish, very natural and lively, like a friendly "
    "girl casually answering the phone. Clearly feminine. Never stiff, flat, monotone, or robotic."
)


async def synthesize_mulaw(text: str) -> bytes:
    """Generate TTS audio as mulaw 8kHz bytes ready for Twilio."""
    t0 = time.time()
    response = await _openai.audio.speech.create(
        model="gpt-4o-mini-tts",  # 比 tts-1 更快、更自然
        voice=_VOICE,             # 溫柔女聲
        input=text,
        response_format="pcm",    # 24kHz, 16-bit, mono linear PCM
        speed=1.2,                # 再快一點（1.0 太慢像 AI；1.2 自然有生氣）
        instructions=_GENTLE,
    )
    try:
        import usage_log
        usage_log.log("tts", "gpt-4o-mini-tts", chars=len(text))
    except Exception:
        pass
    pcm_24k = response.content
    pcm_8k = resample(pcm_24k, 24000, 8000)
    mulaw_8k = linear16_to_mulaw(pcm_8k)
    print(f"[TTS] {time.time()-t0:.2f}s ({len(text)} chars -> {len(mulaw_8k)} bytes)")
    return mulaw_8k


async def synthesize_wav(text: str) -> bytes:
    """瀏覽器用：產生 WAV 音檔位元組。給司機端 Web Audio 播放（iOS 也能播；
    iOS 的 speechSynthesis 只能在使用者手勢內觸發，事件通知唸不出來，所以改走音檔）。"""
    t0 = time.time()
    response = await _openai.audio.speech.create(
        model="gpt-4o-mini-tts",
        voice="nova",
        input=text,
        response_format="wav",   # 24kHz WAV，瀏覽器 decodeAudioData 直接可解（iOS 相容性最好）
        speed=1.05,
        instructions="Speak in clear, natural Traditional Chinese with a friendly, helpful tone like a Taiwanese taxi dispatcher.",
    )
    try:
        import usage_log
        usage_log.log("tts", "gpt-4o-mini-tts", chars=len(text))
    except Exception:
        pass
    print(f"[TTS] wav {time.time()-t0:.2f}s ({len(text)} chars -> {len(response.content)} bytes)")
    return response.content

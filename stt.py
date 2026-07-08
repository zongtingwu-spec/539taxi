"""Whisper STT for Media Streams flow (in-memory WAV)."""
import io
import json
import os
import re
import time
from difflib import SequenceMatcher
from pathlib import Path
from openai import AsyncOpenAI
from dotenv import load_dotenv

load_dotenv()

# 逾時砍到 6 秒：正常辨識 0.6~1.5 秒，6 秒已 4 倍餘裕；萬一卡住，快速失敗重試一次，
# 最壞約 7~8 秒（之前 15 秒逾時 → 卡到 16 秒，電話上等太久、客人一直重講）。
_openai = AsyncOpenAI(timeout=6.0, max_retries=1)

# 提示詞 = 繁體中文 + 在地常見地名（幫 Whisper「聽」對在地街名/地標）。
# 從 places.json 取一份精選清單（地標前段 + 街道前段），跟資料庫同步、你改庫它就跟著變。
# 安全網：靜音/低雜訊由 stream_handler 的能量閘先擋掉；整段把提示吐回來的，下面 echo 偵測再擋。
# 提示詞只放「主要幹道＋地標」（精選），不放完整 688 條路名——
# 提示越長幻聽面越大；完整路名的辨識交給 dialogue 的讀音模糊比對負責。
_PROMPT_STREETS = [
    "中山路", "中正路", "中華路", "林森路", "中央路", "國聯一路", "國聯二路",
    "國聯三路", "國聯五路", "府前路", "和平路", "自由街", "公正街", "博愛街",
    "信義街", "民國路", "光復街", "重慶路", "建國路", "明禮街", "延平街",
    # 廣豐/廣安/廣賢系列常被聽成「廣東」「光復」→ 放進提示幫 Whisper 聽對
    "廣豐一街", "廣豐路", "廣安一街", "廣賢一街",
]
# 偏遠聚落／景點：放進提示幫 Whisper 聽對（尤其「水璉」常被聽成「花蓮」）。
_PROMPT_PLACES = ["水璉", "池南", "鯉魚潭", "七星潭", "壽豐", "志學"]

# 門牌號碼提示：客人常報「八號／十五號／八十五號」這類「短數字句」，
# 但提示詞塞滿地名時，Whisper 一遇到 0.8 秒的短號碼＋一點雜訊就往「常見詞」猜
# （實測「八號」被聽成「你好」）。放幾個號碼範例，讓它知道客人可能在報門牌。
_NUMBER_HINT = "客人會報門牌，地址常含『路、街、巷、弄、號』加數字（例如八號、十五號、一百二十三號、45巷、6弄）。請逐字完整聽寫地址裡的每個數字，尤其巷、弄的數字不要漏掉。"

def _build_prompt() -> str:
    base = "這是台灣花蓮的計程車叫車對話，請用繁體中文。"
    try:
        gaz = json.loads((Path(__file__).parent / "places.json").read_text(encoding="utf-8"))
        if isinstance(gaz, dict):
            names = [p["name"] for p in gaz.get("landmarks", [])][:16] + _PROMPT_STREETS + _PROMPT_PLACES
        else:
            names = [p["name"] for p in gaz][:16]
        if names:
            return base + "常見地點：" + "、".join(names) + "。" + _NUMBER_HINT
    except Exception as e:
        print(f"[Whisper] prompt build failed, using base: {e}")
    return base + _NUMBER_HINT

_WHISPER_PROMPT = _build_prompt()


def _gemini_transcribe_sync(wav_bytes: bytes, *, full_call: bool = False) -> str:
    api_key = os.getenv("GEMINI_API_KEY", "").strip()
    if not api_key:
        print("[Gemini-STT] no GEMINI_API_KEY, skip fallback")
        return ""
    try:
        import google.generativeai as genai

        genai.configure(api_key=api_key)
        model_name = os.getenv("GEMINI_STT_MODEL", "gemini-2.5-flash")
        model = genai.GenerativeModel(model_name)
        prompt = (
            "請將這段台灣花蓮計程車通話音訊逐字轉成繁體中文。"
            "只輸出逐字稿，不要摘要、不要加任何說明。"
            "不要時間戳，不要逐秒標記。"
            "若沒有清楚人聲，請輸出空白。"
        )
        if full_call:
            prompt += "這是整通電話旁聽錄音，請保留司機/客人的地址、車牌、等待時間等口語內容。"
        result = model.generate_content(
            [prompt, {"mime_type": "audio/wav", "data": wav_bytes}],
            request_options={"timeout": 60 if full_call else 20},
        )
        text = (getattr(result, "text", "") or "").strip()
        text = re.sub(r"(?m)^\s*\d{1,2}:\d{2}(?::\d{2})?\s*", "", text).strip()
        if text in {"空白", "（空白）", "(空白)", "無", "無。"}:
            text = ""
        print(f"[Gemini-STT] model={model_name} transcript_len={len(text)}")
        return text
    except Exception as e:
        print(f"[Gemini-STT] ERROR {type(e).__name__}: {str(e)[:200]}")
        return ""


async def _gemini_transcribe_wav(wav_bytes: bytes, *, full_call: bool = False) -> str:
    import asyncio

    return await asyncio.to_thread(_gemini_transcribe_sync, wav_bytes, full_call=full_call)

# 常見「空音檔/雜訊幻聽」整句 → 視為空。
# 前段：Whisper 對空白音常吐的東西；後段：雜訊被在地詞帶出的「整句客服問句」
# （真人報上車點是短句「明禮街八號」，不會講「請問現在有車嗎」這種整句）。
_HALLUCINATION_PHRASES = [
    "請不吝", "點贊", "點讚", "訂閱", "字幕", "謝謝大家", "謝謝觀看",
    "下次再見", "明鏡", "請用繁體中文", "常見地點",
    "有車嗎", "請問現在", "現在有車", "我想預約一台", "我要預約一台",
]


def _is_prompt_echo(t: str) -> bool:
    """整段（或一大段）把提示詞照抄回來 = 雜訊幻聽。
    用「最長共同子字串」判斷：真實短地名（如「花蓮火車站」）只會對到提示裡的一小段、放行；
    雜訊把提示一長串吐回來才會被擋。"""
    t = t.strip("。，、 ")
    if not t:
        return False
    sm = SequenceMatcher(None, t, _WHISPER_PROMPT)
    mt = sm.find_longest_match(0, len(t), 0, len(_WHISPER_PROMPT))
    return mt.size >= max(8, int(len(t) * 0.7))


async def transcribe_wav_bytes(wav_bytes: bytes, prompt: str | None = None, temperature: float | None = None, model: str = "gpt-4o-transcribe") -> str:
    """Transcribe in-memory WAV bytes — used by stream_handler after VAD ends."""
    audio_file = io.BytesIO(wav_bytes)
    audio_file.name = "stream.wav"

    t0 = time.time()
    try:
        _kw = dict(
            model=model,
            file=audio_file,
            language="zh",
            prompt=_WHISPER_PROMPT if prompt is None else prompt,
        )
        if temperature is not None:
            _kw["temperature"] = temperature
        if model == "whisper-1":
            _kw["response_format"] = "verbose_json"
        result = await _openai.audio.transcriptions.create(**_kw)
    except Exception as e:
        # 逾時／網路／速率限制等 → 清楚記下原因，並先用 Gemini 補位，避免逐字稿整段斷線。
        print(f"[Whisper] ERROR {type(e).__name__}: {str(e)[:200]}")
        transcript = (await _gemini_transcribe_wav(wav_bytes)).strip()
        if not transcript:
            return ""
        print(f"[Whisper] fallback transcript={transcript!r}")
        if _is_prompt_echo(transcript):
            print("[Whisper] fallback prompt echo detected, returning empty")
            return ""
        if any(p in transcript for p in _HALLUCINATION_PHRASES):
            print("[Whisper] fallback hallucination phrase detected, returning empty")
            return ""
        return transcript
    print(f"[Whisper] in-memory took {time.time()-t0:.2f}s")
    try:                                   # 記帳：STT 按音檔秒數(失敗不影響辨識)
        import usage_log, wave
        with wave.open(io.BytesIO(wav_bytes)) as _w:
            _sec = _w.getnframes() / float(_w.getframerate() or 8000)
        usage_log.log("stt", model, audio_sec=_sec)
    except Exception as _e:
        print(f"[usage_log] stt skip: {_e}")

    if model == "whisper-1":
        parts = []
        for s in (getattr(result, "segments", None) or []):
            nsp = float(getattr(s, "no_speech_prob", 0.0) or 0.0)
            alp = float(getattr(s, "avg_logprob", 0.0) or 0.0)
            if nsp > 0.6 or alp < -1.0:        # no clear speech / low confidence -> drop
                continue
            parts.append(getattr(s, "text", "") or "")
        transcript = "".join(parts).strip()
    else:
        transcript = result.text.strip()
    print(f"[Whisper] transcript={transcript!r}")

    # 1) 提示詞被整段吐回（雜訊幻聽）→ 視為空
    if _is_prompt_echo(transcript):
        print("[Whisper] prompt echo detected, returning empty")
        return ""
    # 2) 常見「空音檔幻聽」整句（謝謝大家／請訂閱…）→ 視為空
    if any(p in transcript for p in _HALLUCINATION_PHRASES):
        print("[Whisper] hallucination phrase detected, returning empty")
        return ""

    return transcript


async def transcribe_call_audio(wav_bytes: bytes) -> str:
    """整通旁聽錄音「一次完整轉寫」（長音檔，1~2 分鐘）。
    與 transcribe_wav_bytes 的差別：
      · 逾時放寬到 60 秒（短句版是 6 秒，長音檔會逾時回空）。
      · 不套「短句幻聽片語」整段過濾（_HALLUCINATION_PHRASES 用子字串掃，
        整通對話裡出現一次『有車嗎』就把含地址的整段丟掉 → 對長音檔是誤殺）。
      · 只保留安全的 _is_prompt_echo（整段=提示詞回音才視為空）。"""
    audio_file = io.BytesIO(wav_bytes)
    audio_file.name = "call.wav"
    t0 = time.time()
    try:
        result = await _openai.with_options(timeout=60.0).audio.transcriptions.create(
            model="gpt-4o-transcribe",
            file=audio_file,
            language="zh",
            prompt=_WHISPER_PROMPT,
        )
    except Exception as e:
        print(f"[Whisper-full] ERROR {type(e).__name__}: {str(e)[:200]}")
        transcript = (await _gemini_transcribe_wav(wav_bytes, full_call=True)).strip()
        if not transcript:
            return ""
        print(f"[Whisper-full] fallback transcript_len={len(transcript)}")
        if _is_prompt_echo(transcript):
            print("[Whisper-full] fallback prompt echo detected, returning empty")
            return ""
        return transcript
    print(f"[Whisper-full] took {time.time()-t0:.2f}s")
    try:                                   # 記帳：STT 按音檔秒數
        import usage_log, wave
        with wave.open(io.BytesIO(wav_bytes)) as _w:
            _sec = _w.getnframes() / float(_w.getframerate() or 8000)
        usage_log.log("stt", "gpt-4o-transcribe", audio_sec=_sec)
    except Exception as _e:
        print(f"[usage_log] stt-full skip: {_e}")
    transcript = (result.text or "").strip()
    print(f"[Whisper-full] transcript_len={len(transcript)}")
    if _is_prompt_echo(transcript):
        print("[Whisper-full] prompt echo detected, returning empty")
        return ""
    return transcript

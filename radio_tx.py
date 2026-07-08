"""對無線電「廣播一句話」。

流程：TTS 合成(8kHz) → 透過 Asterisk 撥 PJSIP/radio(= HT813 PHONE/FXS)
      → EC-510B 接通並自動壓 PTT → TM-733 把這句話發射出去，全車隊聽得到。

用法：
    venv/bin/python radio_tx.py "國富十一街有客人，哪台車方便？"

前置（缺一不可，缺了只會合成出 wav、發不出去）：
  1. HT813 PHONE/FXS 已在 HT813 網頁註冊成 SIP 帳號 radio（見 sip_asterisk/RADIO_TX.md）
  2. EC-510B 的 RJ12 接在 HT813 PHONE 孔；EC-510B↔TM-733 訊號線/喇叭線接好
  3. EC-510B 會自動接聽來電（phone patch 特性）
"""
import asyncio
import audioop
import subprocess
import sys
import wave
from pathlib import Path

from dotenv import load_dotenv

load_dotenv()
from tts import synthesize_mulaw  # noqa: E402

SOUNDS_DIR = "/usr/share/asterisk/sounds"   # Asterisk Playback 預設找這裡
SND_NAME = "nanchang_radio_msg"             # 播放檔名（不含副檔名）
_LOCAL_WAV = Path.home() / "539taxi" / (SND_NAME + ".wav")


async def _make_wav(text: str) -> Path:
    """TTS → 8kHz/16-bit/單聲道 WAV（Asterisk 'wav' 格式要求 8kHz）。"""
    mulaw = await synthesize_mulaw(text)        # OpenAI TTS，8kHz ulaw（與電話同一把聲音）
    pcm16 = audioop.ulaw2lin(mulaw, 2)          # → 8kHz 16-bit 線性
    w = wave.open(str(_LOCAL_WAV), "wb")
    w.setnchannels(1)
    w.setsampwidth(2)
    w.setframerate(8000)
    w.writeframes(pcm16)
    w.close()
    return _LOCAL_WAV


def radio_say(text: str) -> str:
    """合成 + 發射。回傳 Asterisk originate 的輸出（成功/失敗訊息）。"""
    asyncio.run(_make_wav(text))
    # 複製到 Asterisk sounds 目錄（asterisk 程序讀得到）
    subprocess.run(["sudo", "cp", str(_LOCAL_WAV), f"{SOUNDS_DIR}/{SND_NAME}.wav"], check=True)
    subprocess.run(["sudo", "chmod", "644", f"{SOUNDS_DIR}/{SND_NAME}.wav"], check=False)
    # 撥到 radio(FXS) → 接通後播放這句話 → 播完掛斷（EC-510B 放開 PTT）
    cmd = ["sudo", "asterisk", "-rx",
           f"channel originate PJSIP/radio application Playback {SND_NAME}"]
    r = subprocess.run(cmd, capture_output=True, text=True)
    return (r.stdout or "").strip() + (("  ERR: " + r.stderr.strip()) if r.stderr.strip() else "")


if __name__ == "__main__":
    msg = " ".join(sys.argv[1:]).strip() or "南昌 無線電 測試 廣播"
    print(f"[radio_tx] 發話：{msg!r}")
    print("[radio_tx] 結果：" + radio_say(msg))

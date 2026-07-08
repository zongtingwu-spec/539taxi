"""產生幾種女聲樣本（都用溫柔指令）給老闆挑。run: python gen_voice_samples.py
挑好喜歡的，把 tts.py 的 _VOICE 改成那個名字即可。"""
import asyncio, os, sys
sys.stdout.reconfigure(encoding="utf-8")
from dotenv import load_dotenv
load_dotenv()
from openai import AsyncOpenAI
from tts import _GENTLE

client = AsyncOpenAI()
SAMPLE = "南昌車行，請問您哪裡要車？好的，中正路兩百號，馬上幫您安排。"
VOICES = ["shimmer", "nova", "coral"]   # 明確女聲（ballad/verse/sage 偏中性或男，不用）
SPEED = 1.2


async def main():
    out = os.path.join(os.path.dirname(__file__), "voice_samples")
    os.makedirs(out, exist_ok=True)
    for v in VOICES:
        r = await client.audio.speech.create(
            model="gpt-4o-mini-tts", voice=v, input=SAMPLE,
            response_format="mp3", speed=SPEED, instructions=_GENTLE,
        )
        path = os.path.join(out, f"{v}.mp3")
        with open(path, "wb") as f:
            f.write(r.content)
        print("saved", path)
    print(f"\n好了，打開資料夾雙擊試聽：{out}")
    print("喜歡哪個，跟我說名字（shimmer/coral/sage/ballad/nova），我把 tts.py 設成那個。")


if __name__ == "__main__":
    asyncio.run(main())

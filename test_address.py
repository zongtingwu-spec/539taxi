#!/usr/bin/env python3
"""餵「文字地址」測 AI 的理解/建單 —— 跳過 STT、不打電話、不發無線電。

簡單地址走本地解析（regex + 注音模糊比對 + places.json）→ 完全不花 API。
只有「完全不像地址」的才會 fallback 打 1 次很便宜的 LLM（gpt-4o-mini）。

用法：
  venv/bin/python test_address.py                       # 跑內建範例
  venv/bin/python test_address.py "明禮街八號" "中正路二段50號"   # 餵你自己的
"""
import asyncio
import sys
from dotenv import load_dotenv
load_dotenv()  # 從 .env 載 OPENAI_API_KEY（dialogue 建 client 需要）
from dialogue import CallSession

SAMPLES = [
    "中山路100號", "民李街45號", "明禮街八號", "國聯一路",
    "廣豐一街20號", "花蓮火車站", "中正路二段50號",
    "我在和平路三號", "水璉", "美崙街", "自由街100巷5號",
]


async def run_one(text):
    s = CallSession("test")
    resp, terminal, order = await s.process_input(text)
    built = order["pickup"] if order else None
    print(f"── 輸入：{text}")
    print(f"   AI 回覆：{resp}")
    if built:
        print(f"   ✅ 建單地址：{built}")
    else:
        print(f"   …還在問 / 沒建單（狀態：{s.state}）")
    print()


async def main():
    addrs = sys.argv[1:] or SAMPLES
    print(f"=== 餵 {len(addrs)} 筆地址（簡單地址走本地、零 API）===\n")
    for a in addrs:
        await run_one(a)


if __name__ == "__main__":
    asyncio.run(main())

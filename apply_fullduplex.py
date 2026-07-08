#!/usr/bin/env python3
# FULLDUPLEX:radio_bridge 改「雙頻全雙工」(A 收/B 發同時)。解昨晚兩病:
#   ① 客人聽不到班長 = RX 轉發被 ptt.on 半雙工 gating 丟掉 → 移除
#   ② 手感(側音)= loop_buf 只在非 skip 時餵,ptt.on 時斷 → 隨①一起好
#   + 拉長 hang(換氣不掉發射)、放寬發射硬上限(通話期持續發,EC-510B 行為)。
# 雙頻(A收 B發)不會迴授,單頻的 ptt.on/rx_resume 保護不需要。
# 在 radio_bridge.py 目錄跑:python3 apply_fullduplex.py [--check]  (改檔;radio_bridge 沒在跑時零風險)
import shutil, sys, py_compile, os

P = sys.argv[sys.argv.index("--file")+1] if "--file" in sys.argv else "radio_bridge.py"
s = open(P, encoding="utf-8").read()
if "FULLDUPLEX" in s:
    print("[skip] 已改過"); sys.exit(0)

EDITS = [
    ("TX_HANG_MS = 500           # 靜音超過這麼久 → 放開 PTT",
     "TX_HANG_MS = 1800          # FULLDUPLEX:拉長→通話換氣不掉發射、不咬字(EC-510B 是持續發)",
     "TX_HANG_MS"),
    ("TX_MAX_MS = 8000          # 連續發射硬上限 → 強制放開（保護發射末級 + 斷開回授）",
     "TX_MAX_MS = 180000        # FULLDUPLEX:通話期持續發(通話本身 2~3 分上限);180s 純過熱失控保底",
     "TX_MAX_MS"),
    ("RX_GATE = 700.0           # 無線電 RX 大於此 = 司機在講話（開閘轉發 + 通知 AI 旁聽）。待機底噪 max=1，700 很安全",
     "RX_GATE = 450.0           # FULLDUPLEX:調低→班長較小聲也轉得出去(待機底噪仍 <10);現場再微調",
     "RX_GATE"),
    ("            skip = (not RX_TO_CONF) or ptt.on or now < rx_resume_at[0] or (not drv)",
     "            skip = (not RX_TO_CONF) or (not drv)   # FULLDUPLEX:雙頻可邊收邊發,移除 ptt.on/rx_resume 半雙工 gating → 客人聽得到班長 + 手感側音不斷",
     "skip(核心)"),
]
for old, _n, label in EDITS:
    c = s.count(old)
    if c != 1:
        print(f"[ABORT] {label} 命中 {c} 次(應1),整檔不動"); sys.exit(1)
if "--check" in sys.argv:
    print(f"[--check] {len(EDITS)} 錨點全中 1 次,可套用"); sys.exit(0)
shutil.copy2(P, P + ".bak-fullduplex")
for old, new, _l in EDITS:
    s = s.replace(old, new, 1)
open(P, "w", encoding="utf-8").write(s)
py_compile.compile(P, doraise=True)
print("[ok] FULLDUPLEX 套用 + py_compile 過。備份 .bak-fullduplex")

# *7 接聽 → 建單 設計（2026-07-02，AG03 全面取代 EC-510B 版）

> 這條分支專責 *7。線上「打不進來/不准」事故由另一分支處理，本設計不碰 live。
> 待使用者確認「*7 從哪來（甲/乙）」+ 說「動手」+ 接上 V71 後才實作。

## 目標
- `listen` 模式：人工接、AI 旁聽、掛斷抽地址建單。
- 改成「**\*7（班長確認接這通）才建單**」→ 濾掉誤撥／沒接的空單（還原原「*7 才建」本意，接聽者由 EC-510B 換成班長）。
- AG03 / radio_bridge 全面取代 EC-510B。

## 🔴 鐵則（2026-07-02 線上事故學到，務必遵守）
診斷抓到：一通 `PJSIP/ht813-000025a4` **卡在 dialplan `h`（掛斷）分機 >1 小時**，同時 sqlite **database is locked**。
根因 = `h` 分機用 `System(${CURL(http://127.0.0.1:8000/api/asterisk/incoming-call?...&book=1)})` **同步阻塞**建單 → DB 鎖住時 CURL 卡住 → `h` 跑不完 → **ht813 通道不掛 → 單條類比線被佔死 → 客人打不進來**。
→ **`*7 → 建單` 絕不可走 dialplan 同步 CURL**。一律走 **handler（Python async）**，永不擋 Asterisk 通道。
→ 建議一併**移除 `h` 分機的 `book=1` CURL**（改由 handler 建單後它多餘且危險；`h` 只留必要的清理）。

## 共通改動：建單條件加「star7」旗標
`asterisk_handler.py`：
- `ConnState` 加欄位：`star7: bool = False`。
- listen 收尾（`finally`，約 line 463）：
  `if state.listen_mode and state.listen_lines:` → 改成 `if state.listen_mode and state.star7 and state.listen_lines:`
  - 有 *7 → `extract_pickup_from_chat` 抽地址 → `fill_pending_address` / `save_order`（現成）。
  - 沒 *7 → 不建單（可留逐字稿待校正，或略過）。
- `_STATE["cur"]` 已指向當前通話（現成，供 UDP 分支設旗標）。

## *7 從哪來 → 偵測放哪（關鍵抉擇，需使用者確認）
**現實**：AG03 全面取代後，班長在**無線電**端。班長按 *7 = 在 V71 手麥按 DTMF → 經無線電 → AG03 in。**這是類比音訊，Asterisk 看不到 DTMF 事件，只有 radio_bridge 收得到。**

### ✅ 推薦（甲）：radio_bridge 偵測 *7（goertzel）→ UDP 通知 handler
- `radio_bridge.py` `rx_task` 已在讀 16k RX PCM（`data`）+ 算 rms。加一個輕量 **goertzel DTMF 偵測器**：
  - 列頻 697/770/852/941 Hz、行頻 1209/1336/1477/1633 Hz；`*` = 941+1209、`7` = 852+1209。
  - 偵測「`*` 緊接 `7`」序列；**去彈跳**（連續 N 幀命中才算一個鍵、鍵放開後 reset）避免說話/雜訊誤觸。
- 偵到 *7 → 沿用現成 UDP :8092（`AI_CTRL_ADDR`，現在只送 `b"1"`/`b"0"` 給 `_DRIVER`）多送一個 `b"star7"`。
- handler `datagram_received`（約 line 496）加分支：收到 `b"star7"` → `_STATE["cur"].star7 = True` + log。
- **優點**：全走現成 radio_bridge↔handler UDP 管線、**不碰 Asterisk/dialplan、零阻塞**、與既有「司機 PTT 偵測」同一套機制。
- **注意**：radio 音訊 DTMF 要夠乾淨（電平/頻寬）；去彈跳門檻要調（例如連續 ≥3 幀、每鍵間隔）。

### 替代（乙）：電話線/SIP 端有 DTMF 源 → Asterisk 原生偵測
- 只有當 *7 是從**電話線那端**（非無線電）送進來、Asterisk 通道看得到 DTMF 時才適用。
- handler line 454「KIND_DTMF 先略過」→ 改成：累積 DTMF 按鍵，偵到 `*`→`7` → `state.star7 = True`。
- **前提待驗**：Asterisk 要把該通道 DTMF 經 AudioSocket:8090 送進來。但目前 AI 腿是 `ChanSpy(PJSIP/ht813,qsS)`，**ChanSpy 不一定會把被監聽通道的 DTMF 當事件轉出** → 可能要改用 DTMF hook、或 AI 腿改成直接 bridge（非 ChanSpy）。並確認 `pjsip.conf` ht813 `dtmf_mode`（auto/rfc4733/inband）。

## 驗證（等使用者說動手 + 接上 V71）
- **甲**：按 V71 *7 → radio_bridge log 印「DTMF *7」→ handler log「star7=True」→ 掛斷後有建單；不按 *7 → 不建單。**誤觸測試**：正常講話/無線電雜訊不得誤判成 *7。
- **乙**：電話送 *7 → handler 收到 KIND_DTMF `*`/`7` → star7 → 建單。

## 落地順序
1. （另一分支先）修線上事故：清掉卡在 `h` 的 ht813 通道、解 DB lock、移除 `h` 的阻塞 `book=1` CURL。
2. handler 加 `star7` 旗標 + 收尾條件。
3. 依甲/乙加偵測（甲 = radio_bridge goertzel + UDP；乙 = handler KIND_DTMF）。
4. e2e 驗證（含誤觸）。

## 🔑 \*7 的正確語意 = 「話筒開關(toggle)」，不只是接聽（2026-07-02 使用者定案）
考古定案（使用者 6/11 原話）：**\*7 是 EC-510B 內建功能**（市話直接接 EC-510B、不經 HT813 也能 \*7）；「壓 \*7 就像話筒拿起來再放下去」。**過去從無「不用 EC-510B 的 \*7」**——要取代 EC-510B，\*7 必須由 radio_bridge 軟體重現，且是**完整 toggle**：
- **響鈴中** 壓 \*7 → **接通**（Asterisk 把 FXO 來電接起、進 radio-conf）
- **通話中** 壓 \*7 → **掛斷**（清掉 FXO channel）
- 掛斷同時解三件事：①司機/班長主動掛電話 ②地址辨識不清直接掛 ③ **FXO 不偵測客人掛斷 → 卡線的人工清法**（跟現在 EC-510B 時代同手感）。AI 自動接聽模式也一樣需要（AI 接了，司機要能掛）。

**實作草圖（偵測已驗證，這是「收到 \*7 後做什麼」）**：
- radio_bridge 偵到 \*7 → UDP `b"star7"` → asterisk_handler（或小 daemon）判斷狀態：
  - 有 `incoming-pstn` 通話 **Up/通話中** → `asterisk -rx "channel request hangup PJSIP/ht813-XXX"`（掛;複用 sip_listen 的 sudoers 路子）
  - 有來電**響鈴中**（dialplan 停在等待點）→ 觸發接通（做法：dialplan 等待點用 `Read()`/`WaitExten` 收 AudioSocket 注入…最簡單替代 = dialplan 不 Answer、播回鈴、輪詢一個 flag API；或 handler 用 `channel request answer` 類 CLI —— 實作時選一種驗證）
  - 都沒有 → 忽略（防誤觸）
- **建單時機**沿用現行 `h` 分機（接通才建），與 toggle 相容。

## ✅ 已確認：走甲（radio_bridge 偵測）
使用者確認 RF 拓撲 = **司機車上無線電 → 中繼台 → 車行 V71（基地台）→ AG03 in**。全程類比無線電音訊，Asterisk 看不到 → **只能 radio_bridge 對 AG03 RX 做 goertzel 偵測 *7 → UDP 通知 handler**。乙（Asterisk 原生）在此拓撲不適用。

## ⚠️ 中繼台風險（上線前務必實測）
DTMF 經中繼台 + FM：① 中繼台可能把某些 DTMF 當**自己的控制碼吃掉** ② FM 壓縮/去加重造成 twist 失真。
→ 接上 V71 後**一定要用真的「車機 → 中繼 → V71」實測 `*7` 有沒有乾淨傳過來、會不會被中繼台攔**；必要時換一個中繼台會放行的碼（改 `Star7Matcher` 即可）。

## ✅ 偵測器已完成 + 離線驗證通過（2026-07-02）
- 模組 `dtmf_detect.py`（桌面南昌資料夾）：滑動窗 512 樣本 + Hamming、單點 DFT(goertzel 等價)算 8 頻功率、去彈跳、只認 0-9/*/#（捨 A-D 欄 1633Hz 降誤觸）。`Star7Matcher` 看 `*` 緊接 `7`。
- 測試 `test_dtmf.py`：合成 DTMF 以 320 樣本/幀（=radio_bridge READ_AG）餵入。**9/9 PASS**：
  乾淨/雜訊 SNR10dB/SNR6dB/twist−6dB 的 *7 都 fire；模擬語音(掃過 DTMF 頻段)/靜音/別鍵(5,3)/`*9 7` 插鍵 → 零誤觸；連按兩次 *7 → fire 2 次。
- ⚠️ `DTMFDetector.abs_floor`（靜音門檻）目前為離線振幅所調，**上線要照 AG03 RX 實際電平校準**（同 radio_bridge 的 VOX floor 概念）。

## ⚠️ 偵測器驗證「範圍」更正（2026-07-02，使用者當面更正）
**不是完整實機成功 —— 只驗到「V71 收訊端偵測」這一段。** 實測：另一支無線電發 `*7` → **V71 單方向接收** → AG03 收音 → 偵測器 **8/8 全中、0 誤觸**（`'*'`~8.4e10、`'7'`~8.9e10 穩定）。→ 只證明**偵測演算法對「V71 收到的 *7」有效**。
**尚未驗（別當整套 work）**：① 完整生產鏈路（司機車機 → 中繼台 → 車行 V71）是否一樣乾淨 ② 發射/PTT 那半 ③ 整合進 radio_bridge/handler + 建單 ④ 端到端一通。
（原本寫「✅✅ 實機驗證成功」過度樂觀，已更正為此。）

🔑 **關鍵根因 = V71「音量」旋鈕開太大** → 在無線電的音訊級就已失真（進 AG03 前就糊了）→ 候選字在 2/3/*/#/7… 之間亂跳、guard 爆高（1e11~4e12）、同時多個 row 音 → 認不出。**把 V71 音量轉小到中等**（按鍵時 rms ~2000、峰值 ~5000~8000、削波=0）→ DTMF 立刻乾淨、8/8 偵到、0 誤觸。演進：先修 AG03 gain 太大（削波，峰值頂 32767）→ 再修 V71 音量（真正主因）。

⚠️🔴 **上線鐵則：V71 音量 + AG03 CH2 gain 要維持在這個「中等」水位。誰把音量開大 → 音訊失真 → `*7` 偵測失效。** 現場/文件要標「這兩顆旋鈕別亂轉」。

實機驗證這組偵測參數 work：`abs_floor=1e9, peak_ratio=2.0, confirm_frames=3, guard_frac=0.25, GUARD_FREQS=(500,1050,1900), win=512`。探針 `dtmf_probe.py` 有削波表 + VERBOSE 逐頻診斷，現場再校準用。

## 整合掛載點（apply-script 待線上事故平息 + 重抓現檔後再定稿）
**radio_bridge.py**（`handle()` 內、`rx_task` 迴圈）：
```python
from dtmf_detect import DTMFDetector, Star7Matcher      # 檔頭
# handle() 內(與 ptt 同層,per-connection):
dtmf = DTMFDetector(); star7 = Star7Matcher()
# rx_task 讀到 data 後:
_k = dtmf.process(data)
if _k and star7.feed(_k):
    try: ctrl_sock.sendto(b"star7", AI_CTRL_ADDR)   # 沿用現成 UDP:8092
    except Exception: pass
    print("[rx ] 偵測到 *7 → 通知 handler 建單", flush=True)
```
**asterisk_handler.py**：
- `ConnState` 加 `star7: bool = False`。
- `datagram_received` 加分支：`if data == b"star7": cur=_STATE["cur"]; (cur and not cur.closed) and setattr(cur,'star7',True); return`（放在現有 `on=data[:1]==b"1"` 之前）。
- listen 收尾（finally）建單條件：listen 分支加 `and state.star7`（沒 *7 不建、且不必浪費 LLM 抽取）；manual_assist 分支不動。
- 一併移除 dialplan `h` 的 `System(CURL ...book=1)`（阻塞、佔線元凶）——由 handler 建單後多餘。**此項與線上事故修復重疊,交由事故分支處理或協調。**

## ✅ 步驟①完成：toggle 已部署 + 純軟體驗證通過（2026-07-02 晚）
- **`~/539taxi/dtmf_detect.py`**（偵測器,含 `Star7Matcher(key=...)` 可設鍵）
- **`~/539taxi/radio_bridge.py` 已打補丁**（`.bak-star7bridge`;RX 每 20ms 跑偵測 → 偵到 `*<STAR_KEY>` → UDP `b"star7"` → 127.0.0.1:8095;**STAR_KEY 預設 '5'**=測試碼,EC-510B 對 *5 無感 → 與正式線並行零干擾;正式切換設環境變數 `STAR_KEY=7`）。radio-bridge.service **維持 disabled**。
- **`~/539taxi/star7_ctl.py`**（新 toggle daemon,UDP :8095:通話中→`channel request hangup`;響鈴中(star7-test 的 s)→`channel redirect …,answered,1`;都沒有→忽略;debounce 1.2s;Local 測試腿只動 `;2`）
- **dialplan 純新增 `[star7-test]`**（`.bak.b4star7ctx_20260702_214602`;s=Ringing+Wait 不 Answer、answered=Answer+ConfBridge;**沒碰 [incoming-pstn]**）
- **軟體 e2e 驗過**:`channel originate Local/s@star7-test application Echo` → UDP star7 → 接通(Up/ConfBridge) → 再 star7 → 掛斷全清。測試腳本 `/tmp/test_toggle.sh`。

## 🏢 公司實測(步驟②③,並行不拔 EC-510B)
接線(②,使用者):正式線恢復(市話→HT813 FXO、EC-510B→HT813 FXS);測試線=備用V71 音訊輸出→(3.5→6.3)→AG03 CH2 L/MONO(LINE/GAIN低)、TO PC=INPUT MIX、AG03 USB+CP2102 USB→Mac、自製線→備用V71 PTT(**首測可先不接 PTT 端=保證不發射**)、V71 音量中等。
實測(③,Claude 驅動):起 star7_ctl(sudo)→ 手動起 radio_bridge(不 enable)→ join.sh 接進 conf → originate 測試腿 → 無線電按 **\*5** → 看接通/掛斷;之後安靜時段短測 PTT 發射。全綠才談拔 EC-510B(建議先跑一週雙軌)。

## 待辦（不碰 live）
1. 線上事故平息（另一分支）後,重抓現行 radio_bridge.py / asterisk_handler.py → 寫 `apply_star7.py`（含 --check/備份/py_compile）。
2. 使用者接上 V71 + 說動手 → 部署 → 真機「車機→中繼→V71」實測 *7（含誤觸 + 中繼台是否放行）。
3. 校準 `abs_floor` 到實際 RX 電平。

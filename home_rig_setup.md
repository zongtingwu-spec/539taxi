# 家用 AI 電話旁聽測試環境（Ting PC）— ✅ 已建好（純 Python，零管理員）

目標：HT813 帶回家接 Ting，測「真實電話 → AI 旁聽 → STT → 抽上車地址」，不碰公司 Mac。

## ✅ 已完成並驗證（2026-07-02，全程零管理員 / 零 WSL / 零 Asterisk）
把「SIP 伺服器」自己用純 Python 寫了（HT813 撥進來就收），跑一般使用者權限即可。

**工作區 `C:\Users\zongt\539taxi-home\`：**
- `sip_listen_home.py` — 最小 SIP 伺服器(UAS) + RTP 收音 + 接 AI 大腦。HT813 REGISTER/INVITE → 200 OK → 收 μ-law RTP → 解 PCM → 存 WAV → `stt` 逐字稿 → `dialogue` 抽上車地址 → 印出來。**只收音、不發話、不派車**（純測辨識）。
- `stt.py` / `dialogue.py` / `places.json`（864 路名地名庫）— AI 大腦，已驗證跑得動 Windows Python 3.14。
- `test_sip_home.py` — 離線測試，**15/15 PASS**（SIP 解析、200 OK、Via/To-tag、SDP、REGISTER、μ-law 解碼、WAV）。
- `venv\`（openai 2.44 / numpy 2.5 / pyVoIP / audioop-lts / python-dotenv）。

**啟動實測 OK**：綁 `0.0.0.0:5060`(SIP) + `0.0.0.0:16000`(RTP)成功；**Ting LAN IP = `LAN_IP`**。

---
## 你到家只要 3 件事（都不需重開機）
1. **OpenAI API key**（測 STT 用，你自費）：在 `C:\Users\zongt\539taxi-home\` 建一個 `.env`，內容一行：
   ```
   OPENAI_API_KEY=sk-你的key
   ```
   （或直接把 key 貼給我，我幫你設；我不主動去 Mac 撈你的金鑰。）
2. **HT813 設定**（跟 Ting 同一個 LAN，LAN_SUBNET.x）：
   - SIP Server / 註冊伺服器 = **`LAN_IP`**，Port **5060**
   - FXO（電話線那組）用一個 SIP 帳號註冊到上面；來電走這組
   - 語音編碼選 **PCMU(μ-law)** 或 PCMA
3. **Windows 防火牆**：第一次跑程式時若跳「是否允許 python 通過防火牆」→ 按**允許**（你是這台的管理員）。要保險就允許 **UDP 5060 + 16000 對內**。

## 跑法
```
cd C:\Users\zongt\539taxi-home
venv\Scripts\python.exe -u sip_listen_home.py
```
然後**打家裡的電話線**（讓 HT813 收到來電）→ 講一段像叫車的話（報個上車地址）→ 畫面會印：
```
[STT] 逐字稿: '...'
[抽取] 上車地址 = '...'  (信心 ..)
```
（沒設 key 時只會存 `call_HHMMSS.wav`，設好 key 再打就會辨識。）

---
## 運作原理
```
家裡電話線 → HT813(FXO) → SIP INVITE → Ting:5060 (sip_listen_home.py)
   → 200 OK(SDP: Ting:16000, PCMU) → HT813 送 RTP(μ-law 8k) → Ting:16000
   → 解 μ-law → PCM 緩衝 → (掛斷 BYE 或靜音 2.5 秒) → WAV
   → stt.transcribe_wav_bytes(Whisper, 含地名庫提示) → 逐字稿
   → dialogue.extract_pickup_from_chat → 上車地址
```

## 待調（到現場才知道，我陪你即時修）
- HT813 的 SIP 相容細節（Via/Contact/auth、要不要 401 challenge、codec）— 有 log,現場對著調。
- FXO 掛斷偵測（老坑）：現靠「靜音 2.5 秒」收尾,可調 `SILENCE_END_SEC`。
- 電平：跟 *7 一樣,HT813/線路音量別過大以免失真。

## 備援（暫不需要）
要 100% 跟 Mac 一致的 Asterisk 版 → WSL2（要你管理員裝 + 重開機）。這次測辨識用純 Python 版就夠,先不折騰 WSL。

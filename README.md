# AI 派車電話閘道（家用測試版）

Twilio Media Streams + OpenAI Whisper + Claude + OpenAI TTS，跑在本機透過 ngrok 對外。
規格書見 `../AI市話無線電派車橋接系統_規格書.md`。

---

## 架構

```
客戶手機
  ↓ PSTN
Twilio 號碼（+1 878 356 2007，試用帳號）
  ↓ TwiML <Connect><Stream>
ngrok → 本機 FastAPI :8000
  ↓ WebSocket /ws
stream_handler.py
  ├─ sliding-window VAD（純 Python，看過去 300-400ms 響度比例）
  ├─ Whisper（gpt-4o-mini-transcribe，繁中辨識）
  ├─ Claude（claude-haiku-4-5，地址解析）
  └─ OpenAI TTS（gpt-4o-mini-tts, voice=nova，回傳 mulaw 8kHz）
  ↓ save_order
SQLite（taxi.db）
  ↓ offer_to_next_driver
司機端網頁 /driver/{id}
```

**實測延遲**：客戶停話到 AI 開始回應約 **2-3 秒**。

---

## 檔案

| 檔案 | 作用 |
|---|---|
| `main.py` | FastAPI app，路由：`/voice` `/ws` `/admin` `/driver/*` `/api/*` |
| `stream_handler.py` | WebSocket handler，VAD + 對話迴圈 |
| `audio_utils.py` | mulaw ↔ linear16 轉換、scipy resample_poly、RMS energy |
| `tts.py` | OpenAI TTS → mulaw 8kHz |
| `stt.py` | Whisper 辨識（in-memory WAV） |
| `dialogue.py` | Claude 對話狀態機 + 地址解析 |
| `database.py` | SQLite schema、訂單、司機分派 |
| `places.json` | 花蓮地標清單（給 Claude 優先匹配用） |

---

## 啟動步驟

### 1. 安裝套件
```powershell
cd "C:\Users\zongt\Documents\Codex\2026-05-22\ai-ai-ai\gateway"
pip install -r requirements.txt
```

### 2. 設定 .env
複製 `.env.example` 為 `.env`，填入：
- `TWILIO_ACCOUNT_SID` / `TWILIO_AUTH_TOKEN`（Twilio Console）
- `ANTHROPIC_API_KEY`（console.anthropic.com）
- `OPENAI_API_KEY`（platform.openai.com）

### 3. 啟動 server
```powershell
python -m uvicorn main:app --port 8000
```

### 4. 啟動 ngrok（另一個視窗）
```powershell
ngrok http 8000
```

### 5. 設 Twilio Webhook
Twilio Console → Phone Numbers → Active Numbers → 你的號碼 → Voice Configuration
- **A call comes in** → Webhook → `https://你的ngrok網址/voice` → HTTP POST → Save

### 6. 撥電話測試
撥 +1 (878) 356-2007，試用帳號會先要求按任意鍵跳過，按 `1` 後 AI 接聽。

---

## 介面

| URL | 用途 |
|---|---|
| `/admin` | 訂單列表（每 15s 自動更新） |
| `/driver` | 司機身份選單 |
| `/driver/{id}` | 司機個人頁，看當前單、接 / 拒 / 完成 |
| `/health` | healthcheck |

---

## 已知限制

- **試用帳號**：只能打給已驗證的號碼（Twilio Console → Verified Caller IDs 加自己的手機）
- **ngrok 免費版**：每次重開網址會變，要回 Twilio 改 webhook
- **延遲**：2-3 秒已是 OpenAI Whisper 的下限。若要 < 1.5 秒，要改用 Deepgram streaming
- **單通電話**：目前 `sessions: dict` 在記憶體，重啟伺服器就清空
- **TTS 音質**：mulaw 8kHz 是電話標準，本質上有壓縮失真，無法 hi-fi

---

## 除錯

- Server log 會印 `[VAD]` `[Whisper]` `[Claude]` `[AI]` `[TURN]` `[TTS]` 各階段耗時
- 若客戶說話 VAD 不結束，看 `[VAD] speaking loud_ratio=` 數字，調整 `stream_handler.py` 開頭的 `_LOUD_THRESHOLD`
- 若 Whisper 把人聲辨識成地標名稱（hallucination），調 `stt.py` 的 `_HALLUCINATION_TOKENS` 數量門檻

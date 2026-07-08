"""STT 準度比對：拿 recordings/ 裡的『真實通話音檔』比 Whisper(現場) vs Gemini。

用法：
  1) .env 設 SAVE_AUDIO=1
  2) 重啟伺服器，打 5~10 通真實電話（報路名+門牌）
  3) python compare_stt.py
"""
import os, sys, json, base64, glob, time, urllib.request, urllib.error
sys.stdout.reconfigure(encoding="utf-8")
from dotenv import load_dotenv
load_dotenv()

REC_DIR = os.path.join(os.path.dirname(__file__), "recordings")
GEMINI_MODEL = "gemini-2.5-flash"          # 你的新金鑰只開放 2.5（2.0 對新用戶 404）；503 靠下面重試擋
KEY = os.environ.get("GEMINI_API_KEY", "")


def load_gazetteer():
    """整份在地路名+地標 —— 給 Gemini 當對照清單（它相對 Whisper 的潛在優勢：長上下文塞得下）。"""
    g = json.load(open(os.path.join(os.path.dirname(__file__), "places.json"), encoding="utf-8"))
    streets = "、".join(g.get("streets", []))
    lms = "、".join(p["name"] for p in g.get("landmarks", []))
    return streets, lms


def gemini_transcribe(wav_bytes, streets, lms):
    prompt = (
        "這是台灣花蓮的計程車叫車電話錄音（電話線 8kHz、可能有雜訊）。"
        "請把錄音逐字轉成繁體中文，只輸出聽到的內容本身，不要任何說明或前後綴。"
        "客人通常講「路名＋門牌號」或地標；請優先對應到下面在地清單裡最接近的名稱（路名很容易聽錯）。\n"
        f"路名清單：{streets}\n地標清單：{lms}"
    )
    b64 = base64.b64encode(wav_bytes).decode()
    body = json.dumps({
        "contents": [{"parts": [
            {"text": prompt},
            {"inline_data": {"mime_type": "audio/wav", "data": b64}},
        ]}],
        "generationConfig": {"temperature": 0},
    }).encode()
    url = f"https://generativelanguage.googleapis.com/v1beta/models/{GEMINI_MODEL}:generateContent?key={KEY}"
    req = urllib.request.Request(url, data=body, headers={"Content-Type": "application/json"})
    for attempt in range(4):                 # 503/429 是暫時性高負載 → 退避重試
        try:
            r = urllib.request.urlopen(req, timeout=60)
            d = json.loads(r.read())
            return d["candidates"][0]["content"]["parts"][0]["text"].strip()
        except urllib.error.HTTPError as e:
            if e.code in (503, 429) and attempt < 3:
                time.sleep(2 * (attempt + 1))
                continue
            return f"<Gemini HTTP {e.code}: {e.read().decode()[:140]}>"
        except Exception as e:
            return f"<Gemini ERR {type(e).__name__}: {str(e)[:140]}>"


def main():
    if not KEY:
        print("沒有 GEMINI_API_KEY，請先放進 .env"); return
    wavs = sorted(glob.glob(os.path.join(REC_DIR, "*.wav")))
    if not wavs:
        print("recordings/ 沒有音檔。\n先：1) .env 設 SAVE_AUDIO=1  2) 重啟伺服器  3) 打幾通真實電話，再跑這支。")
        return
    whisper = {}
    tsv = os.path.join(REC_DIR, "whisper.tsv")
    if os.path.exists(tsv):
        for line in open(tsv, encoding="utf-8"):
            p = line.rstrip("\n").split("\t")
            if len(p) >= 2:
                whisper[p[0]] = p[1]
    streets, lms = load_gazetteer()
    print(f"共 {len(wavs)} 段真實音檔　Whisper(現場) vs {GEMINI_MODEL}")
    print("=" * 72)
    for w in wavs:
        name = os.path.basename(w)
        gm = gemini_transcribe(open(w, "rb").read(), streets, lms)
        print(f"\n● {name}")
        print(f"   Whisper: {whisper.get(name, '<無紀錄>')!r}")
        print(f"   Gemini : {gm!r}")
    print("\n" + "=" * 72)
    print("逐段看哪邊把『路名/門牌』聽對。把這份貼回來，我幫你判讀要不要換。")


if __name__ == "__main__":
    main()

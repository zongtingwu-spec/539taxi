import json
import re
from pathlib import Path
from openai import AsyncOpenAI

# 給 LLM 呼叫設逾時 + 只重試 1 次，避免單次卡很久（之前看到一通卡 13 秒）
client = AsyncOpenAI(timeout=8.0, max_retries=1)
LLM_MODEL = "gpt-4o-mini"


def _log_llm(result):
    """記帳：LLM 用量(token)。失敗不影響對話。"""
    try:
        import usage_log
        u = getattr(result, "usage", None)
        if u:
            usage_log.log("llm", LLM_MODEL,
                          in_tok=getattr(u, "prompt_tokens", 0) or 0,
                          out_tok=getattr(u, "completion_tokens", 0) or 0)
    except Exception:
        pass

# 旁聽期靠班長把關（單先進「待班長開報名」、班長放行前會看過/改地址）→ 電話不唸回地址，
# 通話快、客人不被「對嗎」煩。等 AI 夠穩、班長要放手時，改成 True 即可恢復唸回確認。
_READBACK_CONFIRM = False

# 地址關鍵字：Whisper 給的文字含這些就「長得像地址」，可直接用、跳過 LLM
_ADDR_RE = re.compile(
    r"(路|街|巷|弄|號|段|大道|村|里|鄰|夜市|火車站|車站|機場|醫院|診所|公園|市場|"
    r"國小|國中|高中|高職|大學|學校|宮|廟|寺|百貨|飯店|大樓|大廈|社區|新村|廣場|站)")


def _looks_like_address(text: str) -> str | None:
    """Whisper 已經聽成像地址的文字就直接採用，省掉 LLM 那一趟。"""
    t = (text or "").strip().strip("。.，,、 ")
    if len(t) < 3:
        return None
    return t if _ADDR_RE.search(t) else None


def _clean(text: str) -> str:
    return (text or "").strip().strip("。.，,、 ")


def _address_complete(text: str) -> bool:
    """是否算「講完整、可以直接派車」：
    - 有「號」（門牌）→ 完整
    - 有「巷口 / 弄口 / 路口」或結尾是「口」→ 客人在巷弄口等，直接派
    地標（火車站/醫院…）也視為完整。"""
    t = _clean(text)
    if not t:
        return False
    if "號" in t:
        return True
    # 有「N巷 / N弄」門牌（如 三二一巷、5弄）→ 司機找得到，直接派，不必再等門牌號（省掉 2 秒乾等）
    if re.search(r"[\d一二三四五六七八九十百兩]\s*[巷弄]", t):
        return True
    if "巷口" in t or "弄口" in t or "路口" in t or t.endswith("口"):
        return True
    # 地標類（沒有號也算完整）
    if re.search(r"(火車站|車站|機場|醫院|診所|公園|夜市|市場|宮|廟|寺|百貨|飯店|大樓|大廈|廣場|學校|國小|國中|高中|大學)", t):
        return True
    return False

_places_path = Path(__file__).parent / "places.json"
with open(_places_path, "r", encoding="utf-8") as f:
    _gaz = json.load(f)

# 相容舊格式（純 list）與新格式（{landmarks, streets}）
if isinstance(_gaz, list):
    _landmarks = _gaz
    _streets = []
    _ambiguous_roads = set()
    _remote_roads = []
else:
    _landmarks = _gaz.get("landmarks", [])
    _streets = _gaz.get("streets", [])
    _ambiguous_roads = set(_gaz.get("ambiguous_roads", []))   # 花蓮市∩吉安 同名路 → 要問哪一區
    _remote_roads = sorted(_gaz.get("remote_roads", []), key=len, reverse=True)  # 偏遠（壽豐）→ 先問目的地

_streets_set = set(_streets)   # 路名快查表：驗證「這條路存在嗎」，避免派出聽錯的、不存在的地址


def _road_known(addr: str) -> bool:
    """地址的路名在不在資料庫（北區官方路名）。沒路名（地標/聚落）→ 不擋，視為 OK。"""
    road = _road_token(addr)
    if not road:
        return True
    for d in ("花蓮市", "吉安", "市區", "新城", "壽豐"):   # 去掉區前綴再比
        if road.startswith(d):
            road = road[len(d):]
            break
    return road in _streets_set


def _detect_remote(text: str) -> str | None:
    """文字裡有沒有提到偏遠聚落（壽豐/秀林）→ 回那個名稱，否則 None。長的先比。
    後綴判斷：聚落名後面若緊接『街/路/道』代表是市區的同名街道（如 水源→水源街），
    不算偏遠（除非清單裡那筆本來就帶後綴，如 壽豐路/水璉路）。"""
    t = text or ""
    for rm in _remote_roads:
        idx = t.find(rm)
        if idx < 0:
            continue
        # rm 本身沒帶路/街後綴，但後面緊接路/街 → 是同名街道，不是聚落
        if rm[-1] not in "路街道" and t[idx + len(rm): idx + len(rm) + 1] in ("路", "街", "道"):
            continue
        return rm
    return None


# 「市區」(shì-qū) 常被 Whisper 聽成「四區」(sì-qū)，也可能聽成 是區/事區/視區…
# 花蓮沒有別的「X區」地名，把這些「同音＋區」一律當市區，安全。
_SHIQU_HOMO = ("四區", "是區", "事區", "世區", "視區", "室區", "試區", "示區", "司區", "思區")


def _norm_dest(text: str) -> str:
    """把『市區』的同音誤聽正規化回『市區』，避免「我要到市區」被聽成「四區」而被婉拒。"""
    t = text or ""
    if "市區" in t:
        return t
    for h in _SHIQU_HOMO:
        if h in t:
            return t.replace(h, "市區")
    # 兜底：任何『X區』只要 X 讀音像 shì/sì 就當市區（『社區』的 社=shè 不會中）
    m = re.search(r"([一-鿿])區", t)
    if m and _PINYIN_OK and _py(m.group(1)) in ("shi", "si"):
        return t[:m.start()] + "市區" + t[m.end():]
    return t


def _has_district(text: str) -> bool:
    t = _norm_dest(text or "")
    return any(k in t for k in ("市區", "花蓮市", "吉安", "新城", "壽豐"))


def _parse_district(text: str) -> str | None:
    """從客人的回答抓出是哪一區（只分市區/吉安兩個常叫的）。"""
    t = _norm_dest(text or "")
    if "吉安" in t or "吉" in t:
        return "吉安"
    if "市區" in t or "花蓮市" in t or "市" in t:
        return "花蓮市"
    return None


_NUM_RE = re.compile(r"[0-9０-９一二三四五六七八九十百千兩零]+")
_VAGUE = {"花蓮", "花蓮縣", "花蓮市", "市區", "吉安", "吉安鄉", "新城", "新城鄉", "壽豐", "壽豐鄉"}


def _road_token(text: str) -> str:
    """抓出像路名的片段（…路/街/道/大道），沒有就回空字串。"""
    m = re.search(r"[一-鿿]+?(?:大道|路|街|道)", text or "")
    return m.group() if m else ""


def _house_number(text: str) -> str | None:
    """從客人回的門牌答案抓出號碼數字（去掉「號」等），回字串或 None。取最長的一段數字。"""
    nums = _NUM_RE.findall(_clean(text))
    return max(nums, key=len) if nums else None


_TAIL_NUM = r"[0-9０-９一二三四五六七八九十百千兩零]+"


def _addr_tail(text: str, allow_bare: bool = False) -> str:
    """抓出地址尾段：段／巷／弄／號，保留巷弄結構（如「五巷三號」），沒有就回空字串。
    這樣同名路問完區、或補問門牌時重組地址，不會把巷弄號吃掉、也不會把「五巷」的 5 當成門牌號。
    allow_bare=True：客人只回純數字（答「門牌幾號」常這樣）時，把它當門牌號補個「號」。"""
    t = _clean(text)
    parts = []
    for unit in ("段", "巷", "弄"):          # 依台灣地址固定順序 段→巷→弄→號 各抓一段
        m = re.search(_TAIL_NUM + unit, t)
        if m:
            parts.append(m.group())
    m = re.search(_TAIL_NUM + r"(?:[之\-]" + _TAIL_NUM + r")?號", t)  # N號／N之M號／N-M號
    if m:
        parts.append(m.group())
    elif allow_bare and not parts:           # 純數字（沒段巷弄號）→ 當門牌號
        m2 = re.search(_TAIL_NUM, t)
        if m2:
            parts.append(m2.group() + "號")
    return "".join(parts)


# ── 路段 → 行政區 規則：同名路用「第幾段」決定市區/吉安，不用問客人 ──────────────
# 中正路：市區的沒有段；吉安的才有段 → 有段=吉安、沒段=市區。
# 中山路：本身/一段/二段都在市區；三段/四段 市區吉安都有 → 要問。
# 其餘同名路（中興路…）沒有段規則，維持 _ambiguous_roads 的「一律問」。
_ROAD_DISTRICT_RULES = {
    "中正路": {"": "花蓮市", "一段": "吉安", "二段": "吉安", "*": "吉安"},
    "中山路": {"": "花蓮市", "一段": "花蓮市", "二段": "花蓮市", "三段": "?", "四段": "?"},
}
_SEG_CN = {1: "一", 2: "二", 3: "三", 4: "四", 5: "五", 6: "六", 7: "七", 8: "八", 9: "九", 10: "十"}
_ROAD_SEG_RE = re.compile(r"[一-鿿]+?(?:大道|路|街|道)(?:[0-9０-９一二三四五六七八九十]+\s*段)?")


def _small_int(s: str):
    """把『5』『五』『２』轉成數字（段號用，1~10 足夠）。認不出回 None。"""
    s = (s or "").strip().translate(str.maketrans("０１２３４５６７８９", "0123456789"))
    if s.isdigit():
        return int(s)
    cn = {"一": 1, "二": 2, "三": 3, "四": 4, "五": 5, "六": 6, "七": 7, "八": 8, "九": 9, "十": 10}
    if s in cn:
        return cn[s]
    if len(s) == 2 and s[0] == "十":
        return 10 + cn.get(s[1], 0)
    if len(s) == 2 and s[1] == "十":
        return cn.get(s[0], 0) * 10
    return None


def _segment_of(text: str) -> str:
    """抓出『N段』正規化成「一段」「二段」…，沒有回 ''。"""
    m = re.search(r"([0-9０-９一二三四五六七八九十]+)\s*段", text or "")
    if not m:
        return ""
    n = _small_int(m.group(1))
    return f"{_SEG_CN[n]}段" if n in _SEG_CN else (m.group(1) + "段")


def _road_seg_token(text: str) -> str:
    """路名(+段)，如「中正路二段」「中山路」「信義街」。可能含前面的區（吉安中正路二段）。沒有回 ''。"""
    m = _ROAD_SEG_RE.search(text or "")
    return re.sub(r"\s+", "", m.group()) if m else ""


_DIST_PREFIXES = ("花蓮市", "花蓮縣", "吉安鄉", "吉安", "新城鄉", "新城", "壽豐鄉", "壽豐", "市區")


def _strip_district(token: str) -> str:
    """去掉路名 token 前面的區（吉安中正路二段 → 中正路二段），避免組地址時區被重複。"""
    for d in _DIST_PREFIXES:
        if token.startswith(d):
            return token[len(d):]
    return token


# 開頭口語贅字 → 去掉，免得污染路名（「是文化五街」查不到、「我在中山路」抓錯）。
_LEAD_FILLER = ("我這邊是", "我人在", "這邊是", "這裡是", "地址是", "我要去", "我要到", "幫我叫到",
                "幫我", "我在", "我要", "就在", "就是", "你好", "是在", "那個", "這個",
                "喂", "在", "是", "到", "去", "就", "那", "這")


def _strip_lead_filler(text: str) -> str:
    """剝掉開頭的口語贅字（是／我在／喂／到…），讓後面的路名乾淨。台灣路名不會以這些字開頭，安全。"""
    t = _clean(text)
    fillers = sorted(_LEAD_FILLER, key=len, reverse=True)   # 長的先剝（是在 → 在 → …）
    for _ in range(4):
        for f in fillers:
            if t.startswith(f) and len(t) > len(f):
                t = t[len(f):]
                break
        else:
            break
    return t


def _resolve_road_district(road: str, text: str) -> str:
    """同名路用『段』判區：回 '花蓮市'/'吉安'/'?'(要問)/''(此路無段規則)。"""
    rules = _ROAD_DISTRICT_RULES.get(road)
    if not rules:
        return ""
    seg = _segment_of(text)
    if seg in rules:
        return rules[seg]
    if seg and "*" in rules:           # 有講段、但沒明列 → 用通配（中正路任何段=吉安）
        return rules["*"]
    if not seg:
        return rules.get("", "?")
    return "?"                          # 講了沒列到的段（中山路五段，不存在）→ 保險用問的


def _tail_after_road(text: str, allow_bare: bool = False) -> str:
    """路名(+段)後面的門牌尾段（巷/弄/號），不含路名與段本身。"""
    rs = _road_seg_token(text)
    rest = text[text.find(rs) + len(rs):] if rs else (text or "")
    return _addr_tail(rest, allow_bare=allow_bare)


def _is_known_place(text: str) -> bool:
    """對得上地標名／別名 → True（避免把短地標名當半截地址擋掉，如『遠百』『慈濟』）。"""
    t = _clean(text)
    if not t:
        return False
    for lm in _landmarks:
        if t == lm["name"] or t in lm.get("aliases", []):
            return True
    return False


# 唸回確認只對「長尾、容易被聽成另一條真路」的地址做；這些常見幹道有提示詞加持、辨識很穩，
# 直接派、不囉嗦（中正路200號這種送分題不該為了唸回多花一個來回）。
_TRUSTED_ROADS = {
    "中山路", "中正路", "中華路", "中央路", "林森路",
    "國聯一路", "國聯二路", "國聯三路", "國聯四路", "國聯五路",
    "府前路", "和平路", "自由街", "公正街", "博愛街", "信義街",
    "民國路", "光復街", "重慶路", "建國路", "明禮街", "延平街",
}


def _is_trusted_pickup(addr: str) -> bool:
    """常見幹道（提示詞加持、辨識穩）或已知地標 → 免唸回、直接派。"""
    road = _strip_district(_road_token(addr))   # 去區前綴得基底路名（_road_token 停在「路」，不含段）
    return road in _TRUSTED_ROADS or _is_known_place(addr)


def _has_lane(addr: str) -> bool:
    """地址含『巷／弄』→ 複雜、容易被聽錯（七十七巷一弄一號→七星一號），需要唸回確認。"""
    return "巷" in (addr or "") or "弄" in (addr or "")


def _quick_yesno(text: str):
    """唸回確認的快速判斷：True(確認)/False(否認)/None(不確定→交給 LLM)。
    只對『明確』的字快速判定；含糊的（真是、好像…）留給 LLM，免得把抱怨當成 yes。
    （實機看過客人回「你真是騙人」被『是』誤判成確認。）"""
    t = _clean(text).strip("。，、！？!? ").lower()
    if not t:
        return None
    if any(w in t for w in ("沒錯", "沒問題", "正確", "對的", "對啊", "對對", "都對", "是的", "好的", "可以")):
        return True
    if any(w in t for w in ("不對", "不是", "錯", "重講", "重來", "不要", "不好", "換", "沒有")):
        return False
    if "對" in t:                       # 「對」出現在確認情境很安全
        return True
    if t in ("是", "好", "嗯", "ok"):    # 「是/好」太鬆 → 只有『整句就是這個字』才算 yes，其餘交 LLM
        return True
    return None


def _district_in(text: str) -> str:
    """文字裡客人已經講了哪一區（回「吉安」/「花蓮市」/空字串）。"""
    t = _norm_dest(text or "")
    if "吉安" in t:
        return "吉安"
    if "花蓮市" in t or "市區" in t:
        return "花蓮市"
    return ""


def _is_too_vague(text: str) -> bool:
    """整個「花蓮 / 花蓮市 / 市區 / 某鄉鎮」當上車點 → 太籠統、不能派，要問具體在哪。"""
    return _clean(text) in _VAGUE


def _dest_toward_city(text: str) -> bool:
    """偏遠聚落上車的目的地，是不是往市區/吉安（值得跑一趟）。
    True = 市區/吉安/市區地標街道 → 派；False = 又一個偏遠聚落、或認不出 → 婉拒。"""
    t = _norm_dest(_clean(text))   # 「市區」常被聽成「四區」→ 先正規化
    if not t:
        return False
    if _detect_remote(t):                         # 目的地也是偏遠聚落 → 當地短程，不派
        return False
    if "吉安" in t or "市區" in t or "花蓮市" in t:   # 明講市區/吉安
        return True
    if _road_token(t) or _address_complete(t):     # 市區/吉安的路名、門牌、地標
        return True
    if any((lm["name"] in t) or any(a in t for a in lm.get("aliases", [])) for lm in _landmarks):
        return True                                # 對到市區地標（火車站/醫院/遠百…）
    return False

_places_text = "\n".join([
    f"- {p['name']}" + (f"（別名：{', '.join(p['aliases'])}）" if p.get("aliases") else "")
    for p in _landmarks
])


def _db_landmarks(limit: int = 220):
    try:
        import database as _db
        return _db.get_landmarks_for_ai(limit)
    except Exception as e:
        print(f"[LANDMARK][DB] load failed: {type(e).__name__}: {e}")
        return []


def _landmark_prompt_text() -> str:
    lines = []
    seen = set()
    for p in _landmarks:
        name = (p.get("name") or "").strip()
        if not name:
            continue
        key = _clean(name).lower()
        if key in seen:
            continue
        seen.add(key)
        aliases = p.get("aliases") or []
        lines.append(f"- {name}" + (f"（別名：{', '.join(aliases)}）" if aliases else ""))
    for lm in _db_landmarks():
        name = (lm.get("name") or "").strip()
        if not name:
            continue
        key = _clean(name).lower()
        if key in seen:
            continue
        seen.add(key)
        aliases = lm.get("aliases_list") or []
        lines.append(f"- {name}" + (f"（別名：{', '.join(aliases[:8])}）" if aliases else ""))
    return "\n".join(lines) or _places_text


def _resolve_db_landmark(text: str) -> str | None:
    if not text:
        return None
    try:
        import database as _db
        hit = _db.resolve_landmark_text(text)
        if hit and hit.get("target"):
            return hit["target"]
    except Exception as e:
        print(f"[LANDMARK][DB] resolve failed: {type(e).__name__}: {e}")
    return None

# ── 語音模糊比對：把 Whisper 聽錯的在地地名「依讀音」貼近正確名稱 ──────────────
# 中文同音字（民李街 vs 明禮街）字面差很多但讀音幾乎一樣，所以用拼音比對，不是比字。
from difflib import SequenceMatcher
try:
    from pypinyin import lazy_pinyin
    def _py(s: str) -> str:
        return " ".join(lazy_pinyin(s))
    _PINYIN_OK = True
except Exception:  # 沒裝 pypinyin 就退回比字（仍可抓「多一字/少一字」這種錯）
    def _py(s: str) -> str:
        return s
    _PINYIN_OK = False

# 街道讀音索引（先算好，省得每通電話重算）
_streets_py = [(s, _py(s)) for s in _streets]
# 地標名＋別名 → 正式名稱 的讀音索引
_landmark_py = []
for _p in _landmarks:
    _landmark_py.append((_p["name"], _py(_p["name"])))
    for _a in _p.get("aliases", []):
        _landmark_py.append((_p["name"], _py(_a)))

_STREET_TOKEN_RE = re.compile(r"[一-鿿]+?(?:大道|路|街|道)")


def _ratio(a: str, b: str) -> float:
    return SequenceMatcher(None, a, b).ratio()


def fuzzy_fix(text: str) -> str:
    """把語音文字裡的在地地名依「讀音」貼近資料庫正確名稱。
    - 街道：抓出像街名的片段，讀音夠像就替換（門牌數字保留）。
    - 地標：整段很短且讀音和某地標/別名很像，就換成正式名稱。
    夠像才換（高門檻），對不上就原樣回傳，避免把對的改錯。"""
    t = (text or "").strip()
    if not t:
        return text

    # 1) 街道讀音修正（如 民李街45號 → 明禮街45號）
    m = _STREET_TOKEN_RE.search(t)
    if m and _streets_py:
        token = m.group()
        tp = _py(token)
        best, score = None, 0.0
        for s, sp in _streets_py:
            r = _ratio(tp, sp)
            if r > score:
                best, score = s, r
        # 0.90 高門檻：真同音（明禮/民李、公正/公政）都 ≥0.95；只差一點（快樂/卡樂 0.82）不硬改
        if best and best != token and score >= 0.90:
            fixed = t[: m.start()] + best + t[m.end():]
            print(f"[FUZZY] 街道 {token!r}->{best!r} (讀音相似 {score:.2f}) => {fixed!r}")
            t = fixed

    # 2) 地標讀音修正（整段很短、像某地標時才換，避免誤傷一般地址）
    if _landmark_py and len(t) <= 8 and not _STREET_TOKEN_RE.search(t):
        tp = _py(_clean(t))
        best_name, score = None, 0.0
        for canon, rp in _landmark_py:
            r = _ratio(tp, rp)
            if r > score:
                best_name, score = canon, r
        if best_name and score >= 0.90 and best_name != t:
            print(f"[FUZZY] 地標 {t!r}->{best_name!r} (讀音相似 {score:.2f})")
            t = best_name

    if len(t) <= 12 and not _STREET_TOKEN_RE.search(t):
        db_name = _resolve_db_landmark(t)
        if db_name and db_name != t:
            print(f"[FUZZY][DB] 地標 {t!r}->{db_name!r}")
            t = db_name

    return t


async def extract_place(speech_text: str) -> tuple[str | None, float]:
    if not speech_text.strip():
        return None, 0.0

    places_text = _landmark_prompt_text()
    result = await client.chat.completions.create(
        model=LLM_MODEL,
        max_tokens=150,
        temperature=0,
        response_format={"type": "json_object"},
        messages=[{
            "role": "user",
            "content": (
                f"你是花蓮計程車派車員。客戶語音辨識結果是：「{speech_text}」\n\n"
                f"你的工作：判斷這段話有沒有提到一個可以叫車的「地點」，並輸出標準化地名。\n\n"
                f"判斷原則（要寬鬆，盡量接受）：\n"
                f"- 任何街道、地址、社區、店家、地標、區域名稱都接受\n"
                f"- 例如：「中山路100號」「廣東街32號」「光復北路」「美崙山公園」「我家樓下的7-11」都算\n"
                f"- 若客戶說的地點對得上下面這份熱門清單，用清單裡的正式名稱當 normalized：\n{places_text}\n"
                f"- 對不上清單也沒關係，直接用客戶說的內容當 normalized\n"
                f"- 只有完全沒有地點資訊（嗯、啊、對、聽不清楚的雜音）才回 null\n\n"
                f"confidence 設定：\n"
                f"- 對到熱門地標：0.9~1.0\n"
                f"- 街道/門牌/店家：0.75~0.9\n"
                f"- 模糊但有提到地點：0.55~0.75\n"
                f"- 沒有地點：0.0\n\n"
                f"只回覆 JSON：{{\"normalized\": \"地點\", \"confidence\": 0.85}}"
            )
        }]
    )

    _log_llm(result)
    raw = result.choices[0].message.content
    try:
        data = json.loads(raw)
        normalized = data.get("normalized")
        confidence = float(data.get("confidence", 0.0))
        db_name = _resolve_db_landmark(normalized or "")
        if db_name:
            normalized = db_name
        print(f"[LLM] normalized={normalized!r} confidence={confidence}")
        return normalized, confidence
    except Exception as e:
        print(f"[LLM] parse error: {e}, raw={raw!r}")
        return None, 0.0


async def extract_pickup_from_chat(conversation: str) -> tuple[str | None, int | None]:
    """旁聽用：從一整通零散對話的逐句辨識文字裡，抽出『乘客上車地址』+ AI 自評信心(0-100)。
    回 (pickup, confidence)；整段真的沒明確地點 → (None, 0)。把過去人工校正範例餵回 prompt（教 AI 越用越準）。"""
    if not conversation.strip():
        return None, None
    places_text = _landmark_prompt_text()
    # 🧠 教 AI：把最近的人工校正當範例（聽到 X → 正確是 Y）餵回，遇到類似講法比照
    corr_text = ""
    try:
        import database as _db
        lines = []
        for c in _db.get_recent_corrections(15):
            ca = (c.get("correct_address") or "").strip()
            if not ca:
                continue
            tr = (c.get("transcript") or "").strip()[:60]
            wrong = (c.get("ai_guess") or "").strip()
            line = f"- 聽到「{tr}」→ 正確上車地點是「{ca}」"
            if wrong and wrong != ca:
                line += f"（別再誤抽成「{wrong}」）"
            lines.append(line)
        if lines:
            corr_text = "\n以下是派車員過去的人工校正，遇到類似講法請比照修正：\n" + "\n".join(lines) + "\n"
    except Exception as e:
        print(f"[LLM][旁聽抽取] 校正範例載入失敗（不影響）: {e}")
    try:
        result = await client.chat.completions.create(
            model=LLM_MODEL,
            max_tokens=200,
            temperature=0,
            response_format={"type": "json_object"},
            messages=[{
                "role": "user",
                "content": (
                    f"你是花蓮計程車派車員。以下是一通叫車電話／無線電對話的逐句語音辨識"
                    f"（可能零散、含「喂」「嘟嘟」「知道了」「過去了」等雜訊與確認語）：\n"
                    f"「{conversation}」\n\n"
                    f"請從整段裡找出『乘客要上車的地點／地址』，回最完整的那一個"
                    f"（街道、門牌、社區、店家、地標、區域都接受）。\n"
                    f"若對得上下面熱門清單，用清單裡的正式名稱：\n{places_text}\n"
                    f"{corr_text}"
                    f"並評估你對這個地點的把握 confidence（0-100 整數：地址清楚完整=高；"
                    f"模糊、像在猜、只聽到片段、要靠上下文腦補=低）。\n"
                    f"只回覆 JSON：{{\"pickup\": \"地點\", \"confidence\": 數字}}；"
                    f"整段真的聽不出明確上車地點才回 {{\"pickup\": null, \"confidence\": 0}}。"
                )
            }]
        )
        _log_llm(result)
        raw = result.choices[0].message.content
        data = json.loads(raw)
        pickup = data.get("pickup")
        pickup = pickup.strip() if isinstance(pickup, str) else ""
        db_name = _resolve_db_landmark(pickup)
        if db_name:
            pickup = db_name
        pickup = pickup or None
        conf = data.get("confidence")
        try:
            conf = max(0, min(100, int(conf)))
        except (TypeError, ValueError):
            conf = None
        print(f"[LLM][旁聽抽取] pickup={pickup!r} conf={conf} from={conversation[:80]!r}")
        return pickup, conf
    except Exception as e:
        print(f"[LLM][旁聽抽取] error: {type(e).__name__}: {e}")
        return None, None


async def check_confirmation(speech_text: str) -> bool:
    if not speech_text.strip():
        return False

    result = await client.chat.completions.create(
        model=LLM_MODEL,
        max_tokens=5,
        temperature=0,
        messages=[{
            "role": "user",
            "content": (
                f"客戶說：「{speech_text}」\n"
                f"這是確認（對/是/好/沒錯/正確）還是否認（不是/錯了/不對/重來）？\n"
                f"只回覆 yes 或 no。"
            )
        }]
    )
    _log_llm(result)

    return "yes" in (result.choices[0].message.content or "").strip().lower()


class CallSession:
    def __init__(self, call_sid: str):
        self.call_sid = call_sid
        self.state = "ask_pickup"
        self.pickup: str | None = None
        self.destination: str | None = None
        self.retry_count = 0
        self.transcript: list[dict] = []
        self.pickup_partial = ""   # （保留欄位）
        self.pending = False       # （保留欄位）
        self.ask_number_count = 0  # 問了幾次門牌號
        self.awaiting_district = False  # 同名路：正在問「市區還是吉安」
        self.pending_addr = ""          # 同名路：客人第一次講的整句（之後判斷有沒有門牌號）
        self.pickup_road = ""           # 已確定的「區+路」前綴，之後接門牌號組成完整地址
        self._asked_district = False    # 這通有沒有問過區（用來標 cross_district）
        self.awaiting_remote_dest = False  # 偏遠聚落：正在問「要到哪裡」
        self.remote_pickup = ""            # 乾淨的偏遠聚落名（如「水璉」，不含「我的」）
        self.pending_pickup = ""           # 唸回確認中的地址（客人說「對」才真的建單）
        self.pending_cross = False         # 該地址是否跨區同名路（建單時標記給司機核對）

    async def process_input(self, speech_text: str) -> tuple[str, bool, dict | None]:
        """
        Returns (response_text, is_terminal, order_data).
        is_terminal=True means hang up after saying response_text.
        order_data is set when an order is successfully created.
        """
        self.transcript.append({"speaker": "customer", "text": speech_text})

        # 上車/目的地階段：先依讀音把聽錯的在地地名修正好，再往下判斷（確認階段「對/不對」不修）
        if self.state in ("ask_pickup", "ask_destination"):
            speech_text = fuzzy_fix(speech_text)

        if self.state == "ask_pickup":
            return await self._handle_pickup(speech_text)
        if self.state == "confirm_pickup":
            return await self._handle_pickup_confirm(speech_text)
        if self.state == "ask_destination":
            return await self._handle_destination(speech_text)
        if self.state == "confirm_order":
            return await self._handle_confirmation(speech_text)

        return "系統錯誤，請重新撥打。", True, None

    def _reset_pickup(self):
        """重新問上車地點：清掉之前累積的路/區/門牌狀態（retry_count 不清，用來收斂）。"""
        self.pickup_road = ""
        self.pickup_partial = ""
        self.ask_number_count = 0
        self.awaiting_district = False
        self._asked_district = False
        self.pending_addr = ""
        self.awaiting_remote_dest = False
        self.remote_pickup = ""

    def _dispatch_pickup(self, addr: str, cross_district: bool = False):
        # 路名驗證：路名不在資料庫（多半是聽錯，例：迎賓街）→ 不唸回、直接請客人再說一次
        if not _road_known(addr):
            self.retry_count += 1
            if self.retry_count >= 3:
                self.state = "failed"
                return self._say("不好意思，我這邊查不到這個地址，將由專人為您服務，請稍候。"), True, None
            self._reset_pickup()
            print(f"[PICKUP] 地址 {addr!r} 不在資料庫（疑似聽錯）→ 請客人再說一次")
            return self._say(f"不好意思，「{addr}」這個地址我查不到，麻煩您再說一次完整的上車地點？"), False, None
        self.pending_pickup = addr
        self.pending_cross = cross_district
        # 旁聽期：簡單地址（路+號）不唸回、直接建單，靠班長把關 → 快、不煩。
        # 但「巷／弄」這種複雜地址容易被聽錯 → 一定唸回讓客人確認/更正。
        # （_READBACK_CONFIRM=True 可額外把所有長尾地址也都唸回。）
        if _has_lane(addr) or (_READBACK_CONFIRM and not _is_trusted_pickup(addr)):
            self.state = "confirm_pickup"
            print(f"[PICKUP] 巷弄/長尾 → 唸回確認 {addr!r}")
            return self._say(f"跟您確認一下，{addr}，對嗎？"), False, None
        print(f"[PICKUP] 直接建單（不唸回）→ {addr!r}")
        return self._finalize_dispatch()

    def _finalize_dispatch(self):
        """客人確認地址後才真的建單。"""
        addr = self.pending_pickup
        self.pickup = addr
        self.state = "completed"
        self.pending = False
        order = {"pickup": addr, "destination": None, "transcript": self.transcript}
        if self.pending_cross:
            order["cross_district"] = True   # 跨區同名路：標記讓司機接單時再核對
        print(f"[PICKUP] 確認無誤 → 建單 {addr!r}")
        # 旁聽期：單會先進「待班長開報名」，還沒真的派出去，所以講「安排」不講「派車過去」
        return self._say(f"好的，{addr}，馬上為您安排，請稍候。"), True, order

    async def _handle_pickup_confirm(self, speech_text: str):
        """唸回地址後，客人回「對/不對」或「直接改報地址」。
        對→建單；改報地址→當更正重新解析；不對→重問。"""
        yn = _quick_yesno(speech_text)
        if yn is True:                       # 明確「對/沒錯」→ 建單
            return self._finalize_dispatch()
        # 不是明確確認，而客人直接又報了一條路（或聚落）→ 當「更正」重新解析，
        # 不要把這句當成「對」（先前的 bug：客人重報地址被 LLM 判成 yes，結果派了錯的半截地址）。
        fixed = fuzzy_fix(speech_text)
        if yn is None and (_road_token(fixed) or _detect_remote(fixed)):
            print(f"[PICKUP] 確認時客人改報地址 {fixed!r} → 重新解析")
            self._reset_pickup()
            self.state = "ask_pickup"
            return await self._handle_pickup(fixed)
        if yn is None:                       # 還是分不清 → 花一趟 LLM 判 yes/no
            yn = await check_confirmation(speech_text)
        if yn:
            return self._finalize_dispatch()
        # 否認、沒給新地址 → 重問
        self.retry_count += 1
        if self.retry_count >= 4:
            self.state = "failed"
            return self._say("不好意思，將由專人為您確認地址，請稍候。"), True, None
        self._reset_pickup()
        self.state = "ask_pickup"
        print(f"[PICKUP] 客人說地址不對 → 重問")
        return self._say("不好意思，麻煩您再講一次完整的上車地點？"), False, None

    def finalize_pending(self):
        """靜默 2 秒沒再講 → 用目前累積到的地址直接派車。stream_handler 計時後呼叫。"""
        if not (self.pending and _clean(self.pickup_partial)):
            return None
        print(f"[PICKUP] 2 秒靜默 → 用 {self.pickup_partial!r} 派車")
        return self._dispatch_pickup(_clean(self.pickup_partial))

    async def _handle_pickup(self, speech_text: str) -> tuple[str, bool, dict | None]:
        # ── A) 同名路：正在等客人回「市區/吉安」──────────────────────────
        if self.awaiting_district:
            dist = _parse_district(speech_text)
            if not dist:
                return self._say("不好意思，請問是市區還是吉安？"), False, None
            self.awaiting_district = False
            self.pickup_road = dist + self.pickup_road            # 例：吉安 + 中興路 / 吉安 + 中山路三段
            # 門牌可能在「答區那句」或第一句(pending_addr)；只取路(+段)後面的號碼，免得段重複（中山路三段三段）
            # allow_bare：Whisper 常把結尾「號」漏掉（如「中正路二十」），純數字也當門牌
            tail = _tail_after_road(speech_text, allow_bare=True) or _tail_after_road(self.pending_addr, allow_bare=True)
            if tail:
                return self._dispatch_pickup(_clean(self.pickup_road + tail), cross_district=True)
            # 還沒講到門牌 → 接著問門牌（這就是「先問區、再問門牌」）
            self.ask_number_count = 1
            return self._say(f"好的，{self.pickup_road}，請問門牌幾號？"), False, None

        # ── A2) 偏遠聚落：正在等客人回「要到哪裡」──────────────────────────
        if self.awaiting_remote_dest:
            self.awaiting_remote_dest = False
            dest = _norm_dest(speech_text)   # 「市區」常被聽成「四區」→ 先正規化再判斷/記錄
            if _dest_toward_city(dest):
                # 往市區/吉安 → 廣播 + 線上等司機接（用乾淨的聚落名）
                self.pickup = self.remote_pickup
                self.state = "completed"
                order = {"pickup": self.remote_pickup, "destination": _clean(dest),
                         "transcript": self.transcript, "remote": True, "_await_broadcast": True}
                print(f"[PICKUP] 偏遠 {self.remote_pickup!r} 往市區/吉安 → 廣播")
                return self._say("好的，我線上廣播中，請稍等一下。"), False, order
            # 目的地不是市區/吉安（當地短程或認不出）→ 婉拒
            self.state = "failed"
            print(f"[PICKUP] 偏遠 {self.remote_pickup!r} 目的地非市區/吉安 → 婉拒")
            return self._say("不好意思，這個區域目前我們沒有車過去，建議您另外找別的車行，謝謝您。"), True, None

        # ── B) 正在等客人回「門牌幾號」──────────────────────────────────
        if self.ask_number_count >= 1:
            # 客人回門牌時若又講了路名（例：「延平街85號」）→ 用這次的路(+段)（修正先前可能聽錯的）
            new_road = _road_token(speech_text)
            if new_road:
                dist = _district_in(speech_text) or _district_in(self.pickup_road)
                self.pickup_road = dist + _strip_district(_road_seg_token(speech_text))
                tail = _tail_after_road(speech_text, allow_bare=True)
                print(f"[PICKUP] 客人補講路名 → 改用 {self.pickup_road!r}")
            else:
                # 純數字也收（答「門牌幾號」常只講數字）；有巷/弄就連結構一起留，別把巷號當門牌號
                tail = _addr_tail(speech_text, allow_bare=True)
            if tail:
                addr = _clean(self.pickup_road + tail)   # 區+路(+段) + 尾段（巷/弄/號）
                print(f"[PICKUP] 門牌補齊 → {addr!r}")
                return self._dispatch_pickup(addr, cross_district=self._asked_district)
            self.ask_number_count += 1
            if self.ask_number_count >= 4:
                self.state = "failed"
                return self._say("不好意思，需要正確的門牌號碼才能派車，將由專人為您服務，請稍候。"), True, None
            return self._say("不好意思，請問門牌幾號？"), False, None

        # ── C) 第一次聽到上車地點 ──────────────────────────────────────
        combined = _strip_lead_filler(speech_text)   # 去開頭贅字（是／我在／喂…），免得污染路名

        # 偏遠聚落（壽豐/秀林那類）→ 先問目的地，往市區/吉安才派、否則請另找車行（用乾淨聚落名）
        remote = _detect_remote(combined)
        if remote:
            self.remote_pickup = remote          # 乾淨聚落名（不含「我的」等口語）
            self.awaiting_remote_dest = True
            print(f"[PICKUP] 偏遠 {remote!r} → 問目的地")
            return self._say(f"好的，{remote}。請問您要到哪裡？"), False, None

        # 太籠統（整個「花蓮/市區/某鄉鎮」，沒有具體點）→ 問清楚，絕不派整個花蓮
        if _is_too_vague(combined):
            self.retry_count += 1
            if self.retry_count >= 3:
                self.state = "failed"
                return self._say("很抱歉，我無法確認上車地點，將由司機協助您，請稍候。"), True, None
            return self._say("請問您在花蓮的哪一條路、幾號上車？"), False, None

        road = _road_token(combined)

        # 段→區規則（中正路/中山路…）：用「第幾段」決定區，不用問客人
        if road and not _has_district(combined):
            rdist = _resolve_road_district(road, combined)
            if rdist == "?":
                # 兩區都有（中山路三/四段）、客人沒指定 → 問（記住路+段）
                road_seg = _road_seg_token(combined)
                self.awaiting_district = True
                self._asked_district = True
                self.pickup_road = road_seg
                self.pending_addr = combined
                print(f"[PICKUP] 同名路 {road_seg!r}（段未定區）→ 先問市區/吉安")
                return self._say(f"好的，請問是市區還是吉安的{road_seg}？"), False, None
            if rdist in ("花蓮市", "吉安"):
                combined = rdist + combined            # 段已定區 → 補上區，當作客人講過，不用問
                self._asked_district = True
                print(f"[PICKUP] 段定區 {road!r} → {rdist}（{combined!r}）")

        # 舊同名路（無段規則，如中興路）+ 沒指定區 → 先問「市區還是吉安」
        if road and road in _ambiguous_roads and not _has_district(combined):
            self.awaiting_district = True
            self._asked_district = True
            self.pickup_road = road
            self.pending_addr = combined
            print(f"[PICKUP] 同名路 {road!r} → 先問市區/吉安")
            return self._say(f"好的，請問是市區還是吉安的{road}？"), False, None

        # 已完整（號/巷/弄/口/地標）→ 立刻唸回確認
        if _address_complete(combined):
            print(f"[FASTPATH] 完整地址 pickup={combined!r}")
            return self._dispatch_pickup(combined, cross_district=self._asked_district)

        # 有路名 → 看路名(+段)後面有沒有號碼（含 Whisper 把結尾「號」漏掉，如「稻香路三十」「林森路二十」）
        if road:
            raw_seg = _road_seg_token(combined)                       # 可能含區前綴（吉安中正路二段）
            self.pickup_road = _district_in(combined) + _strip_district(raw_seg)  # 區只算一次
            after = combined[combined.find(raw_seg) + len(raw_seg):] if raw_seg else combined
            tail = _addr_tail(after, allow_bare=True)
            if tail:
                addr = _clean(self.pickup_road + tail)
                print(f"[PICKUP] 路名後已有號碼（可能漏「號」）→ {addr!r}")
                return self._dispatch_pickup(addr, cross_district=self._asked_district)
            self.ask_number_count = 1
            print(f"[PICKUP] 只有路名 {self.pickup_road!r} → 問門牌")
            return self._say(f"好的，{self.pickup_road}，請問門牌幾號？"), False, None

        # 完全不像地址 → 問 LLM 正規化（但整個花蓮這種籠統的不收）
        normalized, confidence = await extract_place(speech_text)
        if confidence >= 0.5 and normalized and not _is_too_vague(normalized):
            norm = _clean(normalized)
            # 太短的半截（VAD 把「廣豐一街」切成「廣豐」之類）→ 不要當地址唸回，請客人講完整
            if len(norm) <= 2 and not _is_known_place(norm) and not _detect_remote(norm):
                self.retry_count += 1
                if self.retry_count >= 3:
                    self.state = "failed"
                    return self._say("很抱歉，我無法確認上車地點，將由司機協助您，請稍候。"), True, None
                print(f"[PICKUP] LLM 結果太單薄 {norm!r}（疑似被切斷）→ 請說完整")
                return self._say("不好意思，麻煩您講完整的路名和門牌號碼？"), False, None
            return self._dispatch_pickup(norm)

        self.retry_count += 1
        if self.retry_count >= 3:
            self.state = "failed"
            return self._say("很抱歉，我無法確認上車地點，將由司機協助您，請稍候。"), True, None
        return self._say("抱歉，請再說一次上車地點。"), False, None

    async def _handle_destination(self, speech_text: str) -> tuple[str, bool, dict | None]:
        normalized, confidence = await extract_place(speech_text)

        if confidence >= 0.5 and normalized:
            self.destination = normalized
            self.retry_count = 0
            self.state = "confirm_order"
            msg = f"我跟您確認，上車地點是{self.pickup}，目的地是{normalized}，現在要車，對嗎？"
            return self._say(msg), False, None

        self.retry_count += 1
        if self.retry_count >= 3:
            self.state = "failed"
            return self._say("很抱歉，我無法確認目的地，將由司機協助您，請稍候。"), True, None

        return self._say("抱歉，請再說一次目的地。"), False, None

    async def _handle_confirmation(self, speech_text: str) -> tuple[str, bool, dict | None]:
        confirmed = await check_confirmation(speech_text)

        if confirmed:
            self.state = "completed"
            order = {"pickup": self.pickup, "destination": self.destination, "transcript": self.transcript}
            return self._say("好的，已為您登記叫車。司機將盡快出發，請稍候。"), True, order

        self.pickup = None
        self.destination = None
        self.retry_count = 0
        self.state = "ask_pickup"
        return self._say("好的，我們重新確認。請問您在哪裡上車？"), False, None

    def _say(self, text: str) -> str:
        self.transcript.append({"speaker": "ai", "text": text})
        return text

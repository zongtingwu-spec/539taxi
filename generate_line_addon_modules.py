from pathlib import Path

from PIL import Image, ImageDraw, ImageFont


W, H = 1600, 3220
OUT = Path.home() / "Desktop" / "南昌車行_LINE叫車可選加值模組_大字版.png"

FONT_REG = "C:/Windows/Fonts/msjh.ttc"
FONT_BOLD = "C:/Windows/Fonts/msjhbd.ttc"


def font(size, bold=False):
    return ImageFont.truetype(FONT_BOLD if bold else FONT_REG, size=size)


F = {
    "tag": font(34, True),
    "title": font(70, True),
    "subtitle": font(38),
    "h2": font(44, True),
    "card_title": font(36, True),
    "body": font(31),
    "body_bold": font(31, True),
    "small": font(28),
    "small_bold": font(28, True),
    "price": font(40, True),
    "note": font(32, True),
}

COL = {
    "bg": (232, 244, 250),
    "card": (255, 255, 255),
    "navy": (18, 51, 84),
    "navy2": (49, 95, 145),
    "green": (16, 176, 95),
    "green_dark": (0, 139, 79),
    "teal": (0, 166, 150),
    "ink": (24, 45, 74),
    "muted": (70, 92, 118),
    "line": (205, 229, 246),
    "soft_blue": (235, 247, 255),
    "soft_green": (232, 250, 241),
    "soft_orange": (255, 247, 237),
    "orange": (224, 100, 22),
}

MODULES = [
    {
        "section": "A. 乘客叫車體驗",
        "subtotal": "可獨立選購",
        "items": [
            ("Google API 三件套", "+ NT$ 10,000", "定位 API、地址反查 API、距離 / 路線計算 API；降低地址誤會，支援後續 ETA 與就近派車。"),
            ("預約叫車", "+ NT$ 20,000", "乘客可選日期與時間。預約單進後台，可確認、取消或轉派。"),
            ("加價叫車", "+ NT$ 10,000", "乘客可加價，提高司機接單意願。金額會同步顯示。"),
            ("乘客叫車紀錄", "+ NT$ 3,000", "保存近期叫車與常用地址，方便客服查詢與營運分析。"),
            ("簡易後台查詢", "+ NT$ 3,000", "可依電話、乘客、時間與狀態查詢叫車紀錄。"),
        ],
    },
    {
        "section": "B. 乘客管理與風控",
        "subtotal": "可分批導入",
        "items": [
            ("司機評價系統", "+ NT$ 10,000", "乘客完成行程後可評分，作為服務品質管理資料。"),
            ("黑名單：全公司", "+ NT$ 10,000", "對常放鳥或高風險乘客建立提醒，降低空趟與糾紛。"),
            ("黑名單：單一司機", "+ NT$ 20,000", "支援特定司機避開特定乘客，降低現場衝突。"),
            ("集點 + 優惠券系統", "另估", "可做活動券、里程集點或熟客經營，依規則另估。"),
        ],
    },
    {
        "section": "C. 智慧派遣與通知",
        "subtotal": "需搭配定位/API",
        "items": [
            ("最近空車指派", "+ NT$ 30,000", "依司機位置與距離排序，提高接單效率。"),
            ("司機定位 / ETA / 通知", "另案規劃", "乘客可看司機位置、預估時間與快到提醒。"),
            ("AI / 自動回電", "另估", "送單失敗或無司機接單時，可自動回撥乘客確認。"),
        ],
    },
]


img = Image.new("RGB", (W, H), COL["bg"])
draw = ImageDraw.Draw(img)


def rounded(xy, radius, fill, outline=None, width=1):
    draw.rounded_rectangle(xy, radius=radius, fill=fill, outline=outline, width=width)


def text_size(text, fnt):
    box = draw.textbbox((0, 0), text, font=fnt)
    return box[2] - box[0], box[3] - box[1]


def put(x, y, text, fnt, fill=COL["ink"], anchor=None):
    draw.text((x, y), text, font=fnt, fill=fill, anchor=anchor)


def wrap(text, fnt, max_w):
    lines = []
    cur = ""
    for ch in str(text):
        test = cur + ch
        if text_size(test, fnt)[0] <= max_w:
            cur = test
        else:
            if cur:
                lines.append(cur)
            cur = ch
    if cur:
        lines.append(cur)
    return lines


def paragraph(x, y, text, fnt, max_w, fill=COL["muted"], line_gap=7, max_lines=None):
    lines = wrap(text, fnt, max_w)
    if max_lines and len(lines) > max_lines:
        lines = lines[:max_lines]
        while lines[-1] and text_size(lines[-1] + "...", fnt)[0] > max_w:
            lines[-1] = lines[-1][:-1]
        lines[-1] += "..."
    for line in lines:
        put(x, y, line, fnt, fill)
        y += fnt.size + line_gap
    return y


def price_color(price):
    return COL["orange"] if "另" in price else COL["green_dark"]


# Outer card
M = 58
rounded((M, 50, W - M, H - 55), 44, COL["card"], outline=(206, 228, 240), width=2)

# Header
HEADER_H = 370
rounded((M, 50, W - M, 50 + HEADER_H), 44, COL["navy"])
draw.rectangle((M, 50 + 200, W - M, 50 + HEADER_H), fill=COL["navy"])
rounded((100, 88, 316, 146), 29, COL["navy2"])
put(208, 117, "南昌車行", F["tag"], (238, 248, 255), "mm")
put(W - 126, 116, "選配", F["tag"], (231, 242, 255), "mm")
put(100, 202, "LINE 叫車可選加值模組", F["title"], (255, 255, 255))
put(102, 286, "不含於第一階段報價，可依車行需求分批導入", F["subtitle"], (214, 230, 246))

# Green value strip
y = 430
rounded((82, y, W - 82, y + 92), 32, COL["green"])
put(126, y + 25, "加值模組可獨立選購", F["h2"], (255, 255, 255))
put(W - 118, y + 25, "先上線，再升級", F["h2"], (255, 255, 255), "ra")

y += 118
rounded((82, y, W - 82, y + 152), 30, COL["soft_green"], outline=(127, 219, 172), width=3)
put(118, y + 30, "建議優先導入", F["card_title"], COL["green_dark"])
paragraph(
    118,
    y + 82,
    "第一階段先完成 LINE 叫車與乘客回撥。後續若要提高地址準度、成交率與排程能力，建議優先加購 Google API、預約叫車與加價叫車。",
    F["body"],
    W - 236,
    COL["green_dark"],
    7,
    max_lines=2,
)
y += 198


def section_header(y, title, subtotal):
    rounded((82, y, W - 82, y + 76), 24, (238, 248, 255), outline=COL["line"], width=3)
    rounded((104, y + 18, 124, y + 58), 10, COL["green"])
    put(154, y + 16, title, F["h2"], COL["ink"])
    put(W - 116, y + 21, subtotal, F["body_bold"], COL["green_dark"], "ra")
    return y + 98


def module_card(x, y, w, h, title, price, desc, highlight=False):
    fill = COL["soft_green"] if highlight else (252, 254, 255)
    outline = (133, 224, 179) if highlight else COL["line"]
    rounded((x, y, x + w, y + h), 22, fill, outline=outline, width=3)
    put(x + 26, y + 24, title, F["card_title"], COL["ink"])
    put(x + w - 26, y + 24, price, F["price"], price_color(price), "ra")
    paragraph(x + 26, y + 78, desc, F["small"], w - 52, COL["muted"], 9, max_lines=2)


card_gap = 24
card_w = (W - 164 - card_gap) // 2
card_h = 188

for s_idx, section in enumerate(MODULES):
    y = section_header(y, section["section"], section["subtotal"])
    items = section["items"]
    for idx, (title, price, desc) in enumerate(items):
        x = 82 + (idx % 2) * (card_w + card_gap)
        yy = y + (idx // 2) * (card_h + 16)
        module_card(x, yy, card_w, card_h, title, price, desc, highlight=(title in ("Google API 三件套", "預約叫車", "加價叫車")))
    rows = (len(items) + 1) // 2
    y += rows * card_h + (rows - 1) * 22 + 56

# Notes
note_h = 162
rounded((82, y, W - 82, y + note_h), 30, COL["soft_orange"], outline=(244, 181, 118), width=3)
put(118, y + 34, "注意事項", F["note"], COL["orange"])
paragraph(
    280,
    y + 34,
    "以上為可選加值功能，不列入第一階段導入價。第三方服務費、Google API 實際用量、簡訊、電話語音、雲端運算與金流費用依實際帳單另計。",
    F["body"],
    W - 390,
    (110, 75, 42),
    8,
    max_lines=2,
)
y += note_h + 40

rounded((82, y, W - 82, y + 146), 30, (244, 251, 247), outline=(139, 220, 178), width=3)
put(118, y + 31, "建議優先組合", F["note"], COL["green_dark"])
put(118, y + 88, "Google API + 預約叫車 + 加價叫車 + 乘客紀錄/查詢", F["body_bold"], COL["ink"])
put(W - 118, y + 72, "NT$ 46,000", font(54, True), COL["green_dark"], "ra")

# Footer
footer_y = H - 144
draw.line((95, footer_y - 28, W - 95, footer_y - 28), fill=(212, 229, 240), width=2)
rounded((92, footer_y, W - 92, footer_y + 62), 28, COL["green"])
put(W // 2, footer_y + 31, "可選加值模組：Google API、預約叫車、加價叫車、乘客紀錄、風控、智慧派遣", F["tag"], (255, 255, 255), "mm")

img.save(OUT, quality=95)
print(OUT)

from PIL import Image, ImageDraw, ImageFont


W, H = 1080, 1920
OUT = "南昌LINE叫車_MVP報價圖文.png"

FONT_REG = "C:/Windows/Fonts/msjh.ttc"
FONT_BOLD = "C:/Windows/Fonts/msjhbd.ttc"


def font(size, weight="regular"):
    return ImageFont.truetype(FONT_BOLD if weight == "bold" else FONT_REG, size=size)


F = {
    "eyebrow": font(22, "bold"),
    "h1": font(52, "bold"),
    "h2": font(31, "bold"),
    "price": font(84, "bold"),
    "price_small": font(30, "bold"),
    "body": font(24),
    "body_bold": font(24, "bold"),
    "small": font(20),
    "small_bold": font(20, "bold"),
    "tiny": font(17),
}

COL = {
    "bg1": (232, 248, 240),
    "bg2": (237, 244, 255),
    "green": (6, 199, 85),
    "green_dark": (4, 128, 67),
    "navy": (21, 45, 78),
    "blue": (42, 111, 201),
    "ink": (27, 39, 59),
    "muted": (96, 112, 132),
    "line": (221, 230, 240),
    "card": (255, 255, 255),
    "soft_green": (230, 250, 239),
    "soft_blue": (234, 243, 255),
    "soft_orange": (255, 246, 235),
    "orange": (216, 101, 28),
    "red": (194, 55, 48),
    "gray": (245, 248, 252),
}


img = Image.new("RGB", (W, H), COL["bg2"])
draw = ImageDraw.Draw(img)


def lerp(a, b, t):
    return int(a + (b - a) * t)


for y in range(H):
    t = y / H
    r = lerp(COL["bg1"][0], COL["bg2"][0], t)
    g = lerp(COL["bg1"][1], COL["bg2"][1], t)
    b = lerp(COL["bg1"][2], COL["bg2"][2], t)
    draw.line([(0, y), (W, y)], fill=(r, g, b))


def rounded(xy, r, fill, outline=None, width=1):
    draw.rounded_rectangle(xy, radius=r, fill=fill, outline=outline, width=width)


def text_size(text, fnt):
    box = draw.textbbox((0, 0), text, font=fnt)
    return box[2] - box[0], box[3] - box[1]


def put(x, y, text, fnt, fill=COL["ink"], anchor=None):
    draw.text((x, y), text, font=fnt, fill=fill, anchor=anchor)


def draw_check(cx, cy, color=(255, 255, 255), width=5):
    draw.line([(cx - 8, cy), (cx - 2, cy + 7), (cx + 11, cy - 10)], fill=color, width=width, joint="curve")


def wrap(text, fnt, max_w):
    lines = []
    current = ""
    for ch in text:
        test = current + ch
        if text_size(test, fnt)[0] <= max_w:
            current = test
        else:
            if current:
                lines.append(current)
            current = ch
    if current:
        lines.append(current)
    return lines


def paragraph(x, y, text, fnt, max_w, fill=COL["ink"], line_gap=8):
    for line in wrap(text, fnt, max_w):
        put(x, y, line, fnt, fill)
        y += fnt.size + line_gap
    return y


def bullet_line(x, y, title, detail, color=COL["green_dark"]):
    rounded((x, y + 2, x + 22, y + 24), 11, color)
    put(x + 11, y + 13, "✓", F["tiny"], (255, 255, 255), "mm")
    put(x + 34, y, title, F["small_bold"], COL["ink"])
    if detail:
        paragraph(x + 34, y + 29, detail, F["tiny"], 390, COL["muted"], 4)


def section_label(x, y, text, fill=COL["green_dark"]):
    rounded((x, y, x + 14, y + 34), 7, fill)
    put(x + 28, y - 2, text, F["h2"], COL["navy"])


# Main white card
M = 54
rounded((M, 48, W - M, H - 60), 38, COL["card"], outline=(214, 228, 238), width=2)

# Header
rounded((M, 48, W - M, 372), 38, COL["navy"])
draw.rectangle((M, 260, W - M, 372), fill=COL["navy"])
rounded((82, 78, 238, 116), 19, (255, 255, 255, 34) if False else (48, 80, 123))
put(160, 96, "南昌車行", F["eyebrow"], (220, 246, 230), "mm")
put(82, 135, "LINE 叫車 MVP", F["h1"], (255, 255, 255))
put(82, 203, "第一階段：能綁定、能定位、能送進派遣系統", F["body"], (209, 227, 247))

rounded((82, 270, W - 82, 340), 22, (12, 168, 83))
put(115, 293, "導入優惠價", F["body_bold"], (226, 255, 239))
put(W - 108, 304, "NT$ 98,000", F["price_small"], (255, 255, 255), "rm")

# Core MVP section
y = 414
section_label(82, y, "MVP 必要功能")
y += 54
core_cards = [
    ("LINE / LIFF 設定", "基本資料、LIFF App、Webhook、回呼網址、正式網址、網域 / SSL、部署環境。"),
    ("身分與電話綁定", "LINE 使用者 ID、首次姓名電話建檔、電話保存、下次叫車自動帶入。"),
    ("定位叫車流程", "敬老/愛心卡、現金、上車點定位、地址反查、地址確認、確認 / 取消。"),
    ("派遣系統串接", "送單到派遣系統、成功 / 失敗判斷、等待派車、無司機提示、車牌顯示。"),
]
cx, cy = 82, y
card_w, card_h, gap = 434, 164, 22
for i, (t, d) in enumerate(core_cards):
    x = cx + (i % 2) * (card_w + gap)
    yy = cy + (i // 2) * (card_h + gap)
    rounded((x, yy, x + card_w, yy + card_h), 24, COL["gray"], outline=(218, 229, 241), width=2)
    rounded((x + 22, yy + 22, x + 54, yy + 54), 16, COL["green"])
    draw_check(x + 38, yy + 39)
    put(x + 70, yy + 22, t, F["body_bold"], COL["navy"])
    paragraph(x + 22, yy + 70, d, F["small"], card_w - 44, COL["muted"], 5)

y = cy + 2 * card_h + gap + 34
rounded((82, y, W - 82, y + 88), 22, COL["soft_green"], outline=(160, 224, 189), width=2)
put(112, y + 23, "免費贈送", F["body_bold"], COL["green_dark"])
paragraph(248, y + 22, "視覺調整、隱私 / 資料使用提示、LINE 內建瀏覽器測試、送單失敗人工客服提示、避免重複送單處理。", F["small"], 690, COL["green_dark"], 5)

# Addons
y += 130
section_label(82, y, "加值模組")
y += 54
addons = [
    ("加價叫車", "+10,000"),
    ("叫車紀錄", "+10,000"),
    ("簡易後台查詢", "+20,000"),
    ("司機評價系統", "+10,000"),
    ("黑名單：全公司", "+10,000"),
    ("黑名單：單一司機", "+20,000"),
    ("最近空車指派", "+30,000 + API / 運算費另計"),
    ("司機端接單流程調整", "+30,000"),
    ("集點 + 優惠券系統", "另估"),
    ("AI / 自動回電", "另估"),
    ("司機即時定位 / ETA / 快到通知", "另案規劃"),
]
row_h = 54
for idx, (name, price) in enumerate(addons):
    x = 82 if idx % 2 == 0 else 556
    yy = y + (idx // 2) * (row_h + 12)
    w = 442 if idx % 2 == 0 else 442
    fill = COL["soft_orange"] if "另" in price or "API" in price else (247, 251, 255)
    outline = (244, 199, 154) if fill == COL["soft_orange"] else (218, 229, 241)
    rounded((x, yy, x + w, yy + row_h), 18, fill, outline=outline, width=2)
    put(x + 22, yy + 15, name, F["small_bold"], COL["ink"])
    put(x + w - 22, yy + 15, price, F["small_bold"], COL["orange"] if fill == COL["soft_orange"] else COL["blue"], "ra")

y = y + 6 * (row_h + 12) + 24

# Driver location / smart dispatch note
rounded((82, y, W - 82, y + 202), 24, (253, 250, 246), outline=(245, 203, 160), width=2)
put(112, y + 24, "第二階段提醒：司機定位與智慧派遣是大工程", F["body_bold"], COL["orange"])
paragraph(
    112,
    y + 66,
    "若要讓乘客在 LINE 內看到司機即時位置、預估多久到、抵達前自動傳 LINE 或 AI 電話提醒下樓，需確認司機端定位更新、任務綁定、地圖顯示、ETA 計算與通知機制。相關 API、路線、語音或雲端運算服務費依實際帳單另計。",
    F["small"],
    W - 224,
    (120, 72, 35),
    6,
)

y += 236
rounded((82, y, W - 82, y + 114), 22, (244, 247, 252), outline=(218, 229, 241), width=2)
put(112, y + 22, "第三方費用不含於本報價", F["body_bold"], COL["navy"])
paragraph(
    112,
    y + 60,
    "LINE 官方帳號認證 / 月費、網域、主機、Google API、簡訊、電話語音與其他第三方服務，依公司帳號或實際帳單另計。",
    F["small"],
    W - 224,
    COL["muted"],
    5,
)

put(W // 2, H - 98, "建議：第一階段先做 MVP，後續加值模組可分批導入", F["small_bold"], COL["green_dark"], "mm")

img.save(OUT, quality=95)
print(OUT)

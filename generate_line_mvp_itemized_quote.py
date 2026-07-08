from PIL import Image, ImageDraw, ImageFont


OUT = "南昌LINE叫車_第一階段細項報價.png"
W, H = 1240, 4040

FONT_REG = "C:/Windows/Fonts/msjh.ttc"
FONT_BOLD = "C:/Windows/Fonts/msjhbd.ttc"


def font(size, bold=False):
    return ImageFont.truetype(FONT_BOLD if bold else FONT_REG, size=size)


F = {
    "tag": font(28, True),
    "title": font(64, True),
    "subtitle": font(32),
    "price": font(72, True),
    "h2": font(42, True),
    "body": font(32),
    "body_bold": font(32, True),
    "small": font(28),
    "small_bold": font(28, True),
    "tiny": font(23),
}

COL = {
    "bg_top": (231, 249, 240),
    "bg_bottom": (233, 242, 255),
    "navy": (18, 43, 76),
    "blue": (42, 107, 196),
    "green": (6, 199, 85),
    "green_dark": (0, 132, 71),
    "ink": (28, 42, 65),
    "muted": (88, 108, 132),
    "line": (218, 229, 242),
    "soft": (247, 250, 254),
    "soft_green": (228, 250, 239),
    "soft_orange": (255, 247, 237),
    "orange": (219, 103, 25),
    "white": (255, 255, 255),
}


items = [
    ("前置設定", "協助設定 LINE 基本資料", "2,000"),
    ("前置設定", "建立 LIFF App 並綁定正式網址", "3,000"),
    ("前置設定", "設定 Webhook / Callback URL / 權限", "3,000"),
    ("前置設定", "協助設定網域、DNS、SSL 憑證", "3,000"),
    ("前置設定", "正式主機部署環境設定", "3,000"),
    ("前置設定", "LINE 入口連結 / 圖文選單設定", "3,000"),
    ("品牌設定", "LINE 頭貼 / 叫車入口圖示簡修", "2,000"),
    ("視覺", "南昌車行 LINE 叫車頁視覺調整", "免費贈送"),
    ("身分綁定", "LINE 使用者 ID 綁定", "7,000"),
    ("身分綁定", "第一次使用填寫姓名 / 電話", "5,000"),
    ("身分綁定", "客戶電話資料儲存", "3,000"),
    ("身分綁定", "下次叫車自動帶入客戶資料", "2,000"),
    ("身分綁定", "隱私 / 資料使用同意提示", "免費贈送"),
    ("叫車流程", "敬老 / 愛心卡、現金叫車選擇", "免費贈送"),
    ("叫車流程", "上車點定位 + GPS 經緯度轉地址", "15,000"),
    ("叫車流程", "顯示上車地址確認畫面", "免費贈送"),
    ("叫車流程", "確認叫車 / 取消叫車流程", "3,000"),
    ("訂單狀態", "基本訂單狀態顯示", "5,000"),
    ("訂單狀態", "派車成功顯示車牌", "5,000"),
    ("派遣串接", "派遣系統 API 欄位格式整理", "5,000"),
    ("派遣串接", "將 LINE 叫車資料送入派遣系統", "15,000"),
    ("派遣串接", "派遣系統回傳成功 / 失敗判斷", "5,000"),
    ("派遣串接", "無司機接單回傳訊息", "10,000"),
    ("派遣串接", "送單失敗時顯示人工客服提示", "免費贈送"),
    ("派遣串接", "避免重複送單處理", "免費贈送"),
    ("紀錄", "API 錯誤紀錄", "2,000"),
    ("測試", "LINE 內建瀏覽器測試", "免費贈送"),
    ("上線交付", "正式環境上線測試", "3,000"),
    ("上線交付", "操作說明與設定資料整理", "2,000"),
    ("上線交付", "上線前驗收與小幅調整", "4,000"),
]


img = Image.new("RGB", (W, H), COL["bg_bottom"])
draw = ImageDraw.Draw(img)


def mix(a, b, t):
    return tuple(int(a[i] + (b[i] - a[i]) * t) for i in range(3))


for y in range(H):
    draw.line([(0, y), (W, y)], fill=mix(COL["bg_top"], COL["bg_bottom"], y / H))


def rounded(xy, r, fill, outline=None, width=1):
    draw.rounded_rectangle(xy, radius=r, fill=fill, outline=outline, width=width)


def text_size(text, fnt):
    box = draw.textbbox((0, 0), text, font=fnt)
    return box[2] - box[0], box[3] - box[1]


def put(x, y, text, fnt, fill=COL["ink"], anchor=None):
    draw.text((x, y), text, font=fnt, fill=fill, anchor=anchor)


def fit_text(text, fnt, max_w):
    if text_size(text, fnt)[0] <= max_w:
        return text
    out = ""
    for ch in text:
        if text_size(out + ch + "...", fnt)[0] > max_w:
            return out + "..."
        out += ch
    return out


def price_value(price):
    return int(price.replace(",", "")) if price[0].isdigit() else 0


total = sum(price_value(price) for _, _, price in items)

M = 56
CARD_X1, CARD_Y1, CARD_X2, CARD_Y2 = M, 48, W - M, H - 58
rounded((CARD_X1, CARD_Y1, CARD_X2, CARD_Y2), 42, COL["white"], outline=(210, 226, 240), width=2)

# Header
HEADER_H = 380
rounded((CARD_X1, CARD_Y1, CARD_X2, CARD_Y1 + HEADER_H), 42, COL["navy"])
draw.rectangle((CARD_X1, CARD_Y1 + 230, CARD_X2, CARD_Y1 + HEADER_H), fill=COL["navy"])
rounded((96, 90, 292, 138), 24, (48, 82, 126))
put(194, 114, "南昌車行", F["tag"], (229, 246, 236), "mm")
put(96, 170, "LINE 叫車 MVP", F["title"], COL["white"])
put(98, 250, "第一階段細項報價｜必要功能拆項", F["subtitle"], (213, 229, 247))

rounded((618, 124, 1110, 284), 34, COL["green"])
put(864, 158, "細項合計", F["body_bold"], (230, 255, 240), "mm")
put(864, 228, f"NT$ {total:,}", F["price"], COL["white"], "mm")

# Intro
y = CARD_Y1 + HEADER_H + 44
rounded((96, y, 1144, y + 112), 28, COL["soft_green"], outline=(147, 225, 183), width=2)
put(124, y + 34, "說明", F["body_bold"], COL["green_dark"])
put(222, y + 34, "讓客人能從 LINE 綁定電話、定位叫車，並送入現有派遣系統。", F["body"], COL["green_dark"])

y += 164
put(96, y, "功能明細", F["h2"], COL["navy"])
rounded((96, y + 62, 1144, y + 130), 18, (232, 239, 248), outline=(205, 219, 234), width=1)
put(128, y + 80, "分類", F["small_bold"], COL["navy"])
put(328, y + 80, "第一階段細項", F["small_bold"], COL["navy"])
put(1108, y + 80, "費用", F["small_bold"], COL["navy"], "ra")
y += 144

row_h = 78
cat_colors = {
    "前置設定": (224, 242, 255),
    "品牌設定": (234, 246, 236),
    "視覺": (234, 246, 236),
    "身分綁定": (235, 242, 255),
    "叫車流程": (232, 249, 239),
    "訂單狀態": (255, 246, 232),
    "派遣串接": (238, 242, 255),
    "紀錄": (247, 250, 254),
    "測試": (247, 250, 254),
    "上線交付": (247, 250, 254),
}

for idx, (cat, name, price) in enumerate(items):
    fill = (252, 254, 255) if idx % 2 == 0 else (247, 250, 254)
    rounded((96, y, 1144, y + row_h), 16, fill, outline=COL["line"], width=1)
    tag_fill = cat_colors.get(cat, COL["soft"])
    rounded((116, y + 18, 284, y + 60), 21, tag_fill)
    put(200, y + 28, cat, F["tiny"], COL["navy"], "ma")
    put(318, y + 21, fit_text(name, F["small_bold"], 600), F["small_bold"], COL["ink"])
    if price == "免費贈送":
        rounded((984, y + 18, 1122, y + 60), 21, COL["soft_green"], outline=(167, 227, 194), width=1)
        put(1053, y + 28, price, F["tiny"], COL["green_dark"], "ma")
    else:
        put(1110, y + 20, price, F["small_bold"], COL["blue"], "ra")
    y += row_h + 10

# Total block
y += 18
rounded((96, y, 1144, y + 160), 30, COL["navy"])
put(130, y + 32, "第一階段細項合計", F["h2"], COL["white"])
put(1110, y + 36, f"NT$ {total:,}", F["price"], COL["white"], "ra")
put(130, y + 100, "以上為功能開發與上線導入費用，第三方服務費另計。", F["small"], (213, 229, 247))

y += 198
rounded((96, y, 1144, y + 178), 28, COL["soft_orange"], outline=(245, 193, 137), width=2)
put(124, y + 28, "第三方費用不含於本報價", F["body_bold"], COL["orange"])
put(124, y + 82, "LINE 官方帳號認證 / 月費、網域、主機、Google API、簡訊、電話語音等，", F["small"], (119, 75, 36))
put(124, y + 120, "依公司帳號或實際帳單另計。", F["small"], (119, 75, 36))

put(W // 2, H - 104, "第一階段先完成可用 MVP，後續加值模組可分批導入", F["body_bold"], COL["green_dark"], "mm")

img.save(OUT, quality=95)
print(OUT)

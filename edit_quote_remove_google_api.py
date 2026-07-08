from pathlib import Path

from PIL import Image, ImageDraw, ImageFont


DESKTOP = Path.home() / "Desktop"
PAGE1 = DESKTOP / "南昌車行_LINE叫車細項報價_乘客回撥版_第1頁.png"
PAGE2 = DESKTOP / "南昌車行_LINE叫車細項報價_乘客回撥版_第2頁.png"

OUT1 = DESKTOP / "南昌車行_LINE叫車細項報價_乘客回撥版_第1頁_98000版.png"
OUT2 = DESKTOP / "南昌車行_LINE叫車細項報價_乘客回撥版_第2頁_98000版.png"

FONT_REG = "C:/Windows/Fonts/msjh.ttc"
FONT_BOLD = "C:/Windows/Fonts/msjhbd.ttc"


def font(size: int, bold: bool = False):
    return ImageFont.truetype(FONT_BOLD if bold else FONT_REG, size=size)


def rounded(draw, xy, radius, fill, outline=None, width=1):
    draw.rounded_rectangle(xy, radius=radius, fill=fill, outline=outline, width=width)


def put(draw, xy, text, fnt, fill, anchor=None):
    draw.text(xy, text, font=fnt, fill=fill, anchor=anchor)


def edit_page1():
    im = Image.open(PAGE1).convert("RGB")
    w, h = im.size
    bg = im.getpixel((20, 20))
    white = (255, 255, 255)

    # Remove the optional Google API block by closing the gap:
    # keep content above the block, move A~C sections up, then rebuild the
    # bottom white area and footer.
    cut_top = 535
    cut_bottom = 790
    footer_top = 2145
    footer_h = h - footer_top

    top = im.crop((0, 0, w, cut_top))
    middle = im.crop((0, cut_bottom, w, footer_top))
    footer = im.crop((0, footer_top, w, h))

    new = Image.new("RGB", (w, h), bg)
    new.paste(top, (0, 0))
    new.paste(middle, (0, cut_top + 16))

    d = ImageDraw.Draw(new)
    navy = im.getpixel((760, 245))
    green = (16, 176, 95)
    white = (255, 255, 255)

    # Header subtitle no longer mentions Google API.
    d.rectangle((96, 236, 735, 286), fill=navy)
    put(d, (104, 242), "方案總覽、A～C 細項", font(29), (215, 229, 246))

    # Restore the white card body below the shifted content.
    body_y = cut_top + 16 + middle.height
    rounded(d, (58, body_y - 10, w - 58, h - 58), 0, white)
    # Keep the original footer position so the page still matches page 2.
    new.paste(footer, (0, footer_top))
    # Footer text no longer mentions Google API.
    d = ImageDraw.Draw(new)
    d.rounded_rectangle((92, 2188, 1508, 2248), radius=26, fill=green)
    put(d, (800, 2218), "第 1 頁：LINE 機器人、叫車與後台串接", font(28, True), white, "mm")
    # Remove the large blank area left after deleting the Google API section.
    blank_top = 1648
    blank_bottom = 2110
    compact_h = h - (blank_bottom - blank_top)
    compact = Image.new("RGB", (w, compact_h), bg)
    compact.paste(new.crop((0, 0, w, blank_top)), (0, 0))
    compact.paste(new.crop((0, blank_bottom, w, h)), (0, blank_top))
    compact.save(OUT1, quality=95)


def edit_page2():
    im = Image.open(PAGE2).convert("RGB")
    d = ImageDraw.Draw(im)

    navy = (18, 51, 84)
    green = (16, 176, 95)
    green_dark = (0, 139, 79)
    soft_green = (245, 253, 249)
    line_green = (137, 220, 178)
    white = (255, 255, 255)

    # Third-party fee note no longer lists Google API usage.
    d.rectangle((110, 1567, 1486, 1618), fill=(235, 247, 255))
    put(
        d,
        (116, 1574),
        "LINE 官方帳號認證 / 月費、網域、主機、簡訊、電話語音、AI 模型、雲端運算與其他第三方服務，依官方帳號或實際使用量另計。",
        font(20, True),
        (61, 83, 106),
    )

    # Clean the original summary card and rebuild it without Google API.
    x1, y1, x2, y2 = 82, 1652, 1518, 1988
    rounded(d, (x1, y1, x2, y2), 32, soft_green, outline=line_green, width=3)

    put(d, (112, y1 + 42), "報價總結", font(34, True), navy)
    put(d, (112, y1 + 100), "標準建置價 A～F", font(27), (82, 106, 132))
    put(d, (x2 - 34, y1 + 96), "NT$ 145,000", font(31, True), navy, "ra")

    put(d, (112, y1 + 158), "首波合作導入價 A～F", font(29, True), green_dark)
    put(d, (x2 - 34, y1 + 153), "NT$ 98,000", font(42, True), green, "ra")

    # Final green bar: only 98,000.
    bar_y1, bar_y2 = y1 + 218, y1 + 302
    rounded(d, (100, bar_y1, x2 - 18, bar_y2), 24, green)
    put(d, (132, bar_y1 + 25), "第一階段導入金額", font(31, True), white)
    put(d, (x2 - 50, bar_y1 + 15), "NT$ 98,000", font(50, True), white, "ra")

    im.save(OUT2, quality=95)


if __name__ == "__main__":
    edit_page1()
    edit_page2()
    print(OUT1)
    print(OUT2)

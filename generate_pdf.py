"""
Convert markdown specs to beautifully-laid-out PDFs.

Pipeline: markdown -> HTML (with full CSS) -> Microsoft Edge headless -> PDF

Why this approach:
- Browser engines (Chrome / Edge) are the gold standard for PDF rendering.
- Full CSS support including `break-inside: avoid`, page numbering, etc.
- Perfect Chinese font handling out of the box.
- No fighting flow-based engines like ReportLab.
"""
import os
import re
import subprocess
import sys
import tempfile
import urllib.parse
import markdown

# ───────────────────────────────────────────────────────────────
# Browser detection
# ───────────────────────────────────────────────────────────────
EDGE_CANDIDATES = [
    r"C:\Program Files (x86)\Microsoft\Edge\Application\msedge.exe",
    r"C:\Program Files\Microsoft\Edge\Application\msedge.exe",
]
CHROME_CANDIDATES = [
    r"C:\Program Files\Google\Chrome\Application\chrome.exe",
    r"C:\Program Files (x86)\Google\Chrome\Application\chrome.exe",
]

def find_browser():
    for p in EDGE_CANDIDATES + CHROME_CANDIDATES:
        if os.path.exists(p):
            return p
    raise RuntimeError("Cannot find Edge or Chrome.")

BROWSER = find_browser()
print(f"Browser: {BROWSER}")


# ───────────────────────────────────────────────────────────────
# CSS — modern, print-optimized
# ───────────────────────────────────────────────────────────────
CSS_TEMPLATE = """
@page {
    size: A4;
    margin: 22mm 18mm 22mm 22mm;
    @top-left { content: "{HEADER_LABEL}"; color: #fff; font-family: 'Microsoft YaHei', sans-serif; font-size: 9pt; font-weight: 600; }
    @top-right { content: "2026-05-23"; color: #fff; font-family: 'Microsoft YaHei', sans-serif; font-size: 8pt; }
    @bottom-left { content: "南昌車行  ·  AI 派車系統開發專案"; color: #64748b; font-family: 'Microsoft YaHei', sans-serif; font-size: 8pt; }
    @bottom-right { content: counter(page); color: #fff; background: #1e3a8a; padding: 2pt 6pt; border-radius: 100pt; font-family: 'Microsoft YaHei', sans-serif; font-size: 9pt; font-weight: 700; }
    background: linear-gradient(to bottom, #1e3a8a 0 8mm, transparent 8mm);
}
@page :first {
    margin: 0;
    @top-left { content: none; }
    @top-right { content: none; }
    @bottom-left { content: none; }
    @bottom-right { content: none; }
    background: none;
}

* { box-sizing: border-box; }

html, body {
    font-family: 'Microsoft YaHei', 'PingFang TC', 'Heiti TC', sans-serif;
    font-size: 10pt;
    line-height: 1.6;
    color: #0f172a;
    margin: 0;
    padding: 0;
}

/* ─── Cover page ─── */
.cover {
    page-break-after: always;
    height: 100vh;
    background: linear-gradient(135deg, #1e3a8a 0%, #3b82f6 100%);
    color: #fff;
    padding: 30mm 20mm;
    position: relative;
    overflow: hidden;
}
.cover::before {
    content: '';
    position: absolute;
    top: -20mm; right: -20mm;
    width: 80mm; height: 80mm;
    background: rgba(6, 182, 212, 0.3);
    border-radius: 50%;
}
.cover::after {
    content: '';
    position: absolute;
    top: 10mm; right: 10mm;
    width: 40mm; height: 40mm;
    background: rgba(245, 158, 11, 0.4);
    border-radius: 50%;
}
.cover-title {
    font-size: 38pt;
    font-weight: 700;
    line-height: 1.1;
    margin-top: 50mm;
    position: relative;
    z-index: 2;
}
.cover-accent { width: 50mm; height: 2pt; background: #f59e0b; margin: 14mm 0 6mm; }
.cover-subtitle { font-size: 13pt; opacity: 0.95; }
.cover-info-card {
    position: absolute;
    bottom: 20mm; left: 20mm; right: 20mm;
    background: rgba(255, 255, 255, 0.96);
    color: #0f172a;
    border-radius: 4mm;
    padding: 12mm;
    border-left: 4pt solid #06b6d4;
}
.cover-info-title { font-size: 11pt; font-weight: 700; margin-bottom: 6mm; }
.cover-info-grid { display: grid; grid-template-columns: 30mm 1fr; gap: 3mm 8mm; font-size: 9.5pt; }
.cover-info-grid dt { color: #64748b; font-weight: 400; }
.cover-info-grid dd { color: #0f172a; font-weight: 600; margin: 0; }
.cover-badge {
    position: absolute;
    bottom: 26mm; right: 26mm;
    background: #10b981;
    color: white;
    padding: 3mm 6mm;
    border-radius: 100pt;
    font-size: 10pt;
    font-weight: 700;
}
.cover-badge::before { content: "✓ "; }

/* ─── Headings ─── */
h1 { font-size: 17pt; color: #1e3a8a; font-weight: 700; margin: 12pt 0 6pt; break-after: avoid; }

/* H2 = Section band */
h2 {
    background: #1e3a8a;
    color: #fff;
    font-size: 14pt;
    font-weight: 700;
    margin: 14pt 0 6pt;
    padding: 5pt 10pt 5pt 8mm;
    border-left: 6pt solid #06b6d4;
    border-radius: 0 2pt 2pt 0;
    position: relative;
    break-after: avoid;
    page-break-after: avoid;
}
h2::before {
    content: attr(data-num);
    display: inline-flex;
    align-items: center;
    justify-content: center;
    width: 8mm; height: 8mm;
    background: white;
    color: #1e3a8a;
    border-radius: 50%;
    font-size: 11pt;
    font-weight: 700;
    margin-right: 6mm;
    margin-left: -4mm;
}

h3 {
    font-size: 12pt;
    color: #3b82f6;
    font-weight: 700;
    margin: 10pt 0 4pt;
    padding-left: 6pt;
    border-left: 3pt solid #06b6d4;
    break-after: avoid;
    page-break-after: avoid;
}

h4 {
    font-size: 11pt;
    color: #0f172a;
    font-weight: 700;
    margin: 8pt 0 3pt;
    break-after: avoid;
    page-break-after: avoid;
}
h4::before { content: "◆ "; color: #f59e0b; }

/* ─── Paragraphs / text ─── */
p { margin: 0 0 4pt; }
strong { color: #1e3a8a; font-weight: 700; }
code:not(pre code) {
    background: #fef3c7;
    color: #dc2626;
    padding: 1pt 4pt;
    border-radius: 3pt;
    font-size: 9pt;
    font-family: inherit;
}

/* ─── Blockquote ─── */
blockquote {
    background: #f1f5f9;
    border-left: 3pt solid #06b6d4;
    margin: 6pt 0;
    padding: 6pt 10pt;
    color: #475569;
    font-size: 9.5pt;
    break-inside: avoid;
}
blockquote p:last-child { margin-bottom: 0; }

/* ─── Lists ─── */
ul, ol { margin: 4pt 0 6pt; padding-left: 18pt; }
li { margin: 2pt 0; line-height: 1.5; }
ul li::marker { color: #06b6d4; font-weight: 700; }
ol li::marker { color: #3b82f6; font-weight: 700; }

/* ─── Code blocks ─── */
pre {
    background: #1e293b;
    color: #e2e8f0;
    padding: 8pt 12pt;
    border-radius: 4pt;
    overflow: hidden;
    margin: 6pt 0;
    break-inside: avoid;
    page-break-inside: avoid;
    font-family: inherit;
    font-size: 9pt;
    line-height: 1.4;
    white-space: pre-wrap;
}
pre code { background: none; color: inherit; padding: 0; }

/* ─── Tables ─── */
table {
    width: 100%;
    border-collapse: collapse;
    margin: 6pt 0 8pt;
    font-size: 9.5pt;
    break-inside: avoid;
    page-break-inside: avoid;
}
table thead tr { background: #1e3a8a; color: #fff; }
table thead th {
    padding: 6pt 8pt;
    border-bottom: 2pt solid #06b6d4;
    text-align: left;
    font-weight: 600;
}
table tbody tr:nth-child(even) { background: #f8fafc; }
table tbody td {
    padding: 5pt 8pt;
    border: 0.5pt solid #cbd5e1;
    vertical-align: top;
}
table tbody td:first-child {
    background: #eff6ff;
    color: #1e3a8a;
    font-weight: 600;
    border-left: 2pt solid #06b6d4;
}
/* Tables with header don't get key-value first-col styling */
table.has-header tbody td:first-child {
    background: inherit;
    color: inherit;
    font-weight: normal;
    border-left: 0.5pt solid #cbd5e1;
}

/* ─── Horizontal rule ─── */
hr { border: none; height: 1pt; background: #06b6d4; margin: 8pt 0; }

/* ─── Don't break inside small blocks ─── */
h1, h2, h3, h4, h5, h6 { break-inside: avoid; }
"""


# ───────────────────────────────────────────────────────────────
# HTML template
# ───────────────────────────────────────────────────────────────
HTML_TEMPLATE = """<!DOCTYPE html>
<html lang="zh-TW">
<head>
<meta charset="UTF-8">
<title>{title}</title>
<style>{css}</style>
</head>
<body>

<div class="cover">
    <div class="cover-title">{cover_title}</div>
    <div class="cover-accent"></div>
    <div class="cover-subtitle">{cover_subtitle}</div>
    <div class="cover-info-card">
        <div class="cover-info-title">規 格 書</div>
        <dl class="cover-info-grid">
            {meta_html}
        </dl>
    </div>
    <div class="cover-badge">{badge_text}</div>
</div>

{body_html}

</body>
</html>
"""


# ───────────────────────────────────────────────────────────────
# Markdown post-processing: add numbered data attribute on H2
# ───────────────────────────────────────────────────────────────
def post_process_html(html):
    """Add data-num attribute to H2 elements that start with a number/letter."""
    def repl(m):
        full = m.group(0)
        inner = m.group(1)
        # Match "1. Title" or "A. Title"
        nm = re.match(r"^([\dA-Z]+)\.\s+(.*)$", inner.strip())
        if nm:
            num, title = nm.group(1), nm.group(2)
            return f'<h2 data-num="{num}">{title}</h2>'
        return full
    html = re.sub(r"<h2>(.*?)</h2>", repl, html, flags=re.DOTALL)

    # Mark tables that have <thead> so the CSS knows
    html = re.sub(r"<table>\s*<thead>", '<table class="has-header"><thead>', html)
    return html


def render_md_to_html(md_text):
    """Markdown → HTML body."""
    md = markdown.Markdown(extensions=["tables", "fenced_code", "sane_lists"])
    html = md.convert(md_text)
    return post_process_html(html)


# ───────────────────────────────────────────────────────────────
# Main: generate one PDF
# ───────────────────────────────────────────────────────────────
def generate_pdf(md_path, pdf_path, cover_config, header_label):
    with open(md_path, "r", encoding="utf-8") as f:
        md_text = f.read()

    # Strip the first H1 from markdown (it goes on the cover)
    lines = md_text.splitlines()
    new_lines = []
    skipped = False
    for ln in lines:
        if not skipped and ln.startswith("# ") and not ln.startswith("## "):
            skipped = True
            continue
        new_lines.append(ln)
    md_text = "\n".join(new_lines)

    body_html = render_md_to_html(md_text)

    meta_html = "\n".join(
        f"<dt>{label}</dt><dd>{value}</dd>"
        for label, value in cover_config["meta_lines"]
    )

    css = CSS_TEMPLATE.replace("{HEADER_LABEL}", header_label)

    html = HTML_TEMPLATE.format(
        title=cover_config["title"],
        css=css,
        cover_title=cover_config["title"],
        cover_subtitle=cover_config["subtitle"],
        meta_html=meta_html,
        badge_text=cover_config.get("badge_text", "PoC 已驗證"),
        body_html=body_html,
    )

    # Write HTML to temp file
    tmp_dir = tempfile.mkdtemp(prefix="pdfgen_")
    tmp_html = os.path.join(tmp_dir, "doc.html")
    with open(tmp_html, "w", encoding="utf-8") as f:
        f.write(html)

    # Call browser headless with isolated user-data-dir to avoid race conditions
    file_url = "file:///" + urllib.parse.quote(tmp_html.replace("\\", "/"))
    user_data_dir = os.path.join(tmp_dir, "browser_data")
    cmd = [
        BROWSER,
        "--headless=new",
        "--disable-gpu",
        f"--user-data-dir={user_data_dir}",
        "--no-margins",
        f"--print-to-pdf={pdf_path}",
        "--print-to-pdf-no-header",
        "--virtual-time-budget=15000",
        "--no-pdf-header-footer",
        file_url,
    ]
    # Capture starting mtime to detect regeneration
    import time
    start_mtime = os.path.getmtime(pdf_path) if os.path.exists(pdf_path) else 0

    result = subprocess.run(cmd, capture_output=True, timeout=120)

    # Edge can take quite a while to flush; poll up to 30 seconds.
    for _ in range(120):
        if (os.path.exists(pdf_path)
                and os.path.getsize(pdf_path) > 1024
                and os.path.getmtime(pdf_path) > start_mtime):
            break
        time.sleep(0.25)
    else:
        try:
            err = result.stderr.decode("utf-8", errors="replace")
        except Exception:
            err = repr(result.stderr[:500])
        print("Browser stderr:", err[:2000])
        raise RuntimeError(f"PDF not generated within 30s: {pdf_path}")

    size_kb = os.path.getsize(pdf_path) // 1024
    print(f"PDF generated: {os.path.basename(pdf_path)} ({size_kb} KB)")


if __name__ == "__main__":
    base = r"C:\Users\zongt\OneDrive\Desktop\南昌派遣系統"

    spec_cover = {
        "title": "AI 市話無線電派車橋接系統",
        "subtitle": "Taxi Dispatch · AI Voice Gateway · Radio Bridge",
        "meta_lines": [
            ("版本", "v0.3"),
            ("發行日期", "2026 / 05 / 23"),
            ("目標讀者", "開發團隊"),
            ("PoC 狀態", "電話 + AI 對話 + 建單 已驗證"),
            ("施工狀態", "無線電橋接尚未實施"),
            ("車行", "南昌車行"),
        ],
        "badge_text": "PoC 已驗證",
    }
    generate_pdf(
        os.path.join(base, "AI市話無線電派車橋接系統_規格書.md"),
        os.path.join(base, "AI市話無線電派車橋接系統_規格書.pdf"),
        spec_cover,
        header_label="AI 市話無線電派車橋接系統  ·  規格書 v0.3",
    )

    options_cover = {
        "title": "AI 派車系統 可選擴充功能清單",
        "subtitle": "Optional Modules · Tier 2 / Tier 3 Add-ons",
        "meta_lines": [
            ("版本", "v0.1"),
            ("發行日期", "2026 / 05 / 23"),
            ("基礎版本", "Tier 1 規格書(搭配閱讀)"),
            ("適用對象", "南昌車行 · 開發團隊"),
            ("選購方式", "可單獨挑選 · 可組合升級"),
            ("報價說明", "另案討論"),
        ],
        "badge_text": "模組化升級",
    }
    generate_pdf(
        os.path.join(base, "Tier1之外可選功能清單.md"),
        os.path.join(base, "Tier1之外可選功能清單.pdf"),
        options_cover,
        header_label="AI 派車系統  ·  可選擴充功能清單 v0.1",
    )

    # ── Doc 3: AI 旁聽期導入企劃書 ──
    proposal_cover = {
        "title": "AI 旁聽期 導入企劃書",
        "subtitle": "Shadow-Mode Onboarding · Zero-Risk AI Pilot",
        "meta_lines": [
            ("版本", "v0.2"),
            ("發行日期", "2026 / 05 / 30"),
            ("適用對象", "南昌車行 老闆與管理階層"),
            ("方案性質", "零風險 · 零客訴 · 零打擾"),
            ("旁聽期長度", "建議 6 週"),
            ("旁聽期費用", "含在 Tier 1 導入費內"),
        ],
        "badge_text": "零風險導入",
    }
    generate_pdf(
        os.path.join(base, "AI旁聽期導入企劃書.md"),
        os.path.join(base, "AI旁聽期導入企劃書.pdf"),
        proposal_cover,
        header_label="AI 派車系統  ·  AI 旁聽期導入企劃書 v0.2",
    )

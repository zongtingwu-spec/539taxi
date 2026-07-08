#!/usr/bin/env python3
# 後台修復:把 Codex 回朔時弄丟的功能從 0705e 鏡像嫁接回現行 admin_app.html。
# 保留 Codex 新功能(sys 伺服器分頁、新版 addr 地址修正、新版 perm 含AI校正權限、lazy drv)。
# 嫁接清單:
#   A. nav 按鈕 x5:perm/freq(screen 本來就在只缺入口)+ qa + err/pay(screen 一併補)
#   B. 539go 外部司機面板(dash 內 panel+inline script)
#   C. freq/err/pay 三個 screen
#   D. rev 營收:本月總派出趟四分類卡(取代舊 rMonComm 卡)+ JS 填充
#   E. nav dispatch:freq/err/pay 三行
#   F. JS 函式:loadErr/errResolve/_besc/loadBilling/saveBilling + freq 全家
# 跳過:qaAcc 統計(後端 qa-acc 端點已被 Codex 移除,嫁接會打空 API)。
# 用法:python merge_admin_restore.py <mirror_admin> <live_admin> <out>
import sys, re

mirror_p, live_p, out_p = sys.argv[1], sys.argv[2], sys.argv[3]
M = open(mirror_p, encoding="utf-8").read().split("\n")
s = open(live_p, encoding="utf-8").read()
nl = "\r\n" if "\r\n" in s else "\n"
L = s.split(nl)

def mirror_lines(a, b):  # 1-based inclusive
    return "\n".join(M[a-1:b])

def find_one(pred, desc):
    hits = [i for i, ln in enumerate(L) if pred(ln)]
    assert len(hits) == 1, f"{desc}: 命中 {len(hits)} 行(應1)"
    return hits[0]

# ── A. nav 按鈕 ──
i = find_one(lambda l: 'data-s="drv"' in l and 'class="nav"' in l, "nav drv")
L.insert(i+1, '    <div class="nav" data-s="perm"><span class="ic">🔐</span>權限管理</div>')
i = find_one(lambda l: 'data-s="ord"' in l and 'class="nav"' in l, "nav ord")
L.insert(i+1, '    <div class="nav" data-s="freq"><span class="ic">⭐</span>常客名單</div>')
i = find_one(lambda l: 'data-s="db"' in l and 'class="nav"' in l, "nav db")
L.insert(i+1, '    <div class="nav" data-s="pay"><span class="ic">💳</span>繳費監控</div>')
L.insert(i+1, '    <div class="nav" data-s="err"><span class="ic">🆘</span>錯誤回報</div>')
L.insert(i+1, '    <div class="nav" data-s="qa"><span class="ic">🎯</span>辨識校正</div>')
print("[ok] A nav x5")

# ── B. 539go 面板(鏡像 191-231)插進 dash:makeOrder panel 收尾 </div> 之後 ──
i = find_one(lambda l: "dPickup" in l and "makeOrder" in l, "dash makeOrder btn")
# 從按鈕行往下找 panel 的收尾 </div>(row 收尾 + panel 收尾)
j = i
depth_row = None
for k in range(i+1, i+6):
    if L[k].strip() == "</div>":
        j = k  # row close
        break
assert L[j+1].strip() == "</div>", "dash panel close 不在預期位置"
go_block = mirror_lines(191, 231)
assert 'id="go539Panel"' in go_block and "loadGoDrivers(); setInterval" in go_block, "go panel 範圍錯"
L.insert(j+2, go_block)
print("[ok] B 539go 面板")

# ── C. freq/err/pay screens 插在 qa screen 收尾後 ──
i = find_one(lambda l: '<div id="qaList">' in l, "qaList")
assert L[i+1].strip() == "</div>", "qa screen close?"
freq_scr = mirror_lines(335, 359)
err_scr = mirror_lines(620, 624)
pay_scr = mirror_lines(625, 630)
assert 'id="freq"' in freq_scr and 'id="err"' in err_scr and 'id="pay"' in pay_scr, "screen 範圍錯"
assert freq_scr.count('class="screen"') == 1 and pay_scr.count('class="screen"') == 1, "screen 塊不乾淨"
L.insert(i+2, "\n".join(["", freq_scr, "", err_scr, "", pay_scr]))
print("[ok] C freq/err/pay screens")

# ── D. rev 四分類卡 ──
i = find_one(lambda l: 'id="rMonComm"' in l and "本月班長派出趟" in l, "rMonComm 卡")
L[i] = mirror_lines(434, 434)
i = find_one(lambda l: "$('rMonComm').textContent" in l, "rMonComm JS")
L[i] = mirror_lines(1238, 1239)
print("[ok] D rev 總派出趟四分類")

# ── E. dispatch ──
i = find_one(lambda l: "if(n.dataset.s==='qa') loadQa();" in l, "dispatch qa")
L.insert(i+1, "      if(n.dataset.s==='pay') loadBilling();")
L.insert(i+1, "      if(n.dataset.s==='err') loadErr();")
L.insert(i+1, "      if(n.dataset.s==='freq') loadFreq();")
print("[ok] E dispatch x3")

# ── F. JS 函式(鏡像 730-766 err/billing、901-997 freq 全家)──
i = find_one(lambda l: l.strip() == "const $=id=>document.getElementById(id);", "主 script $ helper")
fn_block = mirror_lines(730, 766) + "\n" + mirror_lines(899, 978)
for need in ["async function loadErr", "function _besc", "async function loadBilling",
             "async function saveBilling", "function freqEsc", "async function loadFreq",
             "function renderFreqList", "async function loadFreqDetail"]:
    assert need in fn_block, f"缺 {need}"
assert "loadQaAcc" not in fn_block.replace("loadQaAcc('2')", ""), "不該帶到 qaAcc"
L.insert(i+1, fn_block)
print("[ok] F JS 函式")

out = nl.join(L)
# 收尾檢查
for m in ["data-s=\"pay\"", "id=\"pay\"", "loadBilling", "id=\"freq\"", "loadFreq",
          "id=\"err\"", "loadErr", "go539Panel", "rMonDispTotal", "data-s=\"perm\"", "data-s=\"qa\""]:
    assert m in out, f"最終檢查失敗:{m}"
open(out_p, "w", encoding="utf-8", newline="").write(out)
print(f"[written] {out_p} ({len(out.encode('utf-8'))} bytes)")

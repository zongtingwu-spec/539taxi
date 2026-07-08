#!/usr/bin/env python3
from pathlib import Path
import shutil
import time

path = Path("admin_app.html")
s = path.read_text(encoding="utf-8")

def once(old, new, label):
    global s
    n = s.count(old)
    if n != 1:
        raise SystemExit(f"{label}: expected 1 match, got {n}")
    s = s.replace(old, new)

once(
'''        <th>建單時間</th><th>狀態</th><th>來電</th><th>錄音</th><th>司機</th><th style="min-width:300px">AI原辨識 / 修正紀錄</th><th style="min-width:360px">上車地址</th><th></th>
''',
'''        <th>建單時間</th><th>狀態</th><th>來電</th><th>錄音</th><th>司機</th><th style="min-width:250px">AI原辨識 / 修正紀錄</th><th style="min-width:360px">上車地址 / 同步</th>
''',
"header",
)

once(
'''      const input=editable
        ? `<input id="addr_${oid}" value="${pickup}" placeholder="上車地址" style="width:100%;min-width:320px">`
        : `<span style="color:var(--gray)">${escHtml(o.pickup_normalized||'—')}</span>`;
      const action=editable
        ? `<button class="btn p sm" id="addrBtn_${oid}" onclick="saveOrderAddress('${oid}')">同步修改</button>`
        : '<span style="color:var(--gray);font-size:12px">已結束</span>';
''',
'''      const addressCell=editable
        ? `<div style="display:flex;align-items:center;gap:8px;min-width:340px;max-width:520px">
             <input id="addr_${oid}" value="${pickup}" placeholder="上車地址" style="flex:1;min-width:0;width:100%;box-sizing:border-box">
             <button class="btn p sm" id="addrBtn_${oid}" onclick="saveOrderAddress('${oid}')" style="white-space:nowrap;flex:0 0 auto">同步地址</button>
           </div>`
        : `<div style="display:flex;align-items:center;gap:8px;min-width:300px">
             <span style="color:var(--gray);flex:1">${escHtml(o.pickup_normalized||'—')}</span>
             <span style="color:var(--gray);font-size:12px;white-space:nowrap">已結束</span>
           </div>`;
''',
"input/action",
)

once(
'''        `<div style="font-size:12.5px;line-height:1.55;min-width:280px">
''',
'''        `<div style="font-size:12.5px;line-height:1.55;min-width:240px;max-width:380px">
''',
"audit width",
)

once(
'''        <td>${audit}</td>
        <td>${input}</td>
        <td style="white-space:nowrap">${action}</td>
      </tr>`;
    }).join('') : '<tr><td colspan="8" class="empty">目前沒有訂單</td></tr>';
''',
'''        <td style="max-width:390px">${audit}</td>
        <td>${addressCell}</td>
      </tr>`;
    }).join('') : '<tr><td colspan="7" class="empty">目前沒有訂單</td></tr>';
''',
"row cells",
)

once(
'''    finally{ if(btn){ btn.disabled=false; btn.textContent='同步修改'; } }
''',
'''    finally{ if(btn){ btn.disabled=false; btn.textContent='同步地址'; } }
''',
"button restore text",
)

bak = path.with_name(f"{path.name}.bak-addrlayout_{time.strftime('%H%M%S')}")
shutil.copy2(path, bak)
path.write_text(s, encoding="utf-8")
print(f"PATCH_OK backup={bak.name}")


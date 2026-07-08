#!/usr/bin/env python3
from pathlib import Path
import py_compile
import shutil
import time

path = Path("database.py")
s = path.read_text(encoding="utf-8")
old = """                      o.source,o.ai_confidence,o.ai_transcript,o.flagged_inaccurate,o.pickup_changed,
"""
new = """                      o.source,o.ai_confidence,substr(o.ai_transcript,1,360) AS ai_transcript,o.flagged_inaccurate,o.pickup_changed,
"""
if s.count(old) != 1:
    raise SystemExit(f"ai_transcript select anchor expected 1, got {s.count(old)}")
s = s.replace(old, new)
old = """                      ec.transcript AS correction_transcript,
"""
new = """                      substr(ec.transcript,1,360) AS correction_transcript,
"""
if s.count(old) != 1:
    raise SystemExit(f"correction_transcript select anchor expected 1, got {s.count(old)}")
s = s.replace(old, new)
bak = path.with_name(f"{path.name}.bak-addraudit_payload_{time.strftime('%H%M%S')}")
shutil.copy2(path, bak)
path.write_text(s, encoding="utf-8")
py_compile.compile(str(path), doraise=True)
print(f"PATCH_OK backup={bak.name}")


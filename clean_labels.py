"""One-off: drop wrong training labels from corrections/labels.jsonl.
Removes any line whose corrected text is a known typo (南埔九妹), keeping the
right one (南埔酒媚) for the same audio. Safe to re-run."""
import json
from pathlib import Path

DROP = {"南埔九妹"}
p = Path(__file__).parent / "corrections" / "labels.jsonl"

if not p.exists():
    print("no labels file")
else:
    keep = []
    dropped = 0
    for line in p.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            o = json.loads(line)
        except Exception:
            continue
        if o.get("text") in DROP:
            dropped += 1
            continue
        keep.append(line)
    p.write_text("\n".join(keep) + "\n", encoding="utf-8")
    print("labels kept=%d dropped=%d" % (len(keep), dropped))

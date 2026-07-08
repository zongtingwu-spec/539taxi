"""
Import local landmarks into the existing landmarks table.

Default source is OSM Overpass + places.json. Imported landmarks keep the
human-facing display as the landmark name; address/lat/lng are stored only as
system data for future dispatch automation.
"""
from __future__ import annotations

import argparse
import json
import re
import sys
from pathlib import Path
from typing import Iterable

import httpx

import database as db

try:
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
except Exception:
    pass


OVERPASS_URLS = (
    "https://overpass-api.de/api/interpreter",
    "https://overpass.kumi.systems/api/interpreter",
)
HUALIEN_BBOX = (23.93, 121.50, 24.16, 121.72)  # south, west, north, east
TARGET_AREAS = ("花蓮市", "吉安鄉", "新城鄉")
NON_TARGET_AREAS = ("壽豐鄉", "秀林鄉", "鳳林鎮", "光復鄉", "豐濱鄉")
SOURCE_NOTE = "OSM/places import for AI landmark correction"


def _split_aliases(value) -> list[str]:
    if not value:
        return []
    if isinstance(value, (list, tuple, set)):
        raw = []
        for item in value:
            raw.extend(_split_aliases(item))
        return raw
    parts = re.split(r"[;；,，、/／\n\r]+", str(value))
    out = []
    seen = set()
    for part in parts:
        part = part.strip()
        if not part:
            continue
        key = re.sub(r"\s+", "", part).lower()
        if key not in seen:
            seen.add(key)
            out.append(part)
    return out


def _key(value) -> str:
    return re.sub(r"[\s,，、。．.・:;；()（）\[\]{}<>\"'`~!！?？\-]+", "", str(value or "")).lower()


def _address_from_tags(tags: dict) -> str:
    if not tags:
        return ""
    if tags.get("addr:full"):
        return str(tags["addr:full"]).strip()
    pieces = []
    for key in (
        "addr:county",
        "addr:city",
        "addr:district",
        "addr:subdistrict",
        "addr:town",
        "addr:village",
        "addr:neighbourhood",
        "addr:road",
        "addr:street",
        "addr:section",
        "addr:lane",
        "addr:alley",
        "addr:housenumber",
        "addr:floor",
    ):
        val = str(tags.get(key) or "").strip()
        if val and (not pieces or pieces[-1] != val):
            pieces.append(val)
    return "".join(pieces)


def _aliases_from_tags(tags: dict) -> list[str]:
    aliases = []
    for key in (
        "alt_name",
        "old_name",
        "official_name",
        "short_name",
        "name:zh",
        "name:zh-Hant",
        "name:en",
        "operator",
        "brand",
    ):
        aliases.extend(_split_aliases(tags.get(key)))
    return aliases


def _area_from_tags(tags: dict, lat: float | None, lng: float | None) -> str:
    joined = " ".join(str(tags.get(k) or "") for k in (
        "addr:city", "addr:district", "addr:town", "addr:village", "name"
    ))
    for area in TARGET_AREAS:
        if area in joined:
            return area
    for area in NON_TARGET_AREAS:
        if area in joined:
            return area
    if lat is None or lng is None:
        return ""
    # Rough fallback only; exact township boundaries are intentionally not guessed.
    if lat >= 24.02:
        return "新城鄉"
    if lat < 23.97 and lng < 121.61:
        return "吉安鄉"
    return "花蓮市"


def _record_from_osm_element(el: dict) -> dict | None:
    tags = el.get("tags") or {}
    name = str(tags.get("name") or "").strip()
    if not name:
        return None
    center = el.get("center") or {}
    lat = el.get("lat", center.get("lat"))
    lng = el.get("lon", center.get("lon"))
    try:
        lat = float(lat) if lat is not None else None
        lng = float(lng) if lng is not None else None
    except (TypeError, ValueError):
        lat = lng = None
    aliases = [a for a in _aliases_from_tags(tags) if a != name]
    if tags.get("railway") in ("station", "halt") and "站" not in name:
        aliases.append(name)
        name = f"{name}車站"
    if len(re.sub(r"\s+", "", name)) < 3:
        return None
    address = _address_from_tags(tags)
    area = _area_from_tags(tags, lat, lng)
    area_blob = " ".join([address, area, str(tags.get("addr:town") or ""), str(tags.get("addr:city") or "")])
    if any(a in area_blob for a in NON_TARGET_AREAS):
        return None
    if area and area not in TARGET_AREAS:
        return None
    osm_type = el.get("type") or "osm"
    osm_id = el.get("id")
    return {
        "name": name,
        "aliases": aliases,
        "address": address,
        "lat": lat,
        "lng": lng,
        "area": area,
        "import_source": "osm",
        "external_id": f"{osm_type}/{osm_id}" if osm_id is not None else "",
        "note": SOURCE_NOTE,
    }


def fetch_osm_landmarks(limit: int = 0) -> list[dict]:
    south, west, north, east = HUALIEN_BBOX
    bbox = f"{south},{west},{north},{east}"
    query = f"""
    [out:json][timeout:60];
    (
      nwr["name"]["amenity"~"school|kindergarten|hospital|clinic|doctors|dentist|pharmacy|marketplace|restaurant|cafe|fast_food|bank|post_office|police|fire_station|townhall|community_centre|social_facility|place_of_worship|fuel|parking|bus_station"]({bbox});
      nwr["name"]["tourism"~"hotel|guest_house|motel|hostel|attraction|museum|viewpoint|information"]({bbox});
      nwr["name"]["shop"~"supermarket|convenience|mall|department_store|bakery|chemist|medical_supply"]({bbox});
      nwr["name"]["leisure"~"park|sports_centre|stadium|fitness_centre|playground"]({bbox});
      nwr["name"]["railway"~"station|halt"]({bbox});
      nwr["name"]["office"~"government|company|association"]({bbox});
      nwr["name"]["public_transport"]({bbox});
    );
    out center {limit if limit and limit > 0 else 2500};
    """
    last_error = None
    data = None
    with httpx.Client(
        timeout=75.0,
        headers={"User-Agent": "nanchang-taxi-landmark-import/1.0"},
    ) as client:
        for url in OVERPASS_URLS:
            try:
                res = client.get(url, params={"data": query})
                res.raise_for_status()
                data = res.json()
                break
            except Exception as e:
                last_error = e
        if data is None:
            raise last_error or RuntimeError("OSM fetch failed")
    records = []
    for el in data.get("elements") or []:
        rec = _record_from_osm_element(el)
        if rec:
            records.append(rec)
        if limit and limit > 0 and len(records) >= limit:
            break
    return records


def load_places_json() -> list[dict]:
    path = Path(__file__).with_name("places.json")
    if not path.exists():
        return []
    data = json.loads(path.read_text(encoding="utf-8"))
    landmarks = data if isinstance(data, list) else data.get("landmarks", [])
    records = []
    for item in landmarks or []:
        if not isinstance(item, dict):
            continue
        name = str(item.get("name") or "").strip()
        if not name:
            continue
        records.append({
            "name": name,
            "aliases": item.get("aliases") or [],
            "address": item.get("address") or "",
            "lat": item.get("lat"),
            "lng": item.get("lng"),
            "area": item.get("area") or "",
            "import_source": "places_json",
            "external_id": "",
            "note": "places.json seed",
        })
    return records


def _dedupe(records: Iterable[dict]) -> list[dict]:
    out = []
    seen = set()
    for rec in records:
        key = (rec.get("import_source") or "", rec.get("external_id") or "", rec.get("name") or "")
        if key in seen:
            continue
        seen.add(key)
        out.append(rec)
    return out


def _record_terms(rec: dict) -> list[str]:
    return [rec.get("name") or ""] + _split_aliases(rec.get("aliases") or [])


def build_existing_backfills(osm_records: list[dict]) -> list[dict]:
    if not osm_records:
        return []
    existing = db.list_landmarks(active_only=True, include_hidden=True)
    backfills = []
    for lm in existing:
        if lm.get("address") and lm.get("lat") is not None and lm.get("lng") is not None:
            continue
        lm_terms = [lm.get("name") or ""] + _split_aliases(lm.get("aliases") or "")
        lm_keys = [_key(t) for t in lm_terms if len(_key(t)) >= 3]
        if not lm_keys:
            continue
        best = None
        best_score = 0
        for rec in osm_records:
            if not (rec.get("address") or (rec.get("lat") is not None and rec.get("lng") is not None)):
                continue
            rec_keys = [_key(t) for t in _record_terms(rec) if len(_key(t)) >= 3]
            for lk in lm_keys:
                for rk in rec_keys:
                    score = 0
                    if lk == rk:
                        score = 1000 + len(lk)
                    elif len(lk) >= 4 and len(rk) >= 4 and (lk in rk or rk in lk):
                        score = 500 + min(len(lk), len(rk))
                    if score > best_score:
                        best_score = score
                        best = rec
        if not best:
            continue
        aliases = _split_aliases(lm.get("aliases") or "")
        aliases.extend(_record_terms(best))
        backfills.append({
            "name": lm.get("name") or "",
            "aliases": aliases,
            "address": best.get("address") or "",
            "lat": best.get("lat"),
            "lng": best.get("lng"),
            "area": best.get("area") or "",
            "import_source": "osm_backfill",
            "external_id": best.get("external_id") or "",
            "note": "OSM backfill for existing landmark",
        })
    return backfills


def import_records(records: list[dict], dry_run: bool = False) -> dict:
    summary = {"total": len(records), "created": 0, "updated": 0, "skipped": 0}
    for rec in records:
        if dry_run:
            summary["skipped"] += 1
            continue
        result = db.import_landmark(**rec)
        if result.get("created"):
            summary["created"] += 1
        elif result.get("updated"):
            summary["updated"] += 1
        else:
            summary["skipped"] += 1
    return summary


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--source", choices=["all", "osm", "places"], default="all")
    parser.add_argument("--dry-run", action="store_true")
    parser.add_argument("--limit", type=int, default=0, help="Limit OSM output for testing")
    args = parser.parse_args()

    db.init_db()
    records = []
    if args.source in ("all", "places"):
        places = load_places_json()
        print(f"[LANDMARK-IMPORT] places_json records={len(places)}")
        records.extend(places)
    if args.source in ("all", "osm"):
        try:
            osm = fetch_osm_landmarks(limit=args.limit)
            print(f"[LANDMARK-IMPORT] osm records={len(osm)}")
            records.extend(osm)
            backfills = build_existing_backfills(osm)
            print(f"[LANDMARK-IMPORT] existing backfills={len(backfills)}")
            records.extend(backfills)
        except Exception as e:
            print(f"[LANDMARK-IMPORT][WARN] OSM fetch failed: {type(e).__name__}: {e}")
    records = _dedupe(records)
    print(f"[LANDMARK-IMPORT] deduped records={len(records)} dry_run={args.dry_run}")
    for rec in records[:8]:
        print(f"  - {rec.get('name')} | {rec.get('area')} | {rec.get('address')}")
    summary = import_records(records, dry_run=args.dry_run)
    print(f"[LANDMARK-IMPORT] summary={summary}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

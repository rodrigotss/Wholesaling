#!/usr/bin/env python3
"""
Off-market COMMERCIAL lead finder — Clark County, NV (Las Vegas metro).

Same free, official sources as clark_county.py (Treasurer FY delinquency
notice + Assessor parcel page + City of Las Vegas code cases), but keeps
commercial, industrial, multifamily (5+ units) and vacant land parcels
instead of single-family homes, and keeps company owners (most commercial
property is held in an LLC).

Usage:
  python3 pipeline/clark_commercial.py --notice-xlsx fy26.xlsx --min-due 8000 --out out/clark-commercial
  python3 pipeline/clark_commercial.py --rescore out/clark-commercial/raw.jsonl --out out/clark-commercial
Outputs (gitignored): raw.jsonl (every parcel looked up), commercial_leads.csv (scored).
"""

import argparse
import csv
import json
import re
import sys
import time
from datetime import date
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import clark_county as cc  # noqa: E402

GOV = re.compile(r"\b(CITY OF|COUNTY|STATE OF|UNITED STATES|USA|BUREAU|SCHOOL DIST\w*|HOUSING AUTH\w*|"
                 r"REDEVELOPMENT|AIRPORT|WATER DIST\w*|TRUSTEE CLARK COUNTY TREASURER)\b")
CHARITY = re.compile(r"\b(CHURCH|IGLESIA|TEMPLO|BAPTIST|MINISTR\w*|CONGREGATION|DIOCESE|MOSQUE|TEMPLE|"
                     r"EVANGEL\w*|CRISTIAN\w*|CHRISTIAN|IGLESIA|HOA|HOMEOWNERS|OWNERS ASS\w*|COMMUNITY ASS\w*|ASSOCIATION|ASSN|MASTER ASS\w*)\b")
ENTITY = re.compile(r"\b(L ?L ?C|INC|CORP\w*|LIMITED|LP|LTD|CO|COMPANY|HOLDINGS|PROPERTIES|INVESTMENTS?|"
                    r"REALTY|PARTNERS\w*|FUND|BANK|GROUP|VENTURES|DEVELOPMENT|ENTERPRISES|CAPITAL|MANAGEMENT|"
                    r"SERIES|TRUST|TRS)\b")

# Clark County land-use code families (first two digits)
FAMILY = {"10": "Vacant land", "12": "Vacant land", "13": "Vacant land", "30": "Multifamily",
          "31": "Multifamily", "32": "Multifamily", "33": "Multifamily 5+ (apartments)", "40": "Commercial",
          "41": "Commercial / office", "42": "Hotel / casino", "43": "Commercial", "44": "Commercial",
          "45": "Commercial", "50": "Industrial", "51": "Industrial", "52": "Industrial", "53": "Industrial"}
SKIP_PREFIX = tuple(f"2{d}." for d in range(10))  # 20-29: houses, condos, townhomes, manufactured homes


def family(land_use: str) -> str:
    code = land_use.split(" ")[0]
    if code.startswith(SKIP_PREFIX) or not code:
        return ""
    return FAMILY.get(code[:2], "Other: " + land_use[:40])


def score(p: dict) -> tuple[int, list[str]]:
    s, why = 0, []
    due, val = p["amount_due"], p.get("taxable_value") or 0
    yrs = due / (0.011 * val) if val else 0  # ~1.1% of taxable value per year in Clark County
    if yrs >= 2.5:
        s += 35; why.append(f"~{'3+' if yrs >= 3.5 else '3'}yrs of taxes owed (${due:,.0f}) - near/at trustee deed")
    elif yrs >= 1.5:
        s += 28; why.append(f"~2yrs of taxes owed (${due:,.0f})")
    elif yrs >= 0.7:
        s += 18; why.append(f"~1yr of taxes owed (${due:,.0f})")
    else:
        s += 8; why.append(f"partial taxes owed (${due:,.0f})")
    o = p["owner"].upper()
    if cc.ESTATE.search(o):
        s += 20; why.append("estate/heirs")
    if not ENTITY.search(o):
        s += 10; why.append("individual owner (not an LLC)")
    if p.get("mail_state") and p["mail_state"] != "NV":
        s += 10; why.append(f"out-of-state owner ({p['mail_state']})")
    if p.get("last_sale"):
        held = (date.today() - p["last_sale"]).days / 365.25
        if held >= 15:
            s += 10; why.append(f"owned {held:.0f}yrs")
        elif held >= 10:
            s += 5; why.append(f"owned {held:.0f}yrs")
    elif p.get("year_built") and p["year_built"] < 2005:
        s += 5; why.append("no sale on record (long-held)")
    if p.get("year_built") and p["year_built"] < 1980:
        s += 5; why.append(f"built {p['year_built']}")
    c = p.get("code") or {}
    if c.get("cases"):
        s += min(15, 5 * c["cases"]); why.append(f"{c['cases']} code cases (Las Vegas)")
        if c.get("open"):
            s += 5; why.append("open code case")
    if p["family"] == "Vacant land":
        why.append("vacant land")
    return min(s, 100), why


def keep(p: dict, max_value: float) -> str:
    """Return '' to keep, else the reason it was dropped."""
    if not p.get("family"):
        return "not commercial"
    o, m = p["owner"].upper(), p.get("mailing", "").upper()
    if GOV.search(o) or GOV.search(m):
        return "government / treasurer-held"
    if CHARITY.search(o):
        return "church / HOA"
    if p.get("last_sale") and (date.today() - p["last_sale"]).days < 365:
        return "sold within a year"
    if p.get("taxable_value") and p["taxable_value"] > max_value:
        return "too large"
    if p.get("taxable_value") and p["amount_due"] > 0.5 * p["taxable_value"]:
        return "back taxes over half the value (not dealable)"
    return ""


COLS = ["score", "family", "land_use", "address", "town", "owner", "mailing", "mail_state", "amount_due",
        "taxable_value", "year_built", "last_sale", "last_sale_price", "apn_fmt", "why"]


def finish(rows, out: Path, max_value: float):
    leads = []
    for p in rows:
        p["family"] = family(p.get("land_use", ""))
        if keep(p, max_value):
            continue
        p["score"], why = score(p)
        p["why"] = "; ".join(why)
        leads.append(p)
    leads.sort(key=lambda p: (-p["score"], -p["amount_due"]))
    with (out / "commercial_leads.csv").open("w", newline="") as f:
        w = csv.DictWriter(f, fieldnames=COLS, extrasaction="ignore")
        w.writeheader()
        w.writerows(leads)
    print(f"{len(leads)} commercial leads → {out / 'commercial_leads.csv'}")


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--notice-xlsx", type=Path)
    ap.add_argument("--min-due", type=float, default=8000)
    ap.add_argument("--lookups", type=int, default=1000)
    ap.add_argument("--delay", type=float, default=0.8)
    ap.add_argument("--max-value", type=float, default=15_000_000, help="Skip parcels above this taxable value")
    ap.add_argument("--out", type=Path, required=True)
    ap.add_argument("--rescore", type=Path, help="Re-score an existing raw.jsonl offline")
    a = ap.parse_args()
    a.out.mkdir(parents=True, exist_ok=True)

    if a.rescore:
        rows = [json.loads(l) for l in a.rescore.read_text().splitlines() if l.strip()]
        for r in rows:
            r["last_sale"] = date.fromisoformat(r["last_sale"]) if r.get("last_sale") else None
        return finish(rows, a.out, a.max_value)

    notice = cc.load_notice(a.notice_xlsx)
    code = cc.load_code_cases()
    pool = sorted(([dict(apn=k, **v) for k, v in notice.items() if v["amount_due"] >= a.min_due]),
                  key=lambda p: -p["amount_due"])[:a.lookups]
    print(f"{len(pool)} parcels owing ≥ ${a.min_due:,.0f}; looking up…", flush=True)
    rows = []
    with (a.out / "raw.jsonl").open("w") as raw:
        for i, p in enumerate(pool):
            try:
                p.update(cc.parse_parcel(cc.text_of(cc.get(cc.PARCEL_URL.format(apn=p["apn"])).decode("utf-8", "replace"))))
            except Exception as e:  # noqa: BLE001
                print(f"  {p['apn']}: lookup failed ({e})", file=sys.stderr)
                continue
            finally:
                time.sleep(a.delay)
            p["code"] = code.get(p["apn"])
            if p["code"]:
                p["code"] = {**p["code"], "types": sorted(p["code"]["types"]), "last": str(p["code"]["last"])}
            raw.write(json.dumps(p, default=str) + "\n")
            raw.flush()
            rows.append(p)
            if (i + 1) % 100 == 0:
                print(f"  {i + 1} looked up", flush=True)
    finish(rows, a.out, a.max_value)


if __name__ == "__main__":
    sys.exit(main())

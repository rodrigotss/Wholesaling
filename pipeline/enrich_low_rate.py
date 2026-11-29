#!/usr/bin/env python3
"""
Cross-reference low_rate_buyers.csv with ownership history and more
financial-pressure signals, all from free official sources:

  * DCAD 2022 vs current bulk files (www.dallascad.org/DataProducts.aspx):
      - owner changed since 2022 (resold / transferred again)
      - homestead exemption dropped since 2022 (moved out: now a rental or vacant)
      - mailing address moved since 2022 (moved away, or out of state)
      - over-65 / disabled / tax-deferral exemptions
      - market value 2022 vs now
      - deed instrument number + date from the legal description
        (the deed of trust for the purchase loan is normally recorded the same
        day, a few instrument numbers later: look it up at the County Clerk)
  * data/dallas.sqlite: how many Dallas County homes the same owner holds
    (portfolio size, a tired-landlord signal)
  * Dallas Open Data 311 (d7e7-envw): code complaints since the purchase

Loan records themselves (deeds of trust, liens, lis pendens, foreclosure
notices) live at the Dallas County Clerk (dallas.tx.publicsearch.us), whose
robots.txt disallows automated access, so they are NOT fetched here. The
output gives a link and instrument number to check each one by hand.

Usage:
  python3 pipeline/enrich_low_rate.py out/low-rate/low_rate_buyers.csv \
      --old data/raw/DCAD2022_CURRENT.zip --new data/raw/DCAD2027_CURRENT.zip --out out/low-rate
"""

import argparse
import csv
import io
import json
import re
import sqlite3
import time
import urllib.parse
import urllib.request
import zipfile
from datetime import date, datetime
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
csv.field_size_limit(10_000_000)
SODA = "https://www.dallasopendata.com/resource/d7e7-envw.json"


def member(zf, name):
    n = next(x for x in zf.namelist() if x.upper().endswith(name))
    return csv.DictReader(io.TextIOWrapper(zf.open(n), encoding="latin-1", newline=""))


def load(zpath: Path, accts: set) -> dict:
    zf = zipfile.ZipFile(zpath)
    out = {a: {"homestead": False, "over65": False, "disabled": False, "deferral": False} for a in accts}
    for r in member(zf, "ACCOUNT_INFO.CSV"):
        a = r["ACCOUNT_NUM"].strip()
        if a in accts:
            out[a].update(
                owner=" ".join(x for x in (r["OWNER_NAME1"].strip(), r["OWNER_NAME2"].strip()) if x),
                mail=" ".join(r[f"OWNER_ADDRESS_LINE{i}"].strip() for i in range(1, 5) if r[f"OWNER_ADDRESS_LINE{i}"].strip()),
                mail_city=r["OWNER_CITY"].strip(), mail_state=r["OWNER_STATE"].strip(),
                deed=r["DEED_TXFR_DATE"].strip(),
                legal=" ".join(r[f"LEGAL{i}"].strip() for i in range(1, 6)))
    for r in member(zf, "ACCOUNT_APPRL_YEAR.CSV"):
        a = r["ACCOUNT_NUM"].strip()
        if a in accts:
            out[a]["value"] = float(r["TOT_VAL"] or 0)
    for r in member(zf, "APPLIED_STD_EXEMPT.CSV"):
        a = r["ACCOUNT_NUM"].strip()
        if a in accts:
            o = out[a]
            o["homestead"] |= r["HOMESTEAD_EFF_DT"].strip() not in ("", "01/01/1900")
            o["over65"] |= r["OVER65_DESC"].strip() not in ("", "UNASSIGNED")
            o["disabled"] |= r["DISABLED_DESC"].strip() not in ("", "UNASSIGNED")
            o["deferral"] |= r["TAX_DEFERRED_DESC"].strip() not in ("", "UNASSIGNED")
    return out


def instrument(legal: str):
    m = re.search(r"\bINT?(\d{12,13})\b.*?\bDD(\d{8})", legal)
    if m:
        d = m.group(2)
        return m.group(1), f"{d[:2]}/{d[2:4]}/{d[4:]}"
    m = re.search(r"\bVOL(\w+)\s*/\s*(\d+)", legal)
    return (f"Vol {m.group(1)} Pg {m.group(2)}", "") if m else ("", "")


def norm(s):
    return re.sub(r"[^A-Z0-9]", "", (s or "").upper())


def complaints(address: str, since: str):
    addr = re.sub(r"\s+", " ", address.upper().replace("'", "")).strip()
    q = (f"upper(address) like '{addr},%' "
         f"and created_date >= '{since}T00:00:00' and department = 'Code Compliance'")
    url = SODA + "?" + urllib.parse.urlencode({"$where": q, "$select": "service_request_type,created_date,status", "$limit": 200})
    for i in range(3):
        try:
            with urllib.request.urlopen(url, timeout=60) as r:
                return json.loads(r.read())
        except Exception:  # noqa: BLE001
            time.sleep(2 * (i + 1))
    return None


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("leads", type=Path)
    ap.add_argument("--old", type=Path, required=True)
    ap.add_argument("--new", type=Path, required=True)
    ap.add_argument("--db", type=Path, default=REPO / "data" / "dallas.sqlite")
    ap.add_argument("--no-311", action="store_true")
    ap.add_argument("--out", type=Path, required=True)
    a = ap.parse_args()
    leads = list(csv.DictReader(a.leads.open()))
    accts = {r["account"] for r in leads}
    print("reading DCAD old/new…", flush=True)
    old, new = load(a.old, accts), load(a.new, accts)

    db = sqlite3.connect(a.db)
    port = {}
    for owner, mail, n in db.execute("select owner, mail_address, count(*) from parcels "
                                     "where not government_owner group by owner, mail_address"):
        port[(norm(owner), norm(mail))] = n

    rows = []
    for i, r in enumerate(leads):
        o, n = old[r["account"]], new[r["account"]]
        sig, extra = [], 0
        if o.get("owner") and norm(o["owner"]) != norm(n.get("owner")):
            ot, nt = set(re.findall(r"[A-Z]+", o["owner"].upper())), set(re.findall(r"[A-Z]+", n.get("owner", "").upper()))
            sur = o["owner"].split()[0].upper() if o["owner"].split() else ""
            if re.search(r"\bEST(ATE)?\b|LIFE EST|HEIRS", n.get("owner", "").upper()) and sur in nt:
                sig.append("owner DIED since 2022 (now an estate)"); extra += 15
            elif sur and sur in nt:
                sig.append(f"transferred within the family since 2022 (was {o['owner'].title()})"); extra += 5
            else:
                sig.append(f"DIFFERENT owner in 2022 ({o['owner'].title()}): current owner may have bought after "
                           "the low-rate window, verify the deed"); extra -= 25
        if o["homestead"] and not n["homestead"]:
            sig.append("moved out since 2022 (homestead dropped)"); extra += 10
        if o.get("mail") and norm(o["mail"]) != norm(n.get("mail")):
            if o.get("mail_state") != n.get("mail_state"):
                sig.append(f"mailing moved {o.get('mail_state', '?').title()} → {n.get('mail_state', '?').title()}"); extra += 5
            else:
                sig.append(f"mailing address changed since 2022 (was {o['mail'].title()})"); extra += 3
        if n["over65"]:
            sig.append("over-65 exemption")
        if n["disabled"]:
            sig.append("disabled exemption"); extra += 5
        if n["deferral"]:
            sig.append("taxes legally DEFERRED (over-65/disabled): no tax-sale risk"); extra -= 15
        cnt = port.get((norm(r["owner"]), norm(r["mail_address"])), 1)
        if cnt >= 3:
            sig.append(f"owns {cnt} Dallas County properties (landlord)"); extra += 5
        # the next-year file has no values until certification: fall back to the DB's current market value
        v0, v1 = o.get("value") or 0, n.get("value") or float(r["market_value"] or 0)
        inst, idate = instrument(n.get("legal", ""))
        if not inst:
            inst, idate = instrument(o.get("legal", ""))
        in_city = r["city"].upper().strip() == "DALLAS"  # 311 covers the City of Dallas only
        c311 = None if a.no_311 or not in_city else complaints(r["address"], r["deed_date"])
        condo = r["account"][2:3] == "C" or " APT " in f" {r['mail_address'].upper()} "
        if c311 and condo:
            sig.append(f"{len(c311)} code complaints at the building address (condo complex, may not be this unit)")
        elif c311:
            sig.append(f"{len(c311)} code complaints since purchase"); extra += min(10, 3 * len(c311))
        rows.append({**r, "score_new": int(r["score"]) + extra, "value_2022": v0, "value_now": v1,
                     "value_change": (v1 - v0) / v0 if v0 else "", "deed_instrument": inst, "deed_recorded": idate,
                     "portfolio": cnt, "code_311": len(c311) if c311 is not None else "",
                     "history_signals": "; ".join(sig)})
        if (i + 1) % 25 == 0:
            print(f"  {i + 1} enriched", flush=True)

    rows.sort(key=lambda d: (-d["score_new"], -float(d["amount_due"] or 0)))
    out = a.out / "low_rate_enriched.csv"
    with out.open("w", newline="") as f:
        w = csv.DictWriter(f, fieldnames=list(rows[0].keys()))
        w.writeheader()
        w.writerows(rows)
    print(f"{len(rows)} rows → {out}")


if __name__ == "__main__":
    main()

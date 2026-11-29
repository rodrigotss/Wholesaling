#!/usr/bin/env python3
"""
Merge every lead list into one ranked dataset and geocode it for the deal map.

Inputs (all gitignored lead files, paths passed on the command line):
  --dallas   sheet-style JSON rows for the Dallas distressed list (with skip-trace phones)
  --vegas    sheet-style JSON rows for the Las Vegas distressed list
  --heirs    JSON of Who-to-Call / Notes corrections for deceased owners (optional)
  --lowrate  out/low-rate/low_rate_enriched.csv (Dallas low-rate-window buyers)
  --commercial  JSON rows for the Las Vegas commercial list
Output: OUT/deals.json, one record per property, ranked.

Geocoding uses the US Census Bureau batch geocoder (free, official; only
street addresses are sent, never owner names). Results are cached in
OUT/geocache.json so reruns only geocode new addresses.

Ranking: each list has its own 0-100ish motivation score. To rank across
lists the score is scaled to the list's own maximum (so the best lead in
each list is ~100), then contactability is added: +10 for a skip-traced
phone, +5 for a named contact (heir, c/o person), -10 if the only phone is
on the Do Not Call list.
"""

import argparse
import csv
import io
import json
import re
import time
import urllib.parse
import urllib.request
from collections import defaultdict
from pathlib import Path

CENSUS = "https://geocoding.geo.census.gov/geocoder/locations/addressbatch"
TPS = "https://www.truepeoplesearch.com/results?name={n}&citystatezip={c}"
TPS_ADDR = "https://www.truepeoplesearch.com/resultaddress?streetaddress={s}&citystatezip={c}"
DCAD = "https://www.dallascad.org/AcctDetail.aspx?ID={a}"
CLARK = "https://maps.clarkcountynv.gov/assessor/AssessorParcelDetail/parceldetail.aspx?hdnParcel={a}&hdnInstance=pcl7"
DAL_CLERK = "https://dallas.tx.publicsearch.us/"
DAL_PROBATE = "https://courtsportal.dallascounty.org/"
CLARK_RECORDER = "https://recorder.clarkcountynv.gov/"
NV_SOS = "https://esos.nv.gov/EntitySearch/OnlineEntitySearch"
TX_SOS = "https://comptroller.texas.gov/taxes/franchise/account-status/search"
CLARK_COURT = "https://www.clarkcountycourts.us/portal"

ENTITY = re.compile(r"\b(L ?L ?C|INC|CORP\w*|LIMITED|LP|LTD|CO|COMPANY|HOLDINGS|PROPERTIES|INVESTMENTS?|REALTY|"
                    r"PARTNERS\w*|FUND|GROUP|VENTURES|DEVELOPMENT|ENTERPRISES|CAPITAL|MANAGEMENT|ACQUISITIONS)\b", re.I)
TRUST = re.compile(r"\b(TRUST|TRS|TR|TRUSTEES?)\b", re.I)
ESTATE = re.compile(r"\b(EST(ATE)?( OF)?|HEIRS|LIFE EST(ATE)?|DECEASED)\b", re.I)
STATES = {"TEXAS": "TX", "NEVADA": "NV", "CALIFORNIA": "CA", "FLORIDA": "FL", "NEW JERSEY": "NJ", "OHIO": "OH",
          "CONNECTICUT": "CT", "IDAHO": "ID", "KANSAS": "KS", "ARKANSAS": "AR", "NEW MEXICO": "NM", "MICHIGAN": "MI"}


def q(s):
    return urllib.parse.quote_plus(s or "")


def num(v):
    if v in (None, ""):
        return None
    try:
        return float(str(v).replace("$", "").replace(",", "").lstrip("'"))
    except ValueError:
        return None


def txt(v):
    return "" if v is None else str(v).lstrip("'").strip()


def owner_type(owner):
    if ESTATE.search(owner):
        return "Estate (owner deceased)"
    if ENTITY.search(owner):
        return "Company / LLC"
    if TRUST.search(owner):
        return "Trust"
    return "Individual"


def norm_addr(a):
    a = re.sub(r"[^A-Z0-9 ]", "", (a or "").upper())
    return re.sub(r"\s+", " ", a).strip()


def mail_street(mail):
    """First real street segment of a mailing string (skips 'Et Al', 'c/o Name', PO boxes)."""
    for seg in (mail or "").split(","):
        seg = re.sub(r"^\s*(C/O|%)\s*\S+(\s+\S+)*?\s+(?=\d)", "", seg.strip(), flags=re.I)
        if re.match(r"^\d+\s+\S+", seg) and not re.search(r"\bP ?O BOX\b", seg, re.I):
            m = re.match(r"^(\d+\s+.*?\b(St|Ave|Dr|Rd|Ln|Way|Ct|Cir|Blvd|Pl|Pkwy|Trl|Ter|Loop|Hwy|Run|Path)\b\.?)", seg, re.I)
            return m.group(1) if m else seg
    return ""


def mail_place(mail):
    """Best-effort 'City, ST' from a mailing string (US only)."""
    m = re.search(r"([A-Za-z .'-]+?),?\s+(Texas|Nevada|[A-Z][a-zA-Z]),?\s+(\d{5})", mail or "")
    if not m:
        return ""
    city = re.sub(r".*\b(Dr|St|Ave|Rd|Ln|Way|Ct|Cir|Blvd|Pl|Pkwy|Trl|Box \d+|Apt \w+|Ste \w+|# ?\w+)\b", "",
                  m.group(1)).strip(" ,")
    st = STATES.get(m.group(2).upper(), m.group(2).upper()[:2])
    return f"{city.title()}, {st}" if city else st


def dallas_rows(path, heirs):
    rows = json.load(open(path))
    hdr, out = rows[0], []
    hj = heirs.get("d_hj", []) if heirs else []
    ac = heirs.get("d_ac", []) if heirs else []
    for i, r in enumerate(rows[1:], start=2):
        d = dict(zip(hdr, r))
        k = i - 30
        if 0 <= k < len(hj) and hj[k][0]:
            d["Who to Call"] = hj[k][0]
        if 0 <= k < len(ac) and ac[k][0]:
            d["Notes"] = ac[k][0]
        out.append(d)
    return out


def vegas_rows(path, heirs):
    rows = json.load(open(path))
    hdr, out = rows[0], []
    hj = heirs.get("v_hj", []) if heirs else []
    ac = heirs.get("v_ac", []) if heirs else []
    for i, r in enumerate(rows[1:], start=2):
        d = dict(zip(hdr, r))
        k = i - 2
        if 0 <= k < len(hj) and hj[k][0]:
            d["Who to Call"] = hj[k][0]
        if 0 <= k < len(ac) and ac[k][0]:
            d["Notes"] = ac[k][0]
        out.append(d)
    return out


def phones(d):
    p = txt(d.get("Phone"))
    backup = [x.strip() for x in txt(d.get("Backup Phones")).split("|") if x.strip()]
    return p, backup


def rec_residential(d, market, state, list_name, record_link):
    owner = txt(d.get("Owner of Record"))
    who = txt(d.get("Who to Call"))
    mail = txt(d.get("Mailing Address"))
    phone, backup = phones(d)
    city = txt(d.get("City"))
    flags = txt(d.get("Call Flags"))
    reasons = [x.strip() for x in txt(d.get("Why It Scored")).split(";") if x.strip()]
    return {
        "market": market, "list": list_name, "address": txt(d.get("Property Address")), "city": city, "state": state,
        "zip": txt(d.get("ZIP")), "score": num(d.get("Score")) or 0, "owner": owner, "who": who, "mailing": mail,
        "phone": phone, "backup_phones": backup, "email": txt(d.get("Email")), "line_type": txt(d.get("Line Type")),
        "match": num(d.get("Match Confidence")), "dnc": txt(d.get("DNC")), "flags": flags, "reasons": reasons,
        "taxes_owed": num(d.get("Taxes Owed ($)")), "value": num(d.get("DCAD Value ($)") or d.get("Taxable Value ($)")),
        "years_behind": txt(d.get("Years Behind")), "beds": num(d.get("Beds")), "baths": num(d.get("Baths")),
        "sqft": num(d.get("Sq Ft")), "built": txt(d.get("Built")), "notes": txt(d.get("Notes")),
        "record": record_link, "type": "Single-family home",
    }


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--dallas", type=Path, required=True)
    ap.add_argument("--vegas", type=Path, required=True)
    ap.add_argument("--heirs", type=Path)
    ap.add_argument("--lowrate", type=Path, required=True)
    ap.add_argument("--commercial", type=Path, required=True)
    ap.add_argument("--out", type=Path, required=True)
    a = ap.parse_args()
    a.out.mkdir(parents=True, exist_ok=True)
    heirs = json.load(open(a.heirs)) if a.heirs else {}
    recs = []

    for d in dallas_rows(a.dallas, heirs):
        link = re.search(r'HYPERLINK\("([^"]+)"', txt(d.get("Record")))
        recs.append(rec_residential(d, "Dallas, TX", "TX", "Distressed homes", link.group(1) if link else ""))
    for d in vegas_rows(a.vegas, heirs):
        link = re.search(r'HYPERLINK\("([^"]+)"', txt(d.get("Record")))
        recs.append(rec_residential(d, "Las Vegas, NV", "NV", "Distressed homes", link.group(1) if link else ""))

    for r in csv.DictReader(a.lowrate.open()):
        if re.search(r"CATECHUMEN|CHURCH", r["owner"], re.I):
            continue
        reasons = [x.strip() for x in r["why"].split(";") if x.strip()]
        hist = [x.strip() for x in r["history_signals"].split(";") if x.strip()]
        inst = r["deed_instrument"]
        loan = (f"Bought {r['deed_date']} (record-low rates). Purchase deed {inst}"
                + (f" recorded {r['deed_recorded']}" if r["deed_recorded"] else "")
                + ". Check the deed of trust (lender + amount) recorded the same day at the County Clerk."
                if inst else f"Bought {r['deed_date']} (record-low rates). Confirm a loan exists at the County Clerk.")
        if inst.startswith("Vol") or (inst[:4].isdigit() and int(inst[:4]) < 2020):
            loan += " NOTE: the deed on file is older than 2020, so the 2020-21 transfer was likely an inheritance, not a financed purchase."
        mail = ", ".join(x for x in [r["mail_address"].title(), r["mail_city"].title(),
                                     STATES.get(r["mail_state"].upper(), r["mail_state"]), r["mail_zip"][:5]] if x)
        recs.append({
            "market": "Dallas, TX", "list": "Low-rate buyers (2020-21)", "address": r["address"].title(),
            "city": re.sub(r"\s*\(DALLAS CO\)", "", r["city"]).title(), "state": "TX", "zip": r["zip"][:5],
            "score": min(100, float(r["score_new"])), "owner": r["owner"].title().strip(" &"), "who": "",
            "mailing": mail, "phone": "", "backup_phones": [], "email": "", "line_type": "", "match": None, "dnc": "",
            "flags": "", "reasons": reasons + hist, "taxes_owed": num(r["amount_due"]), "value": num(r["market_value"]),
            "years_behind": (r["years_delinquent"] + " yrs") if r["years_delinquent"] else "",
            "beds": num(r["beds"]), "baths": num(r["baths"]), "sqft": num(r["living_sqft"]), "built": r["year_built"],
            "notes": "", "loan": loan, "value_2022": num(r["value_2022"]),
            "record": DCAD.format(a=r["account"]), "type": "Single-family home",
        })

    rows = json.load(open(a.commercial))
    hdr = rows[0]
    for row in rows[1:]:
        d = dict(zip(hdr, row))
        why = re.sub(r";?\s*(same (owner|PO box|mailing)[^;]*|owns the fourplex next door too[^;]*)", "", d["Why It Scored"])
        reasons = [x.strip() for x in why.split(";") if x.strip()]
        addr = d["Property Address"] if not d["Property Address"].startswith("(") else ""
        recs.append({
            "market": "Las Vegas, NV", "list": "Commercial", "address": addr, "city": d["Area"] or "Las Vegas",
            "state": "NV", "zip": "", "score": float(d["Score"]), "owner": d["Owner of Record"], "who": d["Name to Search"]
            if d["Name to Search"] and ENTITY.search(d["Owner of Record"]) else "", "mailing": d["Owner Mailing Address"],
            "phone": "", "backup_phones": [], "email": "", "line_type": "", "match": None, "dnc": "", "flags": "",
            "reasons": reasons, "taxes_owed": num(d["Taxes Owed ($)"]), "value": num(d["Taxable Value ($)"]),
            "years_behind": "", "beds": None, "baths": None, "sqft": None, "built": txt(d["Built"]),
            "last_sale": d["Last Sale"], "last_sale_price": num(d["Last Sale Price ($)"]), "notes": "",
            "type": re.sub(r"^\d+\.\d+ - ", "", d["Property Type (County Land Use)"]), "apn": txt(d["APN"]),
            "record": CLARK.format(a=re.sub(r"\D", "", txt(d["APN"]))), "search_name": d["Name to Search"],
            "search_place": d["Search City, ST"],
        })

    # de-duplicate the same property appearing in two lists
    merged, seen = [], {}
    for r in recs:
        k = (norm_addr(r["address"]), r["state"]) if r["address"] else (id(r), "")
        if k in seen:
            m = seen[k]
            m["also_in"] = sorted(set(m.get("also_in", []) + [r["list"]]))
            m["reasons"] += [x for x in r["reasons"] if x not in m["reasons"]]
            for f in ("loan", "value_2022", "phone", "email", "who"):
                if r.get(f) and not m.get(f):
                    m[f] = r[f]
            m["score"] = max(m["score"], r["score"])
            continue
        seen[k] = r
        merged.append(r)
    recs = merged

    # owner research from the data itself
    by_owner = defaultdict(list)
    for r in recs:
        by_owner[norm_addr(re.sub(r"\b(EST(ATE)? OF|ESTATE|LIFE EST\w*|ETAL|JR|SR)\b", "", r["owner"].upper()))].append(r)
    for r in recs:
        ot = owner_type(r["owner"])
        r["owner_type"] = ot
        place = mail_place(r["mailing"]) or r.get("search_place", "")
        r["owner_location"] = place
        same = [x for x in by_owner[norm_addr(re.sub(r"\b(EST(ATE)? OF|ESTATE|LIFE EST\w*|ETAL|JR|SR)\b", "",
                                                       r["owner"].upper()))] if x is not r]
        r["other_properties"] = [f"{x['address'] or x.get('apn', '')}, {x['city']} ({x['list']})" for x in same][:8]
        prof = [ot]
        loc_state = place[-2:] if place else ""
        if not r["mailing"]:
            pass
        elif norm_addr(r["address"]) and norm_addr(r["address"]).split()[0:2] == norm_addr(r["mailing"]).split()[0:2]:
            prof.append("tax bill goes to the property (likely lives there)")
        elif loc_state and loc_state != r["state"]:
            prof.append(f"lives out of state ({place})")
        elif re.search(r"\bP ?O BOX\b", r["mailing"], re.I):
            prof.append(f"tax bill goes to a PO box ({place})")
        else:
            prof.append(f"tax bill goes elsewhere ({place or r['mailing']})")
        if re.search(r"\bC/O\b|^%", r["mailing"], re.I):
            prof.append("bill is sent in care of another person/company")
        if same:
            prof.append(f"owns {len(same) + 1} properties on this map")
        r["owner_profile"] = "; ".join(prof)

        # contact plan
        c = []
        if r["phone"]:
            c.append({"kind": "phone", "label": f"Call {r['phone']}" + (f" ({r['line_type']})" if r["line_type"] else ""),
                      "value": r["phone"]})
            for b in r["backup_phones"][:4]:
                c.append({"kind": "phone", "label": f"Backup {b}", "value": b})
        if r["email"]:
            c.append({"kind": "email", "label": r["email"], "value": r["email"]})
        st2 = place if place and len(place) > 2 else (place or r["state"])
        if ot == "Company / LLC":
            sos = NV_SOS if r["state"] == "NV" else TX_SOS
            c.append({"kind": "link", "label": "Look up the company's managers / registered agent (Secretary of State)", "url": sos})
            if r.get("who"):
                c.append({"kind": "link", "label": f"Search {r['who']} (TruePeopleSearch)",
                          "url": TPS.format(n=q(r["who"]), c=q(st2))})
        else:
            name = r.get("search_name") or ""
            if not name:
                o = re.sub(r"\b(EST(ATE)? OF|ESTATE|LIFE EST\w*|ETAL|ET AL|JR|SR|TRUST|TRS|FAMILY|LIVING|REVOCABLE)\b", "",
                           r["owner"].upper()).split("&")[0].split()
                name = f"{o[1].title()} {o[0].title()}" if len(o) >= 2 else ""
            if ot.startswith("Estate"):
                ms = mail_street(r["mailing"])
                if ms:
                    c.append({"kind": "link", "label": f"Who lives at {ms} now (tax-bill address, likely heirs)",
                              "url": TPS_ADDR.format(s=q(ms), c=q(st2))})
                if not ms or norm_addr(ms).split()[:2] != norm_addr(r["address"]).split()[:2]:
                    c.append({"kind": "link", "label": f"Who lives at {r['address']} now",
                              "url": TPS_ADDR.format(s=q(r["address"]), c=q(f"{r['city']}, {r['state']}"))})
                c.append({"kind": "link", "label": "Probate case search (names the executor/administrator)",
                          "url": DAL_PROBATE if r["state"] == "TX" else CLARK_COURT})
            if name:
                c.append({"kind": "link", "label": f"Search {name} in {st2} (TruePeopleSearch)",
                          "url": TPS.format(n=q(name), c=q(st2))})
        c.append({"kind": "link", "label": "Loans, liens & deed history (County "
                  + ("Clerk" if r["state"] == "TX" else "Recorder") + ")",
                  "url": DAL_CLERK if r["state"] == "TX" else CLARK_RECORDER})
        c.append({"kind": "mail", "label": f"Mail a letter: {r['mailing']}" if r["mailing"] else "Mail the property address"})
        r["contacts"] = c
        if r["phone"]:
            r["next_step"] = ("Call " + (r["who"] or "the owner") + ". " +
                              ("Ask for the family; the line is in the deceased owner's name. " if "deceased" in r["flags"].lower() else "") +
                              ("Low match confidence: confirm you have the right person first. " if "LOW CONFIDENCE" in r["flags"] else ""))
        elif ot.startswith("Estate"):
            r["next_step"] = "Find the heir: check probate, then the tax-bill address. Mail an 'Estate of' letter meanwhile."
        elif ot == "Company / LLC":
            r["next_step"] = "Look up the LLC's manager on the Secretary of State site, then skip-trace that person."
        else:
            r["next_step"] = "Skip-trace for a phone (or use the people-search link), then call. Mail a letter meanwhile."

    # rank across lists
    mx = defaultdict(float)
    for r in recs:
        mx[r["list"]] = max(mx[r["list"]], r["score"])
    for r in recs:
        s = 85 * r["score"] / mx[r["list"]] if mx[r["list"]] else 0
        if r["phone"]:
            s += 15 if (r["match"] or 0) >= 85 else 10
        elif r.get("who"):
            s += 7
        if r["dnc"] and r["dnc"].lower() not in ("clear", ""):
            s -= 10
        r["deal_score"] = round(min(100, s), 1)
    recs.sort(key=lambda r: (-r["deal_score"], -((r["taxes_owed"] or 0) / (r["value"] or 1e9)), -(r["taxes_owed"] or 0)))
    for i, r in enumerate(recs, 1):
        r["rank"] = i

    # geocode (Census batch, cached)
    cache_p = a.out / "geocache.json"
    cache = json.load(open(cache_p)) if cache_p.exists() else {}
    todo = []
    for i, r in enumerate(recs):
        if not r["address"]:
            continue
        key = f"{r['address']}|{r['city']}|{r['state']}|{r['zip']}"
        r["_gk"] = key
        if key not in cache:
            todo.append((str(i), r["address"], r["city"], r["state"], r["zip"]))
    for start in range(0, len(todo), 500):
        chunk = todo[start:start + 500]
        buf = io.StringIO()
        csv.writer(buf).writerows(chunk)
        boundary = "----dealmap"
        body = (f"--{boundary}\r\nContent-Disposition: form-data; name=\"benchmark\"\r\n\r\nPublic_AR_Current\r\n"
                f"--{boundary}\r\nContent-Disposition: form-data; name=\"addressFile\"; filename=\"a.csv\"\r\n"
                f"Content-Type: text/csv\r\n\r\n{buf.getvalue()}\r\n--{boundary}--\r\n").encode()
        req = urllib.request.Request(CENSUS, data=body, headers={"Content-Type": f"multipart/form-data; boundary={boundary}"})
        for t in range(3):
            try:
                with urllib.request.urlopen(req, timeout=600) as resp:
                    out = resp.read().decode("utf-8", "replace")
                break
            except Exception as e:  # noqa: BLE001
                print("geocode retry", e)
                time.sleep(5 * (t + 1))
        else:
            continue
        for row in csv.reader(io.StringIO(out)):
            if len(row) >= 6 and row[2] == "Match":
                lon, lat = row[5].split(",")
                r = recs[int(row[0])]
                cache[r["_gk"]] = [float(lat), float(lon)]
            elif row:
                r = recs[int(row[0])]
                cache[r["_gk"]] = None
    json.dump(cache, open(cache_p, "w"))
    for r in recs:
        ll = cache.get(r.pop("_gk", ""), None)
        r["lat"], r["lon"] = (ll if ll else (None, None))
    json.dump(recs, open(a.out / "deals.json", "w"))
    print(f"{len(recs)} deals; {sum(1 for r in recs if r['lat'])} mapped → {a.out / 'deals.json'}")


if __name__ == "__main__":
    main()

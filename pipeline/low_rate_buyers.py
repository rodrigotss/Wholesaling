#!/usr/bin/env python3
"""
Owners who bought during the record-low mortgage-rate window (default
Jul 2020 - Dec 2021, when the 30-year average was ~2.65-3.1%), ranked by
motivation. These are subject-to candidates: if they financed the purchase,
their loan is far below today's rates and worth taking over.

Source: data/dallas.sqlite (DCAD deed transfer date + Dallas County TRW
delinquent tax roll), built by build_dallas_db.py.

Caveats: Texas is a non-disclosure state, so DCAD has no sale price and no
loan data. A deed date in the window means they BOUGHT then, not that they
financed. Confirm the deed of trust at the Dallas County Clerk before
pitching subject-to. Owners who only refinanced in 2020-21 are not visible.

Usage:
  python3 pipeline/low_rate_buyers.py --top 200 --out out/low-rate
"""

import argparse
import csv
import re
import sqlite3
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
ORG = re.compile(r"\b(FOUNDATION|MUTUAL|NON ?PROFIT|NON\b|MINISTR\w*|CHURCH|FELLOWSHIP|ASSOCIATION|SOCIETY|"
                 r"FREEDOM|TRUSTEES?|SERIES|LLC|L L C|INC|CORP|LTD|LP|HOLDINGS|PROPERTIES|INVESTMENTS?|HOMES|"
                 r"CAPITAL|VENTURES|PARTNERS|GROUP|FUND|BANK|AUTHORITY|DISTRICT|DEVELOPMENT|ACQUISITIONS?|CONSTRUCTION|"
                 r"NEIGHBORHOOD|BUILDERS|REMODEL\w*|RENOVATIONS?|SOLUTIONS|REALTY)\b")

Q = """
select p.*, t.first_year, t.years_delinquent, t.amount_due, t.tax_suit, t.bankruptcy, t.payment_plan
from parcels p left join tax_delinquent t on t.account = p.account
where p.deed_date between ? and ?
  and p.sptd_code like 'A1%' and not p.corporate_owner and not p.government_owner
  and p.market_value between ? and ?
"""


def score(r):
    s, why = 0, []
    bought = int(r["deed_date"][:4])
    if r["amount_due"] and (r["first_year"] or bought) < bought:
        # back taxes older than the purchase: usually a cash / tax-sale buyer, not a low-rate loan
        s += 5
        why.append(f"taxes delinquent since {r['first_year']}, before the {bought} purchase (likely cash buyer)")
    elif r["amount_due"]:
        s += 30 + min(20, 5 * (r["years_delinquent"] or 0))
        why.append(f"taxes {r['years_delinquent']}yr delinquent (${r['amount_due']:,.0f})")
        if r["tax_suit"]:
            s += 15; why.append("tax suit filed")
        if r["bankruptcy"]:
            s += 15; why.append("bankruptcy")
        if r["payment_plan"]:
            s -= 10; why.append("on a payment plan")
    if r["estate_owner"] or r["inherited"]:
        s += 15; why.append("estate/inherited")
    if r["out_of_state"]:
        s += 20; why.append(f"out-of-state owner ({r['mail_state']})")
    elif r["mail_differs"]:
        s += 15; why.append("absentee owner (likely landlord)")
    if not r["homestead"] and not r["mail_differs"]:
        s += 5; why.append("no homestead exemption")
    cond = (r["condition"] or "").upper()
    if cond in ("POOR", "VERY POOR", "UNSOUND", "UNDESIRABLE"):
        s += 10; why.append(f"condition {cond.lower()}")
    return s, why


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--start", default="2020-07-01")
    ap.add_argument("--end", default="2021-12-31")
    ap.add_argument("--min-value", type=float, default=60000)
    ap.add_argument("--max-value", type=float, default=450000)
    ap.add_argument("--min-score", type=int, default=15)
    ap.add_argument("--top", type=int, default=200)
    ap.add_argument("--db", type=Path, default=REPO / "data" / "dallas.sqlite")
    ap.add_argument("--out", type=Path, required=True)
    a = ap.parse_args()
    a.out.mkdir(parents=True, exist_ok=True)
    c = sqlite3.connect(a.db)
    c.row_factory = sqlite3.Row
    rows = c.execute(Q, (a.start, a.end, a.min_value, a.max_value)).fetchall()
    leads = []
    for r in rows:
        if ORG.search(r["owner"].upper()) or ORG.search((r["mail_address"] or "").upper()):
            continue
        s, why = score(r)
        if s >= a.min_score:
            leads.append({**dict(r), "score": s, "why": "; ".join(why)})
    leads.sort(key=lambda d: (-d["score"], -(d["amount_due"] or 0), d["deed_date"]))
    cols = ["score", "address", "city", "zip", "owner", "deed_date", "market_value", "beds", "baths", "living_sqft",
            "year_built", "mail_address", "mail_city", "mail_state", "mail_zip", "amount_due", "years_delinquent",
            "account", "why"]
    with (a.out / "low_rate_buyers.csv").open("w", newline="") as f:
        w = csv.DictWriter(f, fieldnames=cols, extrasaction="ignore")
        w.writeheader()
        w.writerows(leads[:a.top])
    print(f"{len(rows):,} bought {a.start}..{a.end}; {len(leads):,} with a motivation signal; "
          f"top {min(a.top, len(leads))} → {a.out / 'low_rate_buyers.csv'}")


if __name__ == "__main__":
    main()

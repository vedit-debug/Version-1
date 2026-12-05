r"""Work out the MIS numbers with the MIS tracker's own code (5 Dec 2026). Run by mis_run.py as its own process.

MIS Py\update_tracker_inplace.py is loaded as it is and its calculations are called brand by brand
(compute_brand: ClickHouse, the TAT deposit and withdrawal files, the GA traffic sheet, the PG rate sheet), exactly
as the daily MIS run does. Only its file locations are pointed at this computer, and nothing is written to Excel:
the results go to a JSON file that mis_run.py stores for the site.

    python mis_compute.py OUT.json [--backfill]
"""
import datetime as dt
import importlib.util
import json
import ntpath
import os
import sys
from collections import defaultdict

import config


def here_path(win_path):
    """The tracker names files by their place on the MIS PC. Use that place when it exists here; otherwise the file
    of the same name in PYTH (any letter case, since Windows does not care and Linux does)."""
    if os.path.exists(win_path):
        return win_path
    name = ntpath.basename(win_path)
    try:
        for f in os.listdir(config.PYTH_DIR):
            if f.lower() == name.lower():
                return os.path.join(config.PYTH_DIR, f)
    except OSError:
        pass
    return os.path.join(config.PYTH_DIR, name)


def load_tracker():
    path = os.path.join(config.MIS_PY_DIR, "update_tracker_inplace.py")
    if not os.path.exists(path):
        raise SystemExit(f"MIS tracker not found: {path}")
    sys.path.insert(0, config.MIS_PY_DIR)
    spec = importlib.util.spec_from_file_location("update_tracker_inplace", path)
    T = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(T)                       # settings only; its main() is not run
    # file places for this computer (unchanged on the MIS PC itself)
    tdir = T.TELEGRAM_DIR if os.path.isdir(T.TELEGRAM_DIR) else config.TELEGRAM_DIR
    T.TELEGRAM_DIR = tdir
    for b in T.BRANDS:
        b["env"] = here_path(b["env"])
        for k in ("dep_file", "wid_file"):
            if b.get(k):
                b[k] = os.path.join(tdir, ntpath.basename(b[k]))
    for k in ("GA_CLIENT_SECRET", "GA_AUTH_USER", "GA_SHEET_IDS_JSON"):
        setattr(T, k, here_path(getattr(T, k)))
    T.DRY_RUN = True                                 # belt and braces: nothing here may write the workbook
    return T


def match(T, labels, label):
    """The layout row a tracker label belongs to (the tracker's own matching: spacing/case and its aliases)."""
    rows = {T._norm(x): x for x in labels}
    hit = rows.get(T._norm(label))
    if hit is None:
        for alt in T.LABEL_ALIASES.get(label, []):
            hit = rows.get(T._norm(alt))
            if hit:
                break
    return hit


def main(argv):
    out_path = argv[0]
    T = load_tracker()
    with open(config.MIS_LAYOUT, encoding="utf-8") as f:
        L = json.load(f)
    tabs = {t["tab"].lower(): t for t in L["tabs"]}
    print(f"[mis] tracker loaded; T-1 = {T.TMINUS1}; ClickHouse days {T.RANGE['s']}..{T.RANGE['e']}; "
          f"files and TAT from {T.TELEGRAM_DIR}", flush=True)
    try:
        T.GA_DATA = T.load_ga_traffic()
    except Exception as e:
        print(f"[mis] GA traffic skipped: {type(e).__name__}: {e}"); T.GA_DATA = {}
    try:
        T.PG_RATES = T.load_pg_rates()
    except Exception as e:
        print(f"[mis] PG rates skipped: {type(e).__name__}: {e}"); T.PG_RATES = {}
    t1 = dt.date.fromisoformat(T.TMINUS1)
    month_dates = [(t1.replace(day=1) + dt.timedelta(days=i)).isoformat() for i in range(t1.day)]
    result = {"tminus1": T.TMINUS1, "month": T.MONTH_PREFIX, "tabs": {}, "failed": {}}
    acc = defaultdict(lambda: {"ov_s": 0, "ov_t": 0, "ftd_s": 0, "ftd_t": 0})
    for b in T.BRANDS:
        t = tabs.get(b["tab"].lower())
        if not t:
            print(f"[mis] {b['tab']}: no such tab in the layout - skipped"); continue
        print(f"\n[mis] ===== {b['tab']} ({b['name']}) =====", flush=True)
        try:
            per, mtd, dep_counts = T.compute_brand(b, list(T.RECENT), month_dates)
        except Exception as e:
            print(f"[mis] {b['tab']} FAILED: {type(e).__name__}: {e}")
            result["failed"][t["tab"]] = f"{type(e).__name__}: {str(e)[:300]}"
            continue
        labels = [r["label"] for r in t["rows"]]
        P, M, unmatched = {}, {}, []
        for label, series in per.items():
            hit = match(T, labels, label)
            if hit:
                P.setdefault(hit, {}).update({k: v for k, v in series.items() if v is not None})
            else:
                unmatched.append(label)
        for label, v in mtd.items():
            hit = match(T, labels, label)
            if hit and v is not None:
                M[hit] = v
        if t["tab"] == "Tezbd":                      # the tracker writes 0 into Tez-BD's empty current-month days
            for label in list(P):
                for iso in month_dates:
                    P[label].setdefault(iso, 0.0)
        if unmatched:
            print(f"[mis] {b['tab']}: not on the tab, left out: {sorted(set(unmatched))}")
        result["tabs"][t["tab"]] = {"per": P, "mtd": M}
        if b["name"] in ("t8", "pw", "k2", "jk"):   # the Overall tab pools these four (as write_overall does)
            for key, c in dep_counts.items():
                for f in ("ov_s", "ov_t", "ftd_s", "ftd_t"):
                    acc[key][f] += c.get(f, 0)
    if acc and "overall" in tabs:
        labels = [r["label"] for r in tabs["overall"]["rows"]]
        rate = lambda c, s, n: (c[s] / c[n]) if c[n] else 0.0
        P = {"Overall Approval Rate": {}, "FTD Lines Approval Rate": {}}
        M = {}
        for key, c in acc.items():
            if key == "MTD":
                M["Overall Approval Rate"], M["FTD Lines Approval Rate"] = rate(c, "ov_s", "ov_t"), rate(c, "ftd_s", "ftd_t")
            else:
                P["Overall Approval Rate"][key] = rate(c, "ov_s", "ov_t")
                P["FTD Lines Approval Rate"][key] = rate(c, "ftd_s", "ftd_t")
        result["tabs"][tabs["overall"]["tab"]] = {
            "per": {match(T, labels, k): v for k, v in P.items() if match(T, labels, k)},
            "mtd": {match(T, labels, k): v for k, v in M.items() if match(T, labels, k)}}
    with open(out_path, "w", encoding="utf-8") as f:
        json.dump(result, f)
    print(f"\n[mis] done: {len(result['tabs'])} tab(s), {len(result['failed'])} failed", flush=True)
    return 0 if result["tabs"] else 2


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))

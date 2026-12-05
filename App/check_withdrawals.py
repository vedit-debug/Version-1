"""Which source has the right withdrawals? One month, day by day, from three places:

  TAT files      the cache of this site (status 2 and 3, by Wid_End_Time)   - the reference
  Metabase       pekaplay_ch.withdrawal_report (the table the VIP bot uses), read every way that could be right:
                 status approved or approved + completed, each date column, all rows or only this brand's rows
  ClickHouse     withdrawals_settled, one row per id (gross, no status column): what the site uses when TAT files are missing

Run  10_check_withdrawals.bat            last month, or this month up to yesterday
     python check_withdrawals.py 2026-11  a month of your choice
Nothing is changed anywhere; the result is printed and saved as an Excel file in data\\explore.
"""
import datetime as dt
import os
import sys

import cache
import ch_live
import config
import vip

MB_TABLE = "pekaplay_ch.withdrawal_report"
BRANDS = ["T8", "PW", "K2"]


def _span(arg=None, today=None):
    """(first day, last day) to compare: the month given, or yesterday's month up to yesterday."""
    today = today or dt.date.today()
    yday = today - dt.timedelta(days=1)
    if arg:
        first = dt.date(int(arg[:4]), int(arg[5:7]), 1)
        last = (first.replace(day=28) + dt.timedelta(days=4)).replace(day=1) - dt.timedelta(days=1)
        return first, min(last, yday)
    return yday.replace(day=1), yday


def _num(col):
    return f"toFloat64OrZero(toString(`{col}`))"


def _when(col, typ):
    return f"`{col}`" if "Date" in typ else f"parseDateTimeBestEffortOrNull(toString(`{col}`))"


def tat_days(con, brand, first, last):
    q = f"""SELECT substr(end_ts,1,10), COUNT(*), SUM(amount), SUM(COALESCE(commission,0)) FROM wd
            WHERE brand=? AND status IN {cache._SUCC} AND end_ts >= ? AND end_ts < ? GROUP BY 1"""
    return {d: (n, a or 0.0, c or 0.0) for d, n, a, c in
            con.execute(q, (brand, first.isoformat() + " 00:00:00", (last + dt.timedelta(days=1)).isoformat() + " 00:00:00"))}


MB_SETS = [("approved", "lower(toString(status)) = 'approved'"),
           ("approved + completed", "lower(toString(status)) IN ('approved', 'completed')")]


def _brand_values(brand, values):
    """The brand_name values of the report that belong to this brand (the report of one Metabase can hold several brands)."""
    b = config.BRANDS.get(brand, {})
    squash = lambda x: "".join(ch for ch in str(x).lower() if ch.isalnum())
    hit = [v for v in values if any(squash(m) in squash(v) for m in b.get("match", [])) and not any(squash(x) in squash(v) for x in b.get("exclude", []))]
    return hit


def metabase(brand, first, last, tat, log):
    """Every way of reading the report is tried: status set x date column x (all rows / this brand's rows).
    Returns {"cols", "status", "tries": {(rows, statuses, date column): {day: (count, paid)}}, "best", "amt"}."""
    mb = vip.Metabase(brand)
    try:
        _, rows = mb.query(f"DESCRIBE TABLE {MB_TABLE}")
    except Exception:
        db, tb = MB_TABLE.split(".")
        _, rows = mb.query(f"SELECT name, type FROM system.columns WHERE database = '{db}' AND table = '{tb}'")
    cols = [(str(r[0]), str(r[1])) for r in rows]
    if not cols:
        raise RuntimeError(f"{MB_TABLE} not found in this Metabase")
    names = {c.lower(): c for c, _ in cols}
    amt = names.get("amount_paid") or next((c for c, _ in cols if "amount" in c.lower()), None)
    if not amt or "status" not in names:
        raise RuntimeError(f"{MB_TABLE}: no amount or status column ({', '.join(c for c, _ in cols)[:200]})")
    a, b = first.isoformat(), (last + dt.timedelta(days=1)).isoformat()
    dates = [(c, t) for c, t in cols if "Date" in t or any(x in c.lower() for x in ("time", "date", "created", "updated"))]
    main = next(((c, t) for c, t in dates if c.lower() == "timestamp"), dates[0] if dates else None)
    if not main:
        raise RuntimeError(f"{MB_TABLE}: no date column found")
    w = _when(*main)
    bn = names.get("brand_name")
    bsel = f"toString(`{bn}`)" if bn else "''"
    _, st = mb.query(f"SELECT {bsel} AS b, toString(status) AS s, count() AS n, sum({_num(amt)}) AS paid FROM {MB_TABLE} "
                     f"WHERE {w} >= toDateTime('{a} 00:00:00') AND {w} < toDateTime('{b} 00:00:00') GROUP BY b, s ORDER BY b, n DESC")
    status = [(str(x), str(s), int(n or 0), float(p or 0)) for x, s, n, p in st]
    filters = [("all rows of the report", "1")]
    values = sorted({x for x, _, _, _ in status})
    mine = _brand_values(brand, values)
    if bn and len(values) > 1 and mine:
        quoted = ", ".join("'" + v.replace("'", "") + "'" for v in mine)
        filters.append((f"brand_name {' / '.join(mine)}", f"toString(`{bn}`) IN ({quoted})"))
    tries = {}
    for flabel, fsql in filters:
        for slabel, ssql in MB_SETS:
            for c, t in dates:
                w = _when(c, t)
                try:
                    _, rs = mb.query(f"SELECT toString(toDate({w})) AS d, count() AS n, sum({_num(amt)}) AS paid FROM {MB_TABLE} "
                                     f"WHERE {w} >= toDateTime('{a} 00:00:00') AND {w} < toDateTime('{b} 00:00:00') AND {ssql} AND {fsql} GROUP BY d ORDER BY d")
                    got = {str(d)[:10]: (int(n or 0), float(p or 0)) for d, n, p in rs}
                    if got:
                        tries[(flabel, slabel, c)] = got
                except Exception as e:
                    log(f"   {brand}: Metabase {slabel} by {c} skipped ({str(e)[:120]})")
    if not tries:
        raise RuntimeError("no rows could be read from the report for these days")
    best = min(tries, key=lambda k: _miss(tries[k], tat)) if tat else next(iter(tries))
    return {"cols": cols, "status": status, "tries": tries, "best": best, "amt": amt, "brands": values}


def _miss(got, tat):
    """How far a reading is from the TAT: the sum of the daily differences."""
    return sum(abs(got.get(d, (0, 0))[1] - v[1]) for d, v in tat.items()) + sum(p for d, (n, p) in got.items() if d not in tat)


def _close(got, tat, share=0.01):
    return sum(1 for d, v in tat.items() if abs(got.get(d, (0, 0))[1] - v[1]) <= share * v[1])


def clickhouse(brand, first, last):
    cl = ch_live.client(brand)
    a, b = first.isoformat(), (last + dt.timedelta(days=1)).isoformat()
    q = f"""SELECT toString(toDate(u)) AS d, count() AS n, sum(amt) AS gross
            FROM (SELECT id, argMax(toFloat64OrZero(toString(amount)), updated_at) AS amt, max(updated_at) AS u FROM `withdrawals_settled` GROUP BY id)
            WHERE u >= toDateTime('{a} 00:00:00') AND u < toDateTime('{b} 00:00:00') GROUP BY d ORDER BY d"""
    return {str(d)[:10]: (int(n or 0), float(g or 0)) for d, n, g in cl.query(q).result_rows}


def _pct(x, base):
    return "n/a" if not base else f"{(x - base) / base * 100:+.2f}%"


def run(arg=None, log=print, today=None, save=True):
    first, last = _span(arg, today)
    days = [(first + dt.timedelta(days=i)).isoformat() for i in range((last - first).days + 1)]
    con = cache.connect()
    log(f"Withdrawals {first} to {last}, day by day. Reference = TAT files (status 2 and 3, by Wid_End_Time, Amount_Paid).")
    out = {}
    for brand in BRANDS:
        tat = tat_days(con, brand, first, last)
        r = out[brand] = {"tat": tat}
        t_net, t_com = sum(v[1] for v in tat.values()), sum(v[2] for v in tat.values())
        log(f"\n{config.BRANDS[brand]['name'] if brand in config.BRANDS else brand}")
        log(f"   TAT        {sum(v[0] for v in tat.values()):>9,} withdrawals   paid {t_net:>16,.0f}   commission {t_com:>12,.0f}   ({len(tat)} of {len(days)} days held)")
        if not tat:
            log("   no TAT withdrawals held for these days: run 3_refresh.bat first")
        try:
            m = r["mb"] = metabase(brand, first, last, tat, log)
            order = sorted(m["tries"], key=lambda k: _miss(m["tries"][k], tat))
            for i, k in enumerate(order[:6]):
                got = m["tries"][k]; tot = sum(v[1] for v in got.values())
                log(f"   {'Metabase  ' if i == 0 else '          '} {sum(v[0] for v in got.values()):>9,} withdrawals   paid {tot:>16,.0f}   {_pct(tot, t_net)} against TAT   "
                    f"{_close(got, tat)} of {len(tat)} days within 1%   [{k[1]}, by {k[2]}, {k[0]}]" + ("   <- closest" if i == 0 else ""))
            if len(m["brands"]) > 1:
                log("              brands inside this report: " + ", ".join(v or "(blank)" for v in m["brands"]))
        except Exception as e:
            r["mb_error"] = f"{type(e).__name__}: {str(e)[:300]}"; log("   Metabase   FAILED " + r["mb_error"])
        try:
            ch = r["ch"] = clickhouse(brand, first, last)
            c_tot = sum(v[1] for v in ch.values())
            log(f"   ClickHouse {sum(v[0] for v in ch.values()):>9,} withdrawals  gross {c_tot:>16,.0f}   {_pct(c_tot, t_net + t_com)} against TAT gross (paid + commission)")
        except Exception as e:
            r["ch_error"] = f"{type(e).__name__}: {str(e)[:300]}"; log("   ClickHouse FAILED " + r["ch_error"])
    con.close()
    path = _save(out, days, first) if save else None
    if path:
        log(f"\nDay-by-day table saved: {path}")
    log("\nHow to read it: the source to trust is the one that stays within a fraction of a percent of the TAT on every day, not only in total.")
    return out, path


def _save(out, days, first):
    from openpyxl import Workbook
    from openpyxl.styles import Alignment, Font, PatternFill
    from openpyxl.utils import get_column_letter as L
    wb = Workbook(); wb.remove(wb.active)
    font, bold, head = Font(name="Arial", size=10), Font(name="Arial", size=10, bold=True), PatternFill("solid", fgColor="DDE6F5")
    heads = ["Day", "TAT count", "TAT paid", "TAT commission", "TAT gross", "Metabase count", "Metabase paid", "Metabase - TAT paid", "Metabase vs TAT %",
             "ClickHouse count", "ClickHouse gross", "ClickHouse - TAT gross", "ClickHouse vs TAT %"]
    for brand, r in out.items():
        ws = wb.create_sheet(brand)
        m = r.get("mb"); k = m["best"] if m else None
        mb = m["tries"][k] if m else {}; ch = r.get("ch") or {}
        ws.append([f"{brand} withdrawals. TAT = status 2 and 3 by Wid_End_Time. Metabase = {MB_TABLE}, "
                   + (f"closest reading: status {k[1]}, {m['amt']} by {k[2]}, {k[0]}" if m else "FAILED: " + r.get("mb_error", "")) + ". ClickHouse = withdrawals_settled, one row per id, by updated_at"
                   + (" (FAILED: " + r["ch_error"] + ")" if r.get("ch_error") else "") + "."])
        ws.append(heads)
        for i, d in enumerate(days, start=3):
            t = r["tat"].get(d, (0, 0.0, 0.0)); md = mb.get(d); c = ch.get(d)
            ws.append([d, t[0], t[1], t[2], f"=C{i}+D{i}", md[0] if md else None, md[1] if md else None,
                       f'=IF(G{i}="","",G{i}-C{i})', f'=IF(OR(G{i}="",C{i}=0),"",G{i}/C{i}-1)',
                       c[0] if c else None, c[1] if c else None, f'=IF(K{i}="","",K{i}-E{i})', f'=IF(OR(K{i}="",E{i}=0),"",K{i}/E{i}-1)'])
        e, t = len(days) + 2, len(days) + 3
        ws.append(["Total"] + [f"=SUM({L(k)}3:{L(k)}{e})" for k in range(2, 8)] + [f"=G{t}-C{t}", f'=IF(C{t}=0,"",G{t}/C{t}-1)',
                  f"=SUM(J3:J{e})", f"=SUM(K3:K{e})", f"=K{t}-E{t}", f'=IF(E{t}=0,"",K{t}/E{t}-1)'])
        for row in ws.iter_rows():
            for c in row:
                c.font = bold if c.row in (1, 2, t) else font
                if c.row == 2:
                    c.fill = head; c.alignment = Alignment(wrap_text=True, vertical="center")
                elif c.row > 2 and c.column in (9, 13):
                    c.number_format = "0.00%"
                elif c.row > 2 and c.column > 1:
                    c.number_format = "#,##0"
        ws.column_dimensions["A"].width = 12
        for k in range(2, 14):
            ws.column_dimensions[L(k)].width = 17
        ws.freeze_panes = "B3"
        if m:
            tat = r["tat"]; t_net = sum(v[1] for v in tat.values())
            ws2 = wb.create_sheet(brand + " Metabase")
            ws2.append(["Every reading of the Metabase report that was tried, closest to the TAT first"])
            ws2.append(["Rows of the report", "Statuses counted", "Dated by", "Withdrawals", "Paid", "Against TAT paid", "Days within 1% of the TAT", "Days"])
            for key in sorted(m["tries"], key=lambda x: _miss(m["tries"][x], tat)):
                got = m["tries"][key]; tot = sum(v[1] for v in got.values())
                ws2.append([key[0], key[1], key[2], sum(v[0] for v in got.values()), tot, (tot / t_net - 1) if t_net else None, _close(got, tat), len(tat)])
            n_try = ws2.max_row
            ws2.append([]); ws2.append(["Statuses in the report for these days (all rows, by the report's main date)"]); ws2.append(["brand_name", "Status", "Rows", "Paid"])
            for srow in m["status"]:
                ws2.append(list(srow))
            ws2.append([]); ws2.append(["Columns of the report", "Type"])
            for c in m["cols"]:
                ws2.append(list(c))
            for row in ws2.iter_rows():
                for c in row:
                    c.font = bold if c.row in (1, 2) or (isinstance(c.value, str) and c.column == 1 and c.value[:8] in ("Statuses", "brand_na", "Columns ")) else font
                    if 3 <= c.row <= n_try and c.column == 6:
                        c.number_format = "0.00%"
                    elif isinstance(c.value, (int, float)):
                        c.number_format = "#,##0"
            for col, wd_ in zip("ABCDEFGH", (34, 24, 22, 14, 18, 18, 26, 8)):
                ws2.column_dimensions[col].width = wd_
    folder = os.path.join(config.DATA_DIR, "explore"); os.makedirs(folder, exist_ok=True)
    path = os.path.join(folder, f"withdrawals_TAT_vs_Metabase_vs_ClickHouse_{first:%Y-%m}.xlsx")
    wb.save(path)
    return path


if __name__ == "__main__":
    run(sys.argv[1] if len(sys.argv) > 1 else None)

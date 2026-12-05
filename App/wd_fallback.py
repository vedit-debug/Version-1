"""Withdrawals from ClickHouse for the days the TAT files have not covered (asked by Vedit, 4 Dec 2026).

The TAT files from Telegram stay the source of withdrawals. When they stop arriving (Telegram down, the login lost,
a server without Telegram), the days after the last TAT file are filled from each brand's ClickHouse table
withdrawals_settled:
  - one row per withdrawal id (the table holds exact duplicates): the row with the latest updated_at;
  - dated by updated_at (the same time as the TAT's Wid_End_Time);
  - its amount is gross, so it is turned into the TAT's paid amount with the brand's own share
    paid / (paid + commission) over the last FB_WD_NET_DAYS days of TAT files.
Chosen over the Metabase report after the 1-3 Dec 2026 check: ClickHouse within about 1.6% of the TAT on every day
for all three brands, Metabase 15-25% low. The table has no status column, so a withdrawal reversed later stays in;
in November it also had days far off (Tez888) and whole days missing (Khel222). These figures stand in only until
the TAT files arrive, and the TAT replaces them as soon as they do.
The rows are kept per player and day in the table wd_fb; vip.py reads the TAT up to the day of its last file and
wd_fb after it. Every refresh reads again the last FB_WD_REREAD_DAYS days.
"""
import datetime as dt
import re

import config

SCHEMA = """
CREATE TABLE IF NOT EXISTS wd_fb(
  brand TEXT NOT NULL, uid INTEGER NOT NULL, d TEXT NOT NULL, amount REAL, gross REAL, n INTEGER,
  PRIMARY KEY(brand, uid, d)) WITHOUT ROWID;
"""


def covered(con, brand):
    """Last day the TAT files cover for the brand (the date of the newest file that held its rows), or None."""
    r = con.execute("SELECT MAX(asof) FROM wd WHERE brand=? AND asof > '2000'", (brand,)).fetchone()
    return r[0][:10] if r and r[0] else None


def net_share(con, brand, until):
    """paid / (paid + commission) over the brand's last FB_WD_NET_DAYS days of TAT withdrawals; 1.0 if unknown."""
    from cache import _SUCC
    frm = (dt.date.fromisoformat(until) - dt.timedelta(days=config.FB_WD_NET_DAYS)).isoformat() if until else "2000-01-01"
    paid, gross = con.execute(f"""SELECT SUM(amount), SUM(amount + COALESCE(commission, 0)) FROM wd
                                  WHERE brand=? AND status IN {_SUCC} AND end_ts >= ?""", (brand, frm)).fetchone()
    return (paid / gross) if paid and gross and 0.5 < paid / gross <= 1 else 1.0


def _col(cols, *names):
    low = {c.lower(): (c, t) for c, t in cols}
    for n in names:
        if n.lower() in low:
            return low[n.lower()]
    return None


def _sql(cols, a, b):
    table = config.FB_WD_TABLE
    if not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", table):
        raise ValueError(f"not a table name: {table!r}")
    wid, uid, amt, upd = (_col(cols, "id"), _col(cols, "user_id"), _col(cols, "amount"), _col(cols, "updated_at"))
    missing = [n for n, c in (("id", wid), ("user_id", uid), ("amount", amt), ("updated_at", upd)) if not c]
    if missing:
        raise RuntimeError(f"{table}: missing column(s) {', '.join(missing)}")
    t = f"`{upd[0]}`" if "DateTime" in upd[1] else f"parseDateTimeBestEffortOrNull(toString(`{upd[0]}`))"
    return f"""SELECT toString(uid) AS uid, toString(toDate(u)) AS d, sum(amt) AS gross, count() AS n
FROM (SELECT `{wid[0]}` AS wid, argMax(`{uid[0]}`, {t}) AS uid, argMax(toFloat64OrZero(toString(`{amt[0]}`)), {t}) AS amt, max({t}) AS u
      FROM `{table}` WHERE {t} >= toDateTime('{a} 00:00:00') GROUP BY wid)
WHERE u >= toDateTime('{a} 00:00:00') AND u < toDateTime('{b} 00:00:00') AND uid IS NOT NULL
GROUP BY uid, d"""


def fetch(cl, a, b):
    """{(uid, day): (gross, count)} for days a <= day < b from one brand's ClickHouse."""
    cols = [(str(r[0]), str(r[1])) for r in cl.query(f"DESCRIBE TABLE `{config.FB_WD_TABLE}`").result_rows]
    if not cols:
        raise RuntimeError(f"{config.FB_WD_TABLE} not found")
    out = {}
    for uid, d, gross, n in cl.query(_sql(cols, a, b)).result_rows:
        try:
            out[(int(float(uid)), str(d)[:10])] = (float(gross or 0), int(n or 0))
        except (TypeError, ValueError):
            continue
    return out


def _client(brand):
    import ch_live
    return ch_live.client(brand)


def refresh(con, log=print, today=None, brands=None, start=None, client=None):
    """Fill wd_fb for every brand whose TAT files end before yesterday. Returns {brand: note} for the page."""
    con.executescript(SCHEMA)
    client = client or _client
    today = today or dt.date.today()
    yday = today - dt.timedelta(days=1)
    start = start or (yday.replace(day=1) - dt.timedelta(days=370)).replace(day=1)
    notes = {}
    for brand in brands or config.FB_WD_BRANDS:
        cov = covered(con, brand)
        con.execute("DELETE FROM wd_fb WHERE brand=? AND d <= ?", (brand, cov or ""))       # the TAT has these days now
        need = max((dt.date.fromisoformat(cov) + dt.timedelta(days=1)) if cov else start, start)
        if need > yday:
            con.commit()
            continue
        have = con.execute("SELECT MAX(d) FROM wd_fb WHERE brand=? AND d >= ?", (brand, need.isoformat())).fetchone()[0]
        frm = need if not have else max(need, min(dt.date.fromisoformat(have) + dt.timedelta(days=1),
                                                      yday - dt.timedelta(days=config.FB_WD_REREAD_DAYS - 1)))
        share = net_share(con, brand, cov)
        try:
            got = fetch(client(brand), frm.isoformat(), today.isoformat())
        except Exception as e:
            log(f"[withdrawals] {brand}: TAT files end {cov or 'nowhere'}; ClickHouse fallback FAILED "
                f"({type(e).__name__}: {str(e)[:200]}) - earlier fallback figures kept, newer days have none")
            notes[brand] = f"TAT files end {cov}; ClickHouse fallback failed"
            continue
        con.execute("DELETE FROM wd_fb WHERE brand=? AND d >= ?", (brand, frm.isoformat()))
        con.executemany("INSERT OR REPLACE INTO wd_fb VALUES(?,?,?,?,?,?)",
                        [(brand, u, d, g * share, g, n) for (u, d), (g, n) in got.items()])
        con.commit()
        tot = con.execute("SELECT SUM(n), SUM(amount) FROM wd_fb WHERE brand=?", (brand,)).fetchone()
        note = f"{need.isoformat()} to {yday.isoformat()} from ClickHouse (TAT files end {cov or 'nowhere'})"
        notes[brand] = note
        log(f"[withdrawals] {brand}: {note}: {tot[0] or 0:,} withdrawals, {tot[1] or 0:,.0f} paid "
            f"(gross x {share:.4f}, the paid share of the TAT's last {config.FB_WD_NET_DAYS} days)")
    con.execute("INSERT OR REPLACE INTO meta VALUES('wd_fallback', ?)", ("; ".join(f"{b}: {v}" for b, v in sorted(notes.items())),))
    con.commit()
    return notes


def rows_sql():
    """SQL for one brand's withdrawals as (user_id, end_ts, amount): the TAT up to the day of its last file, the
    ClickHouse stand-in after it. Takes the brand as a parameter four times."""
    from cache import _SUCC
    last = "(SELECT COALESCE(MAX(substr(asof,1,10)), '') FROM wd WHERE brand=? AND asof > '2000')"
    return f"""(SELECT user_id, end_ts, amount FROM wd WHERE brand=? AND status IN {_SUCC} AND substr(end_ts,1,10) <= {last}
               UNION ALL
               SELECT uid AS user_id, d || ' 12:00:00' AS end_ts, amount FROM wd_fb WHERE brand=? AND d > {last})"""

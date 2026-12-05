r"""Present day: today so far, from Metabase, against the same point of the day in earlier months.

For every brand one day is compared with the same date of each of the last three months, every day
cut at the same time of day:
  deposits           sum of successful deposits
  unique depositors  players with a successful deposit
  count of deposits  number of successful deposits
and the hourly build-up of deposits for the chart.

The page is on India time (config.TODAY_TZ = Asia/Kolkata, IST). Metabase and the JeetKhel warehouse keep UTC;
every stored time is read as a UTC clock time and converted to IST inside ClickHouse (and the clock itself is taken
in IST) before days and hours are formed: today runs from 00:00 IST to the current IST time, and each earlier date is cut at that same IST time.

Metabase is used because ClickHouse receives a day only after it has ended. These are live figures:
close to, not equal to, the final ones.

JeetKhel has no Metabase. It is read from its own ClickHouse warehouse (core.payment: type deposit,
status success, by create_dttm, moved to IST the same way) and cut at the time of the latest deposit loaded
there, so its earlier dates are cut at that same time. If today's deposits have not been loaded yet,
JeetKhel is left out with a note saying how far its data goes.
"""
import time, threading, datetime as dt
import config

_memo = {"at": 0, "data": None}
_lock = threading.Lock()


def _sql(hourly):
    c = config
    n = c.TODAY_MONTHS
    days = "[d0" + "".join(f", addMonths(d0, -{i})" for i in range(1, n + 1)) + "]"
    extra = "" if hourly else ", uniqExact(uid) AS players, toString(any(t)) AS now_ts"
    tz = _tz()
    return f"""WITH toTimeZone(now(), '{tz}') AS t, toDate(t) AS d0, {days} AS days, toHour(t) * 3600 + toMinute(t) * 60 + toSecond(t) AS cut
SELECT {'d, toHour(ts) AS h' if hourly else 'd'}, sum(amt) AS dep, count() AS n{extra}
FROM (SELECT {_from_utc(c.TODAY_TIME, tz)} AS ts, toDate(ts) AS d, {c.TODAY_AMOUNT} AS amt, {c.TODAY_USER} AS uid
      FROM {c.TODAY_TABLE}
      WHERE {c.TODAY_DAY} >= addMonths(d0, -{n}) - 1 AND ({c.TODAY_SUCCESS}))
WHERE has(days, d) AND toHour(ts) * 3600 + toMinute(ts) * 60 + toSecond(ts) <= cut
GROUP BY {'d, h' if hourly else 'd'} ORDER BY {'d, h' if hourly else 'd'}"""


def _brand(code, out):
    import vip
    try:
        mb = vip.Metabase(code)
        mb.WAITS = [2, 5]
        cols, rows = mb.query(_sql(False))
        ix = {c: i for i, c in enumerate(cols)}
        days, now_ts = {}, ""
        for r in rows:
            days[str(r[ix["d"]])[:10]] = {"dep": float(r[ix["dep"]] or 0), "n": int(r[ix["n"]] or 0), "players": int(r[ix["players"]] or 0)}
            now_ts = str(r[ix["now_ts"]]) or now_ts
        if not now_ts:                                   # no deposit yet on any of the days: still need the clock
            _c, r2 = mb.query(f"SELECT toString(toTimeZone(now(), '{_tz()}')) AS now_ts")
            now_ts = str(r2[0][0])
        cols, rows = mb.query(_sql(True))
        ix = {c: i for i, c in enumerate(cols)}
        hourly = {}
        for r in rows:
            hourly.setdefault(str(r[ix["d"]])[:10], [0.0] * 24)[int(r[ix["h"]])] = float(r[ix["dep"]] or 0)
        out[code] = {"code": code, "name": config.BRANDS[code]["name"], "days": days, "hourly": hourly, "now": now_ts[:19]}
    except Exception as e:
        out[code] = {"code": code, "name": config.BRANDS[code]["name"], "error": f"{type(e).__name__}: {str(e)[:220]}"}


JK_OK = "lower(toString(type)) = 'deposit' AND lower(toString(status)) = 'success'"


def _jk(code, out):
    import export
    cl, st, n = None, {"max_execution_time": 60}, config.TODAY_MONTHS
    tz = _tz()
    local = _from_utc("toDateTime(create_dttm)", tz)                   # warehouse time (UTC) on the page's clock
    try:
        cl = export._client("JK")
        ok = JK_OK + f" AND lower(toString(brand)) = '{config.JK_DB_BRAND.lower()}'"
        r = cl.query(f"SELECT toString({_from_utc('toDateTime(max(create_dttm))', tz)}) FROM `core`.`payment` "
                     f"WHERE {ok} AND create_dttm >= now() - INTERVAL 4 DAY AND create_dttm <= now() + INTERVAL 1 DAY", settings=st).result_rows
        last = str(r[0][0] or "") if r else ""
        if len(last) < 19 or last.startswith("1970"):
            raise RuntimeError("no successful deposit in core.payment in the last 4 days")
        t = dt.datetime.fromisoformat(last[:19])
        days = [_months_back(t.date(), i) for i in range(n, -1, -1)]
        cut = t.hour * 3600 + t.minute * 60 + t.second
        lst = ", ".join("toDate('%s')" % x for x in days)
        # GROUP BY the row's own columns: a payment loaded twice is counted once
        base = (f"FROM (SELECT {local} AS ts, toDate(ts) AS d, toFloat64(ifNull(amount, 0)) AS amt, ifNull(toString(account_id), '') AS uid "
                f"FROM `core`.`payment` WHERE {ok} AND create_dttm >= toDateTime('{days[0]} 00:00:00') - INTERVAL 2 DAY AND toDate({local}) IN ({lst}) "
                f"GROUP BY payment_id, account_id, create_dttm, amount) "
                f"WHERE toHour(ts) * 3600 + toMinute(ts) * 60 + toSecond(ts) <= {cut}")
        res = cl.query(f"SELECT toString(d) AS d, sum(amt) AS dep, count() AS n, uniqExact(uid) AS players {base} GROUP BY d ORDER BY d", settings=st)
        ix = {c.lower(): i for i, c in enumerate(res.column_names)}
        got = {str(r[ix["d"]])[:10]: {"dep": float(r[ix["dep"]] or 0), "n": int(r[ix["n"]] or 0), "players": int(r[ix["players"]] or 0)} for r in res.result_rows}
        res = cl.query(f"SELECT toString(d) AS d, toHour(ts) AS h, sum(amt) AS dep {base} GROUP BY d, h ORDER BY d, h", settings=st)
        ix = {c.lower(): i for i, c in enumerate(res.column_names)}
        hourly = {}
        for r in res.result_rows:
            hourly.setdefault(str(r[ix["d"]])[:10], [0.0] * 24)[int(r[ix["h"]])] = float(r[ix["dep"]] or 0)
        out[code] = {"code": code, "name": config.BRANDS[code]["name"], "days": got, "hourly": hourly, "now": last[:19], "source": "clickhouse"}
    except Exception as e:
        out[code] = {"code": code, "name": config.BRANDS[code]["name"], "error": f"{type(e).__name__}: {str(e)[:220]}"}
    finally:
        if cl is not None:
            try:
                cl.close()
            except Exception:
                pass


def _tz():
    """The page's time zone name, checked so it can be put into SQL as it is."""
    tz = str(getattr(config, "TODAY_TZ", "UTC") or "UTC")
    if not all(ch.isalnum() or ch in "/_+-" for ch in tz):
        raise ValueError(f"TODAY_TZ is not a time zone name: {tz!r}")
    return tz


def _from_utc(expr, tz):
    """SQL: a stored time read as a UTC clock time (whatever time zone the server or column claims), shown in tz.
    Metabase and the JeetKhel warehouse write UTC clock times; reading the digits as UTC keeps that right even on a
    server whose own time zone is set to something else."""
    return f"toTimeZone(toDateTime(toString(toDateTime({expr})), 'UTC'), '{tz}')"


def _months_back(d, i):
    """The same date i months earlier; a day the month does not have becomes its last day (as ClickHouse addMonths does)."""
    y, m = d.year, d.month - i
    while m < 1:
        y, m = y - 1, m + 12
    last = (dt.date(y + (m == 12), (m % 12) + 1, 1) - dt.timedelta(days=1)).day
    return dt.date(y, m, min(d.day, last))


def data(refresh=False):
    with _lock:
        if not refresh and _memo["data"] and time.time() - _memo["at"] < config.TODAY_CACHE_SECONDS:
            return _memo["data"]
        out, threads = {}, []
        for b in config.TODAY_BRANDS:
            t = threading.Thread(target=_jk, args=(b, out), daemon=True) if b == "JK" else threading.Thread(target=_brand, args=(b, out), daemon=True)
            t.start(); threads.append(t)
        for t in threads:
            t.join(240)
        brands = [out.get(b) or {"code": b, "name": config.BRANDS[b]["name"], "error": "no answer from Metabase in time"} for b in config.TODAY_BRANDS]
        for b in brands:
            if b.get("error") == "no answer from Metabase in time" and b["code"] == "JK":
                b["error"] = "no answer from its ClickHouse warehouse in time"
        good = [b for b in brands if "error" not in b]
        live = [b for b in good if b.get("source") != "clickhouse"] or good        # the clock comes from a Metabase brand when one answered
        res = {"brands": brands, "fetched": dt.datetime.now().isoformat(timespec="seconds"), "months": config.TODAY_MONTHS,
               "clock": config.TODAY_CLOCK if _tz() != "UTC" else "UTC"}
        if good:
            now = dt.datetime.fromisoformat(live[0]["now"])
            for b in good:                                   # a warehouse that has not loaded today yet is left out, with the reason
                if b.get("source") == "clickhouse" and b["now"][:10] != live[0]["now"][:10]:
                    upto = b["now"][:16]
                    b.clear()
                    b.update(code="JK", name=config.BRANDS["JK"]["name"], error=f"its warehouse has deposits only up to {upto}, nothing for today yet")
            res["now"] = live[0]["now"]
            res["dates"] = [_months_back(now.date(), i).isoformat() for i in range(config.TODAY_MONTHS, -1, -1)]     # oldest first, today last
        _memo.update(at=time.time(), data=res)
        return res

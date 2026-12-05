"""Who signed in, from which address, and what they downloaded (asked by Vedit, 5 Dec 2026).

Kept in data/activity.sqlite, apart from the figures (the pack does not carry it: each server keeps its own log).
  events  one row per sign-in, failed sign-in, sign-out, new address during a sign-in, question asked and download
  seen    one row per user and address: first and last time seen and the device, so every address a user came from
          stays listed (the address trail), without a row for every page load
Rows older than KEEP_DAYS are removed when the site starts.
"""
import os
import re
import sqlite3
import threading
import time

import config

KEEP_DAYS = 400
SEEN_EVERY = 60                    # seconds between two updates of the same user + address in "seen"
PATH = os.path.join(config.DATA_DIR, "activity.sqlite")

SCHEMA = """
CREATE TABLE IF NOT EXISTS events(ts REAL NOT NULL, user TEXT, ip TEXT, event TEXT NOT NULL, detail TEXT, device TEXT);
CREATE INDEX IF NOT EXISTS events_ts ON events(ts);
CREATE TABLE IF NOT EXISTS seen(user TEXT NOT NULL, ip TEXT NOT NULL, first REAL, last REAL, hits INTEGER, device TEXT,
  PRIMARY KEY(user, ip)) WITHOUT ROWID;
"""
# what each event is called on the page; downloads are the ones shown highlighted
LABEL = {"signed_in": "Signed in", "sign_in_failed": "Wrong password", "code_failed": "Wrong 6-digit code",
         "locked": "Blocked for 10 minutes", "signed_out": "Signed out", "new_address": "New address",
         "asked": "Asked", "download": "Downloaded"}
_lock = threading.Lock()
_ready = False
_last_seen = {}


def _con():
    global _ready
    os.makedirs(os.path.dirname(PATH), exist_ok=True)
    con = sqlite3.connect(PATH, timeout=10)
    if not _ready:
        con.executescript(SCHEMA)
        con.execute("PRAGMA journal_mode=WAL")
        con.execute("DELETE FROM events WHERE ts < ?", (time.time() - KEEP_DAYS * 86400,))
        con.commit()
        _ready = True
    return con


def device(ua):
    """'Windows, Chrome' from a browser's user-agent line: enough to tell a phone from an office PC."""
    ua = ua or ""
    osn = next((n for k, n in (("iPhone", "iPhone"), ("iPad", "iPad"), ("Android", "Android"), ("Windows", "Windows"),
                               ("Mac OS X", "Mac"), ("Macintosh", "Mac"), ("CrOS", "Chromebook"), ("Linux", "Linux")) if k in ua), "")
    br = next((n for k, n in (("Edg/", "Edge"), ("OPR/", "Opera"), ("SamsungBrowser", "Samsung"), ("Firefox/", "Firefox"),
                              ("FxiOS", "Firefox"), ("CriOS", "Chrome"), ("Chrome/", "Chrome"), ("Safari/", "Safari")) if k in ua), "")
    if not (osn or br):
        return re.sub(r"\s+", " ", ua)[:60] or "?"
    return ", ".join(x for x in (osn, br) if x)


def log(event, user=None, ip=None, detail=None, ua=None):
    """Add one event. Never raises: a full disk must not stop anyone signing in."""
    try:
        with _lock:
            con = _con()
            con.execute("INSERT INTO events VALUES(?,?,?,?,?,?)",
                        (time.time(), user, ip, event, (detail or "")[:500] or None, device(ua) if ua is not None else None))
            con.commit()
            con.close()
    except Exception:
        pass


def seen(user, ip, ua=None):
    """Note that a signed-in user is using the site from this address (at most once a minute per user and address)."""
    k, now = (user, ip), time.time()
    if now - _last_seen.get(k, 0) < SEEN_EVERY:
        return
    _last_seen[k] = now
    try:
        with _lock:
            con = _con()
            con.execute("""INSERT INTO seen VALUES(?,?,?,?,1,?) ON CONFLICT(user, ip) DO UPDATE SET
                           last=excluded.last, hits=hits+1, device=excluded.device""", (user, ip, now, now, device(ua)))
            con.commit()
            con.close()
    except Exception:
        pass


def _rows(sql, args=()):
    with _lock:
        con = _con()
        con.row_factory = sqlite3.Row
        try:
            return [dict(r) for r in con.execute(sql, args)]
        finally:
            con.close()


def events(since, user=None, kind=None, limit=2000):
    q, a = "SELECT * FROM events WHERE ts >= ?", [since]
    if user:
        q += " AND lower(user) = lower(?)"; a.append(user)
    if kind == "downloads":
        q += " AND event = 'download'"
    elif kind == "sign-ins":
        q += " AND event IN ('signed_in','sign_in_failed','code_failed','locked','signed_out','new_address')"
    return _rows(q + " ORDER BY ts DESC LIMIT ?", a + [limit])


def people(since):
    """Per user: sign-ins, downloads and every address seen since `since`, newest first."""
    out = {}
    for r in _rows("SELECT * FROM seen WHERE last >= ? ORDER BY last DESC", (since,)):
        p = out.setdefault(r["user"], {"user": r["user"], "last": r["last"], "addresses": [], "signins": 0, "downloads": 0, "failed": 0})
        p["addresses"].append(r)
    for r in _rows("""SELECT lower(user) AS user, SUM(event='signed_in') AS s, SUM(event='download') AS d,
                      SUM(event IN ('sign_in_failed','code_failed')) AS f, MAX(ts) AS last
                      FROM events WHERE ts >= ? AND user IS NOT NULL GROUP BY lower(user)""", (since,)):
        p = out.setdefault(r["user"], {"user": r["user"], "last": r["last"], "addresses": [], "signins": 0, "downloads": 0, "failed": 0})
        p.update(signins=r["s"] or 0, downloads=r["d"] or 0, failed=r["f"] or 0, last=max(p["last"] or 0, r["last"] or 0))
    return sorted(out.values(), key=lambda p: -(p["last"] or 0))


def counts(since):
    r = _rows("""SELECT SUM(event='signed_in') AS signins, SUM(event='download') AS downloads,
                 SUM(event IN ('sign_in_failed','code_failed','locked')) AS failed,
                 COUNT(DISTINCT CASE WHEN event='signed_in' THEN lower(user) END) AS users,
                 COUNT(DISTINCT CASE WHEN event='signed_in' THEN ip END) AS ips FROM events WHERE ts >= ?""", (since,))[0]
    return {k: v or 0 for k, v in r.items()}

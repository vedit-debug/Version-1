r"""Daily refresh of Agent performance and Segment analysis.

    1. withdrawals: fetch yesterday's withdrawal TAT files from Telegram (Tez888, Playwise365, Khel222)
       and merge them into the cache. Deposit files are not downloaded or read: deposits come from ClickHouse.
    2. vip.py: agent list, segments, deposits, GGR and NGR from ClickHouse (JeetKhel from its warehouse).
    3. mis_run.py (config.MIS_IN_REFRESH, once the MIS is set up): the MIS and Financial Summary numbers, with the MIS
       tracker's own code. Step 1 then fetches every TAT file the MIS needs (deposits and Tez BD too).

    python refresh.py                 normal run
    python refresh.py --no-telegram   use the withdrawal files already in the Telegram folder
"""
import os, sys, glob, time, threading, subprocess, datetime as dt
import config, cache

HERE = os.path.dirname(os.path.abspath(__file__))


def log(msg):
    line = f"{dt.datetime.now():%Y-%m-%d %H:%M:%S}  {msg}"
    print(line, flush=True)
    try:
        os.makedirs(config.DATA_DIR, exist_ok=True)
        with open(os.path.join(config.DATA_DIR, "refresh.log"), "a", encoding="utf-8") as f:
            f.write(line + "\n")
    except OSError:
        pass


def mis_on():
    if not getattr(config, "MIS_IN_REFRESH", False):
        return False
    import mis_store
    return mis_store.layout() is not None


def telegram_download(everything=False):
    """Fetch the newest withdrawal TAT files (with everything: all the MIS files, deposits and Tez BD too). The groups
    post the files for day D early on day D+1 (Tez as .zip, Playwise and Khel222 as same-named .csv files). Skipped
    when yesterday's files are already in the folder."""
    day = (dt.date.today() - dt.timedelta(days=1)).isoformat()
    have = lambda pat: len(glob.glob(os.path.join(config.TELEGRAM_DIR, pat)))
    ok = have(f"withdrawal_{day}*.zip") >= 1 and have(f"withdrawal_{day}*.csv") >= 2
    if everything:
        ok = ok and have(f"deposit_{day}*.zip") >= 1 and have(f"deposit_{day}*.csv") >= 2 \
             and have(f"tezbd_deposit_tat_{day}*") >= 1 and have(f"tezbd_withdrawal_tat_{day}*") >= 1
    if ok:
        log(f"[telegram] {'all MIS' if everything else 'withdrawal'} files dated {day} already present - download skipped")
        return
    if not os.path.exists(config.TAT_DOWNLOADER):
        log(f"[telegram] downloader not found: {config.TAT_DOWNLOADER}")
        return
    log(f"[telegram] {'MIS' if everything else 'withdrawal'} files dated {day} not all here - downloading them from the Telegram groups")
    try:
        # the downloader's lines are shown as they come, so a long download is visibly moving
        env = dict(os.environ, PYTHONUNBUFFERED="1", PYTHONIOENCODING="utf-8")
        p = subprocess.Popen([sys.executable, "-u", os.path.join(HERE, "tat_withdrawals.py")] + (["--all"] if everything else []),
                             cwd=HERE, env=env,
                             stdout=subprocess.PIPE, stderr=subprocess.STDOUT, stdin=subprocess.DEVNULL,
                             text=True, encoding="utf-8", errors="replace", bufsize=1)
        cut = []
        killer = threading.Timer(config.TELEGRAM_MAX_MINUTES * 60, lambda: (cut.append(1), p.kill()))
        killer.start()
        tail = []
        for line in p.stdout:
            line = line.rstrip()
            if line:
                tail = (tail + [line])[-6:]
                log("    " + line[:300])
        rc = p.wait()
        killer.cancel()
        if rc != 0:
            log(f"[telegram] the downloader stopped with an error (code {rc})" +
                (f" after {config.TELEGRAM_MAX_MINUTES} minutes - carrying on with the files already here" if cut else "") +
                (": " + tail[-1][:300] if tail else ""))
    except Exception as e:
        log(f"[telegram] download failed: {type(e).__name__}: {e}")


LOCK = os.path.join(config.DATA_DIR, "refresh.lock")


def running():
    """True while another refresh started less than 3 hours ago is still going."""
    try:
        return time.time() - os.path.getmtime(LOCK) < 3 * 3600
    except OSError:
        return False


def main(argv):
    if running() and "--force" not in argv:
        log("another refresh is still running - this one stops (use --force to run anyway)")
        return
    os.makedirs(config.DATA_DIR, exist_ok=True)
    with open(LOCK, "w") as f:
        f.write(str(os.getpid()))
    try:
        _main(argv)
    finally:
        try:
            os.remove(LOCK)
        except OSError:
            pass


def _main(argv):
    t0 = time.time()
    mis = mis_on() and "--no-mis" not in argv
    if "--no-telegram" not in argv:
        telegram_download(everything=mis)
    con = cache.connect()
    cache.ingest_rolling(con, log=log)                       # withdrawals only
    try:                                                     # days the TAT files have not reached: ClickHouse stand-in
        import wd_fallback
        wd_fallback.refresh(con, log=log)
    except Exception as e:
        log(f"[withdrawals] ClickHouse fallback skipped: {type(e).__name__}: {str(e)[:200]}")
    try:
        import vip
        vip.refresh(con, log=log)
    except SystemExit as e:
        log(f"[vip] skipped: {e}")
    except Exception as e:
        log(f"[vip] skipped: {type(e).__name__}: {e}")
    for b, c in sorted(cache.coverage(con).items()):
        log(f"  {b}: {c['rows']:,} withdrawals held, {c['first_start']} -> {c['last_tat']}")
    con.close()
    if mis:
        try:
            import mis_run
            mis_run.run(log)
        except Exception as e:
            log(f"[mis] skipped: {type(e).__name__}: {str(e)[:300]}")
    log(f"refresh done in {int(time.time() - t0)} seconds")


if __name__ == "__main__":
    main(sys.argv[1:])

"""Always-on mode for GitHub Actions.

One workflow run stays alive for about 5.4 hours and runs the bot every few minutes. Just before it ends it
starts the next run, so the bot never stops. An hourly timer in the workflow is only a safety net.
Each check runs as its own fresh process, so one bad check can never poison the next one.
"""
import json
import os
import threading
from datetime import datetime
import subprocess
import sys
import time

from . import settings

ROOT = settings.ROOT


def _git(*args, timeout=120):
    return subprocess.run(["git", *args], cwd=ROOT, capture_output=True, text=True, timeout=timeout)


def _sig():
    """Changes whenever money moves: a trade, a deposit, or any change to the saved accounts."""
    import hashlib
    h = hashlib.md5()
    for name in ("logs/trades.csv",):
        p = ROOT / name
        h.update(str(p.stat().st_size if p.exists() else 0).encode())
    for p in sorted((ROOT / "state").glob("ledger_*.json")):
        try:
            d = json.loads(p.read_text())
            if isinstance(d, dict) and "cash" in d:
                h.update(json.dumps([d.get("cash"), d.get("deposits"), sorted((d.get("positions") or {}).keys())]).encode())
        except Exception:
            pass
    return h.hexdigest()


def save(force=False):
    """Commit and push state + logs (also pulls in settings you changed in the dashboard)."""
    _git("config", "user.name", "trading-bot")
    _git("config", "user.email", "bot@users.noreply.github.com")
    _git("add", "-A", "state", "logs")
    if (ROOT / "STATUS.md").exists():
        _git("add", "STATUS.md")
    if _git("diff", "--cached", "--quiet").returncode != 0:
        _git("commit", "-q", "-m", "bot update " + time.strftime("%Y-%m-%d %H:%M", time.gmtime()))
    push = None
    for i in range(4):
        b = _branch()
        _git("fetch", "-q", "origin", b)
        up, mine = f"origin/{b}", _git("rev-parse", "HEAD").stdout.strip()
        if _git("merge-base", "--is-ancestor", up, "HEAD").returncode != 0:
            # Something new arrived (a settings change, new code, another run). Take it, then put back every file this run
            # changed, whole. Files are never merged line by line: a mixed-up balance would be worse than an old one.
            base = _git("merge-base", up, "HEAD").stdout.strip()
            files = [f for f in _git("diff", "--name-only", "--diff-filter=d", base, "HEAD").stdout.splitlines() if f.startswith(("state/", "logs/")) or f == "STATUS.md"]
            _git("reset", "-q", "--hard", up)
            if files:
                _git("checkout", mine, "--", *files)
                _git("commit", "-q", "-m", "bot update " + time.strftime("%Y-%m-%d %H:%M", time.gmtime()))
        push = _git("push", "-q", "origin", f"HEAD:{b}")
        if push.returncode == 0:
            return True
        time.sleep((i + 1) * 5)
    print("COULD NOT SAVE BOT STATE:", (push.stderr or "")[-300:], file=sys.stderr)
    return False


def _branch():
    b = _git("rev-parse", "--abbrev-ref", "HEAD").stdout.strip()
    return b if b and b != "HEAD" else os.environ.get("GITHUB_REF_NAME") or "main"


def latest_state():
    """A run can start from an older copy if the previous run saved while this one was waiting. Always begin from the newest."""
    b = _branch()
    if _git("fetch", "-q", "origin", b).returncode == 0:
        before = _git("rev-parse", "HEAD").stdout
        _git("reset", "-q", "--hard", f"origin/{b}")
        if before != _git("rev-parse", "HEAD").stdout:
            print("started from the newest saved state", flush=True)
            return True
    return False


def start_next_run():
    wf = os.environ.get("GITHUB_WORKFLOW_FILE", "trade.yml")
    r = subprocess.run(["gh", "workflow", "run", wf, "-f", "action=run"], cwd=ROOT, capture_output=True, text=True)
    print("standby run requested:", "ok" if r.returncode == 0 else (r.stderr or r.stdout)[-300:])
    return r.returncode == 0


def maybe_start_trend_study():
    """Refresh the trend strategy's history test once a month."""
    from . import trend
    try:
        rep = json.loads((ROOT / "state" / "trend_report.json").read_text())
        if rep.get("version") == trend.VERSION and time.time() - datetime.fromisoformat(rep["generated"]).timestamp() < 30 * 86400:
            return False
    except Exception:
        pass
    return subprocess.run(["gh", "workflow", "run", os.environ.get("GITHUB_WORKFLOW_FILE", "trade.yml"), "-f", "action=backtest"], cwd=ROOT, capture_output=True).returncode == 0


def maybe_start_lab():
    """The strategies are tested on history automatically: when there is no report, after a strategy update, and weekly."""
    from . import strategies
    try:
        if settings.effective_mode(settings.load(), "crypto").get("engine") == "trend":
            return maybe_start_trend_study()
    except Exception as e:
        print("could not read the engine setting:", e)
    p, mark = ROOT / "state" / "lab_report.json", ROOT / "state" / "lab_requested.json"
    try:
        rep = json.loads(p.read_text())
        age = (time.time() - datetime.fromisoformat(rep["generated"]).timestamp()) / 86400
        if rep.get("version") == strategies.VERSION and age < 7:
            return False
    except Exception:
        pass
    try:
        if time.time() - json.loads(mark.read_text())["t"] < 6 * 3600:
            return False
    except Exception:
        pass
    mark.parent.mkdir(exist_ok=True)
    mark.write_text(json.dumps({"t": time.time()}))
    wf = os.environ.get("GITHUB_WORKFLOW_FILE", "trade.yml")
    q = subprocess.run(["gh", "workflow", "run", wf, "-f", "action=backtest"], cwd=ROOT, capture_output=True, text=True)
    print("strategy test requested:", "ok" if q.returncode == 0 else (q.stderr or q.stdout)[-200:])
    return q.returncode == 0


def start_feed(wake):
    try:
        cfg = settings.load()
        mc = settings.effective_mode(cfg, "crypto")
        if "crypto" in settings.active_modes(cfg) and mc.get("day_trading") and mc.get("engine", "quant") == "quant" and mc.get("live_feed", True):
            from . import stream
            return stream.launch(cfg, wake)
    except Exception as e:
        print("live feed could not start, using normal requests:", e)
    return None


def one_check(vote_every_check=False):
    env = dict(os.environ)
    if vote_every_check:
        env["BOT_VOTE_EVERY_CHECK"] = "1"      # the committee votes at every check, not on its own slower timer
    try:
        r = subprocess.run([sys.executable, "-m", "bot.main"], cwd=ROOT, timeout=600, env=env)
        return r.returncode
    except subprocess.TimeoutExpired:
        print("check took over 10 minutes and was stopped")
        return 1


def run():
    if os.environ.get("GITHUB_ACTIONS") and latest_state() and not os.environ.get("BOT_FRESH"):
        os.environ["BOT_FRESH"] = "1"
        os.execv(sys.executable, [sys.executable, "-m", "bot.loop"])           # reload, in case the code changed too
    try:
        cfg = settings.load()
        lc = cfg.get("loop") or {}
    except Exception:
        lc = {}
    if os.environ.get("BOT_ACTION") == "backtest":
        from . import strategies
        rc, fresh = 0, False
        try:
            rep = json.loads((ROOT / "state" / "lab_report.json").read_text())
            fresh = rep.get("version") == strategies.VERSION and time.time() - datetime.fromisoformat(rep["generated"]).timestamp() < 3 * 86400
        except Exception:
            pass
        try:
            from . import deep
            rep = json.loads((ROOT / "state" / "deep_report.json").read_text())
            deep_ok = rep.get("version") == deep.VERSION and time.time() - datetime.fromisoformat(rep["generated"]).timestamp() < 6 * 86400
        except Exception:
            deep_ok = False
        try:
            slow = settings.effective_mode(settings.load(), "crypto").get("engine") == "trend"
        except Exception:
            slow = False
        jobs = ["trend"] if slow else ([] if fresh else ["lab"]) + ["trend", "autopsy"] + ([] if deep_ok else ["deep"])           # each in its own process: one failing or running out of memory can't stop the rest
        for job in jobs:
            print(f"=== {job} ===", flush=True)
            r = subprocess.run([sys.executable, "-m", f"bot.{job}"], cwd=ROOT)
            rc = rc or r.returncode
            save()
        sys.exit(rc)
    if os.environ.get("BOT_ACTION") == "selftest" or "--selftest" in sys.argv or not lc.get("enabled", True):
        sys.exit(one_check())
    every = max(1.0, float(lc.get("every_minutes", 5))) * 60
    run_for = float(lc.get("run_hours", 5.4)) * 3600
    commit_gap = max(1.0, float(lc.get("commit_every_minutes", 5))) * 60
    vote = bool(lc.get("vote_every_check", True))
    start = last_commit = time.time()

    def _bye(signum, frame):                   # job cancelled or timed out: save first so nothing is lost
        try:
            save()
        finally:
            sys.exit(0)
    import signal
    for s_ in (signal.SIGTERM, signal.SIGINT):
        try:
            signal.signal(s_, _bye)
        except Exception:
            pass
    seen, n = _sig(), 0
    wake = threading.Event()
    feed = start_feed(wake)
    standby = start_next_run()             # waits in line and takes over at once if this run ends or GitHub drops it
    maybe_start_lab()
    if feed:
        t0, good = time.time(), feed.ready()
        print(f"live feed {'ready' if good else 'still filling, the first check may be slow'} after {time.time() - t0:.0f}s "
              f"({len(feed.quotes)} prices, {len(feed.bars)} candle feeds, {feed.n} messages{', problem: ' + feed.err if feed.err else ''})", flush=True)
    print(f"always-on: a check every {every / 60:g} min for {run_for / 3600:g} h")
    while True:
        tick = time.time()
        n += 1
        print(f"--- check {n} ---", flush=True)
        wake.clear()
        if feed and feed.crossed_at:
            feed.lat_wake.append((time.time() - feed.crossed_at) * 1000)
            feed.crossed_at = None
        one_check(vote)
        if _sig() != seen or time.time() - last_commit >= commit_gap:
            if feed:
                feed.save()                    # written here, not by the feed thread, so git never sees a half-changed folder
            save()
            seen, last_commit = _sig(), time.time()
        if time.time() + every >= start + run_for:
            break
        gap = min(every, 60.0) if feed and feed.up else every          # with live data a check is cheap, so look every minute
        wake.wait(max(1.0, gap - (time.time() - tick)))                # returns early when a stop or target is crossed
        try:                                   # pick up settings changed in the dashboard
            lc = (settings.load().get("loop") or lc)
            every = max(1.0, float(lc.get("every_minutes", every / 60))) * 60
            vote = bool(lc.get("vote_every_check", True))
        except Exception:
            pass
    if feed:
        feed.stop_ = True
        feed.save()
    ok = save()
    if not standby:
        start_next_run()
    sys.exit(0 if ok else 1)


if __name__ == "__main__":
    run()

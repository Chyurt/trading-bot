"""Always-on mode for GitHub Actions.

One workflow run stays alive for about 5.4 hours and runs the bot every few minutes. Just before it ends it
starts the next run, so the bot never stops. An hourly timer in the workflow is only a safety net.
Each check runs as its own fresh process, so one bad check can never poison the next one.
"""
import json
import os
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
    for i in range(4):
        pull = _git("pull", "--rebase", "--autostash", "-q")
        push = _git("push", "-q") if pull.returncode == 0 else pull
        if push.returncode == 0:
            return True
        time.sleep((i + 1) * 5)
    print("COULD NOT SAVE BOT STATE:", (push.stderr or "")[-300:], file=sys.stderr)
    return False


def start_next_run():
    wf = os.environ.get("GITHUB_WORKFLOW_FILE", "trade.yml")
    r = subprocess.run(["gh", "workflow", "run", wf, "-f", "action=run"], cwd=ROOT, capture_output=True, text=True)
    print("next run requested:", "ok" if r.returncode == 0 else (r.stderr or r.stdout)[-300:])
    return r.returncode == 0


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
    try:
        cfg = settings.load()
        lc = cfg.get("loop") or {}
    except Exception:
        lc = {}
    if os.environ.get("BOT_ACTION") == "backtest":
        from . import backtest
        rc = backtest.main()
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
    print(f"always-on: a check every {every / 60:g} min for {run_for / 3600:g} h")
    while True:
        tick = time.time()
        n += 1
        print(f"--- check {n} ---", flush=True)
        one_check(vote)
        if _sig() != seen or time.time() - last_commit >= commit_gap:
            save()
            seen, last_commit = _sig(), time.time()
        if time.time() + every >= start + run_for:
            break
        time.sleep(max(1.0, every - (time.time() - tick)))
        try:                                   # pick up settings changed in the dashboard
            lc = (settings.load().get("loop") or lc)
            every = max(1.0, float(lc.get("every_minutes", every / 60))) * 60
            vote = bool(lc.get("vote_every_check", True))
        except Exception:
            pass
    ok = save()
    start_next_run()
    sys.exit(0 if ok else 1)


if __name__ == "__main__":
    run()

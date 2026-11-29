"""Report net coins/minute and error count from an autofarm log.

Net c/min is the metric that matters here (see the fish_autofarm docstring): the
fish limiter caps catches at ~12/min, so anything that slows a flush shows up
directly in this number.

Two failure modes this tool exists to make obvious, both of which once produced a
plausible-looking report from a farm that was not actually working:

  * Clock-only timestamps. An `HH:MM:SS` stamp cannot be ordered across midnight,
    so a log spanning two days was measured as -616 minutes. New logs are stamped
    with the full date; old clock-only lines are still parsed, but the day is
    inferred and any backwards jump is reported instead of being subtracted.
  * Duplicate farms. Two processes on one account kick each other off with
    "sessione sostituita", so the log looks busy while nothing progresses. That
    is checked first, because no per-flush number is meaningful without it.
"""
import re
import subprocess
import sys
from datetime import datetime

FLUSH_FULL = re.compile(
    r"(\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2})\s+= flush #(\d+): caught (\d+) in "
    r"([\d.]+)s.*?net \+([-\d.]+)c")
FLUSH_CLOCK = re.compile(
    r"(?<!\d)(\d{2}:\d{2}:\d{2})\s+= flush #(\d+): caught (\d+) in "
    r"([\d.]+)s.*?net \+([-\d.]+)c")
ERRORS = re.compile(r"Traceback|PARTIAL|unanswered")


def running_farms():
    """PIDs of autofarm processes, ignoring the uv wrapper and this probe."""
    try:
        out = subprocess.run(["pgrep", "-f", "tools/fish_autofarm.py"],
                             capture_output=True, text=True).stdout
    except OSError:
        return []
    pids = []
    for pid in out.split():
        try:
            cmd = subprocess.run(["ps", "-o", "command=", "-p", pid],
                                 capture_output=True, text=True).stdout
        except OSError:
            continue
        # One logical farm = one `python3 ... tools/fish_autofarm.py` process.
        # The `uv run` parent shares the argv tail, so require the interpreter.
        if cmd.strip().startswith(("python3", "python")) and "fish_autofarm" in cmd:
            pids.append(pid)
    return pids


def span(rows, clock_only):
    """Wall seconds between the first and last flush line.

    Returns (seconds, note). It refuses to invent a positive number when the
    stamps are not ordered, because a silently negative span is what made the
    earlier report read `-616.8min`.
    """
    if clock_only:
        t = lambda s: datetime.strptime(s, "%H:%M:%S")
        raw = [(t(r[0]) - t(rows[0][0])).total_seconds() for r in rows]
        if any(x < 0 for x in raw):
            return None, ("clock-only stamps and a backwards jump (log spans "
                          "midnight or several restarts); cannot time this log")
        return raw[-1], "clock-only stamps (day assumed constant)"
    t = lambda s: datetime.strptime(s, "%Y-%m-%d %H:%M:%S")
    secs = (t(rows[-1][0]) - t(rows[0][0])).total_seconds()
    if secs <= 0:
        return None, "future or duplicated stamps"
    return secs, ""


def main(path="out/logs/autofarm_run.log"):
    pids = running_farms()
    if len(pids) > 1:
        print(f"!! {len(pids)} farms running (pids {', '.join(pids)}).")
        print("   They fight over one account and evict each other "
              '("sessione sostituita"), so no number below is meaningful.')
        print("   Fix: make autofarm-stop && make autofarm-run")
    elif not pids:
        print("(no farm running; reporting the log only)")

    try:
        text = open(path).read()
    except FileNotFoundError:
        raise SystemExit(f"no log at {path}; run 'make autofarm-run' first")

    rows = FLUSH_FULL.findall(text)
    clock_only = False
    if not rows:
        rows = FLUSH_CLOCK.findall(text)
        clock_only = True
    if len(rows) < 2:
        print(f"not enough flushes yet ({len(rows)} found)")
        tail = [ln for ln in text.splitlines() if ln.strip()][-3:]
        for ln in tail:
            print("  | " + ln)
        return

    net = sum(float(r[4]) for r in rows)
    caught = sum(int(r[2]) for r in rows)
    secs, note = span(rows, clock_only)

    print(f"flushes={len(rows)}  caught={caught}  net={net:.0f}c")
    if secs is None:
        print(f"!! {note}")
        print(f"   last flush #{rows[-1][1]} at {rows[-1][0]}")
        return

    print(f"over {secs / 60:.1f}min")
    print(f"sustained {net / secs * 60:.0f} net c/min "
          f"({caught / secs * 60:.1f} fish/min)")
    if note:
        print(f"(note: {note})")

    t = (lambda s: datetime.strptime(s, "%H:%M:%S")) if clock_only else \
        (lambda s: datetime.strptime(s, "%Y-%m-%d %H:%M:%S"))
    gaps = [(t(rows[i + 1][0]) - t(rows[i][0])).total_seconds()
            for i in range(len(rows) - 1)]
    gaps = [g for g in gaps if g >= 0]
    if gaps:
        print(f"flush gap avg {sum(gaps) / len(gaps):.0f}s"
              f" (the 5-token refill floor is ~25s)")

    evict = len(re.findall(r"sessione sostituita", text))
    errs = len(ERRORS.findall(text))
    print(f"errors={errs}  evictions={evict}")
    if evict > 2:
        print("!! repeated 'sessione sostituita': another client is on this "
              "account, or a second farm is running.")


if __name__ == "__main__":
    main(*sys.argv[1:])

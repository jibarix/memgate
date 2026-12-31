"""Every run of memgate's background and hook work, counted, including runs that change nothing (owner,
2026-12-07). One row per run in <store>/runs.tsv: id, local time with offset, component, outcome, count,
checkout. The Stop hook's turns with nothing to show are not rows; they add to a daily total in runs-daily.json.

Writers are separate processes (hooks, capture's background run), and appends from several processes to one
file need serializing (https://docs.python.org/3/howto/logging-cookbook.html#logging-to-a-single-file-from-
multiple-processes). The lock is held by an open file and released by the system when the process ends, as
capture's run lock: a writer that dies leaves no lock behind. A writer that can't get it leaves its row in
runs-pending/ (written whole, then renamed into place) and the next row writer with the lock merges it. A row
merged twice (a crash between the append and the delete) has the same id, and reading counts each id once; an
idle mark's id stays in runs-daily.json for the same reason. A damaged counting file is moved aside, not
overwritten. Recording never raises: counting must not stop the work it counts."""
import datetime as dt
import json
import os
import re
import uuid
from pathlib import Path

TRIES = 20  # x 10 ms: a row writer waits at most about 0.2 s, then leaves its row pending
IDLE = "stop-idle"
START = ".s"  # a start row's id: the run's id and this
OPEN = "started, no end recorded (still running, or stopped before it finished)"


def _now() -> dt.datetime:
    return dt.datetime.now().astimezone()  # local time with its offset: "today" is the owner's day


def _clean(s) -> str:
    return " ".join(str(s).split())[:200]


def _lock(d: Path, tries: int):
    import time
    fh = open(d / "runs.lock", "a+b")
    for i in range(tries):
        try:
            if os.name == "nt":
                import msvcrt
                fh.seek(0)
                msvcrt.locking(fh.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                import fcntl
                fcntl.flock(fh.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
            return fh
        except OSError:
            if i + 1 < tries:
                time.sleep(0.01)
    fh.close()
    return None


def _pending(d: Path, name: str, text: str):
    """Written whole under a name the merge skips, then renamed: the merge never reads half a row."""
    p = d / "runs-pending"
    p.mkdir(exist_ok=True)
    tmp = p / f".{name}.{os.getpid()}.tmp"
    tmp.write_text(text, encoding="utf-8")
    os.replace(tmp, p / name)


def _aside(f: Path):
    """A counting file that can't be read is kept under another name, never overwritten. Raises if it can't be
    moved: the caller then writes nothing over it."""
    os.replace(f, f.with_name(f"{f.name}.damaged-{_now().strftime('%Y%m%d%H%M%S%f')}"))


def _daily(d: Path, fix: bool = False) -> dict:
    """{day: {"stop-idle": n, "ids": [merged mark ids]}}. Unreadable or of another shape: {} and, with fix
    (a writer), the file is moved aside first so its totals aren't lost by the next write."""
    f = d / "runs-daily.json"
    if not f.exists():
        return {}
    try:
        daily = json.loads(f.read_text(encoding="utf-8"))
        if isinstance(daily, dict) and all(isinstance(v, dict) and isinstance(v.get(IDLE, 0), int)
                                           and isinstance(v.get("ids", []), list) for v in daily.values()):
            return daily
    except (OSError, ValueError):
        pass
    if fix:
        _aside(f)  # raises if the file can't be kept: no write over it
    return {}


def _write_daily(d: Path, daily: dict):
    tmp = d / f".runs-daily.{os.getpid()}.tmp"
    tmp.write_text(json.dumps(daily, indent=1, sort_keys=True), encoding="utf-8")
    os.replace(tmp, d / "runs-daily.json")


def _merge(d: Path):
    """Under the lock: pending rows into runs.tsv, pending idle marks into the daily totals. A mark's id is
    kept in the totals, so a mark merged again after a crash before its delete counts once."""
    p = d / "runs-pending"
    if not p.is_dir():
        return
    rows, marks = [], []
    for f in sorted(p.iterdir()):
        if f.name.startswith("."):
            continue
        if f.suffix == ".tsv":
            try:
                rows.append((f, f.read_text(encoding="utf-8")))
            except FileNotFoundError:
                pass
            except (OSError, UnicodeDecodeError):
                try:
                    _aside(f)
                except OSError:
                    pass
        elif f.suffix == ".idle":
            marks.append(f)
    if rows:
        with open(d / "runs.tsv", "a", encoding="utf-8") as fh:
            fh.write("".join(t if t.endswith("\n") else t + "\n" for _, t in rows))
        for f, _ in rows:
            f.unlink(missing_ok=True)
    if marks:
        daily = _daily(d, fix=True)
        for f in marks:  # the mark's name: <date>.<id>
            day, _, mid = f.stem.partition(".")
            entry = daily.setdefault(day, {})
            if mid not in entry.setdefault("ids", []):
                entry["ids"].append(mid)
                entry[IDLE] = entry.get(IDLE, 0) + 1
        _write_daily(d, daily)
        for f in marks:
            f.unlink(missing_ok=True)


def record(d: Path, component: str, outcome: str, count: int = 0, checkout: str = "", rid: str = "") -> str:
    """One run of `component` ended with `outcome`. Returns the row's id ("" if nothing could be written)."""
    try:
        if not d.is_dir():
            return ""
        rid = rid or uuid.uuid4().hex[:12]
        row = "\t".join([rid, _now().isoformat(timespec="microseconds"), _clean(component), _clean(outcome),
                         str(int(count)), _clean(checkout)]) + "\n"
        fh = _lock(d, TRIES)
        if fh is None:
            _pending(d, f"{rid}.tsv", row)
            return rid
        try:
            try:
                _merge(d)
            except Exception:  # noqa: BLE001 - a bad pending file never stops this row
                pass
            with open(d / "runs.tsv", "a", encoding="utf-8") as out:
                out.write(row)
        finally:
            fh.close()
        return rid
    except Exception:  # noqa: BLE001
        return ""


KINDS = ("inputTokens", "cacheCreationInputTokens", "cacheReadInputTokens", "outputTokens")


def usage(d: Path, step: str, out: dict, seconds: float, code):
    """One claude -p call a background run made (not onboarding's own, in onboarding/): a row in the store's usage.tsv (local time, step, models, tokens in, written to
    the cache, read from it, and out, dollars, seconds, exit code, 1 for an error Claude Code reported with exit 0, or "stopped"), from the JSON the call returned. The dollars are
    Claude Code's own estimate at API prices, not a bill (total_cost_usd,
    https://code.claude.com/docs/en/headless.md); a call that returned no JSON or timed out has its tokens and dollars blank."""
    try:
        if not d.is_dir():
            return
        m = out.get("modelUsage") if isinstance(out.get("modelUsage"), dict) else {}
        m = {k: v for k, v in m.items() if isinstance(v, dict)}
        toks = [str(sum(int(v[k]) for v in m.values())) if m and all(isinstance(v.get(k), int) for v in m.values()) else ""
                for k in KINDS]  # a figure left out stays blank, never 0
        usd = out.get("total_cost_usd")
        row = "\t".join([_now().isoformat(timespec="seconds"), _clean(step), "+".join(sorted(m)), *toks,
                         f"{usd:.6f}" if isinstance(usd, (int, float)) else "", str(round(seconds)), str(code)]) + "\n"
        fh = _lock(d, 500)  # up to about 5 s: the call took far longer
        try:
            with open(d / "usage.tsv", "a", encoding="utf-8") as f:
                f.write(row)
        finally:
            if fh is not None:
                fh.close()
    except Exception:  # noqa: BLE001 - counting never stops the work it counts
        pass


def usage_lines(d: Path, today: str = "") -> list:
    """For mem.py status: what memgate's own model calls used, today, in the last 30 days and in all, by step."""
    try:
        rows = [r.split("\t") for r in (d / "usage.tsv").read_text(encoding="utf-8", errors="replace").splitlines()]
        rows = [r for r in rows if len(r) == 10]
    except OSError:
        return ["Model calls by memgate: none recorded yet (counting began with memgate 1.15.0)"]
    today = today or _now().date().isoformat()
    month = (dt.date.fromisoformat(today) - dt.timedelta(days=29)).isoformat()

    def total(some: list) -> str:
        toks = sum(int(x) for r in some for x in r[3:7] if x.isdigit())
        usd = [float(r[7]) for r in some if re.fullmatch(r"[0-9]+(\.[0-9]+)?", r[7])]
        blank = [f"{n} without {what}" for n, what in ((sum(not all(x.isdigit() for x in r[3:7]) for r in some), "tokens"),
                                                       (len(some) - len(usd), "dollars")) if n]
        return (f"{len(some)} call(s), {toks:,} tokens, ${sum(usd):.2f}"
                + (f" (not counted: {', '.join(blank)})" if blank else ""))
    return (["Model calls by memgate (usage.tsv; dollars are Claude Code's estimate at API prices, not a bill):",
             f"  today: {total([r for r in rows if r[0][:10] == today])}",
             f"  last 30 days: {total([r for r in rows if r[0][:10] >= month])}", f"  in all: {total(rows)}"]
            + [f"    {s}: {total([r for r in rows if r[1] == s])}" for s in sorted({r[1] for r in rows})])


def start(d: Path, component: str) -> str:
    """A run of `component` began: a row with id <rid>.s. Pass the returned rid to record() when it ends, so a
    run stopped from outside (the process killed) still shows, as a start with no end. "" if nothing written."""
    rid = uuid.uuid4().hex[:12]
    return rid if record(d, component, "started", rid=rid + START) else ""


def idle(d: Path):
    """A Stop with nothing to show: one more on today's total. On the turn-end path, so it never waits and
    never merges others' rows: if the lock is busy, a mark is left for the next row writer."""
    try:
        if not d.is_dir():
            return
        day, mid = _now().date().isoformat(), uuid.uuid4().hex[:12]
        fh = _lock(d, 1)
        if fh is None:
            _pending(d, f"{day}.{mid}.idle", "")
            return
        try:
            daily = _daily(d, fix=True)
            daily.setdefault(day, {})[IDLE] = daily.get(day, {}).get(IDLE, 0) + 1
            _write_daily(d, daily)
        except Exception:  # noqa: BLE001 - the total can't be written safely: leave a mark to count later
            _pending(d, f"{day}.{mid}.idle", "")
        finally:
            fh.close()
    except Exception:  # noqa: BLE001
        pass


def read(d: Path) -> tuple:
    """(rows, daily, damaged): rows as dicts in written order, each id once, pending ones included; daily
    totals, pending marks included; damaged, how many counting files or rows couldn't be read. Pending files
    are read before runs.tsv, so a merge in between leaves a row in both (counted once), never in neither."""
    damaged = 0
    pend_rows, pend_idle = [], []
    p = d / "runs-pending"
    if p.is_dir():
        for f in sorted(p.iterdir()):
            if f.name.startswith("."):
                continue
            try:
                if f.suffix == ".tsv":
                    pend_rows.append(f.read_text(encoding="utf-8"))
                elif f.suffix == ".idle":
                    pend_idle.append(f.stem)
                elif ".damaged-" in f.name:
                    damaged += 1
            except FileNotFoundError:  # merged into runs.tsv since the listing: read there below
                pass
            except (OSError, UnicodeDecodeError):
                damaged += 1
    daily = _daily(d)
    if (d / "runs-daily.json").exists() and not daily:
        damaged += 1
    damaged += len(list(d.glob("runs-daily.json.damaged-*")))
    texts = []
    try:
        texts.append((d / "runs.tsv").read_text(encoding="utf-8", errors="replace"))
    except FileNotFoundError:
        pass
    except OSError:  # there but unreadable: the count is incomplete, not empty
        damaged += 1
    seen, rows = set(), []
    for t in texts + pend_rows:
        for line in t.splitlines():
            c = line.split("\t")
            if len(c) < 6:
                damaged += bool(line.strip())
                continue
            if c[0] in seen:
                continue
            seen.add(c[0])
            rows.append({"id": c[0], "time": c[1], "component": c[2], "outcome": c[3],
                         "count": int(c[4]) if c[4].isdigit() else 0, "checkout": c[5]})
    for stem in pend_idle:
        day, _, mid = stem.partition(".")
        if mid not in daily.get(day, {}).get("ids", []):
            daily.setdefault(day, {})[IDLE] = daily.get(day, {}).get(IDLE, 0) + 1
    return rows, daily, damaged


def status_lines(d: Path, today: str = "") -> list:
    """For mem.py status: each component's runs today and in all, and its last outcome. Never raises."""
    try:
        rows, daily, damaged = read(d)
        today = today or _now().date().isoformat()
        if not rows and not daily and not damaged:
            out = ["Runs: none recorded yet (counting began with memgate 1.9.0)"]
        else:
            out = ["Runs (runs.tsv): component: today / all, last outcome"]
            began = {r["id"][:-len(START)]: r["time"] for r in rows if r["id"].endswith(START)}
            ended = {r["id"] for r in rows if not r["id"].endswith(START)}
            # one per run: its end (or its start, until it ends); counted on the day it began
            runs_ = [dict(r, day=began.get(r["id"], r["time"])) if not r["id"].endswith(START)
                     else dict(r, outcome=OPEN, day=r["time"]) for r in rows
                     if not r["id"].endswith(START) or r["id"][:-len(START)] not in ended]
            for comp in sorted({r["component"] for r in runs_}):
                mine = [(r["time"], i, r) for i, r in enumerate(runs_) if r["component"] == comp]
                last = max(mine, key=lambda m: m[:2])[2]  # the latest time (to the microsecond); then the later row
                n_today = sum(1 for _, _, r in mine if r["day"].startswith(today))
                when = last["time"][:19].replace("T", " ")
                out.append(f"  {comp}: {n_today} / {len(mine)}, last {when}: {last['outcome']}")
            idle_all = sum(v.get(IDLE, 0) for v in daily.values())
            if idle_all:
                out.append(f"  stop, nothing to show: {daily.get(today, {}).get(IDLE, 0)} / {idle_all}")
        if damaged:
            out.append(f"  incomplete: {damaged} counting file(s) or row(s) couldn't be read; kept in {d}")
        return out
    except Exception as e:  # noqa: BLE001 - status shows the rest of its report
        return [f"Runs: couldn't be read ({type(e).__name__})"]

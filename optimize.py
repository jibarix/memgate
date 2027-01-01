"""The optimizer in the background: after a project is onboarded, its old auto memories get the memory-optimizer's
sort, drafts and review, then applies what passed its checks, with no step for the owner (design: the owner's
choices of 2026-12-07 and 2026-12-09; capture's pattern: work at the next session start, in a process that outlives
the hook).

hook.py session-start calls at_start(): where the old auto-memory folder still holds memories, built-in auto memory
is off and no run has drafted, applied or been declined, it starts run() in the background. A run copies what it
may read into its own folder (inputs/), then calls claude -p with --restricted and the run folder as its working
folder, so the model's file tools reach only that folder, and Edit only work/ (Claude Code enforces both; the
prompt doesn't). Claims about the project's code are written by the model as check: lines and run here, on the
real checkout. Each stage's output is checked by Python (check_ledger.py, the original lines kept, mem.py's own
record rules); the review's findings that block are parsed and block the files and records they touch.

Once drafted, the run applies its draft itself (auto_apply: the apply() the owner's box calls, refused when anything
changed since the review) and the next session start tells the owner once what it did, the owner's own records
included (their choice, 2026-12-09). mem.py optimizer --apply | --decline still work by hand. Three failed runs in a
row stop the runs and tell the owner once; mem.py optimizer --retry starts again. One job per old folder (worktrees
share it), held by an OS lock. Every run is counted in runs.tsv (runs.py). By hand: py -3.13 -I optimize.py --cwd P."""
import argparse, datetime as dt, difflib, hashlib, json, os, re, shlex, shutil, subprocess, sys, tempfile, time
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
import capture  # noqa: E402 - spawn, take_lock, write: the same process and lock rules as capture
import runs  # noqa: E402 - each model call's tokens and dollars
sys.path.insert(0, str(HERE / "skills" / "memory-optimizer"))
import check_ledger  # noqa: E402 - its row reader is the ledger's one reader

TIMEOUT = 1800  # seconds per claude -p call
FAILS = 3  # the owner's choice: stop after 3 failed runs in a row, and tell once
CHEAP, STRONG = "sonnet", "opus"  # memory-optimizer: sort and drafts on the cheaper model, the review on the strongest
FINAL = ("applied", "declined", "not needed")
CHECK = re.compile(r'\s*(contains|absent|exists)\s+(\S+)(?:\s+"([^"]+)")?\s*')


# ---------- where things are ----------
def folder(d: Path, old: Path, make: bool = True) -> Path:
    """The optimizer's folder for one old auto-memory folder (every checkout sharing it shares this)."""
    key = os.path.normcase(str(old))
    slug = re.sub(r"[^A-Za-z0-9]+", "-", key).strip("-")[-40:]
    o = d / "optimizer" / f"{slug}-{hashlib.sha256(key.encode()).hexdigest()[:8]}"
    if make:
        o.mkdir(parents=True, exist_ok=True)
    return o


def old_path(cwd: str):
    """(checkout, this checkout's old auto-memory folder, the setting that moved it or None), without reading it."""
    mem, steps = capture.load()
    top = steps.checkout(cwd)
    old, set_by = steps.old_memory_folder(mem.project_root(str(top)), str(top))
    return top, old, set_by


def old_folder(cwd: str):
    """(checkout, old folder, its memory files) when this checkout's old folder is the optimizer's to read: not set
    by autoMemoryDirectory (a folder other projects may share), built-in auto memory off here, and at least one
    memory besides MEMORY.md (its index). Memory files are its .md files that aren't links. Else (checkout, None, [])."""
    mem, steps = capture.load()
    top, old, set_by = old_path(cwd)
    if set_by or steps.auto_memory_on(str(top)) or not old.is_dir() or not direct(old):
        return top, None, []
    files = sorted(memory_files(old))
    if not any(f.name != "MEMORY.md" for f in files):
        return top, None, []
    return top, old, files


def direct(p: Path) -> bool:
    """p is where its path says: no link or junction in it or any folder above it."""
    try:
        return os.path.normcase(str(p.resolve())) == os.path.normcase(os.path.abspath(p))
    except OSError:
        return False


def memory_files(old: Path):
    """The old folder's .md files, lazily: no links, and nothing whose real path is outside the folder (a junction)."""
    real = old.resolve()
    for f in old.rglob("*.md"):
        try:
            if not f.is_symlink() and f.resolve().is_relative_to(real) and f.is_file():
                yield f
        except OSError:
            continue


def eligible(cwd: str):
    """(checkout, old folder) as old_folder() says, stopping at the first memory instead of listing them all."""
    mem, steps = capture.load()
    top, old, set_by = old_path(cwd)
    if set_by or steps.auto_memory_on(str(top)) or not old.is_dir() or not direct(old):
        return top, None
    return top, (old if any(f.name != "MEMORY.md" for f in memory_files(old)) else None)


def state(o: Path) -> dict:
    try:
        s = json.loads((o / "state.json").read_text(encoding="utf-8"))
        return s if isinstance(s, dict) else {}
    except (OSError, ValueError):
        return {}


def set_state(o: Path, replaces: bool = False, then=None, **kw) -> dict:
    """A new report doesn't drop one no session has shown yet: that one moves to "unshown", shown at the next
    start with the new one. replaces=True: the new report is the same run's fuller one, taking its place.
    then: a function of the state as read, giving more changes, made in the same locked read and write."""
    fh = None
    end = time.time() + 5  # a writer holds it for one small read and write; past this, write as before the lock
    while (fh := capture.take_lock(o / "state.lock")) is None and time.time() < end:
        time.sleep(0.05)
    try:
        s = dict(state(o))
        if then is not None:
            kw.update(then(s))
        if "report" in kw and not replaces and s.get("report") and not s.get("told") and kw["report"] != s["report"]:
            s["unshown"] = [*(s.get("unshown") or []), s["report"]]
        s.update(kw, time=capture.now())
        capture.write(o / "state.json", json.dumps(s, indent=1))
        return s
    finally:
        if fh is not None:
            try:  # unlocked before closing, as the store's lock
                if os.name == "nt":
                    import msvcrt
                    fh.seek(0)
                    msvcrt.locking(fh.fileno(), msvcrt.LK_UNLCK, 1)
                else:
                    import fcntl
                    fcntl.flock(fh.fileno(), fcntl.LOCK_UN)
            except OSError:
                pass
            fh.close()


PLAN_FORMAT = 2  # the manifest's plan format; a draft planned by an older memgate is planned again


def sha(f: Path) -> str:
    return hashlib.sha256(f.read_bytes().replace(b"\r\n", b"\n")).hexdigest()


def cleaned_before(d: Path) -> bool:
    """Onboarding's cleanup history (an import logged by mem.py, or the owner's answer) says a cleanup ran here."""
    _, steps = capture.load()
    return steps.history(d, steps.load(d) if d.is_dir() else {})[0] == "onboarded"


# ---------- the session start ----------
def summary(m: dict) -> str:
    c = m.get("counts", {})
    rev = m.get("review", {})
    told = f"review: {rev.get('findings', 0)} finding(s), {len(rev.get('blocked', []))} row(s) blocked" \
        if rev.get("findings") else "review: no findings"
    return (f"{c.get('memories', 0)} old memories ({c.get('file', 0)} instruction(s) to files, {c.get('keep', 0)} kept "
            f"as memories, {c.get('retire', 0)} retired; {c.get('unsure', 0)} kept because unsure; {told})")


# Splits a cleanup report: the owner sees the line before it at their next start; the session gets all of it.
DETAILS = "\nThe details, for a session: "


def at_start(d: Path, cwd: str, tell: list | None = None, done: list | None = None) -> str:
    """For hook.py session-start, after capture: start a run in the background where one is due (a draft still
    waiting is applied by it), and tell the owner once what a background apply did. tell=None (a scripted session)
    leaves the telling for the next session that has one; marking it told waits on `done`, as in capture.at_start."""

    def told(o, shown=None):
        """Marks what this start showed: the reports in `shown` (a report written since stays unshown), or, with
        shown=None, the stop notice."""
        def mark():
            if shown is None:
                set_state(o, told=True)
                return
            set_state(o, then=lambda now: {"unshown": [x for x in now.get("unshown") or [] if x not in shown],
                                           **({"told": True} if now.get("report") in shown else {})})
        if done is None:
            mark()
        else:
            done.append(mark)
    top, path, _ = old_path(cwd)
    o = folder(d, path, make=False)
    s = state(o)
    said = ""
    pending = [*(s.get("unshown") or []), *([s["report"]] if s.get("report") and not s.get("told") else [])]
    if pending:  # what the background apply did, told once, in one line
        if tell is not None:
            tell.extend(x.split(DETAILS)[0] for x in pending)
            told(o, pending)
            if s.get("report") in pending:  # only an older report shown: a stop pending still shows below
                s = dict(s, told=True)
        said = (f"memgate's background memory cleanup finished run {s.get('run')} by itself (it applies its own "
                f"drafts) and {'told the owner at this start' if tell is not None else 'tells the owner at their next session'}: "
                f"{' '.join(pending)}" + (
                    "" if s.get("state") == "not needed" else
                    " When the owner asks for it: memory-optimizer step 4's load check and commit (the retirements "
                    "listed are done; leave the old memory folder while items are held back). If the owner asks to "
                    "undo it: copy each backup back over its file, delete each file it created, and retire the "
                    "records it added or put back the archived revisions (mem.py)."))
    if s.get("state") in FINAL:
        if any(o.glob("*/inputs")):  # an answer stopped before its copies went
            try:
                drop_copies(o)
            except OSError:
                pass
        return said  # answered: the old folder isn't read again
    waiting = s.get("state") == "drafted"  # a draft from before 1.14.0, or one whose apply failed: applied apart
    if not s.get("state") and cleaned_before(d):
        return ""  # onboarding's cleanup history says it ran (read each time, so the owner's later answer counts)
    if int(s.get("fails") or 0) >= FAILS:  # a draft whose apply keeps failing stops too
        if not s.get("told") and tell is not None:
            tell.append(f"memgate's background memory cleanup failed or held items back {FAILS} times in a row here (last: "
                        f"{s.get('reason', '')}). It won't try again until you ask a session to run "
                        f"{capture.mem_command(f'optimizer --cwd {shlex.quote(str(top))} --retry')}")
            told(o)
        return said
    try:
        o.mkdir(parents=True, exist_ok=True)
        held = capture.take_lock(o / "job.lock")
        if held is None:
            return said  # a run is working: don't start one that would only find it busy
        held.close()
        if eligible(cwd)[1] is None and not waiting:
            return said
        apart = capture.spawn([sys.executable, "-I", str(HERE / "optimize.py"), "--cwd", str(top)], o)
        if tell is not None and not cleaned_before(d) and not waiting:  # the owner's choice: say when the one-time
            # cleanup starts; where it already ran (a rerun for held-back items, a retry), say nothing
            tell.append("memgate started the one-time cleanup of this project's old memories in the background. "
                        "You can keep working. " + (
                            "Closing this session won't stop it. " if apart is True else
                            "Leave this session open until it ends: closing it may stop the cleanup, and the next "
                            "session here would start it again. ") +
                        "When it's done, it applies what passed its checks by itself (each file it changes backed up first) "
                        "and the next session here tells you what changed and how to undo it. To see where it "
                        "stands, ask a session for memgate's onboarding report.")
    except OSError as e:  # counted as a failed run, so a start that never works stops after FAILS too
        try:
            set_state(o, state="failed", fails=int(s.get("fails") or 0) + 1, told=False, report="",
                      reason=f"couldn't start the run: {type(e).__name__}: {e}"[:500])
            count_run(d, f"failed: couldn't start ({type(e).__name__})", str(top))
        except OSError:
            pass
    return said


def count_run(d: Path, outcome: str, checkout: str):
    try:
        import runs
        runs.record(d, "optimizer", outcome, checkout=checkout)
    except Exception:  # noqa: BLE001 - counting never stops the work it counts
        pass



def status_line(d: Path, cwd: str) -> str:
    """For the onboarding report: where this checkout's background cleanup stands ("" where it doesn't apply)."""
    _, old, _ = old_folder(cwd)
    if old is None:
        return ""
    s = state(folder(d, old, make=False))
    if not s.get("state"):
        if cleaned_before(d):
            return f"Background memory cleanup of {old}: not needed (this project was cleaned up before)"
    st = s.get("state") or "not run yet (starts at the next session start)"
    extra = {"drafted": (f": run {s.get('run')}, failed or held items back {s.get('fails')} time(s) in a row: "
                         f"{s.get('reason', '')}; stopped (mem.py optimizer --retry or --apply)"
                         if int(s.get("fails") or 0) >= FAILS else
                         f": run {s.get('run')} is applied in the background at the next session start"
                         + (f" (last time: {str(s.get('reason', ''))[:200]})" if s.get("reason") else "")),
             "failed": f" {s.get('fails')} time(s) in a row: {str(s.get('reason', ''))[:200]}"
                       + (f"; stopped (mem.py optimizer --retry)" if int(s.get("fails") or 0) >= FAILS else ""),
             "held back": f" ({str(s.get('reason', ''))[:200]})" + (
                 "; stopped (mem.py optimizer --retry)" if int(s.get("fails") or 0) >= FAILS
                 else "; a new run drafts them at the next session start")}
    return f"Background memory cleanup of {old}: {st}{extra.get(s.get('state'), '')}"

# ---------- the run ----------
class Failed(Exception):
    pass


def run(cwd: str) -> str:
    """One background run, counted in runs.tsv whatever happens (a start row first, so a killed run shows)."""
    mem, steps = capture.load()
    import runs
    d = mem.store_path(cwd)
    if not mem.has_store(d):
        return "no memgate store here"
    rid = runs.start(d, "optimizer") or __import__("uuid").uuid4().hex[:12]  # the run's folder and --apply id
    said = None
    try:
        said = _run(mem, steps, d, cwd, rid)
        return said
    finally:
        outcome = said if said is not None else f"crashed ({type(sys.exc_info()[1]).__name__})"
        try:
            runs.record(d, "optimizer", outcome.split(":")[0], checkout=str(steps.checkout(cwd)), rid=rid)
        except Exception:  # noqa: BLE001 - counting never stops the work it counts
            pass


def _run(mem, steps, d: Path, cwd: str, rid: str) -> str:
    top, old, files = old_folder(cwd)
    if old is None:
        _, path, _ = old_path(cwd)
        if state(folder(d, path, make=False)).get("state") != "drafted":
            return "not needed: no old memories to clean up here"
        old = path  # a waiting draft is applied from its own copies, even with the old folder gone
    o = folder(d, old)
    lock = capture.take_lock(o / "job.lock")
    if lock is None:
        return "busy: another run holds this folder's job"
    try:
        s = state(o)
        if s.get("state") == "running":  # this lock is free, so that run ended without saying how: killed
            s = set_state(o, state="failed", fails=int(s.get("fails") or 0) + 1, told=False,
                          reason=f"run {s.get('run')} stopped before its end (killed or the computer shut down)")
            drop_copies(o)
        if s.get("state") == "drafted" and int(s.get("fails") or 0) < FAILS:  # waiting from before 1.14.0, or its
            # apply failed before: apply it now (at FAILS it stops, as every run here)
            return auto_apply(d, cwd, s["run"])
        if s.get("state") in FINAL or int(s.get("fails") or 0) >= FAILS:
            return f"not needed: {s.get('state') or 'stopped after failures'}"
        if not s.get("rerun") and cleaned_before(d):  # as at_start: a rerun (held back, a retry) is this cleanup's
            # own, and the history says "onboarded" after its first apply; otherwise the owner's answer stops it
            return "not needed: the cleanup already ran here"
        run_dir = o / rid
        drop_copies(o)  # earlier runs that failed keep their proof, not their copies of the owner's files
        set_state(o, state="running", run=rid, report="")
        try:
            m = {}
            work(mem, steps, d, top, old, files, run_dir, rid, m)
        except Exception as e:  # noqa: BLE001 - counted, and stops the runs after FAILS in a row
            reason = f"{type(e).__name__}: {e}"[:500]
            if m:  # what the run had done, and every problem, kept for the next look at why it failed
                m.update(state="failed", error=f"{type(e).__name__}: {e}")
                capture.write(run_dir / "manifest.json", json.dumps(m, indent=1, ensure_ascii=False))
            fails = int(s.get("fails") or 0) + 1
            set_state(o, state="failed", run=rid, fails=fails, reason=reason, told=False)
            drop_copies(o)  # the proof (manifest, ledger, review) stays; the copies of the owner's files go
            return f"failed: {reason}"
        held = held_back(m)  # counted toward FAILS, so a cleanup whose review keeps blocking stops
        # (blocked items were once closed for good, unnoticed, after the apply)
        if held and not m.get("retire") and all(
                x["blocked"] for x in m.get("files", []) + m.get("new_records", [])):
            # a run blocked whole has nothing to apply: it waits as held back, counted, so it runs again or stops
            # at FAILS without the owner tending it (first runs too since 1.14.0)
            set_state(o, state="held back", run=rid, fails=int(s.get("fails") or 0) + 1, told=False,
                      reason=f"run {rid}: {len(held)} item(s) blocked again, nothing to apply")
            return f"held back: {summary(m)}"
        set_state(o, state="drafted", run=rid, fails=int(s.get("fails") or 0) + (1 if held else 0), told=False,
                  reason=f"run {rid}: {len(held)} item(s) blocked" if held else "")
        return f"drafted: {summary(m)}; " + auto_apply(d, cwd, rid)
    finally:
        lock.close()


def auto_apply(d: Path, cwd: str, rid: str, today=None) -> str:
    """The background cleanup applies its own drafts, with no approval box. For the run
    holding the job lock: apply the drafted run as the owner's box would (the same apply(), under the store lock),
    then retire what the ledger retires. The owner's own records (source 'owner YYYY-MM-DD') are updated and retired
    too, the one exception to mem.py's rule that they change only with the owner's box; the report names each. A draft whose
    originals changed since the review is superseded and drafted again; an apply that fails stays drafted. Both are
    counted, so they stop at FAILS; a draft with nothing to write ends 'not needed'."""
    mem = mem_mod()
    today = today or dt.date.today()
    o, run_dir, m = drafted(d, cwd, rid)
    fails = int(state(o).get("fails") or 0)
    if not [x for x in m.get("files", []) + m.get("new_records", []) if not x["blocked"]] and not m.get("retire"):
        if back := held_back(m):  # all blocked (a draft from before 1.14.0): as _run's whole-blocked run
            set_state(o, state="held back", run=rid, fails=fails + 1, told=False, rerun=True,
                      reason=f"run {rid}: {len(back)} item(s) blocked, nothing to apply")
            return f"held back: {summary(m)}"
        m.update(state="not needed", ended=capture.now())
        proof(run_dir, m, Path(m["checkout"]))
        set_state(o, state="not needed", run=rid, told=False,
                  report=f"memgate's cleanup of this project's old memories found nothing to change (run {rid}); "
                         f"its ledger is in {run_dir}.")
        finish(run_dir, m)
        return "not needed: nothing to change"
    try:
        _, plan = plan_text(d, cwd, rid, "apply")
    except ValueError as e:  # changed since the review: a new run drafts against what is there now
        m.update(state="superseded", superseded=capture.now())
        proof(run_dir, m, Path(m["checkout"]))
        set_state(o, state="failed", run=rid, fails=fails + 1, told=False, rerun=True,
                  reason=f"run {rid} not applied: {e}"[:500])
        finish(run_dir, m)
        return f"failed: not applied: {e}"[:500]
    mine = []  # the owner's own records this apply updates: named in the report
    for k, *_ in plan["updates"]:
        try:
            if mem.owners(mem.locate(d, k)[1]):
                mine.append(k)
        except Exception:  # noqa: BLE001 - unreadable: apply()'s own checks refuse it
            pass
    ups = {u[0] for u in plan["updates"]}
    lost = [r["key"] for r in m.get("new_records", []) if r["key"] in ups and (r.get("update") or {}).get("owner_lost")]
    mine = [u[0] for u in plan["updates"] if u[0] in mine or u[0] in lost]  # a resumed apply finds the lost ones
    # already rewritten without the mark; in the draft's order
    prefetch(Path(m["checkout"]), [f[0] for f in plan["files"]])
    try:
        with mem.Lock(d):
            said = apply(d, cwd, plan, today, mem.import_items, mem.update_items)
    except Exception as e:  # noqa: BLE001
        try:
            on_disk = json.loads((run_dir / "manifest.json").read_text(encoding="utf-8"))
        except Exception:  # noqa: BLE001
            on_disk = {}
        if on_disk.get("state") == "applied":  # apply() wrote everything (proof() says so); only its tidy-up failed
            said = f"applied run {rid} (its tidy-up failed: {type(e).__name__}: {e})"
        elif state(o).get("state") != "drafted":  # answered by hand meanwhile: that answer stands, nothing more here
            return f"not applied here: run {rid} was answered meanwhile ({type(e).__name__}: {e})"[:500]
        else:  # stays drafted; the next start tries again, until FAILS
            done = [w["path"] for w in on_disk.get("written", [])]
            set_state(o, fails=fails + 1, told=False,
                      reason=(f"run {rid}: "
                              + (f"already written: {', '.join(done)} (originals in {run_dir / 'backup'}); " if done else "")
                              + (f"added to .gitignore: {', '.join(on_disk['ignored'])}; " if on_disk.get("ignored") else "")
                              + f"the apply failed: {type(e).__name__}: {e}"[:300]))
            return f"failed: the apply: {type(e).__name__}: {e}"[:500]
    try:  # what apply() recorded about the .gitignore, for the notice
        on_disk = json.loads((run_dir / "manifest.json").read_text(encoding="utf-8"))
        for k in ("ignored", "tracked", "gitignore_made", "gitignore_pending", "kept_local"):
            if k in on_disk:
                m[k] = on_disk[k]
            else:
                m.pop(k, None)
    except Exception:  # noqa: BLE001 - the notice then leaves it out
        pass
    files = [f[0] for f in plan["files"]]
    changed_files = [f for f in files if (run_dir / "backup" / f).is_file()]
    new_files = [f for f in files if f not in changed_files]
    back = held_back(m)
    top = Path(m["checkout"])

    def brief(retired, theirs, kept):
        """The owner's one line: what it changed, what it held back, and where to ask (zero counts left out)."""
        n = [f"added {len(plan['records'])} memories" if plan["records"] else "",
             f"updated {len(plan['updates'])}" if plan["updates"] else "", f"retired {len(retired)}" if retired else ""]
        parts = [", ".join(x for x in n if x) or "changed no memories"]
        own = [f"updated {len(mine)}" if mine else "", f"retired {len(theirs)}" if theirs else ""]
        if mine or theirs:
            parts.append("of your own rules it " + " and ".join(x for x in own if x))
        if lost:
            parts.append(f"changes to {', '.join(lost)} won't ask you first from now on")
        if kept:
            parts.append(f"{len(kept)} planned retirement(s) not done")
        if changed_files:
            parts.append(f"changed {', '.join(changed_files)} (backed up first)")
        if new_files:
            parts.append(f"created {', '.join(new_files)}")
        if m.get("ignored"):
            parts.append(f"added {', '.join(m['ignored'])} to .gitignore")
        if m.get("tracked"):
            parts.append(f"git still tracks {', '.join(m['tracked'])}")
        if back:
            parts.append(f"held back {len(back)} item(s)" + (", and stopped retrying" if int(state(o).get("fails") or 0)
                                                             >= FAILS else ", for a later run to try again"))
        return ("memgate cleaned up this project's old memory folder by itself: " + "; ".join(parts)
                + ". Ask a session for details or to undo it.")

    def told(retired, theirs, kept):
        r = (f"memgate applied the cleanup of this project's old memories by itself (run {rid}): "
             f"wrote {', '.join(files) or 'no files'}; {len(plan['records'])} record(s) added, "
             f"{len(plan['updates'])} updated, {len(retired)} retired. "
             + (f"The files it changed were backed up first, in {run_dir / 'backup'}. " if changed_files else "")
             + (f"New file(s), no backup (undo is deleting them): {', '.join(new_files)}. " if new_files else "")
             + f"Records it added, updated or retired are undone with mem.py (old revisions stay in the store's "
               f"archive). To undo any of it, ask a session. Ledger and diffs: {run_dir}.")
        if m.get("ignored"):
            r += (f" Before writing, it added {', '.join(m['ignored'])} to {top / '.gitignore'}, so they stay on "
                  f"this computer (" + ("a new file; undo is deleting it" if m.get("gitignore_made")
                                       else f"the original is in {run_dir / 'backup'}") + ").")
        if m.get("kept_local"):
            r += f" It didn't add these to .gitignore: {m['kept_local']}."
        if m.get("gitignore_pending"):
            r += (f" It may also have added {', '.join(m['gitignore_pending'])} to {top / '.gitignore'} (it stopped "
                  f"before recording whether it did; any earlier version is in {run_dir / 'backup'}).")
        if m.get("tracked"):
            r += (f" Still tracked by git, so a commit still includes them: {', '.join(m['tracked'])}; "
                  "untracking them is your call.")
        if back:
            r += (f" Held back (blocked by its checks, not applied): {len(back)} item(s); "
                  + (f"it stopped after {FAILS} runs in a row that failed or held items back, until you ask a "
                     f"session for {capture.mem_command(f'optimizer --cwd {shlex.quote(str(top))} --retry')}"
                     if int(state(o).get("fails") or 0) >= FAILS
                     else "a new run drafts them again in the background."))
        if mine or theirs:
            r += (" Of your own rules (the background cleanup changes them without asking), "
                  + "; ".join(([f"updated: {', '.join(mine)}"] if mine else [])
                              + ([f"retired: {', '.join(theirs)}"] if theirs else [])) + ".")
        if lost:
            r += (f" No longer marked as yours, so later changes to them won't ask you either: {', '.join(lost)}.")
        if kept:
            r += " Not retired: " + "; ".join(kept) + "."
        return brief(retired, theirs, kept) + DETAILS + r

    set_state(o, report=told([], [], []), told=False)  # told even if this process dies before the retirements
    retired, theirs, kept = [], [], []
    for k in m.get("retire", []):
        if gone := unusable(mem, d, m, k, today):
            kept.append(f"{k} (its new home isn't loaded: {', '.join(gone)})")
            continue
        try:
            owner = bool(mem.owners(mem.locate(d, k)[1]))
        except Exception:  # noqa: BLE001 - unreadable: cmd_retire's own checks answer
            owner = False
        try:
            mem.cmd_retire(d, argparse.Namespace(key=k, reason=retire_reason(m, k), by=""), today, owner_ok=True)
            retired.append(k)
            if owner:
                theirs.append(k)
        except mem.Refused as e:
            kept.append(f"{k} ({str(e)[:120]})")
        except Exception as e:  # noqa: BLE001
            kept.append(f"{k} ({type(e).__name__})")
    report = told(retired, theirs, kept)
    set_state(o, replaces=True, report=report, told=False)
    return said


def held_back(m: dict) -> list:
    """What a drafted run blocks (the review, the checks, a file changed since): its files and records not applied."""
    return [f"{f['path']}: {'; '.join(f['blocked'])}" for f in m.get("files", []) if f["blocked"]] + [
        f"record {r['key']}: {'; '.join(r['blocked'])}" for r in m.get("new_records", []) if r["blocked"]]


def places(cell: str) -> set:
    """The drafts a ledger row's last cell names as path:line, found as check_ledger.py finds them (AGENTS.MD too)."""
    return {p.replace("\\", "/").removeprefix("work/drafts/") for p in re.findall(r"([^\s;,`]+):\d+", cell)}


def imported_before(o: Path) -> set:
    """The old memories (origin, or the key) whose records an applied run in this folder imported, and none of whose
    rows it held back: a memory split between an imported record and a blocked line stays in the rerun."""
    name = lambda s: s.strip().strip("`").removesuffix(".md")  # check_ledger.py's name for a memory
    names = set()
    for f in o.glob("*/manifest.json"):
        try:
            m = json.loads(f.read_text(encoding="utf-8"))
            led = (f.parent / "work" / "ledger.md").read_text(encoding="utf-8") if m.get("state") == "applied" else ""
        except (OSError, ValueError):
            continue
        if not led:
            continue
        blocked = set((m.get("review") or {}).get("blocked", []))
        stopped = [x["path"] for x in m.get("files", []) if x["blocked"]] + [
            f"records/{r['key']}.json" for r in m.get("new_records", []) if r["blocked"]]
        held = {name(c[1]) for _, c in ledger_rows(led) if "ALL" in blocked or c[0] in blocked or any(
            check_ledger.same_file(p, s) for p in places(c[6]) for s in stopped)}
        names |= {name(str((r.get("item") or {}).get("origin") or r["key"])) for r in m.get("new_records", [])
                  if not r.get("blocked")} - held
    return names


def stage_inputs(mem, steps, d: Path, top: Path, old: Path, files: list, run_dir: Path) -> dict:
    """Copy what the model may read into run_dir/inputs; return the manifest's input part. Only files inside the
    checkout, the store's records, the old folder and the owner's global rules, skills and agents are copied."""
    inp = run_dir / "inputs"
    m = {"old": {}, "records": {}, "originals": {}, "not_copied": [], "global": []}

    def put(src: Path, rel: str):
        """Copy src to inputs/rel; returns the copy's hash (the bytes the model reads), or None for a link."""
        if src.is_symlink() or not direct(src):
            m["not_copied"].append(f"{src} (reached through a link)")
            return None
        dst = inp / rel
        dst.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(src, dst)
        return sha(dst)

    for f in files:
        rel = f.relative_to(old).as_posix()
        if (h := put(f, f"old_memory/{rel}")) is not None:
            m["old"][rel] = h
    for sub in ("active", "quarantine"):
        for f in sorted((d / sub).glob("*.md")):
            if (h := put(f, f"store/{sub}/{f.name}")) is not None:
                m["records"][f"{sub}/{f.name}"] = h
    want = []
    for client in ("claude", "codex"):
        want += steps.rule_inputs(top, client)[0]
    want += sorted((top / ".claude" / "agents").glob("*.md")) + sorted((top / ".claude" / "skills").glob("*/SKILL.md"))
    for f in want:
        try:
            real = f.resolve()
            rel = real.relative_to(top).as_posix()
        except (OSError, ValueError):
            m["not_copied"].append(str(f))  # an import outside the checkout (absolute, ~, ../, a link)
            continue
        if rel not in m["originals"] and not f.is_symlink() and (h := put(real, f"project/{rel}")) is not None:
            m["originals"][rel] = h  # the bytes the model read: the apply's baseline
    code, out = steps.git(top, "ls-files", "--cached", "--others", "--exclude-standard")
    names = out if code == 0 else "\n".join(
        p.relative_to(top).as_posix() for p in sorted(top.rglob("*")) if p.is_file() and ".git" not in p.parts)
    (inp / "project_files.txt").write_text(names + "\n", encoding="utf-8")
    cfg = Path(os.environ.get("CLAUDE_CONFIG_DIR") or Path.home() / ".claude")
    for src, rel in [(cfg / "CLAUDE.md", "global/CLAUDE.md")] + [
            (f, f"global/skills/{f.parent.name}/SKILL.md") for f in sorted((cfg / "skills").glob("*/SKILL.md"))] + [
            (f, f"global/agents/{f.name}") for f in sorted((cfg / "agents").glob("*.md"))]:
        if src.is_file():
            put(src, rel)
            m["global"].append(rel)
    sys.path.insert(0, str(HERE / "skills" / "memory-sort"))
    import owner_messages
    msgs, _ = owner_messages.messages(str(top))
    (inp / "owner_messages.md").write_text(
        "".join(f"u{i} | {t[:10]} | {s} | {x}\n" for i, (t, s, x) in enumerate(msgs, 1)) or "(none)\n", encoding="utf-8")
    m["inputs"] = {p.relative_to(inp).as_posix(): sha(p) for p in sorted(inp.rglob("*")) if p.is_file()}
    return m


DOT = "dot-claude"  # in the model's copy, work/drafts/.claude is work/drafts/dot-claude: a write under a folder
# named .claude is refused there too (a run failed so on .claude/agents and .claude/skills drafts, 2026-12-09)
DOT_NOTE = (f"\nA project file under .claude/ (an agent, a skill) is drafted under work/drafts/{DOT}/ instead, because "
            f"writes under a .claude folder are refused: work/drafts/{DOT}/agents/x.md for .claude/agents/x.md. In the "
            "ledger, name it by its real path, .claude/agents/x.md.\n")
COMMON = """You are one step of a memory cleanup that runs in the background, with no person to ask. Your folder: inputs/old_memory (the old auto memories; MEMORY.md is their index, not a memory), inputs/store/active and inputs/store/quarantine (memgate records, if any: memories too), inputs/project (the project's instruction files only), inputs/project_files.txt (the names of every file in the project, without contents), inputs/global/ (the owner's global rules CLAUDE.md, their skills and agents), inputs/owner_messages.md (every message the owner typed here). You can read only this folder and write only where told. No shell, no mem.py.
You cannot read the project's code. When a decision rests on the code (something is findable in a file, a file no longer exists), write the claim in the row's last cell as one or more machine checks, which the caller runs on the real project afterwards: check: contains PATH "EXACT TEXT" / check: absent PATH / check: exists PATH (PATH relative to the project). A check that fails turns the row into KEEP, unsure. Never retire on a claim you can't state as a check or cite from your inputs.
This cleanup writes only instruction files: a ledger row's FILE may name only a file in inputs/project or a new AGENTS.md or CLAUDE.md. A rule or fact whose home is another file (a facts file, a tracker) is KEEP, its reason starting 'Belongs in PATH', whatever the skills below say about other files.
Before an AGENTS.md or CLAUDE.md is written, the caller adds it to the project's .gitignore when the repository is public, so git add skips it; one git already tracks stays tracked until the owner untracks it.
"""
RECORDS = """A KEEP row stays a memgate record: write it as work/drafts/records/<key>.json with fields key (2-64 chars a-z 0-9 -), kind (one of rule, lesson, status, pointer, design, approval), statement (says plainly who asked for it: if no owner message asks, say the owner did not ask), source ('owner YYYY-MM-DD' only when an owner message of that date backs it; otherwise the word LEDGER), verified ('unknown' or YYYY-MM-DD), valid ('standing' only for kind rule or lesson with an owner source; otherwise 'until YYYY-MM-DD' only if the memory or an owner message gives that date, or 'until <event>' with check), check (for an event validity, how to tell it happened, or 'owner confirms'; for pointer or design: '<what to look at> -> <what claim it settles>'), conditions (for a lesson: when it was seen), origin (the old memory's name). Put records/<key>.json:1 in the row's last cell. For FILE rows, the draft path:line. When a KEEP row's reason says it belongs in a file, end the record's statement with (belongs in PATH)."""
STEP = {
    "sort": "Your step: the sort. Write the ledger to work/ledger.md. Follow these instructions:\n\n{sort}",
    "draft": "Your step: the drafts (section 2 of the skill below only; the sort is done, in work/ledger.md). Write "
             "drafts in work/drafts/ mirroring inputs/project/ (work/drafts/CLAUDE.md for the project CLAUDE.md, "
             "work/drafts/AGENTS.md for a new AGENTS.md). Leave every existing line of an original file in its draft "
             "unless a ledger row's reason names that file:line ('moves CLAUDE.md:5'); moving existing content needs its "
             "own row. A destination cell names draft lines, not the original lines a draft drops.\n" + RECORDS + DOT_NOTE +
             "\nThe skill:\n\n{opt}",
    "repair": "Your step: repair. Write only work/ledger.md and work/drafts/. The caller's checks printed:\n{problems}\n"
              "Fix each problem without changing any decision: fill the last cell (FILE and KEEP: the draft path:line "
              "relative to work/drafts; RETIRE: the citation, or the check: lines already there); put back a dropped "
              "original line, or name it in the reason of the row that moves it; fix a record the rules refuse.\n" + RECORDS + DOT_NOTE,
    "review": "Your step: the review. Read work/ledger.md and work/drafts/ (records/*.json are memgate records to be "
              "imported; their source LEDGER becomes this run's kept ledger, except in a record "
              "whose key is a store record in inputs/store/active: that update keeps the record's own source). Write "
              "only work/review.md. check: lines "
              "in the ledger were already run by the caller on the real project and passed. Check the drafts against "
              "the memories, the ledger, the owner's messages and the skill below, and find losses the ledger misses: "
              "a dropped trigger, scope, condition, date or who said it; an instruction or claim in a draft that no "
              "row or original supports; an agent's habit presented as the owner's wish; an existing line removed or "
              "moved without a row; a private fact in a file git tracks; a retirement whose citation doesn't hold; a "
              "limit or date in a record that nobody set.\nFormat, exactly, one section per finding:\n"
              "### N. Rows A, B: short title\n- Where: file:line\n- What is wrong:\n- Fix:\n- Blocks: yes|no\n"
              "End with a line 'FINDINGS: N'. The skill:\n\n{opt}",
    "correct": "Your step: correction. Write only work/ledger.md and work/drafts/. The reviewer's findings are in "
               "work/review.md (read it; don't edit it). Fix each finding in the ledger and drafts as its Fix says; "
               "where a fix offers a choice, take the one that changes least. A KEEP rule the owner did not ask for: "
               "valid 'until the owner confirms or retires it', check 'owner confirms'.\n" + RECORDS + DOT_NOTE + "\nThe skill:\n\n{opt}",
}


def edit_rule(p: Path) -> str:
    """A path as Claude Code's permission rules write an absolute one: //c/Users/... on Windows."""
    s = p.resolve().as_posix()
    return "//" + s[0].lower() + s[2:] if re.match(r"^[A-Za-z]:/", s) else "/" + s


def outside_claude_dir(p: Path) -> bool:
    """Claude Code denies every write under a .claude folder in dontAsk mode, allow rules or not ("protected
    paths": https://code.claude.com/docs/en/permission-modes.md#protected-paths), and the store is under ~/.claude."""
    return ".claude" not in [x.lower() for x in p.resolve().parts]


def _swap(parts: tuple, a: str, b: str) -> tuple:
    return parts[:2] + (b,) + parts[3:] if parts[:3] == ("work", "drafts", a) else parts


def mirror(run_dir: Path, dest: Path):
    """The run folder's files (no links) copied to dest, where the model works (drafts/.claude as drafts/dot-claude)."""
    for src in run_dir.rglob("*"):
        if src.is_symlink() or not src.is_file():
            continue
        to = dest.joinpath(*_swap(src.relative_to(run_dir).parts, ".claude", DOT))
        to.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(src, to)


def bring_back(work: Path, run_dir: Path):
    """The model's work/ files (no links) copied back into the run folder, drafts/dot-claude back to drafts/.claude
    and in the ledger and review, a dot-claude/ path back to .claude/."""
    for src in work.rglob("*"):
        if src.is_symlink() or not src.is_file():
            continue
        to = run_dir.joinpath(*_swap(("work",) + src.relative_to(work).parts, DOT, ".claude"))
        to.parent.mkdir(parents=True, exist_ok=True)
        if to.parent == run_dir / "work" and src.suffix == ".md":
            to.write_bytes(re.sub(rf"(?<![\w.-]){DOT}/".encode(), b".claude/", src.read_bytes()))
        else:
            shutil.copyfile(src, to)


def model_call(run_dir: Path, stage: str, model: str, prompt: str, edit: str, m: dict):
    """One claude -p step, in a copy of the run folder outside .claude (see outside_claude_dir), deleted after:
    --restricted keeps its file tools inside that copy (its working folder), dontAsk refuses every tool not
    allowed, and Edit (which covers Write) is allowed only under `edit`. Only work/ comes back."""
    exe = shutil.which("claude")
    if not exe:
        raise Failed("claude isn't on PATH")
    t = time.time()
    place = Path(tempfile.mkdtemp(prefix="memgate-optimizer-"))
    try:
        if not outside_claude_dir(place):
            raise Failed(f"the temporary folder {place} is inside a .claude folder, where Claude Code refuses writes")
        names = run_dir / "inputs" / "project_files.txt"
        if names.is_file() and any(x.startswith(DOT + "/") for x in names.read_text(encoding="utf-8").splitlines()):
            raise Failed(f"the project has a {DOT} folder, the name its .claude drafts take in the model's copy")
        mirror(run_dir, place)
        out, code, t1 = {}, "stopped", time.time()  # a call that timed out: no figures came back
        try:
            r = subprocess.run([exe, "-p", "--model", model, "--restricted", "--strict-mcp-config",
                                "--no-session-persistence", "--permission-mode", "dontAsk",
                                "--tools", "Read,Grep,Glob,Write,Edit",
                                "--allowedTools", "Read", "Grep", "Glob", f"Edit({edit_rule(place / edit)})",
                                "--output-format", "json", "--settings", json.dumps({"disableAllHooks": True})],
                               input=prompt.encode("utf-8"), capture_output=True, cwd=place, timeout=TIMEOUT,
                               creationflags=capture.NO_WINDOW)
            out = capture.result_of(r.stdout.decode("utf-8", "replace"))
            code = r.returncode or int(bool(out.get("is_error")))
        except OSError:  # it never started: no call to count
            code = None
            raise
        finally:
            if code is not None:
                runs.usage(run_dir.parent.parent.parent, f"cleanup: {stage}", out, time.time() - t1, code)
        bring_back(place / "work", run_dir)
    finally:
        shutil.rmtree(place, ignore_errors=True)
    used = sorted((out.get("modelUsage") or {}).keys())
    denied = [f"{x.get('tool_name')} {Path(str((x.get('tool_input') or {}).get('file_path', ''))).name}".strip()
              for x in (out.get("permission_denials") or [])] if isinstance(out, dict) else []
    m.setdefault("stages", []).append({"stage": stage, "model": model, "reported": used,
                                       "seconds": round(time.time() - t), "exit": r.returncode, "denied": denied})
    if r.returncode != 0 or (isinstance(out, dict) and out.get("is_error")):
        raise Failed(f"{stage}: claude -p exit {r.returncode}: {r.stderr.decode('utf-8', 'replace').strip()[-300:]}")


def ledger_rows(text: str) -> list:
    """(line index, cells) of each ledger row: | id | memory | line | instruction | decision | reason | last |."""
    # check_ledger.py's own reader, so the two never disagree on which rows exist: optimize.py had read only numeric
    # ids and capital decisions, and skipped every row of one project's ledger (C02, J24) that check_ledger passed (2026-12-09)
    return [(n - 1, c) for n, c in check_ledger.rows("ledger.md", [], text) if c[0]]


def run_check(spec: tuple, top: Path) -> tuple:
    op, rel, text = spec
    if Path(rel).is_absolute() or Path(rel).drive or rel.startswith(("/", "\\")) or ".." in Path(rel).parts:
        return False, f"{rel}: not a path inside the checkout"
    p = (top / rel).resolve()
    if p != top and top not in p.parents:
        return False, f"{rel}: outside the checkout"
    if op == "absent":
        return not p.exists(), f"{rel} {'absent' if not p.exists() else 'exists'}"
    if op == "exists":
        return p.exists(), f"{rel} {'exists' if p.exists() else 'absent'}"
    if not text or not p.is_file():
        return False, f"{rel}: not a file"
    found = text in p.read_text(encoding="utf-8", errors="replace")
    return found, f"{rel} {'contains' if found else 'lacks'} the text"


def only_instruction_files(ledger: Path, top: Path, read: dict) -> list:
    """A FILE row whose file isn't one this run read (the instruction files, .claude agents and skills) or a new
    AGENTS.md or CLAUDE.md becomes KEEP, its reason naming the file it belongs in: the background cleanup writes
    only instruction files. Returns 'id: path' for each row changed."""
    lines = ledger.read_text(encoding="utf-8").splitlines()
    said = []
    for i, c, rel in elsewhere(ledger_rows("\n".join(lines)), top, read):
        c[4], c[5] = "KEEP", f"Belongs in {rel}; the background cleanup writes only instruction files. {c[5]}"
        lines[i] = "| " + " | ".join(c) + " |"
        said.append(f"{c[0]}: {rel}")
    ledger.write_text("\n".join(lines) + "\n", encoding="utf-8")
    return said


def filed_to(cell: str) -> str:
    """The file a FILE decision names: its first path-like word, markup and './' dropped ('' if none), so that
    'FILE **CLAUDE.md** (new section)' names CLAUDE.md."""
    m = re.search(r"[\w.][\w./\\-]*\.\w+", cell[4:])
    return m.group(0).replace("\\", "/").removeprefix("./") if m else ""


def elsewhere(rows: list, top: Path, read: dict) -> list:
    """(line index, cells, path) of each FILE row naming neither a file this run read (case aside, as on Windows)
    nor a new AGENTS.md or CLAUDE.md."""
    known = {os.path.normcase(k) for k in read}
    out = []
    for i, c in rows:
        rel = filed_to(c[4]) if c[4].upper().startswith("FILE") else ""
        if not rel or os.path.normcase(rel) in known or (Path(rel).name.upper() in ("AGENTS.MD", "CLAUDE.MD")
                                                         and not (top / rel).exists()):
            continue
        out.append((i, c, rel))
    return out


def local_checks(ledger: Path, top: Path, passed: dict | None = None) -> list:
    """Run each RETIRE row's check: lines on the real checkout; a row whose check fails, or that says check: in a
    form that can't be run, becomes KEEP, unsure. Returns one line per row checked."""
    lines = ledger.read_text(encoding="utf-8").splitlines()
    said = []
    for i, c in ledger_rows("\n".join(lines)):
        if not c[4].upper().startswith("RETIRE") or "check:" not in c[6]:
            continue
        specs = check_specs(c[6])
        res = [run_check(s, top) for s in specs] if specs else [(False, "a check: that can't be read")]
        ok = all(r for r, _ in res)
        if ok and passed is not None:
            passed[c[0]] = [list(s) for s in specs]
        said.append(f"row {c[0]}: {'pass' if ok else 'fail'}: " + "; ".join(w for _, w in res))
        if not ok:
            c[4], c[5], c[6] = "KEEP", f"Unsure: the local check failed ({'; '.join(w for _, w in res)}). {c[5]}", ""
            lines[i] = "| " + " | ".join(c) + " |"
    ledger.write_text("\n".join(lines) + "\n", encoding="utf-8")
    return said


def check_specs(cell: str) -> list:
    """Each 'check: OP PATH ["TEXT"]' of a cell, read whole (up to the next check: or ';'); [] if any isn't."""
    specs = []
    for part in cell.split("check:")[1:]:
        m = CHECK.fullmatch(re.split(r";|\bcheck:", part)[0])
        if not m or (m.group(1) == "contains") != (m.group(3) is not None):
            return []  # contains needs its text; exists and absent take none
        specs.append(m.groups())
    return specs


def kept_lines(inp: Path, drafts: Path, ledger: str) -> list:
    """Every line of an original instruction file is still in its draft, unless a ledger row names file:line outside
    its destination cell, which names draft lines: CLAUDE.md:2 there is where a row lands, not leave to drop line 2."""
    ledger = "\n".join(" | ".join(c[:6]) for _, c in ledger_rows(ledger))
    out = []
    for f in sorted((inp / "project").rglob("*")):
        rel = f.relative_to(inp / "project").as_posix()
        dr = drafts / rel
        if not f.is_file() or not dr.is_file():
            continue
        draft = dr.read_text(encoding="utf-8")
        for n, line in enumerate(f.read_text(encoding="utf-8", errors="replace").splitlines(), 1):
            if line.strip() and line not in draft and not re.search(rf"(?<![\w./-]){re.escape(rel)}:{n}(?!\d)", ledger):
                out.append(f"{rel}:{n} is missing from work/drafts/{rel} and no ledger row names it: {line[:80]}")
    return out


def to_record(mem, f: Path, ledger_path: Path, top: Path, today) -> tuple:
    """(mem.py import item, the record as mem.py would write it, its problems by mem.py's own rules)."""
    try:
        it = json.loads(f.read_text(encoding="utf-8"))
        if not isinstance(it, dict):
            raise ValueError("not an object")
    except (OSError, ValueError) as e:
        return None, None, [f"records/{f.name}: not readable JSON ({e})"]
    if it.get("source") == "LEDGER":
        it["source"] = ledger_path.as_posix()
    it["decision"] = "import"
    rec = {k: str(it.get(k) or "") for k in mem.FIELDS if k not in ("rev", "superseded_by", "retired", "held")}
    rec["statement"], rec["rev"] = str(it.get("statement") or ""), "1"
    mem.anchor(rec, str(top))
    errs = mem.validate(rec, today, at_write=True)
    if rec.get("key") != f.stem:
        errs.append(f"key {rec.get('key')!r} isn't the file's name")
    return it, rec, [f"records/{f.name}: {e}" for e in errs]


def text_sha(text: str) -> str:
    """sha() of the file mem.py would write with this text."""
    return hashlib.sha256(text.encode("utf-8").replace(b"\r\n", b"\n")).hexdigest()


def candidate(mem, f: Path, run_dir: Path, top: Path, today) -> tuple:
    """(import item, record, problems, update) for a record draft. A draft whose key is a store record this run read
    (inputs/store/active) is an update of that record: the exact next revision, built once and used by the repair,
    the review's checks, the box and apply alike; update is "same" when the draft changes nothing. A field the draft
    leaves out keeps the store's value; one it sets empty is cleared; a source of LEDGER keeps the store's source."""
    it, rec, errs = to_record(mem, f, run_dir / "work" / "ledger.md", top, today)
    staged = run_dir / "inputs" / "store" / "active" / f"{f.stem}.md"
    if it is None or not staged.is_file():
        return it, rec, errs, None
    raw = json.loads(f.read_text(encoding="utf-8"))
    old = mem.parse(staged.read_text(encoding="utf-8"))
    old.pop("held", None)
    new = dict(old)
    for k in UPDATABLE:
        if k in raw and not (k == "source" and raw[k] == "LEDGER"):
            new[k] = "" if raw[k] is None else str(raw[k])
    v = str(raw.get("verified") or "")
    if re.fullmatch(r"\d{4}-\d\d-\d\d", v) or v == "unknown":  # an explicit 'unknown' isn't covered by the old date
        new["verified"] = v
    new["by"], new["rev"] = "", str(int(old.get("rev", "1")) + 1)
    mem.anchor(new, str(top))
    ch = {k: new.get(k, "") for k in UPDATABLE + ("verified", "by") if new.get(k, "") != old.get(k, "")}
    if not any(k in ch for k in UPDATABLE):
        return it, rec, [], "same"  # a new verification date alone isn't a new revision
    errs = list(mem.validate(new, today, at_write=True))
    errs += [f"{k} has a line break" for k, v in new.items() if k != "statement" and re.search(r"[\r\n]", str(v))]
    text = mem.render(new)
    back = mem.parse(text)
    if {k: v for k, v in back.items() if v} != {k: str(v).strip() for k, v in new.items() if str(v or "").strip()}:
        errs.append("the record doesn't come back the same once written")
    if str(raw.get("key")) != f.stem:
        errs.append(f"key {raw.get('key')!r} isn't the file's name")
    up = {"rev": old.get("rev", "1"), "old_sha": sha(staged), "new": new, "new_sha": text_sha(text), "fields": ch,
          "was": {k: old.get(k, "") for k in ch}, "owner_lost": mem.owners(old) and not mem.owners(new)}
    return it, new, [f"records/{f.name}: {e}" for e in errs], up


def problems(mem, run_dir: Path, top: Path, names: Path, today) -> tuple:
    """(ledger problems, other problems) after a drafting step."""
    work = run_dir / "work"
    r = subprocess.run([sys.executable, "-I", str(HERE / "skills" / "memory-optimizer" / "check_ledger.py"),
                        str(work / "ledger.md"), str(work / "drafts"), str(names)],
                       capture_output=True, text=True, encoding="utf-8", errors="replace", creationflags=capture.NO_WINDOW)
    ledger = [ln for ln in r.stdout.splitlines() if ln.strip() and not ln.startswith(("FAIL:", "OK:"))]         if r.returncode else []
    if r.returncode and not ledger:
        ledger = [f"check_ledger.py exit {r.returncode}: {(r.stdout + r.stderr).strip()[-300:]}"]
    text = (work / "ledger.md").read_text(encoding="utf-8")
    proj = run_dir / "inputs" / "project"  # a later step can file a row again into a file this cleanup doesn't write
    read = {p.relative_to(proj).as_posix() for p in proj.rglob("*") if p.is_file()}
    ledger += [f"row {c[0]}: FILE {rel}, which isn't an instruction file this cleanup writes: make the row KEEP, its "
               f"reason starting 'Belongs in {rel}', with its record" for _, c, rel in elsewhere(ledger_rows(text), top, read)]
    other = kept_lines(run_dir / "inputs", work / "drafts", text)
    for f in sorted((work / "drafts" / "records").glob("*.json")):
        other += candidate(mem, f, run_dir, top, today)[2]
    drafts = [{"path": rel, "blocked": []} for f in sorted((work / "drafts").rglob("*")) if f.is_file()
              and not (rel := f.relative_to(work / "drafts").as_posix()).startswith("records/")]
    _, steps = capture.load()
    other += [f"{x['path']}: {why}" for x, why in unread(steps, top, work, drafts, pointed_at(ledger_rows(text)))]
    return ledger, other


def named_rows(said: str) -> tuple:
    """(ids named one by one, ids in ranges) of a review heading's 'Rows ...'. Reviews write ranges ('6–20',
    'C02-C05', '6 to 20'); reading only a range's ends left the rows between unblocked.
    Text in brackets and file names are left out. Ranges is None for one that can't be expanded (different
    prefixes, a letter after the number, backwards or over 500 rows) or anything but ids, spaces, commas,
    semicolons, 'and' or '&', which blocks everything."""
    said = re.sub(r"\([^)]*\)|[\w./\\-]*\.(?:md|json)\b", " ", said)
    span = (r"([A-Za-z]*\d+[A-Za-z]?)\s*(?:[\u2010-\u2015\u2212-]|\.\.\.?|\bto\b|\bthrough\b|\bthru\b)\s*"
            r"([A-Za-z]*\d+[A-Za-z]?)")
    spans = set()
    for a, b in re.findall(span, said):
        (pa, na, sa), (pb, nb, sb) = (re.fullmatch(r"([A-Za-z]*)(\d+)([A-Za-z]?)", x).groups() for x in (a, b))
        if sa or sb or (pb and pb != pa) or not 0 <= int(nb) - int(na) <= 500:
            return set(), None
        spans |= {f"{pa}{n:0{len(na)}d}" for n in range(int(na), int(nb) + 1)}
    rest = re.sub(span, " ; ", said)
    ids = re.findall(r"[A-Za-z]*\d+[A-Za-z]?", rest)
    if not re.fullmatch(r"(?:[\s,;&]|\band\b)*", re.sub(r"[A-Za-z]*\d+[A-Za-z]?", " ", rest), re.I):
        return set(), None  # more than a list of ids ('6/20', '6 to row 20', '6 onwards', '6+'): blocks all
    return set(ids), spans


def parse_review(text: str, row_ids=None) -> dict:
    """{findings, blocked: [row ids or "ALL"]} from work/review.md's '### N. Rows A, B: title' ... '- Blocks: yes'.
    Raises Failed when the review is incomplete: no 'FINDINGS: N' line, or N isn't the number of sections. A finding
    that blocks rows the ledger doesn't have blocks everything."""
    total = re.findall(r"^FINDINGS:\s*(\d+)\s*$", text, re.M)
    found, blocked = 0, set()
    for sec in re.split(r"\n(?=### )", "\n" + text)[1:]:
        head = sec.splitlines()[0]
        if not re.match(r"### \d+\.", head):
            continue
        found += 1
        says = re.findall(r"^\s*[-*]?\s*\**Blocks?:?\**:?\s*\**(yes|no)\**\.?\s*$", sec, re.I | re.M)
        if len(says) != 1:
            raise Failed(f"the review is incomplete: finding {found} says Blocks: yes or no {len(says)} times, not once")
        if says[0].lower() == "yes":
            m = re.match(r"### \d+\.\s*Rows?\s+([^:]*)", head, re.I)
            rows, spans = named_rows(m.group(1)) if m else (set(), set())
            if (row_ids is not None and rows - set(row_ids)) or spans is None:
                rows = set()
            else:  # a range blocks the rows of it the ledger has: an id missing between its ends is no reason to block all
                rows |= spans & set(row_ids) if row_ids is not None else spans
            blocked |= rows or {"ALL"}
    if not total or int(total[-1]) != found:
        raise Failed(f"the review is incomplete: {found} finding section(s), FINDINGS line: {total[-1] if total else 'none'}")
    return {"findings": found, "blocked": sorted(blocked, key=lambda x: (x == "ALL", not x.isdigit(), int(x) if x.isdigit() else 0, x))}


UPDATABLE = ("kind", "source", "valid", "check", "scope", "conditions", "paths", "statement")  # what mem.py update sets


def pointed_at(rows: list) -> dict:
    """draft file (relative to drafts) -> ids of the rows that point into it"""
    dest = {}
    for _, c in rows:
        for p in places(c[6]):
            dest.setdefault(p, set()).add(c[0])
    return dest


def unread(steps, top: Path, work: Path, files: list, dest: dict) -> list:
    """(draft, why) for the drafts that would leave an AGENTS.md where Claude Code doesn't read it: the ones that
    together stop it reading an AGENTS.md it reads now or a new one; with none of those, each AGENTS.md a memory
    was moved to that Claude Code doesn't read anyway. Blocked files don't count as applied."""
    live = [x for x in files if not x["blocked"]]
    draft = lambda xs: {steps.path_key(top / x["path"]): work / "drafts" / x["path"] for x in xs}
    home = lambda f: f.parent.parent if f.parent.name == ".claude" else f.parent
    proj = work.parent / "inputs" / "project"
    at = {top} | {home(top / x["path"]) for x in files} | {home(top / f.relative_to(proj)) for f in proj.rglob("AGENTS.md")}
    out = []
    for folder in sorted(at):
        was, hider = steps.unloaded_agents(top, folder), steps.hides_agents_md(folder, above=folder == top)
        for a in steps.unloaded_agents(top, folder, draft(live)):
            if a in was or (hider and not steps.present(a)):
                continue  # not these drafts' doing
            kept = [x for x in live if top / x["path"] == a]
            for x in live:
                if x in kept:
                    continue
                if a in steps.unloaded_agents(top, folder, draft([*kept, x])):
                    out.append((x, f"with it Claude Code would stop reading {a.relative_to(top).as_posix()}, which "
                                   "it doesn't import"))
                else:
                    kept.append(x)
    if out:
        return out
    return [(x, f"a memory goes to it, but Claude Code doesn't load it here: it reads {steps.hides_agents_md(home(f), draft(live))} "
                "in its place, so a CLAUDE.md in the project must import it")
            for x in live if (f := top / x["path"]).name == "AGENTS.md"
            and any(check_ledger.same_file(k, x["path"]) for k in dest)
            and f in steps.unloaded_agents(top, home(f), draft(live))]


def plan_ops(mem, run_dir: Path, top: Path, m: dict, today) -> None:
    """The operations an apply would make, and which the review or the checks block: m["files"], m["records"],
    m["retire"] (store records the ledger retires: the session retires them, the owner's through their box)."""
    _, steps = capture.load()
    work = run_dir / "work"
    ledger = (work / "ledger.md").read_text(encoding="utf-8")
    rows = ledger_rows(ledger)
    blocked_rows = set(m["review"]["blocked"])
    dest, bad = pointed_at(rows), {}
    for p in m["problems"]:
        bad.setdefault(p.split(":")[0].removeprefix("work/drafts/"), []).append(p)
    files, same_files = [], {}
    for f in sorted(p for p in (work / "drafts").rglob("*") if p.is_file() and "records" not in
                    p.relative_to(work / "drafts").parts[:1]):
        rel = f.relative_to(work / "drafts").as_posix()
        live = top / rel
        before = m["originals"].get(rel)  # the bytes the model read; None for a new file
        if before and sha(f) == before:
            same_files[rel] = before  # a draft identical to its original changes nothing; apply checks it still holds
            continue
        pointed = set().union(*[v for k, v in dest.items() if check_ledger.same_file(k, rel)])
        why = [f"row {r}: the review blocks it" for r in sorted(pointed & blocked_rows)] + bad.get(rel, [])
        if rel not in m["originals"] and f.name not in ("AGENTS.md", "CLAUDE.md"):
            why.append("not one of the project's instruction files, nor a new AGENTS.md or CLAUDE.md")
        elif before is None and (live.exists() or live.is_symlink()):
            why.append(f"{rel} exists in the project but this run didn't read it")
        elif before and (not live.is_file() or sha(live) != before):
            why.append(f"{rel} changed in the project during this run")
        if "ALL" in blocked_rows:
            why.append("the review blocks everything")
        files.append({"path": rel, "before": before, "after": sha(f), "blocked": why})
    more = True
    while more:  # blocking one draft can leave another importing a missing file or hiding an AGENTS.md: until none does
        held = {x["path"] for x in files if x["blocked"]}
        more = []
        for x in files:  # a draft that adds an import of a blocked file would import a file that isn't there
            if x["blocked"]:
                continue
            live = top / x["path"]
            was = live.read_text(encoding="utf-8", errors="replace").splitlines() if live.is_file() else []
            now = (work / "drafts" / x["path"]).read_text(encoding="utf-8", errors="replace").splitlines()
            for line in set(now) - set(was):
                target = line.strip()[1:] if line.strip().startswith("@") else ""
                rel = os.path.normpath(str(Path(x["path"]).parent / target)).replace("\\", "/") if target else ""
                if rel in held:
                    more.append((x, f"it adds an import of {rel}, which is blocked"))
        more = more or unread(steps, top, work, files, dest)
        for x, why in more:
            x["blocked"].append(why)
    same = [{"path": rel, "before": h, "after": h, "blocked": []} for rel, h in same_files.items()]
    for x, why in unread(steps, top, work, files + same, dest):  # a memory said to be in a file that stays as it is
        if x["path"] in same_files:
            x["blocked"].append(why)
            files.append(x)
            del same_files[x["path"]]
    records, same_records = [], set()
    store = Path(m["store"]) if m.get("store") else None
    for f in sorted((work / "drafts" / "records").glob("*.json")):
        it, rec, errs, up = candidate(mem, f, run_dir, top, today)
        rel = f"records/{f.name}"
        if up == "same":
            same_records.add(f.stem)  # the store's record as it is: nothing to do
            continue
        pointed = set().union(*[v for k, v in dest.items() if check_ledger.same_file(k, rel)])
        why = [f"row {r}: the review blocks it" for r in sorted(pointed & blocked_rows)]
        if "ALL" in blocked_rows:
            why.append("the review blocks everything")
        entry = {"key": f.stem, "item": it, "sha": sha(f), "blocked": why, "record": rec,
                 "new_sha": text_sha(mem.render(rec)) if rec else "",
                 "statement": (rec or {}).get("statement", ""),
                 "fields": {k: v for k, v in (rec or {}).items() if v and k not in ("statement", "key", "rev")}}
        if f"quarantine/{f.stem}.md" in m["records"] or (store and (store / "quarantine" / f"{f.stem}.md").exists()):
            why += errs + [f"the store holds a record {f.stem} for the owner's decision: the import would skip it"]
        elif up:
            why += errs
            entry.update(fields={k: v for k, v in up["fields"].items() if k != "statement"}, update=up)
        else:
            why += errs
            if store and (store / "active" / f"{f.stem}.md").exists():
                why.append(f"a record {f.stem} came into the store during this run: the import would skip it")
        records.append(entry)
    store_keys = {Path(k).stem for k in m["records"]} - {Path(k).stem for k in m["old"]}  # a shared name: not sure which
    # where a row's instruction can be found after the apply: a file it writes or that already holds the draft (apply
    # checks both), a record it imports or updates, or a store record the drafts keep as it is
    lands = ({x["path"] for x in files if not x["blocked"]} | set(same_files)
             | {f"records/{r['key']}.json" for r in records if not r["blocked"]}
             | {f"records/{k}.json" for k in same_records})
    by_key = {}
    for _, c in rows:  # check_ledger.py's name for a memory: without backticks or .md
        by_key.setdefault(c[1].strip().strip("`").removesuffix(".md"), []).append(c)

    def goes(k: str):
        """Where a store record goes, when every row of it retires or lands somewhere else that is applied (a file,
        or a record of another name); None when a row the review blocks, or one that keeps it as itself, keeps it."""
        dests, why = set(), []
        for c in by_key.get(k, []):
            if c[0] in blocked_rows:
                return None
            if c[4].upper().startswith("RETIRE"):
                why.append(f"row {c[0]}: {c[5].strip()}")
                continue
            to = places(c[6])
            if c[4].upper().startswith("KEEP") and (f"records/{k}.json" in to or not any(t.startswith("records/") for t in to)):
                return None
            if not to or not to <= lands:
                return None
            dests |= to
        return (sorted(dests), why) if by_key.get(k) else None
    retire_to = {} if "ALL" in blocked_rows else {k: g for k in sorted(store_keys) if (g := goes(k))}
    while bad := [k for k, (to, _) in retire_to.items() if any(p.startswith("records/") and
                                                               p[len("records/"):-len(".json")] in retire_to for p in to)]:
        for k in bad:  # moved into a record that retires too: its new home goes, so it stays
            del retire_to[k]
    m.update(planned_by=PLAN_FORMAT, files=files, same_files=same_files, new_records=records, retire=sorted(retire_to),
             retire_to={k: {"to": t, "why": w} for k, (t, w) in retire_to.items()})
    n = lambda w: sum(1 for _, c in rows if c[4].upper().startswith(w))
    m["counts"] = {"memories": len([k for k in m["old"] if Path(k).name != "MEMORY.md"]) + len(m["records"]),
                   "rows": len(rows), "file": n("FILE"), "keep": n("KEEP"), "retire": n("RETIRE"),
                   "unsure": sum(1 for _, c in rows if c[4].upper().startswith("KEEP") and "unsure" in c[5].lower())}


def work(mem, steps, d: Path, top: Path, old: Path, files: list, run_dir: Path, rid: str, m: dict) -> dict:
    """The run's steps; m, the manifest, is the caller's, so a run that fails still leaves it."""
    today = dt.date.today()
    (run_dir / "work" / "drafts" / "records").mkdir(parents=True, exist_ok=True)
    m |= {"run": rid, "started": capture.now(), "checkout": str(top), "old_folder": str(old), "state": "running"}
    m["store"] = str(d)
    m.update(stage_inputs(mem, steps, d, top, old, files, run_dir))
    done = imported_before(run_dir.parent)  # a rerun after held-back items: those memories are records now (their
    # names would clash with the records, and a new row could retire the record or import it twice)
    for k in [k for k in m["old"] if Path(k).stem in done]:
        del m["old"][k]
        (run_dir / "inputs" / "old_memory" / k).unlink(missing_ok=True)
        m.setdefault("imported_before", []).append(k)
    shared = {Path(k).stem for k in m["old"] if Path(k).name != "MEMORY.md"} & {Path(k).stem for k in m["records"]}
    if shared:
        raise Failed("an old memory and a store record share the name(s) " + ", ".join(sorted(shared))
                     + ": the ledger can't tell them apart; rename or retire one, then mem.py optimizer --retry")
    names = run_dir / "names.txt"  # every memory the ledger must cover: old files and store records
    names.write_text("\n".join([Path(k).stem for k in m["old"] if Path(k).name != "MEMORY.md"]
                               + [Path(k).stem for k in m["records"]]) + "\n", encoding="utf-8")
    sort_skill = (HERE / "skills" / "memory-sort" / "SKILL.md").read_text(encoding="utf-8")
    opt_skill = (HERE / "skills" / "memory-optimizer" / "SKILL.md").read_text(encoding="utf-8")
    save = lambda: capture.write(run_dir / "manifest.json", json.dumps(m, indent=1, ensure_ascii=False))
    save()
    led = run_dir / "work" / "ledger.md"

    def draft_round(stage: str, extra: dict):
        model_call(run_dir, stage, CHEAP, COMMON + STEP[stage].format(**extra), "work/**", m)
        m.setdefault("checks", []).extend(local_checks(led, top, m.setdefault("check_specs", {})))
        ledger_p, other = problems(mem, run_dir, top, names, today)
        if ledger_p or other:
            model_call(run_dir, f"{stage}-repair", CHEAP,
                       COMMON + STEP["repair"].format(problems="\n".join(ledger_p + other)), "work/**", m)
            m["checks"].extend(local_checks(led, top, m["check_specs"]))
            ledger_p, other = problems(mem, run_dir, top, names, today)
        m["problems"], m["ledger_problems"] = other, ledger_p
        if ledger_p:
            raise Failed("the ledger still fails check_ledger.py after one repair: " + "; ".join(ledger_p[:5]))
        m["problems"] = other  # what still breaks a rule blocks its file or record, shown to the owner
        save()

    model_call(run_dir, "sort", CHEAP, COMMON + STEP["sort"].format(sort=sort_skill), "work/ledger.md", m)
    if not led.is_file():
        raise Failed("the sort wrote no ledger" + (f" (refused: {', '.join(m['stages'][-1]['denied'][:5])})"
                                                   if m.get("stages") and m["stages"][-1].get("denied") else ""))
    m["kept_not_filed"] = only_instruction_files(led, top, m["originals"])
    m["check_specs"] = {}
    m["checks"] = local_checks(led, top, m["check_specs"])
    save()
    draft_round("draft", {"opt": opt_skill})
    review = run_dir / "work" / "review.md"

    def review_round(stage: str) -> dict:
        review.unlink(missing_ok=True)  # only this stage's own review counts
        model_call(run_dir, stage, STRONG, COMMON + STEP["review"].format(opt=opt_skill), "work/review.md", m)
        if not review.is_file():
            raise Failed(f"{stage}: wrote no review.md")
        ids = [c[0] for _, c in ledger_rows(led.read_text(encoding="utf-8"))]
        return parse_review(review.read_text(encoding="utf-8"), ids)

    m["review"] = review_round("review")
    if m["review"]["blocked"]:  # one correction, then a second review: what it still blocks waits for the owner
        shutil.copyfile(review, run_dir / "work" / "review-1.md")
        draft_round("correct", {"opt": opt_skill})
        m["review"] = review_round("review-2")
    plan_ops(mem, run_dir, top, m, today)
    m["drafts"] = {p.relative_to(run_dir / "work").as_posix(): sha(p)
                   for p in sorted((run_dir / "work").rglob("*")) if p.is_file()}
    m.update(state="drafted", drafted=capture.now())
    save()
    return m


# ---------- what mem.py shows and applies ----------
def drafted(d: Path, cwd: str, rid: str = "") -> tuple:
    """(optimizer folder, run folder, manifest) of the drafted run here (rid, if given, must be it); raises ValueError."""
    _, old, _ = old_path(cwd)
    o = folder(d, old, make=False)
    s = state(o)
    if s.get("state") != "drafted":
        raise ValueError(f"no drafted run here (state: {s.get('state') or 'none'})")
    if rid and rid != s.get("run"):
        raise ValueError(f"the drafted run here is {s.get('run')}, not {rid}")
    run_dir = o / s["run"]
    return o, run_dir, json.loads((run_dir / "manifest.json").read_text(encoding="utf-8"))


def diff(run_dir: Path, top: Path, op: dict) -> str:
    """The original (its backup, once applied; nothing for a new file) against the draft."""
    live = next((p for p in (run_dir / "backup" / op["path"], run_dir / "inputs" / "project" / op["path"],
                              top / op["path"]) if p.is_file()), top / op["path"])
    a = live.read_text(encoding="utf-8").splitlines() if live.is_file() and op.get("before") else []
    b = (run_dir / "work" / "drafts" / op["path"]).read_text(encoding="utf-8").splitlines()
    return "\n".join(difflib.unified_diff(a, b, op["path"], f"{op['path']} (draft)", lineterm=""))


def show(d: Path, cwd: str) -> str:
    """The drafted run, for the owner: counts, each file's diff and line counts, records to import, what is blocked
    and why, the rows kept because unsure; the ledger and review are named for the full text."""
    _, run_dir, m = drafted(d, cwd)
    top = Path(m["checkout"])
    out = [f"memgate's background memory cleanup, run {m['run']} (drafted {m.get('drafted', '?')[:16]}): {summary(m)}",
           f"Ledger: {run_dir / 'work' / 'ledger.md'}", f"Review: {run_dir / 'work' / 'review.md'}",
           "Models: " + ", ".join(f"{s['stage']} {s['model']}" for s in m.get("stages", [])), ""]
    for op in m.get("files", []):
        live = top / op["path"]
        n0 = len(live.read_text(encoding="utf-8").splitlines()) if live.is_file() else 0
        n1 = len((run_dir / "work" / "drafts" / op["path"]).read_text(encoding="utf-8").splitlines())
        out += [f"{op['path']}: {n0} -> {n1} lines" + (f"; BLOCKED: {'; '.join(op['blocked'])}" if op["blocked"] else ""),
                diff(run_dir, top, op), ""]
    for r in m.get("new_records", []):
        u = r.get("update")
        out.append(f"record {r['key']}" + (f" (update of rev {u['rev']}: {', '.join(u['fields'])})" if u else "")
                   + (f" BLOCKED: {'; '.join(r['blocked'])}" if r["blocked"] else "") + f": {r['statement']}")
    if m.get("retire"):
        out.append("store records the ledger retires (after apply, retire or propose retire each): " + ", ".join(m["retire"]))
    unsure = [f"  row {c[0]} ({c[1]}): {c[5][:200]}" for _, c in ledger_rows((run_dir / "work" / "ledger.md").read_text(
        encoding="utf-8")) if c[4].upper().startswith("KEEP") and "unsure" in c[5].lower()]
    if unsure:
        out += ["Kept because unsure:"] + unsure
    if m.get("kept_not_filed"):
        out.append("Kept as memories, as they belong in files this cleanup doesn't write (row: file): "
                   + ", ".join(m["kept_not_filed"]))
    if m.get("not_copied"):
        out.append("Not read (outside the checkout): " + ", ".join(m["not_copied"]))
    return "\n".join(out)


def changed(d: Path, run_dir: Path, m: dict) -> list:
    """What moved since the review: the originals, the old memories, the store's records, the drafts."""
    top, old = Path(m["checkout"]), Path(m["old_folder"])
    why = []
    for rel, h in m.get("drafts", {}).items():
        f = run_dir / "work" / rel
        if not f.is_file() or sha(f) != h:
            why.append(f"the reviewed draft {rel} changed")
    for rel, h in m.get("old", {}).items():
        f = old / rel
        if not f.is_file() or sha(f) != h:
            why.append(f"old memory {rel} changed")
    have = {f"{s}/{f.name}": sha(f) for s in ("active", "quarantine") for f in sorted((d / s).glob("*.md"))}
    # only the records this plan updates, retires, moves to or imports over: a draft waiting for the owner isn't
    # voided by the store's ordinary life
    keys = {r["key"] for r in m.get("new_records", []) if not r["blocked"]} | set(m.get("retire", [])) | {
        p[len("records/"):-len(".json")] for t in (m.get("retire_to") or {}).values() for p in t.get("to", [])
        if p.startswith("records/")}
    touched = {k: h for k, h in m.get("records", {}).items() if Path(k).stem in keys}
    why += [f"record {k} is gone since the review" for k in sorted(set(touched) - set(have))]
    updated = {f"active/{r['key']}.md": r for r in m.get("new_records", []) if r.get("update") and not r["blocked"]}
    why += [f"record {k} changed since the review" for k, h in touched.items() if k in have and have[k] != h
            and not (k in updated and have[k] == updated[k]["update"]["new_sha"])]  # an update a stopped apply made
    for rel, h in m.get("same_files", {}).items():  # a row that lands in a file the drafts left as it was
        live = top / rel
        if not live.is_file() or sha(live) != h:
            why.append(f"{rel} changed since the review")
    if m.get("planned_by", 0) < PLAN_FORMAT:  # drafted by an older memgate, whatever its rows: retirements and
        # blocked records too were planned without the exact records
        why.append("this run was drafted by an older memgate, which can't tell its imports from same-text records")
    mem, today = mem_mod(), dt.date.today()
    for r in m.get("new_records", []):  # what mem.py would refuse or quarantine now, though the review passed it
        if not r["blocked"] and r.get("record") and not ours(d / "active" / f"{r['key']}.md", r):
            errs = mem.validate(dict(r["record"]), today, at_write=True)
            if errs:
                why.append(f"record {r['key']} is no longer valid ({'; '.join(errs)})")
    planned = {r["key"] for r in m.get("new_records", []) if not r["blocked"]}
    for k in m.get("retire", []):  # a destination the drafts keep as it is must still load
        for p in ((m.get("retire_to") or {}).get(k) or {}).get("to", []):
            dk = p[len("records/"):-len(".json")] if p.startswith("records/") else None
            if dk and dk not in planned and (bad := unusable(mem, d, {"retire_to": {k: {"to": [p]}}}, k, today)):
                why.append(f"{k}'s new home {', '.join(bad)} wouldn't load")
    for op in m.get("files", []):
        if op["blocked"]:
            continue  # not applied: shown with its reason, nothing to check
        live = top / op["path"]
        now = sha(live) if live.is_file() else None
        if now not in (op["before"], op["after"]):  # after: an apply that stopped is resumed
            why.append(f"{op['path']} changed since the review")
    led = run_dir / "work" / "ledger.md"
    if led.is_file():  # a CLAUDE.md or CLAUDE.local.md added since the plan can keep Claude Code from a file a memory went to
        _, steps = capture.load()
        kept = [{"path": rel, "blocked": []} for rel in m.get("same_files", {})]
        why += [f"{x['path']}: {said}" for x, said in unread(steps, top, run_dir / "work", m.get("files", []) + kept,
                                                             pointed_at(ledger_rows(led.read_text(encoding="utf-8"))))]
    ledger = led.as_posix()
    for r in m.get("new_records", []):
        if r["blocked"] or r.get("update"):
            continue
        for s in ("active", "quarantine"):
            f = d / s / f"{r['key']}.md"
            if f.is_file() and not ours(f, r):
                why.append(f"a record {r['key']} is in the store since the review (not this run's)")
    retired = {c[0] for _, c in ledger_rows((run_dir / "work" / "ledger.md").read_text(encoding="utf-8"))
               if c[4].upper().startswith("RETIRE")} if (run_dir / "work" / "ledger.md").is_file() else set()
    for row, specs in m.get("check_specs", {}).items():
        if row in retired:
            for spec in specs:
                ok, said = run_check(tuple(spec), top)
                if not ok:
                    why.append(f"row {row}'s check no longer holds ({said})")
    return why


def mem_mod():
    """mem.py's module: the one running, or imported from this folder."""
    main = sys.modules.get("__main__")
    if main is not None and hasattr(main, "import_items") and hasattr(main, "validate"):
        return main
    import mem
    return mem


def ours(f: Path, r: dict) -> bool:
    """A store record is exactly the one this run imported or updated (line endings aside)."""
    want = r["update"]["new_sha"] if r.get("update") else r.get("new_sha")
    return want is not None and f.is_file() and sha(f) == want  # None: drafted before 1.11.1, refused by changed()


def unusable(mem, d: Path, m: dict, k: str, today) -> list:
    """The destinations of store record k that a session wouldn't load now: a record that is missing, held or
    invalid, or an AGENTS.md that Claude Code reads a CLAUDE.md in place of."""
    out = []
    for p in ((m.get("retire_to") or {}).get(k) or {}).get("to", []):
        if not p.startswith("records/"):
            if Path(p).name == "AGENTS.md":
                _, steps = capture.load()
                top = Path(m["checkout"])
                f = top / p
                folder = f.parent.parent if f.parent.name == ".claude" else f.parent
                if f in steps.unloaded_agents(top, folder):
                    out.append(f"{p} (Claude Code reads {steps.hides_agents_md(folder)} in its place)")
            continue
        f = d / "active" / (p[len("records/"):-len(".json")] + ".md")
        try:
            rec = mem.parse(f.read_text(encoding="utf-8"))
            errs = (["held"] if rec.get("held") else []) + list(mem.validate(rec, today, at_write=False))
            until = str(rec.get("valid", ""))[6:].strip() if str(rec.get("valid", "")).startswith("until ") else ""
            if mem.DATE_RE.match(until) and (mem.real_date(until) or today) < today:  # as mem.check holds it at load
                errs.append(f"expired {until}")
        except Exception as e:  # noqa: BLE001 - missing or unreadable: not loaded
            errs = [type(e).__name__]
        if errs:
            out.append(f"{p[len('records/'):-len('.json')]} ({'; '.join(errs)})")
    return out


def plan_text(d: Path, cwd: str, rid: str, op: str) -> tuple:
    """(the approval box text, the plan the box binds) for apply, decline or retry. Raises ValueError when it can't."""
    if op == "retry":
        top, old, _ = old_folder(cwd)
        if old is None:
            raise ValueError("no old auto memories for the optimizer here")
        s = state(folder(d, old, make=False))
        if int(s.get("fails") or 0) < FAILS and s.get("state") in ("failed", "held back"):
            raise ValueError(f"nothing to retry here: the cleanup runs again by itself at the next session start "
                             f"(state: {s.get('state')}, {s.get('fails') or 0} of {FAILS} failure(s) before it stops)")
        if int(s.get("fails") or 0) < FAILS and s.get("state") not in ("declined", "drafted"):
            raise ValueError(f"nothing to retry here (state: {s.get('state') or 'none'}, {s.get('fails') or 0} failure(s))")
        return (f"memgate: start memgate's background memory cleanup again for {top}? It runs at the next session start "
                f"(the last state: {s.get('state')}, run {s.get('run')}; {s.get('reason', '')[:200]})."), \
            {"op": "retry", "old": str(old), "run": s.get("run"), "state": s.get("state"), "time": s.get("time")}
    o, run_dir, m = drafted(d, cwd, rid)
    if op == "decline":
        return (f"memgate: decline memgate's drafted memory cleanup, run {rid}, for {m['checkout']}? Nothing is written; "
                "the ledger, review and diffs stay as proof, the copies go, and no new run starts here."), \
               {"op": "decline", "run": rid, "drafts": m.get("drafts")}
    why = changed(d, run_dir, m)
    if why:
        raise ValueError("changed since the review, so nothing is applied: " + "; ".join(why[:8])
                         + ". Show the owner, then mem.py optimizer --retry for a new run")
    files = [f for f in m["files"] if not f["blocked"]]
    recs = [r for r in m["new_records"] if not r["blocked"]]
    if not files and not recs and not m.get("retire"):
        raise ValueError("every change of this run is blocked; show the owner (mem.py show-optimizer), then decline")
    top = Path(m["checkout"])
    box = [f"memgate: apply memgate's drafted memory cleanup, run {rid}, to {top}? {summary(m)}"]
    for f in files:
        box += [f"\nWrite {top / f['path']} (backed up first):", diff(run_dir, top, f)]
    for r in recs:
        if u := r.get("update"):
            box.append(f"\nUpdate record {r['key']} (rev {u['rev']} -> {int(u['rev']) + 1}; the old revision is archived):"
                       + "".join(f"\n- {k}:\n    was: {u['was'].get(k) or '(none)'}\n    now: {v or '(none)'}"
                                 for k, v in u["fields"].items())
                       + ("\n  The new source isn't the owner's: later changes to this record won't need your approval."
                          if u.get("owner_lost") else ""))
        else:
            box.append(f"\nImport record {r['key']}: {r['statement']}"
                       + "".join(f"\n  {k}: {v}" for k, v in r.get("fields", {}).items()))
    if blocked := held_back(m):
        box.append("\nNot applied (blocked; " + (f"memgate then stops after {FAILS} runs in a row that failed or held "
                   "items back, until you ask for a retry): " if int(state(o).get("fails") or 0) >= FAILS else
                   "a new run drafts them again in the background): ") + " | ".join(blocked))
    if m.get("kept_not_filed"):
        box.append("\nKept as memories, as they belong in files this cleanup doesn't write: " + ", ".join(m["kept_not_filed"]))
    if m.get("retire"):
        box.append("\nAfterwards the session retires (each only if its new home is in place): "
                   + "; ".join(f"{k} ({retire_reason(m, k)})" for k in m["retire"]))
    return "\n".join(box), {"op": "apply", "run": rid, "drafts": m.get("drafts"),
                            "files": [(f["path"], f["before"], f["after"]) for f in files],
                            "records": [(r["key"], r["sha"]) for r in recs if not r.get("update")],
                            "updates": [(r["key"], r["sha"], r["update"]["old_sha"], r["update"]["new_sha"])
                                        for r in recs if r.get("update")]}


def retire_reason(m: dict, k: str) -> str:
    """Why the ledger retires store record k, naming where it went."""
    t = (m.get("retire_to") or {}).get(k) or {}
    to = [f"record {p[len('records/'):-len('.json')]}" if p.startswith("records/") else p for p in t.get("to", [])]
    return "; ".join((["moved to " + ", ".join(to)] if to else []) + t.get("why", [])) or "the ledger retires it"


def count(d: Path, outcome: str, checkout: str, rid: str):
    """The owner's answer to a drafted run: its own component, so it isn't counted as a second optimizer run."""
    try:
        import runs
        runs.record(d, "optimizer-answer", f"{outcome} (run {rid})", checkout=checkout)
    except Exception:  # noqa: BLE001 - counting never stops the work it counts
        pass


INSTRUCTIONS = ("AGENTS.md", "CLAUDE.md")


# a remote on github.com itself, by its host: owner/repo (a repo name may start with a dot: .github-private)
GITHUB = re.compile(r"^(?:https://(?:[^@/?#]+@)?github\.com/|ssh://git@github\.com(?::22)?/|git@github\.com:)"
                    r"([A-Za-z0-9][A-Za-z0-9-]*/[\w.][\w.-]*?)(?:\.git)?/?$", re.I | re.ASCII)
SEEN = {}  # owner/repo -> gh's answer; prefetch() fills it before the store lock, so the apply under it doesn't wait


def gh_visibility(repo: str):
    """GitHub's answer for owner/repo on github.com (PUBLIC, PRIVATE or INTERNAL), from the owner's own gh; None when
    it can't tell. Asked once per process."""
    if repo not in SEEN:
        try:
            r = subprocess.run(["gh", "repo", "view", f"github.com/{repo}", "--json", "visibility", "-q", ".visibility"],
                               capture_output=True, text=True, timeout=15)
            SEEN[repo] = (r.stdout.strip().upper() or None) if r.returncode == 0 else None
        except (OSError, subprocess.SubprocessError):
            SEEN[repo] = None
    return SEEN[repo]


def remote_repos(top: Path, steps):
    """The github.com repositories every fetch and push URL of the checkout's remotes names (empty with no remote),
    or None when one names another host or git can't say."""
    code, out = steps.git(top, "remote")
    if code != 0:
        return None
    repos = set()
    for name in out.split():
        for push in ((), ("--push",)):
            c, urls = steps.git(top, "remote", "get-url", *push, "--all", name)
            if c != 0 or not urls.strip():
                return None
            for url in urls.splitlines():
                hit = GITHUB.match(url.strip())
                if not hit:
                    return None
                repos.add(hit.group(1))
    return repos


def prefetch(top: Path, rels: list) -> None:
    """Ask GitHub before the store lock is taken, so a slow or offline gh doesn't hold up other writers; only when
    ignore_in_git would ask: an AGENTS.md or CLAUDE.md is written and git doesn't already ignore both names."""
    try:
        _, steps = capture.load()
        names = [str(Path(r).parent / n) for r in rels if Path(r).name in INSTRUCTIONS for n in INSTRUCTIONS]
        if all(steps.git(top, "check-ignore", "-q", "--no-index", "--", Path(n).as_posix())[0] == 0 for n in names):
            return
        for r in sorted(remote_repos(top, steps) or ()):
            gh_visibility(r)
    except Exception:  # noqa: BLE001 - kept_local asks again under the lock
        pass


def kept_local(top: Path, steps, dirs: list) -> str:
    """Why this checkout needs no .gitignore lines, or "" when it does. Tracking them is fine
    in a private repository; a public one needs them ignored. So: no remote, or every URL of every remote a private
    repository on github.com, and each folder written in this checkout (not a submodule or nested repository). A
    public one, another host, or one gh can't check: ""."""
    for p in dirs:
        f = top / p
        while not f.exists() and f != top:
            f = f.parent
        c, out = steps.git(f, "rev-parse", "--show-toplevel")
        if c != 0 or Path(out).resolve() != top.resolve():
            return ""
    repos = remote_repos(top, steps)
    if repos is None:
        return ""
    if not repos:
        return "the checkout had no remote when the cleanup checked"
    if all(gh_visibility(r) == "PRIVATE" for r in sorted(repos)):
        return f"the repository is private on GitHub: {', '.join(sorted(repos))}; tracking them is fine there"
    return ""


def ignore_in_git(top: Path, rels: list, run_dir: Path, m: dict) -> tuple:
    """The owner's rule: before the cleanup writes an AGENTS.md or CLAUDE.md, both names in that folder
    go into the checkout's .gitignore unless kept_local finds the repository private (made if there is none; the original backed up in the run's backup/, its line
    endings kept), so they stay on this computer. Raises, before anything is written, when git can't be run or
    can't read a repository that is there, the .gitignore is a link or changed meanwhile, or a name still isn't
    ignored after the edit (another rule re-includes it). Returns (added this time, still tracked): ignoring a file
    git tracks doesn't untrack it. Outside git, or with no such file to write, nothing."""
    dirs = sorted({Path(r).parent.as_posix() for r in rels if Path(r).name in INSTRUCTIONS})
    if not dirs:
        return [], []
    names = [("" if p == "." else p + "/") + n for p in dirs for n in INSTRUCTIONS]
    _, steps = capture.load()
    code, _ = steps.git(top, "rev-parse", "--git-dir")
    if code != 0:
        if code is None or any((p / ".git").exists() for p in (top, *top.parents)):
            raise RuntimeError(f"git could not be run on {top} to check the .gitignore; nothing was written")
        return [], []

    def ignored(r):  # git's own answer for this path, a negating rule included; tracked or not
        return steps.git(top, "check-ignore", "-q", "--no-index", "--", r)[0] == 0

    gi = top / ".gitignore"
    link = gi.is_symlink()  # git doesn't read a linked .gitignore, and memgate doesn't open or edit it
    existed = gi.is_file() and not link
    data = gi.read_bytes() if existed else b""
    have = {ln.strip() for ln in data.decode("utf-8", "replace").splitlines()}

    def pattern(r):  # the path itself, not a glob
        return "/" + re.sub(r"([\\*?\[])", r"\\\1", r)

    add = [r for r in names if not ignored(r) and pattern(r) not in have]
    m.pop("kept_local", None)  # decided again on each try: a remote may have changed since
    if add and (why := kept_local(top, steps, dirs)):
        m["kept_local"] = f"{', '.join(add)}, because {why}"
        listed = {r: steps.git(top, "ls-files", "--error-unmatch", "--", r)[0] for r in names}
        if None in listed.values():
            raise RuntimeError(f"git could not be run on {top} to check what it tracks; nothing was written")
        m["tracked"] = [r for r, c in listed.items() if c == 0]
        m["verified"] = [r for r in names if ignored(r)]
        capture.write(run_dir / "manifest.json", json.dumps(m, indent=1, ensure_ascii=False))
        return [], m["tracked"]
    if add and link:
        raise RuntimeError(f"{gi} is a link; memgate doesn't edit it, so nothing was written")
    if add:
        if existed:
            b = run_dir / "backup" / ".gitignore"
            b.parent.mkdir(parents=True, exist_ok=True)
            if not b.exists():  # copied and checked under another name first: a half copy is never the undo copy
                part = b.with_name(".gitignore.part")
                shutil.copyfile(gi, part)
                if part.read_bytes() != data:
                    part.unlink()
                    raise RuntimeError(f"the backup of {gi} doesn't match it; nothing was written")
                os.replace(part, b)
        m["gitignore_pending"] = add  # a stop between the edit and the record below still shows in the notice
        capture.write(run_dir / "manifest.json", json.dumps(m, indent=1, ensure_ascii=False))
        text = ("" if not data or data.endswith(b"\n") else "\n") + ("\n" if data else "") + \
            "# Agent instructions: local only, never committed or published (memgate cleanup)\n" + \
            "".join(f"{pattern(r)}\n" for r in add)
        new = text.encode("utf-8")
        if b"\r\n" in data:
            new = new.replace(b"\n", b"\r\n")
        tmp = gi.with_name(f".gitignore.{os.getpid()}.tmp")
        tmp.write_bytes(data + new)
        if gi.is_symlink() or gi.is_file() != existed or (existed and gi.read_bytes() != data):
            tmp.unlink()
            raise RuntimeError(f"{gi} changed while memgate was editing it; nothing was written")
        os.replace(tmp, gi)
        m.setdefault("gitignore_made", not existed)  # only once the edit is made: a later undo may delete it
        m["ignored"] = sorted(set(m.get("ignored", [])) | set(add))
        m.pop("gitignore_pending", None)
    listed = {r: steps.git(top, "ls-files", "--error-unmatch", "--", r)[0] for r in names}
    if None in listed.values():
        raise RuntimeError(f"git could not be run on {top} to check what it tracks; nothing was written")
    tracked = [r for r, c in listed.items() if c == 0]
    m["tracked"] = tracked
    capture.write(run_dir / "manifest.json", json.dumps(m, indent=1, ensure_ascii=False))
    loose = [r for r in names if not ignored(r)]
    if loose:
        raise RuntimeError(f"still not git-ignored after the .gitignore edit (another ignore rule re-includes them, "
                           f"or a nested repository?): {', '.join(loose)}; nothing was written")
    m["verified"] = names
    capture.write(run_dir / "manifest.json", json.dumps(m, indent=1, ensure_ascii=False))
    return add, tracked


def apply(d: Path, cwd: str, plan: dict, today, import_items, update_items=None) -> str:
    """The plan the owner approved, or auto_apply took (each checked still what the review saw). Under the store lock: back up each
    file into the run folder, write it whole, import the new records, update the store's records the drafts changed,
    then keep the proof and delete the copies. A file already holding its draft, or a record already updated (an
    apply that stopped), is not written again."""
    o, run_dir, m = drafted(d, cwd, plan["run"])
    top = Path(m["checkout"])
    done = []
    ignored, tracked = ignore_in_git(top, [rel for rel, *_ in plan["files"]], run_dir, m)  # before any write
    for rel, before, after in plan["files"]:
        live, src = top / rel, run_dir / "work" / "drafts" / rel
        if live.is_file() and sha(live) == after:
            done.append(rel)
            continue
        data = src.read_bytes()
        if live.is_file():
            b = run_dir / "backup" / rel
            b.parent.mkdir(parents=True, exist_ok=True)
            if not b.exists():
                shutil.copyfile(live, b)
            if sha(b) != before:
                raise ValueError(f"the backup of {rel} doesn't match the reviewed original; written so far: "
                                 f"{', '.join(done) or 'nothing'}")
            if b"\r\n" in b.read_bytes():  # keep the file's own line endings
                data = data.replace(b"\r\n", b"\n").replace(b"\n", b"\r\n")
        live.parent.mkdir(parents=True, exist_ok=True)
        tmp = live.with_name(f".{live.name}.{os.getpid()}.tmp")
        tmp.write_bytes(data)
        os.replace(tmp, live)
        done.append(rel)
        m.setdefault("written", []).append({"path": rel, "time": capture.now()})
        capture.write(run_dir / "manifest.json", json.dumps(m, indent=1, ensure_ascii=False))
    # updates before imports: an import's reindex would hold a record an update is about to fix (one expired while
    # the box waited), and update_items would then refuse after the imports were written and logged
    ukeys = {k for k, *_ in plan.get("updates", [])}
    ups = [r for r in m.get("new_records", []) if r["key"] in ukeys and r.get("update")
           and not ours(d / "active" / f"{r['key']}.md", r)]
    updated = ""
    if ups:
        if update_items is None:
            raise ValueError("this mem.py can't update records; nothing more done")
        updated = "; " + update_items(d, [(r["key"], r["update"]) for r in ups], str(top), today)
    keys = {k for k, _ in plan["records"]}
    items = [r["item"] for r in m.get("new_records", []) if r["key"] in keys]
    imported = (import_items(d, items, str(top), today) if items else "no records to import") + updated
    m.update(state="applied", applied=capture.now())
    proof(run_dir, m, top)
    back = held_back(m)
    if back:  # not final: the next session start runs again for them (its failure count kept, so it stops at FAILS)
        set_state(o, state="held back", run=plan["run"], told=False, rerun=True,
                  reason=f"run {plan['run']} applied with {len(back)} item(s) held back")
    else:
        set_state(o, state="applied", run=plan["run"], fails=0)
    finish(run_dir, m)
    count(d, "applied", str(top), plan["run"])
    out = [f"applied the background memory cleanup, run {plan['run']}: wrote {', '.join(done) or 'no files'} "
           f"(originals backed up in {run_dir / 'backup'}); records: {imported}"]
    if m.get("ignored"):
        out.append(f"Added to .gitignore first, so they stay on this computer: {', '.join(m['ignored'])}")
    if m.get("kept_local"):
        out.append(f"Not added to .gitignore: {m['kept_local']}")
    if tracked:
        out.append(f"Still tracked by git, so .gitignore doesn't keep them local; untrack them only on the "
                   f"owner's yes: {', '.join(tracked)}")
    ready, held = [], []
    mem = mem_mod()
    for k in m.get("retire", []):  # only once every record it moved to loads (an import can be quarantined)
        gone = unusable(mem, d, m, k, today)
        (held if gone else ready).append((k, gone))
    if ready:
        out.append("Retire each store record the ledger retires (mem.py retire, or propose retire for the owner's), "
                   "with these reasons:\n" + "\n".join(f"- {k}: {retire_reason(m, k)}" for k, _ in ready))
    if held:
        out.append("Don't retire (its new home isn't loaded; show the owner): "
                   + "; ".join(f"{k} (not loaded: {', '.join(g)})" for k, g in held))
    if back:
        stopped = int(state(o).get("fails") or 0) >= FAILS
        out.append("Held back (blocked, not applied): " + " | ".join(back) + ". Don't move the old memory folder to "
                   "the trash while these remain: " + (
                       f"memgate stopped after {FAILS} runs in a row that failed or held items back; tell the owner, "
                       f"who can ask for {capture.mem_command(f'optimizer --cwd {shlex.quote(str(top))} --retry')}"
                       if stopped else
                       "a new run drafts them again in the background at the next session start here."))
    local = (set(done) & set(m.get("verified", []))) - set(tracked)  # checked ignored by git, outside git none
    out.append(f"Next, memory-optimizer step 4 from the load check on; commit only these paths, by name"
               + (f" (not {', '.join(sorted(local))}: git-ignored)" if local else "")
               + f". Ledger: {run_dir / 'work' / 'ledger.md'}")
    return "\n".join(out)


def decline(d: Path, cwd: str, rid: str) -> str:
    o, run_dir, m = drafted(d, cwd, rid)
    top = Path(m["checkout"])
    m.update(state="declined", declined=capture.now())
    proof(run_dir, m, top)
    set_state(o, state="declined", run=rid)
    finish(run_dir, m)
    count(d, "declined", str(top), rid)
    return f"declined the background memory cleanup, run {rid}: nothing written; its proof stays in {run_dir}"


def retry(d: Path, cwd: str) -> str:
    _, old, _ = old_folder(cwd)
    o = folder(d, old)
    s = state(o)
    if s.get("state") == "drafted":  # superseded: its proof is written, then its copies go
        run_dir = o / s["run"]
        m = json.loads((run_dir / "manifest.json").read_text(encoding="utf-8"))
        m.update(state="superseded", superseded=capture.now())
        proof(run_dir, m, Path(m["checkout"]))
        set_state(o, state="retry", fails=0, told=False, report="", rerun=True, reason="the owner asked for a new run")
        finish(run_dir, m)
        return "the background memory cleanup runs again from the next session start here"
    set_state(o, state="retry", fails=0, told=False, report="", rerun=True, reason="the owner asked for a new run")
    return "the background memory cleanup runs again from the next session start here"


def proof(run_dir: Path, m: dict, top: Path):
    """Before an answer's state is set: diffs.md (each draft against what the model read) and the manifest."""
    text = "\n\n".join(diff(run_dir, top, f) for f in m.get("files", []) if (run_dir / "work" / "drafts" / f["path"]).is_file())
    capture.write(run_dir / "diffs.md", text + "\n")
    capture.write(run_dir / "manifest.json", json.dumps(m, indent=1, ensure_ascii=False))


def finish(run_dir: Path, m: dict):
    """After an answer, its proof written: delete this run's copies (drafts other than records, its inputs/)."""
    for f in (run_dir / "work" / "drafts").rglob("*"):
        if f.is_file() and f.suffix != ".json":
            f.unlink()
    left = []
    shutil.rmtree(run_dir / "inputs", onexc=lambda fn, p, e: left.append(p))
    if left:
        m["not_deleted"] = left
        capture.write(run_dir / "manifest.json", json.dumps(m, indent=1, ensure_ascii=False))


def drop_copies(o: Path) -> list:
    """Delete every run's inputs/ (the copies of the owner's files) under one optimizer folder; returns what stayed."""
    left = []
    for inp in sorted(o.glob("*/inputs")):
        shutil.rmtree(inp, onexc=lambda fn, p, e: left.append(p))
    return left


if __name__ == "__main__":
    import argparse
    p = argparse.ArgumentParser(prog="optimize.py")
    p.add_argument("--cwd", default=os.getcwd())
    print(run(p.parse_args().cwd))

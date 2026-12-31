"""Can the installed memgate still read stores this one writes? Run from the new folder before an update:
    <RUN> compat.py OLD_MG
In a throwaway MEMGATE_HOME and project, two stores get the same sample records (an add, an update to rev 2, a
retired record, an expired one, a pointer with a source file): one written by this memgate, one by OLD_MG's.
Each is checked and listed by this memgate and by OLD_MG's, in the order of an update and its undo. It passes
when every read sees the same records (key, revision, kind), the same loaded and held counts, each read of what a
session is told shows the current text of each loaded sample and no old or retired text, and no read moves or
changes a record file. Python runs with -B, so nothing is written outside the temporary folder.
Not tested: an approved release in progress across the switch, and records unlike the samples.
Exit 0: compatible. 1: not compatible. 3: inconclusive (a sample write was refused, a run failed or its
output couldn't be read): treat it as not shown, not as compatible.
"""
import datetime as dt, os, re, subprocess, sys, tempfile
from pathlib import Path

NEW = Path(__file__).resolve().parent
LIST_RE = re.compile(r"^(\S+) rev (\S+) \((\w+)\): ")
CHECK_RE = re.compile(r"^(\d+) loaded, (\d+) held")
EXPECT = {("a-rule", "1", "rule"), ("b-status", "2", "status"), ("e-pointer", "1", "pointer")}
# What a session must be told (each loaded record's line holds its text) and must not be (old or retired text).
SHOWN = {"a-rule": "Rules keep accents: é, ü, 漢字.", "b-status": "Second wording, rev 2.", "e-pointer": "Docs are in docs/."}
NOT_SHOWN = ("First wording.", "Gone soon.")


class Inconclusive(Exception):
    pass


def run(mg: Path, home: Path, proj: Path, today: str, *args) -> subprocess.CompletedProcess:
    env = dict(os.environ, MEMGATE_HOME=str(home))
    try:
        return subprocess.run([sys.executable, "-I", "-B", str(mg / "mem.py"), "--cwd", str(proj), "--today", today,
                               *args], capture_output=True, text=True, encoding="utf-8", env=env, timeout=120)
    except (OSError, subprocess.SubprocessError) as e:
        raise Inconclusive(f"{mg.name}/mem.py {args[0]} could not run: {e}")


def snapshot(home: Path) -> dict:
    """Every record file under the store, by path, with its bytes: placement and text in one comparison."""
    return {str(f.relative_to(home)): f.read_bytes() for f in sorted(home.rglob("*")) if f.is_file()
            and f.parent.name in ("active", "archive", "quarantine")}


def samples(proj: Path, write_day: str, later: str, soon: str) -> list:
    owner = f"owner {write_day}"
    doc = str(proj / "docs" / "where.md")  # not the owner's: from 1.5.1 their records change only by approval
    return [
        ("add", "--key", "a-rule", "--kind", "rule", "--statement", "Rules keep accents: é, ü, 漢字.",
         "--source", owner, "--valid", "standing"),
        ("add", "--key", "b-status", "--kind", "status", "--statement", "First wording.", "--source", doc,
         "--valid", f"until {later}"),
        ("update", "--key", "b-status", "--rev", "1", "--statement", "Second wording, rev 2."),
        ("add", "--key", "c-retired", "--kind", "status", "--statement", "Gone soon.", "--source", doc,
         "--valid", f"until {later}"),
        ("retire", "--key", "c-retired", "--reason", "compatibility check"),
        ("add", "--key", "d-expires", "--kind", "status", "--statement", "Held once its date passes.",
         "--source", owner, "--valid", f"until {soon}"),
        ("add", "--key", "e-pointer", "--kind", "pointer", "--statement", "Docs are in docs/.",
         "--source", str(proj / "docs" / "where.md"), "--valid", f"until {later}",
         "--check", "docs/where.md -> the docs live there"),
    ]


def trial(label: str, writer: Path, reads: list, old: Path, tmp: Path, days: tuple) -> list:
    """One store written by `writer`, then read in order by each (name, folder, command). Returns problems."""
    write_day, check_day, later, soon = days
    home, proj = tmp / label / "memgate", tmp / label / "project"
    (proj / "docs").mkdir(parents=True)
    (proj / "docs" / "where.md").write_text("The docs live here.\n", encoding="utf-8")
    (proj / ".claude").mkdir()  # onboarded: from 1.14.4 mem.py add refuses elsewhere
    (proj / ".claude" / "settings.local.json").write_text(
        '{"hooks": {"SessionStart": [{"hooks": [{"type": "command", "command": "py x/memgate/hook.py session-start"}]}]}}',
        encoding="utf-8")
    for w in samples(proj, write_day, later, soon):
        r = run(writer, home, proj, write_day, *w)
        if r.returncode:
            raise Inconclusive(f"{label}: {writer.name}/mem.py refused its sample {' '.join(w[:3])}: "
                               f"{(r.stderr or r.stdout).strip()[:300]}")
    fails, before = [], None
    for name, mg, cmd in reads:
        r = run(mg, home, proj, check_day, *cmd.split())
        if r.returncode:
            raise Inconclusive(f"{label}: {name} exited {r.returncode}: {(r.stderr or r.stdout).strip()[:300]}")
        out = r.stdout.strip()
        if cmd == "check --inject":
            lines = out.splitlines()
            for key, text in SHOWN.items():
                if not any(x.startswith(f"- {key} (") and text in x for x in lines):
                    fails.append(f"{label}: {name} doesn't show the session {key}: {text!r}")
            for text in NOT_SHOWN:
                if text in out:
                    fails.append(f"{label}: {name} shows the session old or retired text {text!r}")
        elif cmd == "check":
            m = CHECK_RE.match(out)
            if not m:
                raise Inconclusive(f"{label}: {name} printed no 'N loaded, M held' line: {out[:200]!r}")
            if (m.group(1), m.group(2)) != ("3", "1"):
                fails.append(f"{label}: {name} gave {m.group(0)!r}, expected '3 loaded, 1 held'")
        else:
            rows = [LIST_RE.match(x) for x in out.splitlines()]
            if not all(rows):
                raise Inconclusive(f"{label}: {name} printed lines this check can't read: {out[:200]!r}")
            got = {m.groups() for m in rows}
            if got != EXPECT:
                fails.append(f"{label}: {name} sees {sorted(got)}, expected {sorted(EXPECT)}")
        now = snapshot(home)
        if before is not None and now != before:
            moved = sorted(set(now) ^ set(before)) or [k for k in now if now[k] != before[k]]
            fails.append(f"{label}: {name} changed record files: {', '.join(moved[:5])}")
        before = now
    if not any(Path(k).parent.name == "archive" and Path(k).name.startswith("c-retired.") for k in before or {}):
        fails.append(f"{label}: the retired record is not in archive/")
    return fails


def main(argv) -> int:
    sys.stdout.reconfigure(encoding="utf-8")  # records may hold any text; Windows pipes default to cp1252
    if len(argv) != 1 or not (Path(argv[0]) / "mem.py").is_file():
        print("usage: compat.py OLD_MG  (the installed memgate folder, holding mem.py)", file=sys.stderr)
        return 2
    old = Path(argv[0]).resolve()
    t0 = dt.date.today()
    days = (t0.isoformat(), (t0 + dt.timedelta(days=2)).isoformat(), (t0 + dt.timedelta(days=365)).isoformat(),
            (t0 + dt.timedelta(days=1)).isoformat())
    update_then_undo = [("new check", NEW, "check"), ("new list", NEW, "list"), ("old list", old, "list"),
                        ("old check", old, "check"), ("old session text", old, "check --inject"),
                        ("new check again", NEW, "check")]
    old_store_through_both = [("old check", old, "check"), ("new check", NEW, "check"), ("new list", NEW, "list"),
                              ("new session text", NEW, "check --inject"), ("old check again", old, "check"),
                              ("old list", old, "list"), ("old session text", old, "check --inject")]
    fails, unsure = [], []
    with tempfile.TemporaryDirectory() as tmp:
        for label, writer, reads in (("written by the new memgate", NEW, update_then_undo),
                                     ("written by the installed memgate", old, old_store_through_both)):
            try:
                fails += trial(label, writer, reads, old, Path(tmp), days)
            except Inconclusive as e:
                unsure.append(str(e))
    for f in fails:
        print("FAIL:", f)
    for u in unsure:
        print("INCONCLUSIVE:", u)
    if unsure and not fails:
        print("Compatibility not shown: treat it as not compatible.")
        return 3
    if fails:
        print(f"NOT compatible ({len(fails)} problem(s)): after an undo, the installed memgate could misread stores "
              "this one wrote.")
        return 1
    print("compatible on the samples: both read each other's sample stores the same way. Not tested: an approved "
          "release in progress across the switch, and records unlike the samples.")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))

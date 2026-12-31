"""Fixture test for snapshot.py (item 29): a snapshot keeps each memory file's full text, a second with
nothing changed isn't saved, and a compare names what was added, removed, changed or not read, with the
text. Also: a retired copy beside a reused key, two folders with one file name, a front-matter-only edit,
two saves in one second, an excluded repository, and a mistyped reference."""
import datetime as dt, json, os, re, subprocess, sys, tempfile
from pathlib import Path

HERE = Path(__file__).resolve().parent.parent
T = Path(tempfile.mkdtemp(prefix="mm-snap-")).resolve()
WS, CP, MG, SNAP = T / "WS", T / "claude-projects", T / "memgate", T / "snaps"
enc = lambda p: re.sub(r"[^A-Za-z0-9]", "-", str(p))
env = dict(os.environ, CLAUDE_PROJECTS_DIR=str(CP), MEMGATE_HOME=str(MG))
LONG = "word " * 400  # longer than meta_memory's 600-character body cut


def session(repo, memories, folder=None):
    f = CP / (folder or enc(repo)); (f / "memory").mkdir(parents=True, exist_ok=True)
    ev = {"type": "user", "cwd": str(repo), "timestamp": "2026-12-01T00:00:00Z",
          "message": {"role": "user", "content": "hi"}}
    (f / "s1.jsonl").write_text(json.dumps(ev) + "\n", encoding="utf-8")
    for old in (f / "memory").glob("*.md"):
        old.unlink()
    for k, body in memories.items():
        head = body.pop("head", "") if isinstance(body, dict) else ""
        text = body["text"] if isinstance(body, dict) else body
        (f / "memory" / f"{k}.md").write_text(f"---\ndescription: {k}\n{head}---\n{text}\n", encoding="utf-8")


def run(*args, ok=True):
    r = subprocess.run([sys.executable, "-I", "-B", str(HERE / "snapshot.py"), *map(str, args)],
                       env=env, capture_output=True, text=True, encoding="utf-8")
    assert (r.returncode == 0) == ok, r.stderr + r.stdout
    return r.stdout + r.stderr


def mem(*args):
    r = subprocess.run([sys.executable, "-I", "-B", str(HERE.parent / "mem.py"), "--cwd", str(WS / "a"), *args],
                       env=env, capture_output=True, text=True, encoding="utf-8")
    assert r.returncode == 0, r.stderr + r.stdout


for d in (WS / "a", WS / "b"):
    d.mkdir(parents=True)
    subprocess.run(["git", "init", "-q", str(d)], check=True)
A2 = enc(WS / "a") + "-second"  # a second session folder of repo a, with the same file name
session(WS / "a", {"keep": "same rule", "edit": "first wording\n" + LONG, "drop": "old rule\n" + LONG,
                   "front": "front rule", "MEMORY": "- keep\n- edit"})
session(WS / "a", {"keep": "same name, other folder"}, folder=A2)
session(WS / "b", {"b1": "b rule"})
# mem.py saves only where the project's own settings run memgate's start hook
(WS / "a" / ".claude").mkdir()
(WS / "a" / ".claude" / "settings.local.json").write_text(json.dumps({"hooks": {"SessionStart": [
    {"hooks": [{"type": "command", "command": "py x/memgate/hook.py session-start"}]}]}}), encoding="utf-8")
# not an owner record: since 1.5.1 the command line refuses to retire one, and this test needs retire
add = ["add", "--kind", "status", "--source", "https://example.com/test", "--valid", "until 2027-12-31"]
mem(*add, "--key", "reused", "--statement", "First meaning.")
mem("retire", "--key", "reused", "--reason", "test")
mem(*add, "--key", "reused", "--statement", "Second meaning.")

assert run(WS, SNAP).startswith("saved"), "first snapshot"
first = json.loads(sorted(SNAP.glob("*.json"))[0].read_text(encoding="utf-8"))["memories"]
ids = sorted(first)
print("\n".join(ids))
assert any(LONG.strip() in m["text"] for k, m in first.items() if k.endswith("/edit.md")), "full text kept"
assert len([k for k in ids if k.endswith("/keep.md")]) == 2, "two folders, one file name: both kept"
reused = [m["text"] for k, m in first.items() if "/memgate/" in k]
assert len(reused) == 2 and any("First meaning." in t for t in reused) and any("Second meaning." in t for t in reused), \
    "a retired copy and the active record with the same key: both kept"
assert run(WS, SNAP).startswith("nothing changed"), "no change, no snapshot"
assert len(list(SNAP.glob("*.json"))) == 1

sys.path.insert(0, str(HERE)); os.environ.update(env)
import snapshot  # noqa: E402  (same process: two saves in one second)
session(WS / "a", {"keep": "same rule", "edit": "second wording\n" + LONG, "new": "new rule",
                   "front": {"text": "front rule", "head": "valid: until 2026-12-31\n"}, "MEMORY": "- keep\n- new"})
session(WS / "a", {"keep": "same name, other folder", "drop": "unrelated, same name"}, folder=A2)
now = dt.datetime.now()  # later saves use the real clock, so they sort after these two
f1 = snapshot.save(WS, SNAP, now=now)
session(WS / "a", {"keep": "same rule", "edit": "second wording\n" + LONG, "new": "new rule",
                   "front": {"text": "front rule", "head": "valid: until 2026-12-31\n"}, "MEMORY": "- keep\n- new",
                   "late": "late rule"})
f2 = snapshot.save(WS, SNAP, now=now)
assert f1 and f2 and f1 != f2 and f1.name[:17] == f2.name[:17] and f2.name > f1.name, (f1, f2)
assert snapshot.snapshots(SNAP)[-1] == f2, "the later save sorts last"
assert not list(SNAP.glob("*.partial")), "no partial file left"

out = run("--compare", SNAP, sorted(SNAP.glob("*.json"))[0].name, f2.name)
print(out)
assert "3 added, 1 removed, 3 changed (0 of them moved), 5 unchanged." in out, out  # drop.md in another
assert "+- new" in out, "MEMORY.md is kept"                                        # folder isn't a move
assert "+new rule" in out and "+late rule" in out, "added text shown"
assert "-old rule" in out and out.count("-word word") >= 1, "removed text shown in full"
assert "-first wording" in out and "+second wording" in out
assert "+valid: until 2026-12-31" in out, "a front-matter-only edit is a change"

assert run(WS, SNAP, "--exclude", "b").startswith("saved"), "reading less is a change worth saving"
out = run("--compare", SNAP)
print(out)
assert "0 removed" in out and "1 not read in the later snapshot" in out and "no longer: b" in out, out

mem("retire", "--key", "reused", "--reason", "test again")
assert run(WS, SNAP, "--exclude", "b").startswith("saved")
out = run("--compare", SNAP)
print(out)
assert "0 added, 0 removed, 1 changed (1 of them moved)" in out and "/memgate/active/reused.md -> " in out \
    and "+retired: " in out, out

assert run(WS, SNAP).startswith("saved")  # b read again: its memory was there all along
out = run("--compare", SNAP)
assert "0 added" in out and "1 not read in the earlier snapshot" in out, out
mem(*add, "--key", "other", "--statement", "One.")
assert run(WS, SNAP).startswith("saved")
mem("update", "--key", "other", "--rev", "1", "--statement", "Two.")
assert run(WS, SNAP).startswith("saved")
out = run("--compare", SNAP)
assert "1 added, 0 removed, 1 changed (0 of them moved)" in out and "[earlier revision]" in out \
    and "[retired]" not in out, out  # an update keeps the old revision, labelled as such, not as retired

def no_links(*_):
    raise OSError("no hard links here")
link, os.link = os.link, no_links  # a drive without hard links (FAT, exFAT)
session(WS / "b", {"b1": "b rule", "b2": "b rule two"})
f3 = snapshot.save(WS, SNAP)
os.link = link
assert f3 and snapshot.snapshots(SNAP)[-1] == f3 and "b2" in f3.read_text(encoding="utf-8")
assert not list(SNAP.glob(".*.partial"))

WS2 = T / "WS2"; (WS2 / "c").mkdir(parents=True)
assert run(WS2, SNAP).startswith("saved")
assert "different workspaces" in run("--compare", SNAP, ok=False)

out = run("--compare", SNAP, "typo", ok=False)
assert "neither a date" in out, out
assert "neither a date" in run("--compare", SNAP, "2030-02-30", ok=False)
day = sorted(SNAP.glob("*.json"))[0].name[:10]
assert "0 added, 0 removed, 0 changed" in run("--compare", SNAP, day, day)  # a date picks the last of that day
print("snapshot test OK")

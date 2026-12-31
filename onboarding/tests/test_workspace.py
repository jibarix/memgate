"""Fixture test for the workspace boundary (fix 1). Builds everything under a temp folder."""
import json, os, re, subprocess, sys, tempfile
from pathlib import Path

HERE = Path(__file__).resolve().parent.parent
T = Path(tempfile.mkdtemp(prefix="mm-ws-")).resolve()
WS, OLD, OUT = T / "WS", T / "WS-old", T / "outside"
for d in (WS / "a" / "sub", WS / "b", WS / "c", OLD, OUT):
    d.mkdir(parents=True)
subprocess.run(["cmd", "/c", "mklink", "/J", str(WS / "lnk"), str(OUT)], check=True, capture_output=True)
CP, MG = T / "claude-projects", T / "memgate"
enc = lambda p: re.sub(r"[^A-Za-z0-9]", "-", str(p))

def session(cwd, tag, folder=None):
    f = CP / (folder or enc(cwd)); (f / "memory").mkdir(parents=True, exist_ok=True)
    ev = {"type": "user", "cwd": str(cwd), "timestamp": "2026-12-01T00:00:00Z",
          "message": {"role": "user", "content": f"always do {tag}"}}
    (f / "s1.jsonl").write_text(json.dumps(ev) + "\n", encoding="utf-8")
    (f / "memory" / f"{tag}.md").write_text(f"---\ndescription: {tag}\n---\nrule {tag}\n", encoding="utf-8")

for cwd, tag in ((WS, "root"), (WS / "a", "a"), (WS / "a" / "sub", "asub"), (WS / "b", "b"),
                 (WS / "c", "c"), (WS / "lnk", "lnk"), (OUT, "outside")):
    session(cwd, tag)
session(OLD, "old")                                  # sibling: name starts with enc(WS) + "-"
(CP / "orphan").mkdir()                              # no transcript
(WS / "d").mkdir()
for name, tag in ((enc(WS / "d"), "d_expired"), (enc(OLD) + "-x", "old_expired")):  # memory left, transcripts expired
    (CP / name / "memory").mkdir(parents=True)
    (CP / name / "memory" / f"{tag}.md").write_text(f"description: {tag}" + chr(10) + f"rule {tag}" + chr(10), encoding="utf-8")
env = dict(os.environ, CLAUDE_PROJECTS_DIR=str(CP), MEMGATE_HOME=str(MG))
sys.path.insert(0, str(HERE.parent)); os.environ.update(env)
import mem
for repo, tag in ((WS / "a", "store_a"), (OLD, "store_old")):
    d = mem.store_path(str(repo)); (d / "active").mkdir(parents=True)
    (d / "active" / f"{tag}.md").write_text(f"---\nname: {tag}\ndescription: {tag}\n---\nrule {tag}\n", encoding="utf-8")

r = subprocess.run([sys.executable, "-I", "-B", str(HERE / "meta_memory.py"), str(WS), str(T / "out"), "--exclude", "c"],
                   env=env, capture_output=True, text=True)
assert r.returncode == 0, r.stderr
items = json.loads((T / "out" / "items.json").read_text(encoding="utf-8"))["items"]
got = sorted(i["key"] for i in items)
report = (T / "out" / "report.md").read_text(encoding="utf-8")
a = subprocess.run([sys.executable, "-I", "-B", str(HERE / "asks.py"), str(WS), str(T / "asks.json"), "--exclude", "c"],
                   env=env, capture_output=True, text=True)
assert a.returncode == 0, a.stderr
asks = sorted(x["text"] for x in json.loads((T / "asks.json").read_text(encoding="utf-8")))
want = ["a", "asub", "b", "d_expired", "root", "store_a"]
print("items:", got); print("asks:", asks); print([l for l in report.splitlines() if l.startswith("Left out")][0])
assert got == want, got
assert asks == ["always do " + t for t in ("a", "asub", "b", "root")], asks
for bad in ("old", "store_old", "outside", "lnk", "c", "old_expired"):
    assert bad not in got

# Known issue 27: a folder shared by WS2/p and the sibling WS2-p, newest transcript the sibling's.
# Finding 1 of the 2026-12-03 review: a "." cwd must not resolve to where asks.py runs.
W2, SIB = T / "WS2", T / "WS2-p"
for d in (W2 / "p", SIB):
    d.mkdir(parents=True)
def line(cwd, text):
    return json.dumps({"type": "user", "cwd": str(cwd), "timestamp": "2026-12-01T00:00:00Z",
                       "message": {"role": "user", "content": text}}) + chr(10)
shared = CP / enc(W2 / "p"); shared.mkdir()
(shared / "own.jsonl").write_text(line(W2 / "p", "always do p-own"), encoding="utf-8")
(shared / "sib.jsonl").write_text(line(SIB, "always do sibling"), encoding="utf-8")
os.utime(shared / "own.jsonl", (1e9, 1e9))  # older than the sibling's
root = CP / enc(W2); root.mkdir()
(root / "r.jsonl").write_text(line(W2, "always do root2"), encoding="utf-8")
(root / "dot.jsonl").write_text(line(".", "always do dot"), encoding="utf-8")
(shared / "memory").mkdir()
(shared / "memory" / "shared-note.md").write_text("description: whose?" + chr(10) + "rule" + chr(10), encoding="utf-8")
late = CP / enc(W2 / "q"); late.mkdir(); (W2 / "q").mkdir()  # its first cwd comes after line 10
(late / "l.jsonl").write_text(json.dumps({"type": "summary"}) + chr(10) * 12 + line(W2 / "q", "always do q-late"), encoding="utf-8")
a = subprocess.run([sys.executable, "-I", "-B", str(HERE / "asks.py"), str(W2), str(T / "asks2.json")],
                   env=env, capture_output=True, text=True, cwd=W2)
assert a.returncode == 0, a.stderr
asks2 = sorted(x["text"] for x in json.loads((T / "asks2.json").read_text(encoding="utf-8")))
assert asks2 == ["always do p-own", "always do q-late", "always do root2"], asks2
m = subprocess.run([sys.executable, "-I", "-B", str(HERE / "meta_memory.py"), str(W2), str(T / "out2")],
                   env=env, capture_output=True, text=True)
assert m.returncode == 0, m.stderr
items2 = json.loads((T / "out2" / "items.json").read_text(encoding="utf-8"))["items"]
rep2 = (T / "out2" / "report.md").read_text(encoding="utf-8")
assert not any(i["key"] == "shared-note" for i in items2) and "/memory/shared-note.md (the folder holds sessions" in rep2, rep2
print("meta_memory: a shared folder's memory file is listed by name, not read")
assert "dot.jsonl (no recorded cwd" in a.stdout, a.stdout
print("asks, shared folder and '.' cwd:", asks2)

# Re-check of 2026-12-03, finding 1: a sibling's session that can't be placed (no cwd, or unreadable) still
# makes the folder shared. Finding 2: a byte-order mark on line one doesn't move the start to a later line.
# Finding 3: a folder with a placed session and an unreadable one doesn't stop asks.py.
W3, SIB3 = T / "WS3", T / "WS3-p"
for d in (W3 / "p", SIB3):
    d.mkdir(parents=True)
f3 = CP / enc(W3 / "p"); f3.mkdir()
(f3 / "own.jsonl").write_text(line(W3 / "p", "always do p3"), encoding="utf-8")
(f3 / "sib.jsonl").write_text(json.dumps({"type": "user", "message": {"role": "user", "content": "always do sib3"}}) + chr(10), encoding="utf-8")
(f3 / "memory").mkdir()
(f3 / "memory" / "sib-note.md").write_text("description: whose?" + chr(10) + "rule" + chr(10), encoding="utf-8")
f4 = CP / enc(W3); f4.mkdir()
(f4 / "bom.jsonl").write_bytes(bytes([0xEF, 0xBB, 0xBF]) + line(SIB3, "always do bom-sibling").encode() + line(W3, "always do bom-later").encode())
(f4 / "own.jsonl").write_text(line(W3, "always do root3"), encoding="utf-8")
(f4 / "locked.jsonl").mkdir()  # a "transcript" that can't be opened as a file
m = subprocess.run([sys.executable, "-I", "-B", str(HERE / "meta_memory.py"), str(W3), str(T / "out3")],
                   env=env, capture_output=True, text=True)
assert m.returncode == 0, m.stderr
items3 = json.loads((T / "out3" / "items.json").read_text(encoding="utf-8"))["items"]
rep3 = (T / "out3" / "report.md").read_text(encoding="utf-8")
assert not any(i["key"] == "sib-note" for i in items3) and "/memory/sib-note.md (" in rep3, rep3
a = subprocess.run([sys.executable, "-I", "-B", str(HERE / "asks.py"), str(W3), str(T / "asks3.json")],
                   env=env, capture_output=True, text=True)
assert a.returncode == 0, a.stderr
asks3 = sorted(x["text"] for x in json.loads((T / "asks3.json").read_text(encoding="utf-8")))
assert asks3 == ["always do p3", "always do root3"], asks3
assert "sib.jsonl (no recorded cwd" in a.stdout and "locked.jsonl (couldn't be read" in a.stdout, a.stdout
print("unplaceable sibling session: memory listed; BOM start kept; unreadable transcript listed:", asks3)
print("PASS")

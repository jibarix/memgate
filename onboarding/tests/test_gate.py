"""Fix 2 test on a synthetic workspace: nothing is sent without --send; a changed payload is refused;
--drop removes an item from every prompt; every prompt sent was shown. A fake model; no calls."""
import json, os, re, subprocess, sys, tempfile
from pathlib import Path

HERE = Path(__file__).resolve().parent.parent
T = Path(tempfile.mkdtemp(prefix="mm-gate-")).resolve()
WS, CP, MG, OUT = T / "WS", T / "cp", T / "mg", T / "out"
enc = lambda p: re.sub(r"[^A-Za-z0-9]", "-", str(p))
for repo, rules in (("a", "Always run the tests."), ("b", ""), ("s", "")):
    (WS / repo).mkdir(parents=True)
    if rules:
        (WS / repo / "AGENTS.md").write_text(rules + "\n", encoding="utf-8")
    f = CP / enc(WS / repo); (f / "memory").mkdir(parents=True)
    for k in range(3):
        (f / "memory" / f"{repo}{k}.md").write_text(f"---\nmodified: 2026-11-0{k + 1}\ndescription: rule {repo}{k}\n---\nalways check {repo}{k}\n", encoding="utf-8")
    ev = {"type": "user", "cwd": str(WS / repo), "timestamp": "2026-11-20T00:00:00Z", "message": {"content": f"I told you, always check {repo}0"}}
    side = dict(ev, isSidechain=True, message={"content": f"SIDECHAIN always {repo}"})
    (f / "s.jsonl").write_text(json.dumps(ev) + "\n" + json.dumps(side) + "\n", encoding="utf-8")
    if repo != "s":
        continue  # s's folder also holds a sibling's sessions
    other = dict(ev, cwd=str(T / "elsewhere-repo"), message={"content": f"SIBLING always {repo}"})
    (f / "t.jsonl").write_text(json.dumps(other) + "\n", encoding="utf-8")
    os.utime(f / "t.jsonl", (1e9, 1e9))  # older than s.jsonl, so the folder stays this repository's
    meta = {"type": "system", "cwd": str(T / "elsewhere-repo")}
    cd = dict(ev, cwd=str(WS / repo), message={"content": f"SIBLINGCD always {repo}"})
    (f / "u.jsonl").write_text(json.dumps(meta) + "\n" + json.dumps(cd) + "\n", encoding="utf-8")
    os.utime(f / "u.jsonl", (1e9, 1e9))
(WS / "b" / ".claude").mkdir(); (WS / "b" / ".claude" / "settings.local.json").write_text(json.dumps({"autoMemoryDirectory": str(T / "elsewhere")}), encoding="utf-8")
FAKE = T / "sent.jsonl"
env = dict(os.environ, CLAUDE_PROJECTS_DIR=str(CP), MEMGATE_HOME=str(MG), MM_FAKE_MODEL=str(FAKE),
           CLAUDE_CONFIG_DIR=str(T / "config"))  # no global rules or skills: none of the runner's own

def run(script, *args):
    return subprocess.run([sys.executable, "-I", "-B", str(HERE / script), *map(str, args)], env=env, capture_output=True, text=True)

def sent():
    return [json.loads(l) for l in open(FAKE, encoding="utf-8")] if FAKE.exists() else []

assert run("meta_memory.py", WS, OUT).returncode == 0
report = "".join(p.read_text(encoding="utf-8") for p in OUT.glob("*.md"))
items = json.loads((OUT / "items.json").read_text(encoding="utf-8"))["items"]
assert enc(WS / "s") + "/memory/s0.md (the folder holds sessions of more than one place" in report, report
assert {i["key"] for i in items if i["store"] == "auto"} == {"a0", "a1", "a2", "b0", "b1", "b2"}, items
print("meta_memory: memories in a folder shared with a sibling's sessions are left out and listed")
assert "autoMemoryDirectory is set" in "".join(p.read_text(encoding="utf-8") for p in OUT.glob("*.md")), "custom memory folder not listed"
assert run("asks.py", WS, T / "asks.json").returncode == 0
asks_text = (T / "asks.json").read_text(encoding="utf-8")
assert "SIDECHAIN" not in asks_text and "SIBLING" not in asks_text and "SIBLINGCD" not in asks_text and "check a0" in asks_text, asks_text
qf = CP / enc(WS / "a") / "q.jsonl"  # messages queued while the agent worked: the owner's is read, a peer's isn't
qf.write_text("".join(json.dumps({"type": "attachment", "cwd": str(WS / "a"), "timestamp": "2026-11-20T00:00:00Z", "attachment": {
    "type": "queued_command", "commandMode": "prompt", "origin": {"kind": k}, "prompt": f"QUEUED always {k}"}}) + "\n"
    for k in ("human", "peer")), encoding="utf-8")
assert run("asks.py", WS, T / "asks-q.json").returncode == 0
queued = (T / "asks-q.json").read_text(encoding="utf-8")
assert "QUEUED always human" in queued and "QUEUED always peer" not in queued, queued
qf.unlink()
print("asks: a message the owner queued while the agent worked is read; a peer's isn't")
r = run("group.py", OUT, T / "asks.json", "--drop", "m999")
assert "No such item: m999" in r.stderr and not sent(), r.stderr
r = run("group.py", OUT, T / "asks.json")
assert r.returncode != 0 and not sent() and (OUT / "payload-group.md").exists(), "group sent without --send"
h = re.search(r"--send (\w+)", r.stderr + r.stdout).group(1)
r = run("group.py", OUT, T / "asks.json", "--send", "0" * 16)
assert "Refused" in r.stderr and not sent()
r = run("group.py", OUT, T / "asks.json", "--drop", "m0", "--send", h)
assert "Refused" in r.stderr and not sent(), "a changed payload was sent"
h2 = re.search(r"now (\w+)", r.stderr).group(1)
shown = (OUT / "payload-group.md").read_text(encoding="utf-8")
r = run("group.py", OUT, T / "asks.json", "--drop", "m0", "--send", h2)
assert r.returncode == 0 and sent(), r.stderr
for c in sent():
    assert not re.search(r"(^|\n)m0 \|", c["prompt"]), "dropped item sent"
    for l in (l for l in c["prompt"].splitlines() if re.match(r"[am]\d+ \| ", l)):
        assert l in shown, f"sent but not shown: {l}"
print(f"group: {len(sent())} fake calls; every item line was shown; m0 never sent")

items = json.loads((OUT / "items.json").read_text(encoding="utf-8"))["items"]
gi = [{"uid": f"m{i['id']}", "repo": i["repo"], "date": i["date"], "src": "memory", "key": i["key"], "status": i["status"],
       "what": i["title"], "theme": "t1", "ask": "check things"} for i in items]
gi.append({"uid": "a0", "repo": "a", "date": "2026-11-20", "src": "ask", "session": "s", "what": "I told you, always check a0",
           "theme": "t1", "ask": "check a0"})
(OUT / "groups.json").write_text(json.dumps({"themes": [{"id": "t1", "name": "Checks", "covers": "checks"}], "items": gi}), encoding="utf-8")
FAKE.unlink()
r = run("dims.py", OUT, "--drop", "p0")
assert "No such item or repository: p0" in r.stderr and not sent(), r.stderr
r = run("dims.py", OUT, "--skip-repo", "b")
pay = (OUT / "payload-dims.md").read_text(encoding="utf-8")
b_ids = [i["uid"] for i in gi if i["repo"] == "b"]
assert b_ids and not any(re.search(rf"\b{u}\b", pay) for u in b_ids) and not sent(), "skipped repo in payload"
r = run("dims.py", OUT)
assert r.returncode != 0 and not sent()
h = re.search(r"--send (\w+)", r.stderr + r.stdout).group(1)
env["MM_FAKE_ANSWER"] = json.dumps({"p0": {"same": True, "why": "fake"}})
r = run("dims.py", OUT, "--send", h)
assert r.returncode == 0, r.stderr
shown = (OUT / "payload-dims.md").read_text(encoding="utf-8")
assert sent() and all(c["prompt"] in shown for c in sent()), "a dims prompt differs from what was shown"
md = (OUT / "dims.md").read_text(encoding="utf-8")
assert "Model-matched pairs" in md and "from its modified field" in md, md[-600:]
print(f"dims: {len(sent())} fake calls, each identical to a prompt shown; model-matched pairs labelled with the date basis")
r = run("suggest.py", OUT); assert r.returncode == 0, r.stderr
sg = (OUT / "suggestions.md").read_text(encoding="utf-8")
assert "## 1. Checks" in sg and "check a0 [a 2026-11-20 (message)]" in sg, sg
print("suggest: one card, the ask listed with repository, date and source")
gi += [{"uid": "c0", "repo": "c", "date": "2026-11-21", "src": "ask", "session": "s", "what": "always check c0",
        "theme": "t1", "ask": "check c0"},
       {"uid": "a9", "repo": "a", "date": "2026-11-21", "src": "ask", "session": "s", "what": "always check a9",
        "theme": "t1", "ask": "check a9"}]
(OUT / "groups.json").write_text(json.dumps({"themes": [{"id": "t1", "name": "Checks", "covers": "checks"}], "items": gi}), encoding="utf-8")
r = run("dims.py", OUT, "--skip-repo", "c", "--drop", "a9")
h = re.search(r"--send (\w+)", r.stderr + r.stdout).group(1)
r = run("dims.py", OUT, "--skip-repo", "c", "--drop", "a9", "--send", h); assert r.returncode == 0, r.stderr
sg = (OUT / "suggestions.md").read_text(encoding="utf-8") if run("suggest.py", OUT).returncode == 0 else ""
assert "## 1. Checks" in sg and "check a0" in sg and "check c0" not in sg and "check a9" not in sg, sg
print("suggest: asks of a skipped repository and a dropped item are left off the card")
d = json.loads((OUT / "dims.json").read_text(encoding="utf-8")); d["rows"][0]["global"]["coverage"] = "full"
(OUT / "dims.json").write_text(json.dumps(d), encoding="utf-8")
sg = (OUT / "suggestions.md").read_text(encoding="utf-8") if run("suggest.py", OUT).returncode == 0 else ""
assert "## 1. Checks" in sg and "Global rules: full (judged on 7 of 7 asks)" in sg, sg
print("suggest (item 26): a theme judged fully covered on a sample keeps its card, with the sample size")
d = json.loads((OUT / "dims.json").read_text(encoding="utf-8")); del d["dropped"], d["skipped_repos"]
(OUT / "dims.json").write_text(json.dumps(d), encoding="utf-8")
r = run("suggest.py", OUT); assert r.returncode != 0 and "Rerun dims.py" in r.stderr, r.stderr
print("suggest: a dims.json that doesn't record what was left out is refused")
sys.path.insert(0, str(HERE)); os.environ.update(env)
import dims  # in process: a send pass that makes fewer calls than the payload showed
dims.gate = lambda *a, **k: None
dims.ask_model = lambda text, log, label: {}
def fake_main(out_dir, ask, drop=(), skip=(), dry=False, before_write=None):
    for label in (("one", "two") if dry else ("one",)):
        ask(f"prompt {label}", None, label)
    if not dry and before_write:
        before_write()
dims.main = fake_main
try:
    dims.run(OUT, send="h"); raise AssertionError("a shortened send pass was accepted")
except SystemExit as e:
    assert "fewer calls" in str(e), e
print("dims: a send pass that makes fewer calls than it showed is refused before the report is written")
print("PASS")

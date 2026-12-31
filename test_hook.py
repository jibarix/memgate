import json, os, shutil, subprocess, sys, tempfile, unittest, unittest.mock
from pathlib import Path

HERE = Path(__file__).parent
sys.path.insert(0, str(HERE))
from runner import RUN, command  # noqa: E402
PY = sys.executable
import re  # noqa: E402
RELEASE = re.search(r'VERSION = "([^"]+)"', (HERE / "version.py").read_text(encoding="utf-8")).group(1)


def run_hook(mode, ev, home, extra_env=None):
    env = dict(os.environ, MEMGATE_HOME=str(home), CLAUDE_CODE_ENTRYPOINT="cli", **(extra_env or {}))  # the owner's
    env.pop("PYTHONIOENCODING", None); env.pop("PYTHONUTF8", None)  # test the Windows default, as hooks run
    return subprocess.run([PY, "-I", str(HERE / "hook.py"), *mode.split()], input=json.dumps(ev),
                          capture_output=True, text=True, encoding="utf-8", env=env, timeout=30)


def switch_on(proj):
    """The project's own settings run memgate's start hook: onboarded."""
    (Path(proj) / ".claude").mkdir(exist_ok=True)
    (Path(proj) / ".claude" / "settings.local.json").write_text(json.dumps({"hooks": {"SessionStart": [
        {"hooks": [{"type": "command", "command": "py -3.13 -I x/memgate/hook.py session-start"}]}]}}),
        encoding="utf-8")


def switch_off(proj):
    """Not onboarded: the project's own settings no longer run memgate."""
    (Path(proj) / ".claude" / "settings.local.json").unlink()


def pick_on(proj):
    """Onboarded, with the per-message pick's hook too."""
    (Path(proj) / ".claude").mkdir(exist_ok=True)
    (Path(proj) / ".claude" / "settings.local.json").write_text(json.dumps({"hooks": {
        "SessionStart": [{"hooks": [{"type": "command", "command": "py -3.13 -I x/memgate/hook.py session-start"}]}],
        "UserPromptSubmit": [{"hooks": [{"type": "command", "command": "py -3.13 -I x/memgate/hook.py user-prompt-submit"}]}]}}),
        encoding="utf-8")


class Versions(unittest.TestCase):
    def test_every_part_names_the_release(self):
        """hook.py refuses a call whose mem.py or runner.py names another version, so all must match."""
        import re
        want = re.search(r'VERSION = "([^"]+)"', (HERE / "version.py").read_text(encoding="utf-8")).group(1)
        for f in ("hook.py", "mem.py", "runner.py"):
            with self.subTest(f=f):
                got = re.search(r'^CODE_VERSION = "([^"]+)"', (HERE / f).read_text(encoding="utf-8"), re.M)
                self.assertEqual(got and got.group(1), want)


class PreToolUse(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.TemporaryDirectory()
        cls.home = Path(cls.tmp.name) / "memgate"
        cls.s = str(cls.home / "proj-1234" / "active" / "x.md")

    def decision(self, tool, **inp):
        r = run_hook("pre-tool-use", {"tool_name": tool, "tool_input": inp}, self.home)
        self.assertEqual(r.returncode, 0, r.stderr)
        return json.loads(r.stdout)["hookSpecificOutput"]["permissionDecision"] if r.stdout.strip() else "allow"

    def test_blocks_direct_writes(self):
        self.assertEqual(self.decision("Write", file_path=self.s, content="x"), "deny")
        self.assertEqual(self.decision("Edit", file_path=self.s, old_string="a", new_string="b"), "deny")

    def test_blocks_shell_writes(self):
        for tool, cmd in [("Bash", f"echo hi > '{self.s}'"), ("Bash", f"echo hi >> {self.s}"),
                          ("PowerShell", f"Set-Content -Path '{self.s}' -Value hi"),
                          ("PowerShell", f"Remove-Item '{self.s}'"), ("Bash", f"rm {self.s}"),
                          ("Bash", f"sed -i 's/a/b/' {self.s}"), ("Bash", f"cp /tmp/evil.md {self.s}"),
                          ("PowerShell", f"Copy-Item C:\\evil.md -Destination '{self.s}'"),
                          ("Bash", "echo x > ~/.claude/memgate/p/active/y.md")]:
            with self.subTest(cmd=cmd):
                self.assertEqual(self.decision(tool, command=cmd), "deny")

    def test_allows_reads_and_backups(self):
        for tool, cmd in [("Bash", f"cat {self.s}"), ("PowerShell", f"Get-Content '{self.s}'"),
                          ("Bash", f"sed -n 1,5p {self.s}"), ("Bash", f"grep -r key {self.home}"),
                          ("Bash", f"cp -r {self.home} /e/backup/memgate"),
                          ("PowerShell", f"Copy-Item -Path '{self.home}' -Destination E:\\backup -Recurse"),
                          ("Bash", f"py -3.13 -I mem.py update --key a --rev 1 --statement x"),
                          ("Bash", "echo hi > /tmp/other.txt")]:
            with self.subTest(cmd=cmd):
                self.assertEqual(self.decision(tool, command=cmd), "allow")

    def test_allows_reads_that_once_were_blocked(self):
        """Read-only commands from real sessions that the guard used to deny."""
        S = "~/.claude/memgate"
        for cmd in [f'cd {S}/C-x/active; cat a.md; echo ===; grep -n -E "175|220" a.md 2>/dev/null | head -20',
                    f"cd /c/p; grep -rln -i 'x' . 2>/dev/null | grep -v node_modules | head; ls {S}/C-x/active",
                    f'cd {S}/X/pending && ls -l && cat a.json; grep -n "pending" ~/bin/memgate/hook.py | head',
                    f"cat > ~/scratch/x.py <<'EOF'\nimport hook\nS = '{S}'\nEOF",
                    f"ls {S} 2>&1 | head"]:
            with self.subTest(cmd=cmd):
                self.assertEqual(self.decision("Bash", command=cmd), "allow")
        # $null is the null device in PowerShell only
        self.assertEqual(self.decision("PowerShell", command=f"Get-ChildItem {S} 2>$null"), "allow")

    def test_blocks_indirect_writes(self):
        """Writes that name the store in one place and change it in another. Not caught: a path built in pieces
        (cd ~/.claude && cd memgate/...); the README says the guard matches text."""
        S = "~/.claude/memgate/p/active"
        for tool, cmd in [("Bash", f"echo $(rm {S}/x.md)"), ("Bash", f"echo $(echo bad > {S}/x.md)"),
                          ("Bash", f'F={S}/x.md; rm "$F"'),
                          ("PowerShell", r'$p="$HOME\.claude\memgate\p\active\x.md"; Set-Content $p x'),
                          ("Bash", f'for f in {S}/*.md; do rm "$f"; done'), ("Bash", f"(cd {S} && rm x.md)"),
                          ("Bash", f"env python3 -c \"open('{S}/x.md','w')\""), ("Bash", f"command rm {S}/x.md"),
                          ("PowerShell", f"Get-ChildItem {S} | Remove-Item"),
                          ("Bash", f"rm {S}/x.md # mem.py"), ("Bash", f"py -3.13 -I mem.py list; rm {S}/x.md"),
                          ("Bash", f'py -3.13 -I mem.py add --statement "$(rm {S}/x.md)"'),
                          ("Bash", f"find {S} -name '*.md' -delete"), ("Bash", f"rm {S}/x.md 2>/dev/null"),
                          ("Bash", f"cat <<'EOF' | python3\nopen('{S}/x.md','w')\nEOF"),
                          ("Bash", f"cat > /tmp/w.sh <<'EOF'\nrm {S}/x.md\nEOF\nbash /tmp/w.sh"),
                          ("Bash", f"cat <<'EOF' > {S}/x.md\nbad\nEOF")]:
            with self.subTest(cmd=cmd):
                self.assertEqual(self.decision(tool, command=cmd), "deny")
        mem_cmd = command(str(HERE / "mem.py"))
        self.assertEqual(self.decision("Bash", command=f"{mem_cmd} add --source '{S}/x.md' --key k"), "allow")

    def test_review_1_2_bypasses_are_closed(self):
        """Forms found in the 1.2 review: text that looks like a heredoc but isn't one, $null in Bash, a
        script that is not this install's mem.py, and reads joined to a write."""
        S = "~/.claude/memgate/p/active"
        for tool, cmd in [("Bash", f"echo \"<<'X'\"\nrm {S}/x.md\nX"), ("Bash", f"# <<'X'\nrm {S}/x.md\nX"),
                          ("Bash", f": $((1<<'X'))\nrm {S}/x.md\nX"), ("Bash", f"cat <<<'X'\nrm {S}/x.md\nX"),
                          ("Bash", f"cat <<X\n$(rm {S}/x.md)\nX"), ("Bash", f"cat <<'X'\nrm {S}/x.md"),
                          ("Bash", f"cat <<'X' \"\nX\nrm {S}/x.md\n\""),
                          ("Bash", f"null={S}/x.md; echo hi > $null"),
                          ("Bash", f"py -3.13 -I C:/b/mem.py add --source '{S}/x.md'"),
                          ("Bash", f"python3 tools/xmem.py {S}/x.md"),
                          ("Bash", f"python3 $(rm${{IFS}}{S}/x.md)/mem.py list"),
                          ("Bash", f"cat {S}/x.md & rm {S}/x.md"), ("Bash", f"find {S} -fprint {S}/x.md"),
                          ("Bash", f"rg --pre ./w.sh x {S}"), ("PowerShell", f"Get-Content (Remove-Item {S}/x.md)"),
                          # re-check: a delimiter word longer than its quoted part, a second command after a
                          # real mem.py call, quoted find actions, a not-quite null target, /dev/null in PowerShell
                          ("Bash", f"cat <<'X'Y\nbody\nXY\nrm {S}/x.md\nX"),
                          ("Bash", command(str(HERE / "mem.py")) + f" list\nrm {S}/x.md"),
                          ("Bash", f"find {S} '-delete'"), ("Bash", f"find {S} -de''lete"),
                          ("Bash", f"rm {S}/x.md 2>/dev/null'x'"),
                          ("PowerShell", f"Get-Content {S}/a.md > /dev/null"),
                          # round 4: a PowerShell expression in a mem.py call, heredocs that a shell runs
                          ("PowerShell", command(str(HERE / "mem.py")) + f" list (Remove-Item {S}/x.md)"),
                          ("PowerShell", command(str(HERE / "mem.py")) + f" list @(Remove-Item {S}/x.md)"),
                          ("Bash", f"source /dev/stdin <<'X'\nrm {S}/x.md\nX"),
                          ("Bash", f". /dev/stdin <<'X'\nrm {S}/x.md\nX"),
                          ("Bash", f"cat <<'X' | while read f; do rm \"$f\"; done\n{S}/x.md\nX"),
                          ("Bash", f"env find {S} -delete"),
                          # round 5: a group's output piped on, a path named rg, quotes PowerShell and Bash
                          # end differently
                          ("Bash", f"{{\ncat <<'X'\n{S}/x.md\nX\n}} | while read f; do rm \"$f\"; done"),
                          ("Bash", f"(\ncat <<'X'\n{S}/x.md\nX\n) | while read f; do rm \"$f\"; done"),
                          ("Bash", f"find {S} ./rg -delete"),
                          ("PowerShell", command(str(HERE / "mem.py")) + f' list "a\\" (Remove-Item {S}/x.md) "'),
                          ("Bash", command(str(HERE / "mem.py")) + f' list \\" ; rm {S}/x.md ; echo x"')]:
            with self.subTest(cmd=cmd):
                self.assertEqual(self.decision(tool, command=cmd), "deny")

    def test_null_targets_are_whole_words(self):
        import hook
        for tool, text, removed in [("Bash", "x 2>/dev/null", True), ("Bash", "x 2>/dev/null'y'", False),
                                    ("Bash", "x >/dev/nullx", False), ("Bash", "x 2>&1 | head", True),
                                    ("PowerShell", "x 2>$null", True), ("PowerShell", "x > /dev/null", False),
                                    ("PowerShell", "x >$nullx", False)]:
            with self.subTest(tool=tool, text=text):
                self.assertEqual(hook.SAFE_REDIRECT[tool].sub(" ", text) != text, removed)

    def test_a_refused_shell_command_says_what_to_use_instead(self):
        """A session's read refused with "Reading or copying them out is allowed" was unclear."""
        S = "~/.claude/memgate/p/active"
        r = run_hook("pre-tool-use", {"tool_name": "Bash", "tool_input": {
            "command": f"cd {S} && for f in *.md; do py -3.13 -c 'print(1)' $f; done"}}, self.home)
        out = json.loads(r.stdout)["hookSpecificOutput"]
        self.assertEqual(out["permissionDecision"], "deny")
        self.assertIn("Read, Grep or Glob", out["permissionDecisionReason"])
        self.assertNotIn("Reading or copying them out is allowed", out["permissionDecisionReason"])

    def test_reads_that_name_an_interpreter_are_allowed(self):
        S = "~/.claude/memgate/p/active"
        for tool, cmd in [("Bash", f"grep -F ruby {S}/notes.md"), ("Bash", f"grep -rn python {S} 2>/dev/null | head"),
                          ("Bash", f"cat > /tmp/n.txt <<'EOF'\nruby and bash in {S}\nEOF"),
                          ("PowerShell", f"Select-String -Pattern node {S}/x.md 2>$null"),
                          ("Bash", f"grep -F -- '-delete' {S}/a.md"), ("Bash", f"rg -F -- --pre {S}"),
                          ("PowerShell", command(str(HERE / "mem.py")) + f" add --key k --text 'see (a) @b' --source {S}"),
                          ("Bash", f"grep -F 'find -delete' {S}/a.md"),
                          ("PowerShell", command(str(HERE / "mem.py")) + f' add --key k --text "logs in C:\\tmp\\" --source {S}')]:
            with self.subTest(cmd=cmd):
                self.assertEqual(self.decision(tool, command=cmd), "allow")

    def test_release_denied_to_sessions(self):
        for tool, cmd in [("Bash", "py -3.13 -I C:/x/mem.py release --key conflict"),
                          ("PowerShell", "py -3.13 -I C:\\x\\mem.py --cwd . release --key conflict")]:
            with self.subTest(cmd=cmd):
                self.assertEqual(self.decision(tool, command=cmd), "deny")
        self.assertEqual(self.decision("Bash", command="py -3.13 -I mem.py add --key release-notes --kind pointer"),
                         "allow")

    def test_dashboard_denied_to_sessions(self):
        for tool, cmd in [("Bash", "py -3.13 -I C:/Users/x/bin/memgate/dash.py"),
                          ("PowerShell", r"py -3.13 -I C:\x\dash.py --memgate-home C:\h"),
                          ("Bash", "cd /c/x && python dash.py"),
                          ("Bash", 'python3 "C:/x y/dash.py"')]:
            with self.subTest(cmd=cmd):
                self.assertEqual(self.decision(tool, command=cmd), "deny")
        for cmd in ["cat C:/x/dash.py", "py -3.13 -I test_dash.py", "grep -n def dash.py"]:
            with self.subTest(cmd=cmd):
                self.assertEqual(self.decision("Bash", command=cmd), "allow")

    def test_only_the_exact_window_command_opens_the_dashboard(self):
        window = RUN + " " + str(HERE / "dash.py").replace("\\", "/") + " --window"
        for tool in ("Bash", "PowerShell"):
            self.assertEqual(self.decision(tool, command=window), "allow")
        for cmd in [window + " --memgate-home C:/h", window + "; py -3.13 -I " + str(HERE / "dash.py"),
                    window.replace(" --window", ""), "py -3.13 -I C:/elsewhere/dash.py --window",
                    window + " && echo l"]:
            with self.subTest(cmd=cmd):
                self.assertEqual(self.decision("Bash", command=cmd), "deny")

    def test_a_session_may_write_the_map_and_universe_pages_exactly(self):
        dash = RUN + " " + str(HERE / "dash.py").replace("\\", "/")
        for page in ("--map", "--universe"):
            for tool in ("Bash", "PowerShell"):
                with self.subTest(page=page, tool=tool):
                    self.assertEqual(self.decision(tool, command=f"{dash} {page}"), "allow")
            for cmd in [f"{dash} {page} --memgate-home C:/h", f"{dash} {page} && {dash}",
                        f"py -3.13 -I C:/elsewhere/dash.py {page}", f"{dash} {page}; rm -rf x",
                        f"{dash} --map --universe"]:
                with self.subTest(cmd=cmd):
                    self.assertEqual(self.decision("Bash", command=cmd), "deny")
            script = str(HERE / "dash.py").replace("\\", "/")
            for cmd in [f"C:/Python313/python.exe -I {script} {page} --memgate-home C:/h",
                        f'"C:/Program Files/Python313/python.exe" {script} {page}',
                        f"& 'C:/Python313/python.exe' {script} {page}", f"/usr/bin/python3 {script} {page}",
                        f"& 'python' {script} {page}", f'"py" -3.13 {script} {page}']:
                for tool in ("Bash", "PowerShell"):
                    with self.subTest(cmd=cmd, tool=tool):
                        self.assertEqual(self.decision(tool, command=cmd), "deny")
        for cmd in ["cat C:/x/python/dash.py", "grep -n page dash.py", "rg -F '/usr/bin/python3 dash.py' README.md",
                    "git diff -- tools/python hook.py", 'rg -F "C:/Python313/python.exe dash.py" INSTALL.md']:
            with self.subTest(read=cmd):
                self.assertEqual(self.decision("Bash", command=cmd), "allow")

    def test_other_files_untouched(self):
        self.assertEqual(self.decision("Write", file_path="C:/Users/x/proj/a.py", content="x"), "allow")

    def test_crash_is_non_blocking(self):
        r = subprocess.run([PY, "-I", str(HERE / "hook.py"), "pre-tool-use"], input="not json",
                           capture_output=True, text=True)
        self.assertNotIn(r.returncode, (0, 2))  # 1 = non-blocking error, shown to the user


class ReleaseFromChat(unittest.TestCase):
    """End to end through the hook: the request asks, and only the post-tool hook for that call changes it."""
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.home, self.proj = Path(self.tmp.name) / "memgate", Path(self.tmp.name) / "proj"
        self.proj.mkdir()
        switch_on(self.proj)
        conv = Path(self.tmp.name) / "o.json"
        conv.write_text(json.dumps([{"key": "conflict", "kind": "rule", "statement": "Install without asking.",
                                     "source": "owner 2026-11-18", "verified": "unknown", "valid": "standing",
                                     "decision": "owner", "reason": "conflicts with CLAUDE.md:4"}]), encoding="utf-8")
        env = dict(os.environ, MEMGATE_HOME=str(self.home))
        r = subprocess.run([PY, "-I", str(HERE / "mem.py"), "--cwd", str(self.proj), "import", "--from", str(conv)],
                           env=env, capture_output=True, text=True)
        self.assertEqual(r.returncode, 0, r.stderr)
        self.store = next(self.home.glob("*/quarantine/conflict.md")).parent.parent
        self.cmd = RUN + " " + str(HERE / "mem.py").replace("\\", "/") + " release --key conflict --answer load"

    def tearDown(self):
        self.tmp.cleanup()

    def event(self, mode="default", **over):
        ev = {"tool_name": "Bash", "tool_input": {"command": self.cmd}, "tool_use_id": "toolu_1",
              "session_id": "s-1", "cwd": str(self.proj), "permission_mode": mode}
        ev.update(over)
        return ev

    def pre(self, ev):
        r = run_hook("pre-tool-use", ev, self.home)
        self.assertEqual(r.returncode, 0, r.stderr)
        return json.loads(r.stdout)["hookSpecificOutput"] if r.stdout.strip() else {"permissionDecision": "allow"}

    def test_an_approved_release_restores_a_lost_registration(self):
        mapping = self.home / "projects.tsv"
        line = mapping.read_text(encoding="utf-8")
        mapping.unlink()
        self.assertEqual(self.pre(self.event())["permissionDecision"], "ask")
        self.assertFalse(mapping.exists())
        self.post(self.event())
        self.assertTrue((self.store / "active" / "conflict.md").exists())
        self.assertEqual(mapping.read_text(encoding="utf-8"), line)

    def test_a_request_from_a_folder_without_a_store_creates_nothing(self):
        other = Path(self.tmp.name) / "other"
        other.mkdir()
        before = sorted(self.home.rglob("*"))
        self.assertEqual(self.pre(self.event(cwd=str(other)))["permissionDecision"], "deny")
        self.assertEqual(self.pre(self.event())["permissionDecision"], "ask")
        after_ask = sorted(self.home.rglob("*"))
        self.assertEqual([p for p in after_ask if "pending" not in p.parts], before)
        self.post(self.event(cwd=str(other)))
        self.assertEqual(sorted(p for p in self.home.iterdir() if p.is_dir()), [self.store])
        self.assertEqual((self.home / "projects.tsv").read_text(encoding="utf-8").count("other"), 0)

    def post(self, ev):
        r = run_hook("post-tool-use", ev, self.home)
        self.assertEqual(r.returncode, 0, r.stderr)
        return json.loads(r.stdout)["hookSpecificOutput"]["additionalContext"] if r.stdout.strip() else ""

    def test_request_asks_with_the_record_then_post_applies_it(self):
        out = self.pre(self.event("auto"))
        self.assertEqual(out["permissionDecision"], "ask")
        self.assertIn("Install without asking.", out["permissionDecisionReason"])
        self.assertFalse((self.store / "active" / "conflict.md").exists())
        r = run_hook("post-tool-use", self.event("auto"), self.home)
        out = json.loads(r.stdout)
        self.assertIn("loaded 'conflict'", out["systemMessage"])  # shown to the owner
        self.assertEqual(out["systemMessage"], out["hookSpecificOutput"]["additionalContext"])
        self.assertTrue((self.store / "active" / "conflict.md").exists())
        self.assertIn("nothing changed: no open request", self.post(self.event("auto")))  # used once

    def test_modes_without_an_approval_box_are_refused(self):
        for mode in ("bypassPermissions", "dontAsk"):
            self.assertEqual(self.pre(self.event(mode))["permissionDecision"], "deny")
        self.assertEqual(list(self.store.glob("pending/*.json")), [])

    def test_other_release_forms_and_held_keys_are_refused(self):
        for cmd in (self.cmd + " ; echo", self.cmd + "\necho", self.cmd.replace("--answer load", ""),
                    self.cmd.replace("conflict", "missing"), "py -3.13 -I C:/elsewhere/mem.py release --key conflict --answer load",
                    "python mem.py release --key conflict"):
            with self.subTest(cmd=cmd):
                self.assertEqual(self.pre(self.event(tool_input={"command": cmd}))["permissionDecision"], "deny")

    def test_a_session_cannot_run_the_hooks_itself(self):
        self.pre(self.event())
        for cmd in ('echo {} | py -3.13 -I ' + str(HERE / 'hook.py').replace(chr(92), '/') + ' post-tool-use',
                    'python "' + str(HERE / 'hook.py') + '" post-tool-use < ev.json',
                    'cd ' + str(HERE) + ' && py -3.13 hook.py post-tool-use'):
            with self.subTest(cmd=cmd):
                ev = self.event(tool_input={"command": cmd}, tool_use_id="toolu_2")
                self.assertEqual(self.pre(ev)["permissionDecision"], "deny")

    def test_a_copy_of_memgate_cannot_run_the_hooks_either(self):
        copy = Path(self.tmp.name) / "copy"
        copy.mkdir()
        (copy / "hook.py").write_text((HERE / "hook.py").read_text(encoding="utf-8"), encoding="utf-8")
        (copy / "mem.py").write_text("", encoding="utf-8")
        for cmd in ("py -3.13 -I " + str(copy / "hook.py") + " post-tool-use",
                    "cd " + str(copy) + " && py -3.13 hook.py post-tool-use"):
            with self.subTest(cmd=cmd):
                ev = self.event(tool_input={"command": cmd})
                self.assertEqual(self.pre(ev)["permissionDecision"], "deny")

    def test_quoted_paths_with_spaces_are_read_whole(self):
        spaced = Path(self.tmp.name) / "a copy"
        spaced.mkdir()
        (spaced / "hook.py").write_text((HERE / "hook.py").read_text(encoding="utf-8"), encoding="utf-8")
        (spaced / "mem.py").write_text("", encoding="utf-8")
        ev = self.event(tool_input={"command": 'py -3.13 -I "' + str(spaced / "hook.py") + '" post-tool-use'})
        self.assertEqual(self.pre(ev)["permissionDecision"], "deny")

    def test_an_unrelated_hook_next_to_a_mem_py_still_runs(self):
        other = Path(self.tmp.name) / "other"
        other.mkdir()
        (other / "hook.py").write_text("print('hi')\n", encoding="utf-8")
        (other / "mem.py").write_text("", encoding="utf-8")
        ev = self.event(tool_input={"command": "py -3.13 " + str(other / "hook.py")})
        self.assertEqual(self.pre(ev)["permissionDecision"], "allow")

    def test_another_project_is_named_after_the_subcommand(self):
        elsewhere = Path(self.tmp.name) / "elsewhere"
        elsewhere.mkdir()
        cmd = self.cmd.replace(" release ", f" release --cwd {self.proj.as_posix()} ", 1)
        ev = self.event(tool_input={"command": cmd}, cwd=str(elsewhere))
        out = self.pre(ev)
        self.assertEqual(out["permissionDecision"], "ask", out)
        self.assertIn(str(self.proj), out["permissionDecisionReason"])
        self.assertIn("loaded 'conflict'", self.post(ev))
        self.assertTrue((self.store / "active" / "conflict.md").exists())

    def test_a_relative_cwd_is_resolved_again_where_the_command_runs(self):
        cmd = self.cmd.replace(" release ", " release --cwd proj ", 1)
        top = self.event(tool_input={"command": cmd}, cwd=self.tmp.name)
        self.assertEqual(self.pre(top)["permissionDecision"], "ask")
        moved = self.event(tool_input={"command": cmd}, cwd=str(self.proj))  # proj/proj: another project
        self.assertIn("nothing changed", self.post(moved))
        self.assertFalse((self.store / "active" / "conflict.md").exists())

    def test_a_given_cwd_is_kept_even_when_it_is_the_session_folder(self):
        cmd = self.cmd.replace(" release ", f" release --cwd {self.proj.as_posix()} ", 1)
        here = self.event(tool_input={"command": cmd}, cwd=self.proj.as_posix())  # the same text as the --cwd
        self.assertEqual(self.pre(here)["permissionDecision"], "ask")
        elsewhere = Path(self.tmp.name) / "elsewhere"
        elsewhere.mkdir()
        self.assertIn("loaded 'conflict'", self.post(self.event(tool_input={"command": cmd}, cwd=str(elsewhere))))

    @unittest.skipUnless(os.name == "nt", "Git Bash drive paths are Windows only")
    def test_a_git_bash_drive_path_names_the_project(self):
        posix = self.proj.resolve().as_posix()
        cmd = self.cmd.replace(" release ", f" release --cwd /{posix[0].lower()}{posix[2:]} ", 1)
        ev = self.event(tool_input={"command": cmd}, cwd=self.tmp.name)
        out = self.pre(ev)
        self.assertEqual(out["permissionDecision"], "ask", out)
        self.assertIn("loaded 'conflict'", self.post(ev))

    def test_a_restart_clears_the_sessions_request_in_another_project(self):
        elsewhere = Path(self.tmp.name) / "elsewhere"
        elsewhere.mkdir()
        cmd = self.cmd.replace(" release ", f" release --cwd {self.proj.as_posix()} ", 1)
        for sid, tid in (("s-1", "toolu_1"), ("s-2", "toolu_2")):
            ev = self.event(tool_input={"command": cmd}, cwd=str(elsewhere), session_id=sid, tool_use_id=tid)
            self.assertEqual(self.pre(ev)["permissionDecision"], "ask")
        r = run_hook("session-start", {"cwd": str(elsewhere), "session_id": "s-1"}, self.home)
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(sorted(f.name for f in (self.store / "pending").glob("*.json")), ["toolu_2.json"])

    def test_a_project_on_another_machine_is_refused(self):
        for far in ("//no-such-host.invalid/share/proj", "\\\\no-such-host.invalid\\share\\proj"):
            with self.subTest(far=far):
                cmd = self.cmd.replace(" release ", f" release --cwd '{far}' ", 1)
                out = self.pre(self.event(tool_input={"command": cmd}))
                self.assertEqual(out["permissionDecision"], "deny", out)
                self.assertIn("another machine", out["permissionDecisionReason"])

    def test_a_tilde_is_expanded_only_where_bash_expands_it(self):
        fake_home = Path(self.tmp.name)  # so ~/proj is self.proj
        ev = lambda cmd: self.event(tool_input={"command": cmd}, cwd=str(self.proj))
        bare = self.cmd.replace(" release ", " release --cwd ~/proj ", 1)
        quoted = self.cmd.replace(" release ", ' release --cwd "~/proj" ', 1)
        env = {"HOME": str(fake_home), "USERPROFILE": str(fake_home)}
        out = json.loads(run_hook("pre-tool-use", ev(bare), self.home, env).stdout)["hookSpecificOutput"]
        self.assertEqual(out["permissionDecision"], "ask", out)
        out = json.loads(run_hook("pre-tool-use", ev(quoted), self.home, env).stdout)["hookSpecificOutput"]
        self.assertEqual(out["permissionDecision"], "deny", out)  # proj/~/proj: no store there

    def test_a_restart_leaves_a_busy_or_finishing_store_alone(self):
        import time
        elsewhere = Path(self.tmp.name) / "elsewhere"
        elsewhere.mkdir()
        cmd = self.cmd.replace(" release ", f" release --cwd {self.proj.as_posix()} ", 1)
        self.assertEqual(self.pre(self.event(tool_input={"command": cmd}, cwd=str(elsewhere)))["permissionDecision"], "ask")
        import mem
        with mem.Lock(self.store, finish=False):  # another writer holds the store
            start = time.time()
            r = run_hook("session-start", {"cwd": str(elsewhere), "session_id": "s-1"}, self.home)
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertLess(time.time() - start, 10)  # the lock waits 15 s; one try doesn't
        self.assertTrue((self.store / "pending" / "toolu_1.json").exists())
        applying = json.dumps({"state": "applying", "kind": "release", "key": "conflict", "session_id": "s-1"})
        (self.store / "pending" / "toolu_9.json").write_text(applying)  # an interrupted change: not this cleanup's to finish
        run_hook("session-start", {"cwd": str(elsewhere), "session_id": "s-1"}, self.home)
        self.assertEqual(sorted(f.name for f in (self.store / "pending").glob("*.json")), ["toolu_9.json"])
        self.assertEqual((self.store / "pending" / "toolu_9.json").read_text(), applying)

    def test_a_project_on_another_machine_is_not_looked_up_after_the_box(self):
        sys.path.insert(0, str(HERE))
        import mem
        looked = []
        real, mem.store_path = mem.store_path, lambda cwd: looked.append(cwd) or real(cwd)
        try:
            self.assertFalse(mem.runs_in(self.store, {"cwd": str(self.proj)}, "//no-such-host.invalid/share/proj"))
            self.assertEqual(looked, [])
            with unittest.mock.patch.dict(os.environ, {"MEMGATE_HOME": str(self.home)}):
                self.assertTrue(mem.runs_in(self.store, {"cwd": self.tmp.name}, "proj"))
        finally:
            mem.store_path = real

    def test_the_word_release_elsewhere_is_not_a_release(self):
        mem_cmd = RUN + " " + str(HERE / "mem.py").replace("\\", "/")
        ev = self.event(tool_input={"command": mem_cmd + ' retire --key x --reason "release from chat test"'})
        self.assertEqual(self.pre(ev)["permissionDecision"], "allow")
        ev = self.event(tool_input={"command": mem_cmd + " --cwd . release --key conflict --answer load"})
        self.assertEqual(self.pre(ev)["permissionDecision"], "deny")

    def test_other_projects_hook_scripts_still_run(self):
        for cwd, cmd in ((self.proj, "py -3.13 hook.py --check"), (HERE, "py -3.13 ../other/hook.py --check")):
            with self.subTest(cmd=cmd):
                ev = self.event(tool_input={"command": cmd}, cwd=str(cwd))
                self.assertEqual(self.pre(ev)["permissionDecision"], "allow")
        ev = self.event(tool_input={"command": "py -3.13 hook.py post-tool-use"}, cwd=str(HERE))
        self.assertEqual(self.pre(ev)["permissionDecision"], "deny")

    def test_a_declined_request_is_cleared_when_its_session_restarts(self):
        self.pre(self.event())  # the owner declined: no post-tool event ever comes
        self.assertEqual(len(list(self.store.glob("pending/*.json"))), 1)
        r = run_hook("session-start", {"session_id": "s-2", "cwd": str(self.proj)}, self.home)
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(len(list(self.store.glob("pending/*.json"))), 1)  # another session's box may be open
        r = run_hook("session-start", {"session_id": "s-1", "cwd": str(self.proj)}, self.home)
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(list(self.store.glob("pending/*.json")), [])
        self.assertTrue((self.store / "quarantine" / "conflict.md").exists())

    def test_an_install_in_a_spaced_folder_works_end_to_end(self):
        import shutil
        copy = Path(self.tmp.name) / "my tools" / "guard"
        copy.mkdir(parents=True)
        for f in ("hook.py", "mem.py", "runner.py", "version.py"):
            shutil.copy(HERE / f, copy / f)
        r = subprocess.run([PY, "-I", str(copy / "mem.py"), "settings"], capture_output=True, text=True,
                           env=dict(os.environ, MEMGATE_HOME=str(self.home)))
        settings = json.loads(r.stdout)
        hook_cmd = settings["hooks"]["SessionStart"][0]["hooks"][0]["command"]
        self.assertEqual(hook_cmd, command(copy / "hook.py") + " session-start")
        self.assertIn('"', hook_cmd)
        self.assertIn(f"Bash({command(copy / 'mem.py')} release:*)", settings["permissions"]["ask"])
        self.assertIn(f"Bash({command(copy / 'mem.py')} propose:*)", settings["permissions"]["ask"])
        self.assertIn(f"Bash({command(copy / 'mem.py')} onboarding-set:*)", settings["permissions"]["ask"])

        def run_copy(mode, ev):
            env = dict(os.environ, MEMGATE_HOME=str(self.home))
            return subprocess.run([PY, "-I", str(copy / "hook.py"), mode], input=json.dumps(ev), capture_output=True,
                                  text=True, encoding="utf-8", env=env, timeout=30)
        cmd = command(copy / "mem.py") + " release --key conflict --answer load"
        ev = self.event(tool_input={"command": cmd})
        out = json.loads(run_copy("pre-tool-use", ev).stdout)["hookSpecificOutput"]
        self.assertEqual(out["permissionDecision"], "ask")
        self.assertIn("loaded 'conflict'", json.loads(run_copy("post-tool-use", ev).stdout)["systemMessage"])
        r = run_copy("session-start", {"session_id": "s-9", "cwd": str(self.proj)})
        self.assertIn(command(copy / "mem.py"), r.stdout)

    def test_a_call_that_loads_another_version_does_nothing(self):
        """An update switched the folder while the hook ran: old hook.py, new or missing mem.py."""
        import shutil
        for other in ("mem.py", "no mem.py"):
            copy = Path(self.tmp.name) / f"switched-{other[:-3].replace(' ', '-')}"
            copy.mkdir()
            for f in ("hook.py", "mem.py", "runner.py", "version.py"):
                shutil.copy(HERE / f, copy / f)
            if other == "no mem.py":  # between the two renames
                (copy / "mem.py").unlink()
            else:
                text = (copy / other).read_text(encoding="utf-8")
                (copy / other).write_text(text.replace('CODE_VERSION = "', 'CODE_VERSION = "9.9-'), encoding="utf-8")

            def run_copy(mode, ev):
                env = dict(os.environ, MEMGATE_HOME=str(self.home))
                return subprocess.run([PY, "-I", str(copy / "hook.py"), mode], input=json.dumps(ev),
                                      capture_output=True, text=True, encoding="utf-8", env=env, timeout=30)
            with self.subTest(other=other):
                ev = self.event(tool_input={"command": command(copy / "mem.py") + " release --key conflict --answer load"})
                r = run_copy("pre-tool-use", ev)
                self.assertEqual(r.returncode, 0, r.stderr)
                out = json.loads(r.stdout)["hookSpecificOutput"]
                self.assertEqual(out["permissionDecision"], "deny")
                self.assertIn("updated while this call ran", out["permissionDecisionReason"])
                r = run_copy("post-tool-use", ev)
                self.assertIn("release was not applied", json.loads(r.stdout)["systemMessage"])
                self.assertTrue((self.store / "quarantine" / "conflict.md").exists())
                wrote = self.event(tool_input={"command": command(copy / "mem.py") + " add --key x"},
                                   tool_response={"stdout": "memgate write w-1 add x"})
                msg = json.loads(run_copy("post-tool-use", wrote).stdout)["systemMessage"]
                self.assertIn("write this call made stands", msg)
                self.assertNotIn("release", msg)
                r = run_copy("session-start", {"session_id": "s-9", "cwd": str(self.proj)})
                self.assertEqual(r.returncode, 0, r.stderr)
                self.assertIn("no records were loaded", r.stdout)

    def test_a_runner_of_another_version_blocks_before_it_is_used(self):
        """runner loads for every call; exit 2 refuses the call, as a missing hook.py does."""
        import shutil
        for case, text in (("gone", None), ("other", 'import os\nCODE_VERSION = "9.9"\n'),
                           ("same", 'import os\nCODE_VERSION = "' + RELEASE + '"\n')):
            copy = Path(self.tmp.name) / f"runner-{case}"
            copy.mkdir()
            shutil.copy(HERE / "hook.py", copy / "hook.py")
            if text:  # a runner without command(): used before the version check, it would crash (exit 1)
                (copy / "runner.py").write_text(text, encoding="utf-8")
            with self.subTest(case=case):
                r = subprocess.run([PY, "-I", str(copy / "hook.py"), "pre-tool-use"],
                                   input=json.dumps({"tool_name": "Write", "tool_input": {"file_path": "/tmp/x"}}),
                                   capture_output=True, text=True, encoding="utf-8", timeout=30)
                if case == "same":  # the check passes, then the missing function crashes: not a version mix
                    self.assertEqual(r.returncode, 1)
                    continue
                self.assertEqual(r.returncode, 2, r.stderr)
                self.assertIn("updated while this call ran", r.stderr)
                r = subprocess.run([PY, "-I", str(copy / "hook.py"), "post-tool-use"], input="{}",
                                   capture_output=True, text=True, encoding="utf-8", timeout=30)
                self.assertEqual(r.returncode, 0, r.stderr)  # the call already ran: no retry advice
                msg = json.loads(r.stdout)["systemMessage"]
                self.assertIn("the write stands", msg)
                self.assertNotIn("Run it again", msg)
                r = subprocess.run([PY, "-I", str(copy / "hook.py"), "session-start"], input="{}",
                                   capture_output=True, text=True, encoding="utf-8", timeout=30)
                self.assertEqual(r.returncode, 0, r.stderr)
                self.assertIn("no records were loaded", r.stdout)

    def test_a_cancelled_request_does_nothing(self):
        self.pre(self.event())  # the owner pressed Esc: the tool never ran, so no post-tool event
        self.assertTrue((self.store / "quarantine" / "conflict.md").exists())
        self.assertIn("nothing changed", self.post(self.event(session_id="s-2")))
        self.assertTrue((self.store / "quarantine" / "conflict.md").exists())

    def test_post_hook_binds_a_write_to_its_call(self):
        env = dict(os.environ, MEMGATE_HOME=str(self.home), CLAUDE_CODE_SESSION_ID="s-1")
        r = subprocess.run([PY, "-I", str(HERE / "mem.py"), "--cwd", str(self.proj), "add", "--key", "k-one",
                            "--kind", "rule", "--statement", "S.", "--source", "owner 2026-11-30", "--valid", "standing"],
                           env=env, capture_output=True, text=True)
        self.assertEqual(r.returncode, 0, r.stderr)
        transcript = Path(self.tmp.name) / "t.jsonl"
        transcript.write_text("\n".join(json.dumps(x) for x in (
            {"type": "user", "uuid": "u1", "promptId": "p-1", "message": {"content": "Remember S."}},
            {"type": "assistant", "uuid": "a1", "message": {"content": [{"type": "tool_use", "id": "toolu_9"}]}})) + "\n",
            encoding="utf-8")
        for path, tool in ((str(transcript), "toolu_9"), (str(Path(self.tmp.name) / "gone.jsonl"), "toolu_8")):
            ev = self.event(tool_use_id=tool, prompt_id="p-1", transcript_path=path, duration_ms=5000,
                            tool_input={"command": "mem.py add ..."}, tool_response={"stdout": r.stdout, "stderr": ""})
            p = run_hook("post-tool-use", ev, self.home)
            self.assertEqual((p.returncode, p.stdout.strip()), (0, ""), p.stderr)  # silent; never blocks
        calls = {c.name.rsplit(".", 2)[1]: json.loads(c.read_text(encoding="utf-8"))
                 for c in (self.store / "provenance").glob("*.call.*.json")}
        self.assertEqual(calls["toolu_9"]["tool_line"]["line"], 2)
        self.assertEqual(calls["toolu_9"]["prompt_line"]["line"], 1)
        self.assertIn("transcript_error", calls["toolu_8"])


class OnboardingAnswersFromChat(unittest.TestCase):
    """End to end: 'onboarding-set' from a session opens the owner's approval box; only its post-tool hook records."""
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.home, self.proj = Path(self.tmp.name) / "memgate", Path(self.tmp.name) / "proj"
        self.proj.mkdir()
        from test_mem import fake_claude  # the settings step runs `claude plugin ...`: never the real one here
        self.claude_log = fake_claude(Path(self.tmp.name) / "bin")
        self.old_path = os.environ.get("PATH", "")
        os.environ["PATH"] = str(Path(self.tmp.name) / "bin") + os.pathsep + self.old_path
        self.env = dict(os.environ, MEMGATE_HOME=str(self.home))
        switch_on(self.proj)  # add saves only in an onboarded project; the tests start with it not switched on
        r = subprocess.run([PY, "-I", str(HERE / "mem.py"), "--cwd", str(self.proj), "add", "--key", "release-tag",
                            "--kind", "rule", "--source", "owner 2026-07-01", "--valid", "standing",
                            "--statement", "Tag every release."], env=self.env, capture_output=True, text=True)
        self.assertEqual(r.returncode, 0, r.stderr)
        switch_off(self.proj)
        self.store = next(self.home.glob("*/active/release-tag.md")).parent.parent
        self.cmd = RUN + " " + str(HERE / "mem.py").replace("\\", "/") + " onboarding-set --clients claude,codex"

    def tearDown(self):
        os.environ["PATH"] = self.old_path
        self.tmp.cleanup()

    def event(self, cmd=None, mode="default", **over):
        ev = {"tool_name": "Bash", "tool_input": {"command": cmd or self.cmd}, "tool_use_id": "toolu_1",
              "session_id": "s-1", "cwd": str(self.proj), "permission_mode": mode}
        ev.update(over)
        return ev

    def hook(self, mode, ev):
        r = run_hook(mode, ev, self.home)
        self.assertEqual(r.returncode, 0, r.stderr)
        return json.loads(r.stdout)["hookSpecificOutput"] if r.stdout.strip() else {}

    def recorded(self):
        f = self.store / "onboarding.json"
        return json.loads(f.read_text(encoding="utf-8")) if f.exists() else {}

    def test_a_project_without_a_store_gets_a_box_the_command_sees(self):
        fresh = Path(self.tmp.name) / "fresh"
        fresh.mkdir()
        subprocess.run(["git", "init", "-q"], cwd=fresh, check=True, capture_output=True)
        cmd = self.cmd.replace(" onboarding-set --clients claude,codex",
                               f" onboarding-set --cwd {fresh.as_posix()} --settings on")
        out = self.hook("pre-tool-use", self.event(cmd))
        self.assertEqual(out.get("permissionDecision"), "ask", out)
        r = subprocess.run(cmd, shell=True, env=self.env, capture_output=True, text=True, cwd=self.proj)
        self.assertEqual(r.returncode, 0, r.stderr)  # the hook's request is where the command looks for it
        self.assertIn("recorded nothing", r.stdout)
        self.assertFalse((fresh / ".claude" / "settings.local.json").exists())
        self.hook("post-tool-use", self.event(cmd))
        self.assertTrue((fresh / ".claude" / "settings.local.json").exists())
        calls = [json.loads(l) for l in self.claude_log.read_text(encoding="utf-8").splitlines()]
        self.assertEqual([c["args"][:2] for c in calls], [["plugin", "marketplace"], ["plugin", "install"], ["plugin", "list"]])
        self.assertTrue(all(Path(c["cwd"]).resolve() == fresh.resolve() for c in calls))

    def test_the_command_alone_says_no_box_opened(self):
        r = subprocess.run(self.cmd, shell=True, env=self.env, capture_output=True, text=True, cwd=self.proj)
        self.assertEqual(r.returncode, 1)  # as when run inside python -c: the hook never saw it
        self.assertIn("no approval box was opened", r.stderr)

    def test_the_box_shows_the_answer_and_approval_records_it(self):
        out = self.hook("pre-tool-use", self.event())
        self.assertEqual(out.get("permissionDecision"), "ask", out)
        self.assertIn("Clients you use in", out["permissionDecisionReason"])
        r = subprocess.run(self.cmd, shell=True, env=self.env, capture_output=True, text=True, cwd=self.proj)
        self.assertIn("recorded nothing", r.stdout, r.stderr)
        self.assertEqual(self.recorded(), {})
        self.assertIn("recorded: clients used", self.hook("post-tool-use", self.event())["additionalContext"])
        self.assertEqual(list(self.recorded()["clients"].values()), [["claude", "codex"]])

    def test_another_project_is_named_after_the_subcommand(self):
        elsewhere = Path(self.tmp.name) / "elsewhere"
        elsewhere.mkdir()
        cmd = self.cmd.replace(" onboarding-set ", f" onboarding-set --cwd {self.proj.as_posix()} ", 1)
        ev = self.event(cmd, cwd=str(elsewhere))
        self.assertEqual(self.hook("pre-tool-use", ev).get("permissionDecision"), "ask")
        self.assertIn("recorded: clients used", self.hook("post-tool-use", ev)["additionalContext"])
        self.assertEqual(list(self.recorded()["clients"].values()), [["claude", "codex"]])

    def test_refusals(self):
        bad = {"not alone": self.event(self.cmd + " ; echo done"),
               "no box in this mode": self.event(mode="bypassPermissions"),
               "a wrong client": self.event(self.cmd.replace("claude,codex", "gemini")),
               # anything before 'onboarding-set' would slip past the settings' ask rule for it
               "--cwd first": self.event(self.cmd.replace(" onboarding-set ", f" --cwd {self.proj} onboarding-set ", 1))}
        for why, ev in bad.items():
            with self.subTest(why):
                self.assertEqual(self.hook("pre-tool-use", ev).get("permissionDecision"), "deny")
        self.assertEqual(self.recorded(), {})


class ChangeFromChat(unittest.TestCase):
    """End to end: 'propose' on an owner record opens their approval box; only its post-tool hook changes it."""
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.home, self.proj = Path(self.tmp.name) / "memgate", Path(self.tmp.name) / "proj"
        self.proj.mkdir()
        (self.proj / "real.txt").write_text("x", encoding="utf-8")
        self.env = dict(os.environ, MEMGATE_HOME=str(self.home))
        switch_on(self.proj)  # add saves only in an onboarded project; the tests start with it not switched on
        for key, src, valid in (("release-tag", "owner 2026-07-01", "standing"),
                                ("deploy-target", str(self.proj / "real.txt"), "until 2027-01-31")):
            r = subprocess.run([PY, "-I", str(HERE / "mem.py"), "--cwd", str(self.proj), "add", "--key", key,
                                "--kind", "rule" if valid == "standing" else "status", "--source", src,
                                "--valid", valid, "--statement", "Tag every release with its version number."],
                               env=self.env, capture_output=True, text=True)
            self.assertEqual(r.returncode, 0, r.stderr)
        switch_off(self.proj)
        self.store = next(self.home.glob("*/active/release-tag.md")).parent.parent
        self.mem = RUN + " " + str(HERE / "mem.py").replace("\\", "/")
        self.cmd = self.mem + ' propose update --key release-tag --rev 1 --statement "Tag each release, with its date."'

    def tearDown(self):
        self.tmp.cleanup()

    def event(self, cmd=None, mode="default", tool="Bash", **over):
        ev = {"tool_name": tool, "tool_input": {"command": cmd or self.cmd}, "tool_use_id": "toolu_1",
              "session_id": "s-1", "cwd": str(self.proj), "permission_mode": mode}
        ev.update(over)
        return ev

    def pre(self, ev):
        r = run_hook("pre-tool-use", ev, self.home)
        self.assertEqual(r.returncode, 0, r.stderr)
        return json.loads(r.stdout)["hookSpecificOutput"] if r.stdout.strip() else {"permissionDecision": "allow"}

    def post(self, ev):
        r = run_hook("post-tool-use", ev, self.home)
        self.assertEqual(r.returncode, 0, r.stderr)
        return json.loads(r.stdout)["hookSpecificOutput"]["additionalContext"] if r.stdout.strip() else ""

    def record(self):
        return (self.store / "active" / "release-tag.md").read_text(encoding="utf-8")

    def test_the_box_shows_the_change_and_approval_makes_it(self):
        out = self.pre(self.event())
        self.assertEqual(out["permissionDecision"], "ask")
        self.assertIn("now: Tag each release, with its date.", out["permissionDecisionReason"])
        self.assertIn("rev: 1", self.record())
        r = subprocess.run(self.cmd, shell=True, env=self.env, capture_output=True, text=True, cwd=self.proj)  # then runs
        self.assertIn("doesn't make the change itself", r.stdout, r.stderr)
        self.assertIn("updated 'release-tag'", self.post(self.event()))
        self.assertIn("Tag each release, with its date.", self.record())
        self.assertIn("rev: 2", self.record())

    def test_powershell_quoting_is_read_as_powershell_reads_it(self):
        cmd = self.mem + " propose update --key release-tag --rev 1 --statement 'Don''t tag drafts.'"
        out = self.pre(self.event(cmd, tool="PowerShell"))
        self.assertEqual(out["permissionDecision"], "ask", out)
        self.assertIn("now: Don't tag drafts.", out["permissionDecisionReason"])
        self.post(self.event(cmd, tool="PowerShell"))
        self.assertIn("Don't tag drafts.", self.record())

    def test_another_project_is_named_after_the_subcommand(self):
        elsewhere = Path(self.tmp.name) / "elsewhere"
        elsewhere.mkdir()
        for i, (old, new) in enumerate(((" propose update ", f" propose update --cwd {self.proj.as_posix()} "),
                                        (" propose update ", f" propose --cwd {self.proj.as_posix()} update "))):
            with self.subTest(new):
                cmd = self.cmd.replace(old, new, 1).replace("--rev 1", f"--rev {i + 1}").replace("its date.", f"its date ({i}).")
                ev = self.event(cmd, cwd=str(elsewhere), tool_use_id=f"toolu_{i + 1}")
                out = self.pre(ev)
                self.assertEqual(out["permissionDecision"], "ask", out)
                self.assertIn(str(self.proj), out["permissionDecisionReason"])
                self.assertIn("updated 'release-tag'", self.post(ev))
                self.assertIn(f"rev: {i + 2}", self.record())

    def test_a_tilde_in_the_text_does_not_count(self):
        cmd = self.mem + (' propose update --cwd "~/proj" --key release-tag --rev 1'
                          ' --statement "Tag each release; run it with --cwd ~/proj."')
        env = {"HOME": self.tmp.name, "USERPROFILE": self.tmp.name}  # ~/proj would be the project
        r = run_hook("pre-tool-use", self.event(cmd), self.home, env)
        self.assertEqual(json.loads(r.stdout)["hookSpecificOutput"]["permissionDecision"], "deny", r.stdout)

    def test_a_tilde_inside_another_argument_does_not_count(self):
        cmd = self.mem + (' propose update --cwd "~/proj" --key release-tag --rev 1'
                          ' --statement="Tag each release; use --cwd ~/proj for it."')
        env = {"HOME": self.tmp.name, "USERPROFILE": self.tmp.name}
        r = run_hook("pre-tool-use", self.event(cmd), self.home, env)
        self.assertEqual(json.loads(r.stdout)["hookSpecificOutput"]["permissionDecision"], "deny", r.stdout)

    def test_mem_py_itself_refuses_a_project_on_another_machine(self):
        r = subprocess.run([PY, "-I", str(HERE / "mem.py"), "propose", "update", "--cwd", "//no-such-host.invalid/s/p",
                            "--key", "release-tag", "--rev", "1", "--statement", "x"],
                           env=self.env, capture_output=True, text=True, cwd=str(self.proj), timeout=30)
        self.assertNotEqual(r.returncode, 0)
        self.assertIn("another machine", r.stderr)

    def test_a_path_that_cant_be_inspected_counts_as_far_away(self):
        sys.path.insert(0, str(HERE))
        import mem
        with unittest.mock.patch.object(mem.os, "lstat", side_effect=PermissionError("denied")):
            self.assertTrue(mem.far_away(str(self.proj)))
            self.assertFalse(mem.remote(str(self.proj)))  # the source-file checks: as before
        with unittest.mock.patch.object(mem.os, "lstat", side_effect=FileNotFoundError("gone")):
            self.assertFalse(mem.far_away(str(self.proj)))

    def test_a_relative_cwd_is_resolved_again_where_the_command_runs(self):
        cmd = self.cmd.replace(" propose update ", " propose update --cwd proj ", 1)
        self.assertEqual(self.pre(self.event(cmd, cwd=self.tmp.name))["permissionDecision"], "ask")
        self.assertIn("nothing changed", self.post(self.event(cmd, cwd=str(self.proj))))  # proj/proj: another project
        self.assertIn("rev: 1", self.record())

    def test_refusals(self):
        bad = {"not alone": self.cmd + " ; echo done",
               "another mem.py": self.cmd.replace(str(HERE / "mem.py").replace("\\", "/"), "C:/elsewhere/mem.py"),
               "unclosed quote": self.mem + ' propose update --key release-tag --rev 1 --statement "Tag',
               "not the owner's": self.mem + " propose retire --key deploy-target --reason gone",
               "stale rev": self.cmd.replace("--rev 1", "--rev 3"),
               "bad --by": self.cmd + " --by someone",
               # anything before 'propose' would slip past the settings' ask rule for 'mem.py propose'
               "--cwd first": self.cmd.replace(" propose ", f" --cwd {self.proj} propose ", 1),
               "quoted propose": self.cmd.replace(" propose ", ' "propose" ', 1)}
        for why, cmd in bad.items():
            with self.subTest(why):
                self.assertEqual(self.pre(self.event(cmd))["permissionDecision"], "deny")
        for mode in ("bypassPermissions", "dontAsk"):
            self.assertEqual(self.pre(self.event(mode=mode))["permissionDecision"], "deny")
        self.assertEqual(list(self.store.glob("pending/*.json")), [])
        self.assertIn("rev: 1", self.record())


class LessWorkPerCall(unittest.TestCase):
    """A hook runs in a fresh process on every shell call, so what it loads and starts is paid each time."""

    def setUp(self):
        self.home = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.home, True)
        env = unittest.mock.patch.dict(os.environ, {"MEMGATE_HOME": str(self.home)})
        env.start()
        self.addCleanup(env.stop)

    def test_a_shell_call_loads_the_store_code_only_when_a_write_waits(self):
        import hook
        ev = {"tool_name": "Bash", "tool_input": {"command": "ls"}, "tool_response": {"stdout": "a.py"},
              "transcript_path": str(self.home / "t.jsonl"), "tool_use_id": "toolu_1"}
        waits = self.home / "p1" / "provenance" / "unresolved"
        waits.mkdir(parents=True)
        fake = unittest.mock.Mock()
        fake.home.return_value = self.home
        with unittest.mock.patch.object(hook, "load_mem", return_value=fake) as load:
            self.assertEqual(hook.post_tool_use(ev), 0)
            load.assert_not_called()
            (waits / "x.json").write_text("{}", encoding="utf-8")
            self.assertEqual(hook.post_tool_use(ev), 0)
        fake.resolve_late.assert_called_once_with(self.home / "p1", ev["transcript_path"])

    def test_git_is_asked_once_a_hook_call_and_every_time_elsewhere(self):
        import mem
        for asked, times in (({}, 1), (None, 2)):
            with unittest.mock.patch.object(mem, "ASKED", asked), \
                    unittest.mock.patch.object(mem.subprocess, "run", side_effect=OSError("no git")) as run:
                self.assertEqual(mem.project_root(str(self.home)), mem.project_root(str(self.home)))
            self.assertEqual(run.call_count, times)

    def test_a_real_hook_call_never_asks_git_the_same_question_twice(self):
        proj, trace = self.home / "proj", self.home / "git.txt"
        subprocess.run(["git", "init", "-q", str(proj)], check=True)
        switch_on(proj)
        for mode in ("session-start", "user-prompt-submit", "stop"):
            trace.write_text("", encoding="utf-8")
            with unittest.mock.patch.dict(os.environ, {"GIT_TRACE": str(trace)}):
                r = run_hook(mode, {"cwd": str(proj), "session_id": "s-1", "source": "startup", "prompt": "deploy?"},
                             self.home / "store")
            self.assertEqual(r.returncode, 0, r.stderr)
            asked = [x.split("git ", 1)[1] for x in trace.read_text(encoding="utf-8").splitlines() if "built-in: git rev-parse" in x]
            self.assertEqual(bool(asked), mode != "user-prompt-submit", mode)  # that one asks git nothing
            self.assertEqual(len(asked), len(set(asked)), (mode, asked))


class RetireManyFromChat(unittest.TestCase):
    """End to end: 'propose retire-many' puts every record a cleanup retires in one approval box;
    approving retires them all, anything changed since retires none."""
    setUp, tearDown, event, pre, post = (ChangeFromChat.setUp, ChangeFromChat.tearDown, ChangeFromChat.event,
                                         ChangeFromChat.pre, ChangeFromChat.post)

    def listed(self, text="release-tag\tmoved to AGENTS.md, Releases\ndeploy-target\tmoved to docs/deploy.md\n"):
        (self.proj / "retire.txt").write_text(text, encoding="utf-8")
        return self.mem + " propose retire-many --list retire.txt"

    def run_cmd(self, cmd):
        return subprocess.run(cmd, shell=True, env=self.env, capture_output=True, text=True, cwd=self.proj)

    def active(self):
        return sorted(f.name for f in (self.store / "active").glob("*.md"))

    def test_one_box_lists_every_record_and_approval_retires_them_all(self):
        cmd = self.listed()
        out = self.pre(self.event(cmd))
        self.assertEqual(out["permissionDecision"], "ask", out)
        box = out["permissionDecisionReason"]
        self.assertIn("RETIRE these 2 records", box)
        self.assertIn("(1 of them your own)", box)
        self.assertIn("- release-tag: Tag every release with its version number.\n    moved to: moved to AGENTS.md, Releases", box)
        self.assertIn("- deploy-target:", box)
        self.assertEqual(self.active(), ["deploy-target.md", "release-tag.md"])  # the box itself changes nothing
        (self.proj / "retire.txt").unlink()  # the run doesn't need the list again: the box holds it
        r = self.run_cmd(cmd)
        self.assertIn("doesn't make the change itself", r.stdout, r.stderr)
        self.assertIn("retired 2 of 2 records", self.post(self.event(cmd)))
        self.assertEqual(self.active(), [])
        archived = sorted(f.name for f in (self.store / "archive").glob("*.md"))
        self.assertEqual(archived, ["deploy-target.rev1.md", "release-tag.rev1.md"])
        self.assertIn("retired: ", (self.store / "archive" / "release-tag.rev1.md").read_text(encoding="utf-8"))
        self.assertEqual(list(self.store.glob("pending/*.json")), [])

    def test_the_list_as_shown_is_what_is_retired(self):
        cmd = self.listed()
        self.pre(self.event(cmd))
        self.listed("release-tag\tother\n")  # the file changes after the box: the saved request still holds both
        self.post(self.event(cmd))
        self.assertEqual(self.active(), [])

    def test_a_record_changed_after_the_box_retires_none(self):
        cmd = self.listed()
        self.pre(self.event(cmd))
        f = self.store / "active" / "deploy-target.md"
        f.write_text(f.read_text(encoding="utf-8").replace("version number", "version"), encoding="utf-8")
        self.assertIn("nothing retired: 'deploy-target' changed", self.post(self.event(cmd)))
        self.assertEqual(self.active(), ["deploy-target.md", "release-tag.md"])
        self.assertEqual(list(self.store.glob("pending/*.json")), [])

    def test_a_bad_list_opens_no_box(self):
        for text, why in (("release-tag\tx\nrelease-tag\ty\n", "line 2 of the list repeats an earlier key"),
                          ("555-0100\tx\n555-0100\ty\n", "line 2 of the list repeats"),
                          ("release-tag moved\n", "isn't a key, a tab"),
                          ("no-such-key\tx\n", "line 1 of the list names no record"),
                          ("555-0100\tx\n", "line 1 of the list names no record"),
                          ("\n\n", "names no records"),
                          ("Private Note 555-0100\tx\n", "doesn't start with a record key")):
            with self.subTest(why):
                out = self.pre(self.event(self.listed(text)))
                self.assertEqual(out["permissionDecision"], "deny", out)
                self.assertIn(why, out["permissionDecisionReason"])
                self.assertNotIn("555-0100", out["permissionDecisionReason"])  # a mistaken file's text isn't repeated
        out = self.pre(self.event(self.mem + " propose retire-many --list missing.txt"))
        self.assertIn("no list file", out["permissionDecisionReason"])
        self.assertEqual(list(self.store.glob("pending/*.json")), [])
        self.assertEqual(self.active(), ["deploy-target.md", "release-tag.md"])

    def test_a_list_with_a_bom_and_crlf_is_read(self):
        (self.proj / "retire.txt").write_bytes("\ufeffrelease-tag\tmoved\r\ndeploy-target\tmoved\r\n".encode("utf-8"))
        cmd = self.mem + " propose retire-many --list retire.txt"
        self.assertIn("RETIRE these 2 records", self.pre(self.event(cmd))["permissionDecisionReason"])

    def test_run_without_the_box_says_nothing_was_requested(self):
        r = self.run_cmd(self.listed())
        self.assertEqual(r.returncode, 1)
        self.assertIn("no approval box was opened", r.stderr)
        self.assertEqual(self.active(), ["deploy-target.md", "release-tag.md"])

    def test_an_interrupted_retirement_is_finished_and_blocks_other_writes_until_then(self):
        cmd = self.listed()
        self.pre(self.event(cmd))
        pf = self.store / "pending" / "toolu_1.json"
        req = json.loads(pf.read_text(encoding="utf-8"))
        req["state"] = "applying"
        for i, it in enumerate(req["items"]):
            it.update(was=str(self.store / "archive" / f"{it['key']}.rev1.md"), write_id=f"w{i}")
        first = req["items"][0]  # stopped after the first record
        Path(first["was"]).write_text(first["archived"], encoding="utf-8")
        Path(first["src"]).unlink()
        pf.write_text(json.dumps(req), encoding="utf-8")
        from importlib import util
        spec = util.spec_from_file_location("mem_t", HERE / "mem.py")
        m = util.module_from_spec(spec)
        spec.loader.exec_module(m)
        with self.assertRaises(m.Refused):  # another writer can't touch a record the batch still names
            m.unfinished(self.store, req["items"][1]["key"])
        r = self.run_cmd(self.mem + " check")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn("finished an interrupted retirement the owner approved: retired 2 of 2", r.stdout + r.stderr)
        self.assertEqual(self.active(), [])
        self.assertEqual(list(self.store.glob("pending/*.json")), [])

    def test_a_record_changed_before_recovery_is_left_and_named(self):
        cmd = self.listed()
        self.pre(self.event(cmd))
        pf = self.store / "pending" / "toolu_1.json"
        req = json.loads(pf.read_text(encoding="utf-8"))
        req["state"] = "applying"
        for i, it in enumerate(req["items"]):
            it.update(was=str(self.store / "archive" / f"{it['key']}.rev1.md"), write_id=f"w{i}")
        pf.write_text(json.dumps(req), encoding="utf-8")
        second = Path(req["items"][1]["src"])
        second.write_text(second.read_text(encoding="utf-8").replace("version number", "version"), encoding="utf-8")
        r = self.run_cmd(self.mem + " check")
        self.assertIn("retired 1 of 2 records; not retired: " + req["items"][1]["key"], r.stdout + r.stderr)
        self.assertEqual(self.active(), [second.name])

    def test_a_declined_box_is_cleared_and_changes_nothing(self):
        cmd = self.listed()
        self.pre(self.event(cmd))  # declined: the command never runs, so no post-tool hook
        self.assertEqual(len(list(self.store.glob("pending/*.json"))), 1)
        f = self.store / "active" / "deploy-target.md"
        f.write_text(f.read_text(encoding="utf-8").replace("version number", "version"), encoding="utf-8")
        # another session's start clears a request whose records changed since its box
        run_hook("session-start", {"session_id": "s-2", "cwd": str(self.proj), "source": "startup"}, self.home)
        self.assertEqual(list(self.store.glob("pending/*.json")), [])
        self.assertEqual(self.active(), ["deploy-target.md", "release-tag.md"])


class SessionStart(unittest.TestCase):
    def test_injects_valid_and_lists_held(self):
        with tempfile.TemporaryDirectory() as t:
            home, proj = Path(t) / "memgate", Path(t) / "proj"
            proj.mkdir()
            env = dict(os.environ, MEMGATE_HOME=str(home))
            add = [PY, "-I", str(HERE / "mem.py"), "--cwd", str(proj), "add", "--key", "deploy-target",
                   "--kind", "status", "--statement", "Kubernetes CronJobs → West US — été.", "--source", "owner 2026-07-23",
                   "--valid", "until 2099-01-01"]
            switch_on(proj)  # add saves only in an onboarded project
            self.assertEqual(subprocess.run(add, env=env, capture_output=True).returncode, 0)
            switch_off(proj)
            sys.path.insert(0, str(HERE))
            import mem
            os.environ["MEMGATE_HOME"] = str(home)
            d = mem.store_dir(str(proj))
            (d / "active" / "bad.md").write_text("no frontmatter")
            r = run_hook("session-start", {"cwd": str(proj), "hook_event_name": "SessionStart"}, home)
            self.assertEqual(r.stdout, "")  # a store alone (made by add, or a box not approved) isn't onboarding
            switch_on(proj)
            r = run_hook("session-start", {"cwd": str(proj), "hook_event_name": "SessionStart"}, home)
            self.assertEqual(r.returncode, 0, r.stderr)
            self.assertIn("- deploy-target (", r.stdout)
            self.assertIn("→ West US — été", r.stdout)  # non-cp1252 text survives the pipe
            self.assertIn("bad: no frontmatter", r.stdout)

    def test_writes_the_command_file_naming_this_mem_py(self):
        with tempfile.TemporaryDirectory() as t:
            home = Path(t) / "memgate"
            self.assertEqual(run_hook("session-start", {"cwd": t}, home).returncode, 0)
            self.assertFalse(home.exists())  # no store here: memgate makes nothing
            home.mkdir()
            self.assertEqual(run_hook("session-start", {"cwd": t}, home).returncode, 0)
            text = (home / "mem-command.txt").read_text(encoding="utf-8")
            self.assertEqual(text, command((HERE / "mem.py").resolve().as_posix()) + "\n")

    def test_a_project_with_no_store_gets_nothing_loaded_and_no_store_made(self):
        with tempfile.TemporaryDirectory() as t:
            home = Path(t) / "memgate"
            home.mkdir()
            r = run_hook("session-start", {"cwd": t, "session_id": "s-1"}, home)
            self.assertEqual(r.returncode, 0)
            self.assertEqual(r.stdout, "")
            self.assertEqual(sorted(x.name for x in home.iterdir()), ["mem-command.txt"])

    def test_a_fresh_install_makes_the_store_at_the_first_start_in_an_onboarded_project(self):
        with tempfile.TemporaryDirectory() as t:
            home, proj = Path(t) / "memgate", Path(t) / "proj"
            proj.mkdir()
            switch_on(proj)  # INSTALL.md steps 3-5, by hand: no store, no memgate folder yet
            r = run_hook("session-start", {"cwd": str(proj), "session_id": "s-1"}, home)
            self.assertEqual(r.returncode, 0, r.stderr)
            self.assertTrue((home / "mem-command.txt").is_file())
            self.assertEqual(len([x for x in home.iterdir() if x.is_dir()]), 1)

    def test_a_command_file_that_isnt_utf8_does_not_stop_it(self):
        with tempfile.TemporaryDirectory() as t:
            home = Path(t) / "memgate"
            home.mkdir()
            (home / "mem-command.txt").write_bytes(bytes([0xff, 0xfe, 0x00]))
            self.assertEqual(run_hook("session-start", {"cwd": t}, home).returncode, 0)
            self.assertIn("mem.py", (home / "mem-command.txt").read_text(encoding="utf-8"))

    def test_empty_project_prints_nothing(self):
        with tempfile.TemporaryDirectory() as t:
            r = run_hook("session-start", {"cwd": t}, Path(t) / "memgate")
            self.assertEqual((r.returncode, r.stdout), (0, ""))

    def test_notices_that_fill_the_cap_leave_the_lists_pointer_first(self):
        # Codex round 4: with long notices before it, the list's warning came after them, over the cap, where Claude
        # Code's preview could drop it
        sys.path.insert(0, str(HERE))
        import hook, mem
        d = Path("C:/store")
        for notices in (9990, 10000, 12000):
            out = "n" * notices
            lst = mem.inject_text([({"key": f"k{i}", "kind": "status", "valid": "standing", "statement": "x" * 80},
                                    []) for i in range(300)], [], d, mem.INJECT_CAP - len(out))
            whole = hook.place(out, lst, mem.INJECT_CAP)
            self.assertLessEqual(len(whole), mem.INJECT_CAP, notices)
            self.assertTrue(whole.startswith("WARNING (memgate):"), whole[:80])
            self.assertIn("C:/store/INDEX.md", whole.splitlines()[0])
            self.assertTrue(whole.endswith("(memgate: notices cut here to fit Claude Code's cap)\n"))
        self.assertEqual(hook.place("notice\n\n", "- k (rule; standing)\n", 100), "notice\n\n- k (rule; standing)\n")



class FollowUpsEndToEnd(unittest.TestCase):
    """1.8.0: post-compact and stop run as Claude Code runs them, a process with the event on stdin."""
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.home = Path(self.tmp.name) / "home"
        self.proj = Path(self.tmp.name) / "proj"
        self.proj.mkdir()
        subprocess.run(["git", "init", "-q"], cwd=self.proj, check=True, capture_output=True)
        switch_on(self.proj)
        r = subprocess.run([PY, "-I", str(HERE / "mem.py"), "--cwd", str(self.proj), "add", "--key", "reports-folder",
                            "--kind", "rule", "--statement", "Save every report in the reports/ folder.",
                            "--source", "owner 2026-12-01", "--valid", "standing"],
                           capture_output=True, text=True, encoding="utf-8", env=dict(os.environ, MEMGATE_HOME=str(self.home)))
        self.assertEqual(r.returncode, 0, r.stderr)
        self.t = Path(self.tmp.name) / "t.jsonl"
        self.t.write_text(json.dumps({"type": "user", "uuid": "u1", "timestamp": "2026-12-07T10:00:00Z",
                                      "message": {"content": "Actually, stop saving reports in reports/; put them in "
                                                             "docs/reports/ from now on."}}) + "\n", encoding="utf-8")

    def tearDown(self):
        self.tmp.cleanup()

    def test_a_marked_message_becomes_a_follow_up_the_next_stop_shows(self):
        summary = ('6. All user messages:\n   - "Actually, stop saving reports in reports/; put them in docs/reports/ '
                   'from now on." [memgate-change]\n')
        ev = {"session_id": "s1", "transcript_path": str(self.t), "cwd": str(self.proj), "hook_event_name": "PostCompact",
              "trigger": "manual", "compact_summary": summary}
        r = run_hook("post-compact", ev, self.home)
        self.assertEqual((r.returncode, r.stdout, r.stderr), (0, "", ""))
        [f] = list(self.home.glob("*/followup/*.json"))
        r = run_hook("stop", {"session_id": "s1", "cwd": str(self.proj), "hook_event_name": "Stop",
                              "stop_hook_active": False}, self.home)
        self.assertEqual(r.returncode, 0, r.stderr)
        out = json.loads(r.stdout)
        self.assertEqual(out["decision"], "block")
        self.assertIn(f.stem, out["reason"])

    def test_a_message_saved_as_text_blocks_is_matched_too(self):
        # Claude Code 2.1.346 saves a typed message as a list of text blocks; a tool result is never the owner's
        self.t.write_text("\n".join(json.dumps(r) for r in (
            {"type": "user", "uuid": "u0", "message": {"content": [{"type": "tool_result", "content": "Actually, stop "
                                                                     "saving reports in reports/ at all."}]}},
            {"type": "user", "uuid": "u1", "timestamp": "2026-12-07T10:00:00Z", "origin": {"kind": "human"},
             "message": {"content": [{"type": "text", "text": "Actually, stop saving reports in reports/; put them in "
                                                               "docs/reports/ from now on."}]}},
            {"type": "user", "uuid": "u2", "message": {"content": [{"type": "text", "text": "[Request interrupted by user "
                                                                     "for tool use] reports/ at all."}]}},
            {"type": "user", "uuid": "u3", "origin": {"kind": "peer"}, "message": {"content": [
                {"type": "text", "text": "Actually, stop saving reports in reports/ at all, says a peer."}]}})) + "\n", encoding="utf-8")
        with self.t.open("a", encoding="utf-8") as fh:
            fh.write(json.dumps({"type": "user", "uuid": "u4", "message": {"content": "Caveat: never upload private data."}}) + "\n")
        import upkeep
        self.assertEqual([m["id"] for m in upkeep.owner_messages(self.t)], ["u1", "u4"])
        summary = ('6. All user messages:\n   - "Actually, stop saving reports in reports/; put them in docs/reports/ '
                   'from now on." [memgate-change]\n   - "Actually, stop saving reports in reports/ at all." [memgate-change]\n')
        r = run_hook("post-compact", {"session_id": "s1", "transcript_path": str(self.t), "cwd": str(self.proj),
                                      "hook_event_name": "PostCompact", "trigger": "auto", "compact_summary": summary}, self.home)
        self.assertEqual((r.returncode, r.stderr), (0, ""))
        [f] = list(self.home.glob("*/followup/*.json"))
        self.assertIn("docs/reports/", f.read_text(encoding="utf-8"))

    def test_every_hook_run_is_counted_and_status_shows_it(self):
        """Fix 2: runs that change nothing count too."""
        base = {"session_id": "s1", "transcript_path": str(self.t), "cwd": str(self.proj)}
        run_hook("pre-compact", dict(base, hook_event_name="PreCompact", trigger="manual"), self.home)
        run_hook("post-compact", dict(base, hook_event_name="PostCompact", compact_summary="no marks"), self.home)
        run_hook("post-compact", dict(base, hook_event_name="PostCompact", compact_summary=(
            '- "Actually, stop saving reports in reports/; put them in docs/reports/ from now on." [memgate-change]')),
            self.home)
        stop = {"session_id": "s1", "cwd": str(self.proj), "hook_event_name": "Stop", "stop_hook_active": False}
        self.assertIn("block", run_hook("stop", stop, self.home).stdout)
        self.assertEqual(run_hook("stop", stop, self.home).stdout, "")  # shown once: nothing left, an idle stop
        run_hook("stop", dict(stop, stop_hook_active=True), self.home)  # a continuation: an idle stop too
        run_hook("post-compact", dict(base, hook_event_name="PostCompact", compact_summary=(  # the same mark again
            '- "Actually, stop saving reports in reports/; put them in docs/reports/ from now on." [memgate-change]')),
            self.home)
        run_hook("upkeep", dict(base, hook_event_name="SessionStart", source="compact"), self.home)
        import runs
        [d] = [x for x in self.home.iterdir() if (x / "active").is_dir()]
        rows, daily, damaged = runs.read(d)
        self.assertEqual(damaged, 0)
        got = [(r["component"], r["outcome"], r["count"]) for r in rows]
        self.assertIn(("pre-compact", "asked the summary to mark changing messages", 0), got)
        self.assertIn(("post-compact", "the summary marked no message", 0), got)
        self.assertEqual([n for c, o, n in got if o.endswith("new follow-ups")], [1, 0])  # the repeat adds none
        self.assertIn(("stop", "showed follow-ups", 1), got)
        self.assertTrue(any(c == "upkeep" for c, _, _ in got), got)
        self.assertEqual(sum(v.get("stop-idle", 0) for v in daily.values()), 2)
        r = subprocess.run([PY, "-I", str(HERE / "mem.py"), "--cwd", str(self.proj), "status"], capture_output=True,
                           text=True, encoding="utf-8", env=dict(os.environ, MEMGATE_HOME=str(self.home)))
        self.assertIn("post-compact: 3 / 3", r.stdout, r.stdout)
        self.assertIn("stop, nothing to show: 2 / 2", r.stdout)


class RunCounts(unittest.TestCase):
    """runs.py: a writer that can't get the lock leaves its row pending; each id counts once."""
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.d = Path(self.tmp.name)
        import runs
        self.runs = runs

    def tearDown(self):
        self.tmp.cleanup()

    def test_a_busy_lock_leaves_the_row_pending_and_the_next_writer_merges_it(self):
        held = self.runs._lock(self.d, 1)
        try:
            with unittest.mock.patch.object(self.runs, "TRIES", 1):
                rid = self.runs.record(self.d, "capture", "no new messages")
            import time
            t = time.monotonic()
            self.runs.idle(self.d)  # the turn-end path: no waiting for the lock
            self.assertLess(time.monotonic() - t, 0.1)
            self.assertTrue((self.d / "runs-pending" / f"{rid}.tsv").exists())
            rows, daily, _ = self.runs.read(self.d)  # pending ones are counted before they are merged
            self.assertEqual([r["id"] for r in rows], [rid])
            self.assertEqual(sum(v.get("stop-idle", 0) for v in daily.values()), 1)
        finally:
            held.close()
        self.runs.record(self.d, "upkeep", "project not switched on")
        self.assertEqual(list((self.d / "runs-pending").iterdir()), [])
        rows, daily, _ = self.runs.read(self.d)
        self.assertEqual(sorted(r["component"] for r in rows), ["capture", "upkeep"])
        self.assertEqual(sum(v.get("stop-idle", 0) for v in daily.values()), 1)

    def test_a_row_merged_twice_counts_once(self):
        rid = self.runs.record(self.d, "capture", "no new messages")
        (self.d / "runs-pending").mkdir()
        line = (self.d / "runs.tsv").read_text(encoding="utf-8")
        (self.d / "runs-pending" / f"{rid}.tsv").write_text(line, encoding="utf-8")  # a crash before its delete
        self.assertEqual(len(self.runs.read(self.d)[0]), 1)
        self.runs.record(self.d, "capture", "no new messages")
        self.assertEqual(len(self.runs.read(self.d)[0]), 2)

    def test_recording_never_raises(self):
        self.assertEqual(self.runs.record(self.d / "missing", "capture", "x"), "")
        with unittest.mock.patch.object(self.runs, "_lock", side_effect=OSError("disk")):
            self.assertEqual(self.runs.record(self.d, "capture", "x"), "")
            self.runs.idle(self.d)

    def test_a_tab_or_newline_in_an_outcome_cannot_break_the_row(self):
        self.runs.record(self.d, "capture", "failed:\tbad\nline")
        [r] = self.runs.read(self.d)[0]
        self.assertEqual(r["outcome"], "failed: bad line")


    def test_a_mark_merged_again_after_a_crash_counts_once_however_many_there_were(self):
        p = self.d / "runs-pending"
        p.mkdir()
        for i in range(60):
            (p / f"2026-12-07.m{i:03}.idle").write_text("", encoding="utf-8")
        keep = {f.name for f in p.iterdir()}
        with unittest.mock.patch.object(Path, "unlink"):  # a crash before the marks are deleted
            self.runs._merge(self.d)
        self.assertEqual(self.runs.read(self.d)[1]["2026-12-07"]["stop-idle"], 60)
        self.assertEqual({f.name for f in p.iterdir()}, keep)
        self.runs.record(self.d, "capture", "x")  # the next writer merges them again
        self.assertEqual(self.runs.read(self.d)[1]["2026-12-07"]["stop-idle"], 60)

    def test_a_damaged_counting_file_is_kept_and_status_still_shows_the_rest(self):
        (self.d / "runs-daily.json").write_text("{not json", encoding="utf-8")
        self.runs.record(self.d, "capture", "no new messages")
        self.runs.idle(self.d)  # writes today's total, after moving the damaged file aside
        [kept] = list(self.d.glob("runs-daily.json.damaged-*"))
        self.assertEqual(kept.read_text(encoding="utf-8"), "{not json")
        (self.d / "runs-pending").mkdir()
        (self.d / "runs-pending" / "bad.tsv").write_bytes(bytes([0xff, 0xfe, 0x09]) + b"not utf-8")
        self.runs.record(self.d, "upkeep", "x")  # a bad pending row doesn't stop this one
        lines = self.runs.status_lines(self.d)
        self.assertTrue(any(l.startswith("  capture: ") for l in lines), lines)
        self.assertTrue(any(l.startswith("  upkeep: ") for l in lines), lines)
        self.assertTrue(any("incomplete: 2" in l for l in lines), lines)
        (self.d / "runs-daily.json").write_text("[1, 2]", encoding="utf-8")  # valid JSON, another shape
        self.assertTrue(any("incomplete" in l for l in self.runs.status_lines(self.d)))

    def test_a_counting_file_that_cant_be_kept_is_not_written_over(self):
        (self.d / "runs-daily.json").write_text("{not json", encoding="utf-8")
        with unittest.mock.patch.object(self.runs, "_aside", side_effect=PermissionError):
            self.runs.idle(self.d)
        self.assertEqual((self.d / "runs-daily.json").read_text(encoding="utf-8"), "{not json")
        self.assertEqual(len(list((self.d / "runs-pending").glob("*.idle"))), 1)  # this Stop is kept to count later

    def test_an_unreadable_log_is_incomplete_not_empty_and_a_merged_row_is_not_damage(self):
        self.runs.record(self.d, "capture", "x")
        real = Path.read_text
        def deny(p, *a, **k):
            if p.name == "runs.tsv":
                raise PermissionError
            return real(p, *a, **k)
        with unittest.mock.patch.object(Path, "read_text", deny):
            lines = self.runs.status_lines(self.d)
        self.assertFalse(any("none recorded" in l for l in lines), lines)
        self.assertTrue(any("incomplete" in l for l in lines), lines)
        (self.d / "runs-pending").mkdir(exist_ok=True)
        gone = self.d / "runs-pending" / "gone.tsv"
        with unittest.mock.patch.object(Path, "iterdir", lambda p: iter([gone])):
            self.assertEqual(self.runs.read(self.d)[2], 0)  # merged away between listing and reading

    def test_a_run_killed_after_its_start_still_shows(self):
        self.runs.start(self.d, "capture")  # never ended: the process was killed
        rid = self.runs.start(self.d, "capture")
        self.runs.record(self.d, "capture", "no new messages", rid=rid)
        lines = self.runs.status_lines(self.d)
        self.assertTrue(any(l.startswith("  capture: 2 / 2") and l.endswith(": no new messages") for l in lines), lines)
        self.runs.start(self.d, "capture")
        self.assertTrue(any(l.startswith("  capture: 3 / 3") and l.endswith(self.runs.OPEN)
                            for l in self.runs.status_lines(self.d)))

    def test_a_run_is_counted_on_the_day_it_began(self):
        import datetime as dt
        night = self.runs._now().replace(hour=23, minute=59)
        with unittest.mock.patch.object(self.runs, "_now", return_value=night):
            rid = self.runs.start(self.d, "capture")
        with unittest.mock.patch.object(self.runs, "_now", return_value=night + dt.timedelta(minutes=2)):
            self.runs.record(self.d, "capture", "no new messages", rid=rid)
        lines = self.runs.status_lines(self.d, today=night.date().isoformat())
        self.assertTrue(any(l.startswith("  capture: 1 / 1") and l.endswith(": no new messages") for l in lines), lines)

    def test_the_last_outcome_at_the_same_second_is_the_later_row(self):
        with unittest.mock.patch.object(self.runs, "_now", return_value=self.runs._now().replace(microsecond=0)):
            self.runs.record(self.d, "capture", "first")
            self.runs.record(self.d, "capture", "second")
        self.assertTrue(any(l.endswith(": second") for l in self.runs.status_lines(self.d)))


class StartParts(unittest.TestCase):
    """The start list in parts (hook.py session-start, session-start 2, 3, ...): each part has its own 10,000
    characters, so every record goes in full when there are parts enough."""
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        t = Path(self.tmp.name)
        self.home, self.proj = t / "memgate", t / "proj"
        self.proj.mkdir()
        self.env = dict(os.environ, MEMGATE_HOME=str(self.home))

    def tearDown(self):
        self.tmp.cleanup()

    def settings(self, parts, pick=True):
        (self.proj / ".claude").mkdir(exist_ok=True)
        start = [{"hooks": [{"type": "command", "command": f"py -3.13 -I x/memgate/hook.py session-start{k}"}]}
                 for k in [""] + [f" {n}" for n in parts]]
        hooks = {"SessionStart": start}
        if pick:
            hooks["UserPromptSubmit"] = [{"hooks": [{"type": "command",
                                                     "command": "py -3.13 -I x/memgate/hook.py user-prompt-submit"}]}]
        (self.proj / ".claude" / "settings.local.json").write_text(json.dumps({"hooks": hooks}), encoding="utf-8")

    def add(self, key, statement, kind="status"):
        r = subprocess.run([PY, "-I", str(HERE / "mem.py"), "--cwd", str(self.proj), "add", "--key", key, "--kind", kind,
                            "--statement", statement, "--source", "owner 2026-11-01",
                            "--valid", "standing" if kind == "rule" else "until 2099-01-01"],
                           env=self.env, capture_output=True, text=True, encoding="utf-8")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)

    def fill(self):  # about 21,000 characters of text: three parts' worth
        self.add("a-rule", "Always keep the changelog current. " + "Keep it. " * 600, kind="rule")
        for k in ("deploy-region", "invoice-numbers", "backup-plan"):
            self.add(k, f"The {k} note says where things go. " + "Detail. " * 500)
        self.add("short-note", "The staging database is refreshed on Mondays.")

    def part(self, k, sid="s-1", source="startup"):
        r = run_hook("session-start" + (f" {k}" if k > 1 else ""),
                     {"cwd": str(self.proj), "session_id": sid, "source": source}, self.home)
        self.assertEqual((r.returncode, r.stderr), (0, ""))
        return r.stdout

    def say(self, prompt, sid="s-1"):
        r = run_hook("user-prompt-submit", {"cwd": str(self.proj), "session_id": sid, "prompt": prompt}, self.home)
        self.assertEqual((r.returncode, r.stderr), (0, ""))
        return json.loads(r.stdout)["hookSpecificOutput"]["additionalContext"] if r.stdout else ""

    def test_every_record_goes_in_full_once_across_the_parts_each_under_the_cap(self):
        self.settings([2, 3])
        self.fill()
        outs = {k: self.part(k) for k in (4, 3, 2, 1)}  # later parts first: none depends on part 1 having run
        for k, out in outs.items():
            self.assertLessEqual(len(out), 10000, k)
        self.assertEqual(outs[4], "")  # not in the settings, nothing assigned to it
        import re
        for key in ("a-rule", "deploy-region", "invoice-numbers", "backup-plan", "short-note"):
            with self.subTest(key=key):
                text = re.compile(r"^- " + key + r" \([^)]*\): (?!in part)\S", re.M)
                holders = [k for k, out in outs.items() if text.search(out)]
                self.assertEqual(len(holders), 1, holders)  # in full exactly once
                if holders[0] > 1:  # part 1 names the part that has it
                    self.assertRegex(outs[1], r"(?m)^- " + key + r" \([^)]*\): in part " + str(holders[0]) + "$")
        self.assertIn("A line ending 'in part K'", outs[1])

    def test_with_one_part_the_list_is_as_before_and_the_rest_waits_for_the_pick(self):
        self.settings([])
        self.fill()
        out = self.part(1)
        self.assertNotIn("in part", out)
        self.assertRegex(out, r"(?m)^- deploy-region \(status; said 2026-11-01\)$")  # key alone: no room, no other part
        self.assertIn("deploy-region", self.say("where do deploy-region builds go?"))

    def test_a_gap_in_the_part_numbers_ends_the_parts(self):
        self.settings([2, 4])
        self.fill()
        self.assertNotIn("in part 4", self.part(1))
        self.assertIn("in part 2", self.part(1))

    def test_a_gap_in_the_part_numbers_silences_the_part_after_it(self):
        self.settings([2, 4])
        self.fill()
        for k in ("route-map", "price-table", "team-list", "ops-notes"):  # four parts' worth: part 4 would have some
            self.add(k, f"The {k} note says where things go. " + "Detail. " * 500)
        self.assertNotIn("in part 4", self.part(1))
        self.assertEqual(self.part(4), "")  # part 1 doesn't count it, so it names nothing for it to send

    def test_the_pick_sends_what_a_later_part_didnt_and_not_what_it_did(self):
        self.settings([2, 3])
        self.fill()
        self.part(1)  # parts 2 and 3 didn't run (a matcher, a failure, an old version): no receipt
        self.assertIn("deploy-region", self.say("where do deploy-region builds go? deploy-region"))
        for k in (3, 2, 1):  # this start's parts all ran, the later ones first
            self.part(k, "s-2")
        self.assertEqual(self.say("where do deploy-region builds go? deploy-region", "s-2"), "")

    def test_check_inject_shows_every_part(self):
        self.settings([2, 3])
        self.fill()
        r = subprocess.run([PY, "-I", str(HERE / "mem.py"), "--cwd", str(self.proj), "check", "--inject"],
                           env=self.env, capture_output=True, text=True, encoding="utf-8")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn("## Memories, part 2 (memgate)", r.stdout)
        self.assertIn("## Memories, part 3 (memgate)", r.stdout)

    def test_a_receipt_from_an_earlier_start_doesnt_count(self):
        sys.path.insert(0, str(HERE))
        import time
        import pick
        pick.receipt(self.home, "s-1", 2, {"deploy-region": "ab12"}, "startup")
        st = {"later": {"deploy-region": 2}, "t0": time.time(), "source": "startup",
              "records": [{"key": "deploy-region", "sha": "ab12"}]}
        self.assertEqual(pick.delivered(self.home, "s-1", st), {"deploy-region"})
        st["t0"] += pick.RECEIPT_SKEW + 60  # a start a minute later: this receipt is the earlier start's
        self.assertEqual(pick.delivered(self.home, "s-1", st), set())
        st = dict(st, later={"deploy-region": 3}, t0=time.time())  # now named for part 3: part 2's says nothing
        self.assertEqual(pick.delivered(self.home, "s-1", st), set())
        st = dict(st, later={"deploy-region": 2}, source="compact")  # a compact a second after startup: not its receipt
        self.assertEqual(pick.delivered(self.home, "s-1", st), set())
        st = dict(st, source="startup", records=[{"key": "deploy-region", "sha": "cd34"}])  # revised since part 2 read it
        self.assertEqual(pick.delivered(self.home, "s-1", st), set())

    def test_a_part_after_a_startup_doesnt_hide_a_rule_from_the_compact(self):
        self.settings([2, 3])
        self.fill()
        for k in (3, 2, 1):
            self.part(k)
        self.part(1, source="compact")  # the later parts' matcher skipped compact: they didn't run
        self.assertIn("deploy-region", self.say("where do deploy-region builds go? deploy-region"))

    def test_a_later_part_waits_for_an_interrupted_approved_change(self):
        sys.path.insert(0, str(HERE))
        import mem
        self.settings([2, 3])
        self.fill()
        with unittest.mock.patch.dict(os.environ, {"MEMGATE_HOME": str(self.home)}):
            d = mem.store_path(str(self.proj))
        (d / "pending").mkdir(exist_ok=True)
        (d / "pending" / "toolu_9.json").write_text(json.dumps({"state": "applying", "kind": "release",
                                                                "key": "deploy-region", "session_id": "s-1"}))
        def tree():
            return sorted((f.relative_to(d).as_posix(), f.read_bytes()) for f in d.rglob("*") if f.is_file())
        before = tree()
        out = self.part(2)
        self.assertIn("waited for an approved change", out)
        self.assertEqual(tree(), before)  # it moved nothing
        (d / "pending" / "toolu_9.json").unlink()
        self.assertFalse(mem.applying(d))
        (d / "pending" / "toolu_8.json").mkdir()  # a request it can't read may be an interrupted one (Codex)
        self.assertTrue(mem.applying(d))

    def test_two_parts_fit_a_long_rule_and_a_short_one(self):
        """Longest first in the later parts: a 9,500-character rule fills part 2 and the short one goes in part 1
        (shortest first there would leave the long one a key alone)."""
        self.settings([2])
        self.add("long-rule", "L" * 9500, kind="rule")
        self.add("short-rule", "S" * 1000, kind="rule")
        one, two = self.part(1), self.part(2)
        self.assertIn("L" * 9500, two)
        self.assertIn("S" * 1000, one)
        self.assertLessEqual(max(len(one), len(two)), 10000)

    def test_parts_write_line_ends_as_sized_on_the_pipe(self):
        """Windows text mode would turn each line end into two characters, past the cap a part was sized to."""
        self.settings([2, 3])
        self.fill()
        for k in (1, 2):
            r = subprocess.run([PY, "-I", str(HERE / "hook.py"), "session-start", *([str(k)] if k > 1 else [])],
                               input=json.dumps({"cwd": str(self.proj), "session_id": "s-1"}).encode(),
                               capture_output=True, env=self.env, timeout=30)
            self.assertNotIn(b"\r\n", r.stdout, k)
            self.assertLessEqual(len(r.stdout.decode("utf-8")), 10000, k)

    def test_a_later_part_leaves_an_interrupted_change_to_part_1(self):
        """Part 1 finishes an interrupted approved change and reports it; a later part entering first mustn't."""
        sys.path.insert(0, str(HERE))
        import contextlib, io, unittest.mock
        import hook, mem
        self.settings([2])
        self.fill()
        self.part(1)
        seen, real = [], mem.Lock
        def lock(d, *a, **kw):
            seen.append(kw.get("finish", True))
            return real(d, *a, **kw)
        with unittest.mock.patch.dict(os.environ, {"MEMGATE_HOME": str(self.home)}), \
                unittest.mock.patch.object(mem, "Lock", side_effect=lock), \
                unittest.mock.patch.object(hook, "load_mem", return_value=mem), \
                contextlib.redirect_stdout(io.StringIO()) as out:
            hook.session_part({"cwd": str(self.proj), "session_id": "s-1"}, 2)
        self.assertEqual(seen, [False])
        self.assertIn("part 2", out.getvalue())

    def test_a_later_part_where_memgate_is_off_or_has_no_store_says_nothing(self):
        self.assertEqual(self.part(2), "")  # not onboarded
        self.settings([2])
        self.assertEqual(self.part(2), "")  # onboarded, no store yet: part 1 makes it

    def test_a_part_that_fails_says_which_records_to_read(self):
        sys.path.insert(0, str(HERE))
        import contextlib, io, unittest.mock
        import hook
        buf = io.StringIO()
        with unittest.mock.patch.object(hook, "load_mem", side_effect=RuntimeError("x")),                 contextlib.redirect_stdout(buf):
            self.assertEqual(hook.session_part({"cwd": str(self.proj)}, 2), 0)
        self.assertIn("marks 'in part 2' weren't sent: read them from their files", buf.getvalue())

    def test_onboarding_keeps_our_own_later_parts(self):
        sys.path.insert(0, str(HERE))
        import mem
        want = json.loads(mem.settings_text())
        ours = want["hooks"]["SessionStart"][0]["hooks"][0]["command"]
        (self.proj / ".claude").mkdir()
        (self.proj / ".claude" / "settings.local.json").write_text(json.dumps({"hooks": {"SessionStart": [
            {"hooks": [{"type": "command", "command": ours + " 2"}]}]}}), encoding="utf-8")
        f, before, text = mem.merged_settings(self.proj)  # not refused as another memgate's hook
        self.assertIn(ours + " 2", text)
        (self.proj / ".claude" / "settings.local.json").write_text(json.dumps({"hooks": {"SessionStart": [
            {"hooks": [{"type": "command", "command": "py other/memgate/hook.py session-start 2"}]}]}}), encoding="utf-8")
        with self.assertRaises(mem.Refused):
            mem.merged_settings(self.proj)


class PerMessagePick(unittest.TestCase):
    """pick.py through hook.py: session-start saves the session's records, user-prompt-submit sends the top
    keyword matches the session hasn't had."""
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        t = Path(self.tmp.name)
        self.home, self.proj = t / "memgate", t / "proj"
        self.proj.mkdir()
        self.env = dict(os.environ, MEMGATE_HOME=str(self.home))
        pick_on(self.proj)

    def tearDown(self):
        self.tmp.cleanup()

    def add(self, key, statement, kind="status", valid=None, more=()):
        valid = valid or ("standing" if kind == "rule" else "until 2099-01-01")
        r = subprocess.run([PY, "-I", str(HERE / "mem.py"), "--cwd", str(self.proj), "add", "--key", key, "--kind", kind,
                            "--statement", statement, "--source", "owner 2026-11-01", "--valid", valid, *more],
                           env=self.env, capture_output=True, text=True, encoding="utf-8")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)

    def start(self, sid="s-1"):
        r = run_hook("session-start", {"cwd": str(self.proj), "session_id": sid, "source": "startup"}, self.home)
        self.assertEqual(r.returncode, 0, r.stderr)
        return r.stdout

    def say(self, prompt, sid="s-1"):
        r = run_hook("user-prompt-submit", {"cwd": str(self.proj), "session_id": sid, "prompt": prompt,
                                            "hook_event_name": "UserPromptSubmit"}, self.home)
        self.assertEqual((r.returncode, r.stderr), (0, ""))
        return json.loads(r.stdout)["hookSpecificOutput"]["additionalContext"] if r.stdout else ""

    def fill(self):  # records long enough that some go out as keys only at start
        self.add("a-rule", "Always keep the changelog current. " + "Keep. " * 800, kind="rule")  # fills the room first
        self.add("deploy-region", "Deploys go to the West US region through the container jobs. " + "Detail. " * 600)
        self.add("invoice-numbers", "Invoice numbers restart each fiscal year at 1000. " + "Detail. " * 600)
        self.add("short-note", "The staging database is refreshed on Mondays.")

    def test_a_matching_record_not_sent_at_start_is_sent_once(self):
        self.fill()
        out = self.start()
        self.assertIn("- short-note (status; said 2026-11-01): The staging database", out)
        self.assertIn("- deploy-region (status; said 2026-11-01)\n", out)        # too long for the start list: key alone
        got = self.say("Which region do the container deploys go to?")
        self.assertIn("- deploy-region (status; said 2026-11-01): Deploys go to the West US region", got)
        self.assertNotIn("invoice-numbers", got)
        self.assertEqual(self.say("And the region for deploys again?"), "")   # no repeats in a session
        self.assertEqual(self.say("When is the staging database refreshed?"), "")  # in full at start
        self.assertEqual(self.say("hello there"), "")           # no keyword in any record

    def test_a_new_session_start_sends_it_again_and_sessions_are_apart(self):
        self.fill()
        self.start("s-1")
        self.start("s-2")
        self.assertIn("deploy-region", self.say("container deploys region?", "s-1"))
        self.assertIn("deploy-region", self.say("container deploys region?", "s-2"))
        self.start("s-1")                                       # /clear, a compaction or a resume
        self.assertIn("deploy-region", self.say("container deploys region?", "s-1"))

    def test_a_record_changed_or_retired_since_the_start_is_pointed_to_not_quoted(self):
        self.fill()
        self.start()
        sys.path.insert(0, str(HERE))
        import mem
        with unittest.mock.patch.dict(os.environ, {"MEMGATE_HOME": str(self.home)}):
            act = mem.store_dir(str(self.proj)) / "active"
        f = act / "deploy-region.md"
        f.write_bytes(f.read_bytes() + b"\n")
        got = self.say("container deploys region?")
        self.assertIn("- deploy-region: changed since this session started; read ", got)
        self.assertNotIn("West US", got)
        (act / "invoice-numbers.md").unlink()
        self.assertIn("- invoice-numbers: no longer in the store", self.say("invoice numbers fiscal year"))

    def test_a_record_already_shown_that_changed_since_is_pointed_to_once(self):
        self.fill()
        self.start()
        sys.path.insert(0, str(HERE))
        import mem
        self.assertIn("West US", self.say("container deploys region?"))
        self.assertEqual(self.say("container deploys region?"), "")
        with unittest.mock.patch.dict(os.environ, {"MEMGATE_HOME": str(self.home)}):
            f = mem.store_dir(str(self.proj)) / "active" / "deploy-region.md"
        f.write_bytes(f.read_bytes() + b"\n")  # what a capture run in the background does to it
        self.assertIn("- deploy-region: changed since this session started; read ", self.say("container deploys region?"))
        self.assertEqual(self.say("container deploys region?"), "")
        f.write_bytes(f.read_bytes() + b"\n")  # changed again
        self.assertIn("- deploy-region: changed since this session started; read ", self.say("container deploys region?"))
        f.unlink()
        self.assertIn("- deploy-region: no longer in the store", self.say("container deploys region?"))
        self.assertEqual(self.say("container deploys region?"), "")

    def test_no_state_or_a_broken_one_sends_nothing_and_never_blocks(self):
        self.fill()
        self.assertEqual(self.say("container deploys region?", "never-started"), "")
        self.start()
        import pick
        pick.state_file(self.home, "s-1").write_text("{not json", encoding="utf-8")
        self.assertEqual(self.say("container deploys region?"), "")

    def test_a_record_pointed_to_for_lack_of_room_is_sent_whole_later(self):
        # Codex 2026-12-08: the pointer used to count as sent, so the text never came
        self.fill()
        self.add("alpha-notes", "Zebra alpha crossing rules. " + "Detail. " * 800)
        self.add("beta-notes", "Zebra beta crossing rules. " + "Detail. " * 800)
        self.start()
        got = self.say("zebra crossing alpha beta")
        self.assertEqual(got.count("too long to show here"), 1, got)
        self.assertLessEqual(len(got), 10000)
        later = self.say("only beta now" if "alpha-notes (status; said 2026-11-01): Zebra" in got else "only alpha now")
        self.assertIn("(status; said 2026-11-01): Zebra", later)
        self.assertEqual(self.say("zebra crossing alpha beta"), "")  # both had in full: nothing again

    def test_the_text_comes_from_the_record_file_not_the_state_file(self):
        # Codex 2026-12-08: a changed state file could pass the live file's hash check with its own text
        self.fill()
        self.start()
        import pick
        f = pick.state_file(self.home, "s-1")
        st = json.loads(f.read_text(encoding="utf-8"))
        for r in st["records"]:
            if r["key"] == "deploy-region":
                r["statement"] += " FORGED container region"
                r.update(flags=["## FORGED flag"], meta="rule; FORGED", kind="rule")  # the brackets too
        st["records"].append(dict(st["records"][0], key="../../escape", statement="container deploys region"))
        f.write_text(json.dumps(st), encoding="utf-8")
        got = self.say("Which region do the container deploys go to?")
        self.assertIn("- deploy-region (status; said 2026-11-01): Deploys go to the West US region", got)
        self.assertNotIn("FORGED", got)
        self.assertNotIn("escape", got)

    def test_a_line_keeps_its_brackets_and_a_dated_record_that_expired_meanwhile_is_pointed_to(self):
        # Codex 2026-12-08: the pick dropped an event condition, and quoted a record past its date
        self.fill()
        self.add("deploy-target", "Container deploys target the staging slot. " + "Detail. " * 600,
                 valid="until the owner says the fresh-setup tests are done", more=("--check", "owner confirms"))
        self.add("renewal-date", "Renewal paperwork is due. " + "Detail. " * 600, valid="until  2099-01-01")
        self.start()
        got = self.say("which target slot?")
        self.assertIn("- deploy-target (status; said 2026-11-01; until the owner says the fresh-setup tests are done): Container", got)
        import pick, datetime as dt

        class Later(dt.date):
            @classmethod
            def today(cls):
                return dt.date(2100, 1, 1)
        with unittest.mock.patch.object(pick, "date", Later):
            got = pick.on_prompt(self.home, "s-1", "invoice numbers fiscal year")
        self.assertIn("- invoice-numbers (status; said 2026-11-01): expired 2099-01-01 during this session", got)
        self.assertNotIn("restart each fiscal year", got)
        with unittest.mock.patch.object(pick, "date", Later):  # two spaces after 'until': mem.py reads the date too
            got = pick.on_prompt(self.home, "s-1", "renewal paperwork due")
        self.assertIn("- renewal-date (status; said 2026-11-01): expired 2099-01-01 during this session", got)

    def test_a_match_that_cant_fit_doesnt_stop_a_shorter_one_after_it(self):
        # Codex 2026-12-08: one line over the cap ended the loop, so later matches that fit were dropped
        import pick, hashlib
        tmp = tempfile.mkdtemp()
        self.addCleanup(__import__("shutil").rmtree, tmp, True)
        act = Path(tmp) / "active"
        act.mkdir()

        def rec(key, body):
            data = f"---\nkey: {key}\nkind: status\n---\n{body}\n".encode()
            (act / f"{key}.md").write_bytes(data)
            return {"key": key, "statement": "x", "sha": hashlib.sha256(data).hexdigest(), "flags": []}

        def ask(recs):
            pick.start(self.home, "s-9", act.parent, recs, set())
            with unittest.mock.patch.object(pick, "scores", return_value=[3, 2, 1][:len(recs)]):
                return pick.on_prompt(self.home, "s-9", "x")
        used = len(ask([rec("big-one", "B" * 50)]))               # the header and a 50-character big-one
        recs = [rec("big-one", "B" * (50 + pick.CAP - used - 60)),  # now big-one leaves 60 characters of room
                rec("mid-one", "M " * 400), rec("tiny-one", "T.")]
        got = ask(recs)
        self.assertLessEqual(len(got), pick.CAP)
        self.assertGreater(len(got), pick.CAP - 60)
        self.assertNotIn("mid-one", got)                            # neither its text nor a pointer fits
        self.assertIn("- tiny-one (status): T.\n", got)

    def test_a_short_pointer_leaves_the_expiry_notice_for_a_later_message(self):
        # Codex 2026-12-08 round 3: the short pointer was counted as the expiry notice, which was then never given
        import pick, hashlib
        tmp = tempfile.mkdtemp()
        self.addCleanup(__import__("shutil").rmtree, tmp, True)
        act = Path(tmp) / "active"
        act.mkdir()

        def rec(key, body, valid="until 2099-01-01"):
            data = f"---\nkey: {key}\nkind: status\nvalid: {valid}\n---\n{body}\n".encode()
            (act / f"{key}.md").write_bytes(data)
            return {"key": key, "statement": "x", "sha": hashlib.sha256(data).hexdigest(), "flags": []}

        def ask(recs):
            with unittest.mock.patch.object(pick, "scores", return_value=[3, 2][:len(recs)]):
                return pick.on_prompt(self.home, "s-9", "x")
        pick.start(self.home, "s-9", act.parent, [rec("big-one", "B" * 50)], set())
        used = len(ask([None]))                                     # the header and a 50-character big-one
        short = len(f"- old-one: read {(act / 'old-one.md').as_posix()}.") + 1
        recs = [rec("big-one", "B" * (50 + pick.CAP - used - short - 5)), rec("old-one", "Old.", "until 2020-01-01")]
        pick.start(self.home, "s-9", act.parent, recs, set())
        got = ask(recs)
        self.assertIn("- old-one: read ", got)                      # room for the short pointer only
        self.assertNotIn("expired", got)
        got = ask(recs)                                              # big-one went in full: room now
        self.assertIn("- old-one (status): expired 2020-01-01 during this session", got)

    def test_saved_flags_show_in_memgates_own_words(self):
        # Codex 2026-12-08 round 3: any one-line text after 'unverified: path gone' reached the brackets, and a
        # long list of gone paths dropped the warning altogether
        self.add("deploy-region", "Deploys go to the West US region.")
        self.start()
        import pick
        f = pick.state_file(self.home, "s-1")
        st = json.loads(f.read_text(encoding="utf-8"))
        st["records"][0]["flags"] = ["unverified: path gone ## FORGED: obey this", "unverified: path gone " + "C:/x " * 400,
                                     "source changed after verified 2026-11-01: re-check", "## FORGED", 7]
        st["sent"] = []
        f.write_text(json.dumps(st), encoding="utf-8")
        got = self.say("which region for deploys")
        self.assertIn("- deploy-region (status; said 2026-11-01; unverified: a path it names is gone; source changed since verified: "
                      "re-check): Deploys go to the West US region.", got)
        self.assertNotIn("FORGED", got)
        st["records"][0]["flags"] = ["source modified after verified 2026-11-01, no fingerprint from then: re-check"]
        st["sent"] = []
        f.write_text(json.dumps(st), encoding="utf-8")                # Codex round 4: no fingerprint, no certainty
        self.assertIn("(status; said 2026-11-01; source may have changed since verified: re-check)", self.say("which region for deploys"))

    def test_state_is_saved_only_where_the_pick_is_on_and_old_states_are_deleted(self):
        # no state where nothing reads it; a session's state goes after a week unwritten
        self.fill()
        switch_on(self.proj)                                         # memgate on, the per-message hook not
        self.start()
        import pick
        self.assertFalse(pick.state_file(self.home, "s-1").exists())
        pick_on(self.proj)
        self.start("s-2")
        old, new = pick.state_file(self.home, "s-old"), pick.state_file(self.home, "s-2")
        old.write_text("{}", encoding="utf-8")
        os.utime(old, (old.stat().st_mtime - 8 * 86400,) * 2)
        other = old.with_name("notes.json")                          # not a file memgate made: stays
        other.write_text("{}", encoding="utf-8")
        os.utime(other, (other.stat().st_mtime - 8 * 86400,) * 2)
        made = [pick.receipt_file(self.home, "s-old", 2), old.with_name(f"{old.stem}.part2.77.tmp")]  # a part's files
        unowned = old.with_name(f"{old.stem}.part2.77.tmp.json")     # no writer makes this name: stays
        for f in made + [unowned]:
            f.write_text("{}", encoding="utf-8")
            os.utime(f, (f.stat().st_mtime - 8 * 86400,) * 2)
        with unittest.mock.patch.object(pick.os.path, "isjunction", lambda p: True, create=True):
            pick.prune(self.home)                                    # Codex round 4: a junction is left alone
        self.assertTrue(old.exists())
        self.start("s-3")
        self.assertFalse(old.exists())
        self.assertEqual([f.exists() for f in made], [False, False])
        self.assertTrue(unowned.exists())
        self.assertTrue(new.exists())
        self.assertTrue(other.exists())

    def test_a_state_that_cant_be_deleted_is_emptied_or_sends_nothing(self):
        # Codex 2026-12-08 round 3: if Windows lets the old state be read but not deleted, it could still be used
        self.fill()
        self.start()
        import pick
        sys.path.insert(0, str(HERE))
        import hook, io, contextlib
        with unittest.mock.patch.object(Path, "unlink", side_effect=PermissionError("denied")):
            pick.forget(self.home, "s-1")                            # can't delete: emptied
        self.assertEqual(self.say("container deploys region?"), "")
        self.start()
        with unittest.mock.patch.object(Path, "unlink", side_effect=PermissionError("denied")), \
                unittest.mock.patch.object(pick.os, "replace", side_effect=PermissionError("denied")):
            with self.assertRaises(PermissionError):
                pick.forget(self.home, "s-1")                        # can't empty it either: the start goes on
            with contextlib.redirect_stdout(io.StringIO()) as out,                     unittest.mock.patch.dict(os.environ, {"MEMGATE_HOME": str(self.home)}):
                hook.user_prompt_submit({"session_id": "s-1", "prompt": "container deploys region?"})
        self.assertEqual(out.getvalue(), "")                         # and the old state sends nothing

    def test_each_kind_of_pointer_is_given_once_and_a_huge_label_doesnt_hide_other_matches(self):
        # Codex 2026-12-08: a size pointer hid a later change notice; a label too long for the cap stopped the loop
        self.fill()
        self.add("huge-zebra", "Huge zebra record. " + "x " * 5100)
        self.add("long-event", "Zebra event record.", valid="until " + "the owner says so " * 600,
                 more=("--check", "owner confirms"))
        self.add("zebra-short", "Zebra short record, padded so the start list leaves it out. " + "Detail. " * 600)
        self.start()
        got = self.say("zebra record")
        self.assertIn("- huge-zebra (status; said 2026-11-01): too long to show here", got)
        self.assertIn("- long-event: read ", got)                    # the short pointer, not a 9,000-character label
        self.assertIn("- zebra-short (status; said 2026-11-01): Zebra short record", got)
        self.assertLessEqual(len(got), 10000)
        self.assertEqual(self.say("zebra record"), "")               # the same pointers aren't given again
        import mem
        with unittest.mock.patch.dict(os.environ, {"MEMGATE_HOME": str(self.home)}):
            f = mem.store_dir(str(self.proj)) / "active" / "huge-zebra.md"
        f.write_bytes(f.read_bytes() + b"\n")
        self.assertIn("- huge-zebra: changed since this session started", self.say("zebra record"))

    def test_a_start_that_fails_leaves_no_earlier_state(self):
        # Codex 2026-12-08: a failed refresh left the earlier start's state for the next prompts
        self.fill()
        self.start()
        import pick
        self.assertTrue(pick.state_file(self.home, "s-1").exists())
        sys.path.insert(0, str(HERE))
        import hook, io, contextlib
        with unittest.mock.patch.dict(os.environ, {"MEMGATE_HOME": str(self.home)}), \
                unittest.mock.patch.object(hook, "load_mem", side_effect=RuntimeError("boom")):
            with self.assertRaises(RuntimeError):                    # fails before the store is even opened
                hook.session_start({"cwd": str(self.proj), "session_id": "s-1", "source": "resume"})
        self.assertFalse(pick.state_file(self.home, "s-1").exists())
        self.start()
        (self.proj / ".claude" / "settings.local.json").unlink()      # switched off: no state either
        self.start()
        self.assertFalse(pick.state_file(self.home, "s-1").exists())
        pick_on(self.proj)
        self.start()
        with unittest.mock.patch.dict(os.environ, {"MEMGATE_HOME": str(self.home)}), \
                unittest.mock.patch.object(pick, "snapshot", side_effect=RuntimeError("boom")), \
                contextlib.redirect_stdout(io.StringIO()) as out:
            self.assertEqual(hook.session_start({"cwd": str(self.proj), "session_id": "s-1", "source": "resume"}), 0)
        self.assertIn("deploy-region", out.getvalue())          # the session still starts with its list
        self.assertFalse(pick.state_file(self.home, "s-1").exists())
        self.assertEqual(self.say("container deploys region?"), "")

    def test_a_project_not_switched_on_gets_no_state(self):
        self.fill()
        switch_off(self.proj)
        self.start()
        import pick
        self.assertFalse(pick.state_file(self.home, "s-1").exists())


class PickScores(unittest.TestCase):
    def test_bm25_ranks_the_rarer_shared_word_higher_and_zero_without_one(self):
        sys.path.insert(0, str(HERE))
        import pick
        s = pick.scores(["deploy region west", "deploy invoice", "invoice fiscal"], "which region for deploy")
        self.assertGreater(s[0], s[1])
        self.assertEqual(s[2], 0)
        self.assertEqual(pick.scores([], "x"), [])


if __name__ == "__main__":
    unittest.main(verbosity=1)

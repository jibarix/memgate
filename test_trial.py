"""py -3.13 -m unittest test_trial.py: skills/try-memgate/trial.py from plan to result, with no model called."""
import contextlib
import io
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import tempfile
import unittest
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent / "skills" / "try-memgate"))
import trial

Q = {"prompt": "x", "points": ["y"], "trap": ""}

class Trial(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.addCleanup(tmp.cleanup)
        base = Path(tmp.name).resolve()
        self.top, self.w, cfg = base / "proj", base / "work", base / "cfg"
        self.top.mkdir()
        who = {f"GIT_{r}_{k}": v for r in ("AUTHOR", "COMMITTER") for k, v in (("NAME", "t"), ("EMAIL", "t@example.com"),
                                                                            ("DATE", "2026-01-01T00:00:00Z"))}
        env = mock.patch.dict(os.environ, {**who, "CLAUDE_CONFIG_DIR": str(cfg)})
        env.start()
        self.addCleanup(env.stop)
        (self.top / "a.txt").write_text("old\n")
        (self.top / ".claude").mkdir()
        (self.top / ".claude" / "settings.json").write_text('{"hooks": {}}')
        for a in (["init", "-q", "-b", "main"], ["add", "-A"], ["commit", "-qm", "one"]):
            subprocess.run(["git", "-C", str(self.top), *a], check=True, capture_output=True)
        (self.top / "a.txt").write_text("new, not committed\n")
        self.logs = trial.messages.folder(self.top)
        self.notes = self.logs / "memory"
        self.notes.mkdir(parents=True)
        self.rows, self.n = [], 0
        for i in range(10):  # two sittings: the pause is before the eighth message
            t = f"2026-01-{2 if i < 7 else 9:02}T10:{i:02}:00Z"
            self.row(t, "user", f"Always answer request number {i} in French please")
            self.row(t, "assistant", [{"type": "text", "text": f"Done with number {i}"}])
        self.tool("2026-01-02T11:00:00Z", "Write", {"file_path": str(self.notes / "lang.md"), "content": "French"})
        self.tool("2026-01-09T11:00:00Z", "Edit", {"file_path": str(self.notes / "lang.md"), "old_string": "French",
                                                   "new_string": "Spanish"})
        self.write("s1")
        (self.notes / "lang.md").write_text("Spanish")

    def write(self, name):
        (self.logs / f"{name}.jsonl").write_text("\n".join(map(json.dumps, self.rows)) + "\n", encoding="utf-8")

    def row(self, t, kind, content):
        self.n += 1
        self.rows.append({"type": kind, "uuid": f"u{self.n}", "timestamp": t, "cwd": str(self.top), "sessionId": "s1",
                          "entrypoint": "cli", "message": {"role": kind, "content": content}})

    def tool(self, t, name, given):
        self.row(t, "assistant", [{"type": "tool_use", "id": f"t{self.n}", "name": name, "input": given}])

    def go(self, *a):
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = trial.main([str(x) for x in a])
        return code, out.getvalue() + err.getvalue()

    def plan(self, *more):
        return self.go("plan", "--cwd", self.top, "--work", self.w, *more)

    def test_plan_splits_at_the_longest_pause_and_sends_nothing(self):
        with mock.patch.object(trial, "ask", side_effect=AssertionError("called")):
            code, out = self.plan()
        self.assertEqual(code, 0, out)
        p = trial.load(self.w / "plan.json")
        self.assertEqual((p["cutoff"], p["before"], p["after"]), ("2026-01-09T10:07:00Z", 7, 3))
        self.assertEqual(p["arms"], ["memgate", "claude", "none"])
        self.assertIn("Estimated use: $", out)

    def test_a_longer_history_costs_more_and_the_limit_holds_before_memgate_reads_it(self):
        self.plan()
        p = trial.load(self.w / "plan.json")
        self.assertGreater(p["chars"]["memgate's memory"], 300)
        p["chars"]["memgate's memory"] = 1_900_000  # about a real run: 1,204 messages, $11.26
        self.assertAlmostEqual(trial.estimate(p)["memgate's memory"], 11.06, places=2)
        with mock.patch.object(trial.subprocess, "run", side_effect=AssertionError("sent")), self.assertRaises(trial.Stop):
            trial.build(self.w, p, trial.Money(self.w, 12))

    def test_claudes_notes_keep_a_list_when_the_old_one_is_lost(self):
        (self.notes / "MEMORY.md").write_text("- [new](new.md)")
        (self.notes / "lang.md").write_text("Spanish")
        out, gaps = trial.notes_at(self.top, "2026-01-05T00:00:00Z")
        self.assertEqual(out["MEMORY.md"], "- [lang](lang.md)\n")
        self.assertTrue(any("was made again" in g for g in gaps), gaps)

    def test_plan_refuses_a_folder_inside_the_project(self):
        code, out = self.go("plan", "--cwd", self.top, "--work", self.top / "x")
        self.assertEqual(code, 1)
        self.assertIn("must be outside the project", out)

    def test_copies_hold_the_project_and_notes_as_they_were_and_leave_out_skipped_conversations(self):
        self.rows = []
        self.row("2026-01-03T10:00:00Z", "user", "What is the client called again, please?")
        self.row("2026-01-03T10:01:00Z", "assistant", [{"type": "text", "text": "The client is SECRET Ltd"}])
        self.row("2026-01-03T10:02:00Z", "user", "Never write their name in a file")
        self.tool("2026-01-03T10:03:00Z", "Write", {"file_path": str(self.notes / "client.md"), "content": "Secret Ltd"})
        self.write("s2")
        self.plan("--skip", "secret")
        before = {f: f.read_bytes() for f in self.top.rglob("*") if f.is_file()}
        p = trial.load(self.w / "plan.json")
        with contextlib.redirect_stdout(io.StringIO()):
            trial.prepare(self.w, p)
        copy = self.w / "memgate" / "proj"
        self.assertEqual((copy / "a.txt").read_text(), "old\n")
        self.assertFalse((self.w / "plain" / "proj" / ".claude" / "settings.json").exists())
        self.assertIn("session-start", (copy / ".claude" / "settings.json").read_text())
        self.assertEqual((self.w / "notes" / "lang.md").read_text(), "French")
        with mock.patch.dict(os.environ, {"CLAUDE_CONFIG_DIR": str(self.w / "home" / ".claude")}):
            got = trial.messages.read(copy)["messages"]
        self.assertEqual(len(got), 7)
        self.assertNotIn("Never write their name", json.dumps(got))  # said in the conversation that named it
        self.assertEqual(sorted(f.name for f in (self.w / "notes").iterdir()), ["MEMORY.md", "lang.md"])
        self.assertEqual((self.w / "notes" / "MEMORY.md").read_text(), "- [lang](lang.md)\n")
        self.assertEqual(before, {f: f.read_bytes() for f in self.top.rglob("*") if f.is_file()})

    def test_a_skipped_note_is_found_by_the_start_of_its_text(self):
        with mock.patch.object(trial, "notes_at", lambda *a: ({"x.md": "Secret Ltd", "MEMORY.md": "- [x](x.md)\n"}, [])):
            self.assertEqual(trial.notes_kept(self.top, "", "^secret"), ({}, []))

    def test_the_notes_folder_is_the_repositorys_or_the_one_the_settings_name(self):
        tree = self.w.parent / "tree"
        subprocess.run(["git", "-C", str(self.top), "worktree", "add", "-q", "--detach", str(tree)], check=True)
        self.assertEqual(trial.notes_folder(tree.resolve()), trial.notes_folder(self.top.resolve()))
        (tree / ".claude").mkdir(exist_ok=True)
        (tree / ".claude" / "settings.local.json").write_text(json.dumps({"autoMemoryDirectory": str(self.w)}))
        self.assertEqual(trial.notes_folder(tree), (self.w, True))

    def test_six_repeated_calls_at_once_pass_the_amount_by_little(self):
        self.w.mkdir(exist_ok=True)
        m = trial.Money(self.w, 100)
        for i in range(6):
            for _ in range(3):
                m.used(0.2 if m.hold(0.2, f"a{i}") else 0, f"a{i}", 0.2)
        m.most = trial.spent(self.w) + 2.2
        before = trial.spent(self.w)
        self.assertLess(before + sum(m.hold(0.2, f"a{i}") for i in range(6)), m.most + 3.01)  # as SKILL.md says

    def test_a_question_needs_its_quote_in_a_message_before_the_cutoff(self):
        said = {"P0": {"text": "Never push on Fridays, ask me first, please", "prev": ""},
                "P1": {"text": "ask me first", "prev": "Shall I never push"}}
        case = {"prompt": "x", "key": [{"point": "p", "ids": ["P0"], "words": "push on fridays, ask me ... first, please"}]}
        self.assertTrue(trial.proved(case, said))
        for change in ({"ids": ["Q0"]}, {"ids": []}, {"words": "never push on mondays"}, {"words": ""}, {"words": "ask me"},
                       {"words": "never push on ... ask me first"}, {"ids": 1}, {"ids": [["P0"]]},
                       {"ids": ["P1"], "words": "never push ask me first"}):
            self.assertFalse(trial.proved({**case, "key": [{**case["key"][0], **change}]}, said), change)
        for key in ("x", {"point": "p"}, ["x"]):
            self.assertFalse(trial.proved({**case, "key": key}, said), key)

    def test_a_call_cut_off_counts_as_the_whole_amount_set_aside(self):
        self.w.mkdir()
        trial.Money(self.w, 5).hold(3, "answer")  # and the process is killed here
        self.assertEqual(trial.spent(self.w), 3)
        with self.assertRaises(trial.Stop):
            trial.Money(self.w, 7).hold(3, "answer")
        self.assertEqual(trial.spent(self.w), 5)  # the next run counts it as the most it could use
        with mock.patch.object(trial.subprocess, "run", side_effect=subprocess.TimeoutExpired("claude", 1)):
            trial.ask(self.w, {"model": ""}, trial.Money(self.w, 30), "grading", 2, "x", self.w, {})
        self.assertEqual(trial.spent(self.w), 11)

    def test_a_call_carries_its_own_limit(self):
        self.w.mkdir()
        done = subprocess.CompletedProcess([], 0, json.dumps({"type": "result", "result": "x", "total_cost_usd": 0.25},
                                                                  separators=(",", ":")).encode(), b"")
        with mock.patch.object(trial.subprocess, "run", return_value=done) as run:
            for most, cap in ((9, "6.00"), (30, "12.00"), (4, "3.50")):  # three times what is expected, more when repeated, or what is left
                trial.ask(self.w, {"model": ""}, trial.Money(self.w, most), "answer", 2, "x", self.w, {})
                cmd = run.call_args.args[0]
                self.assertEqual(cmd[cmd.index("--max-budget-usd") + 1], cap)
        self.assertEqual(trial.spent(self.w), 0.75)

    def test_building_the_memory_starts_no_call_once_its_amount_is_used(self):
        """The real `build` command, with a stand-in for Claude Code that says each call cost 0.6 dollars."""
        import capture
        self.plan()
        p = trial.load(self.w / "plan.json")
        with contextlib.redirect_stdout(io.StringIO()):
            trial.prepare(self.w, p)
        seen = []

        def run(cmd, *a, **k):
            seen.append(cmd[cmd.index("--max-budget-usd") + 1])
            return subprocess.CompletedProcess(cmd, 0, json.dumps(
                {"type": "result", "result": "not the JSON asked for", "total_cost_usd": 0.6, "modelUsage": {}}).encode(), b"")
        real = subprocess.run
        with mock.patch.dict(os.environ, {"MEMGATE_HOME": str(self.w / "store")}), mock.patch.object(Path, "home", Path.home), \
                mock.patch.object(capture.shutil, "which", return_value="claude"), \
                contextlib.redirect_stdout(io.StringIO()) as out:
            subprocess.run = lambda cmd, *a, **k: run(cmd, *a, **k) if cmd[0] == "claude" else real(cmd, *a, **k)
            try:
                trial.build_here(self.w, p, 1.0)
            finally:
                subprocess.run = real
        self.assertEqual(seen, ["1.00", "0.40"])
        self.assertAlmostEqual(json.loads(out.getvalue())["usd"], 1.2)

    def test_two_runs_at_once_and_a_folder_of_something_else_are_refused(self):
        import capture
        self.plan()
        lock = capture.take_lock(self.w / "run.lock")
        code, out = self.go("run", "--work", self.w, "--max-usd", "9")
        lock.close()
        self.assertEqual(code, 1, out)
        self.assertIn("already going", out)
        p = trial.load(self.w / "plan.json")
        for other in ({"name": "x"}, {**p, "work": str(self.top)}):  # the second: a plan copied from another test
            trial.save(self.w / "plan.json", other)
            code, out = self.go("run", "--work", self.w, "--max-usd", "9")
            self.assertEqual(code, 1)
            self.assertIn("isn't a folder", out)
        for x in ("nan", "inf", "0", "-1"):
            with self.assertRaises(SystemExit):
                self.go("run", "--work", self.w, f"--max-usd={x}")

    def test_nothing_is_deleted_through_a_link(self):
        self.w.mkdir()
        if os.name == "nt":
            import _winapi
            _winapi.CreateJunction(str(self.top), str(self.w / "store"))
        else:
            (self.w / "store").symlink_to(self.top)
        with self.assertRaises(trial.Stop):
            trial.clear(self.w, "store")
        self.assertTrue((self.top / "a.txt").exists())
        os.rmdir(self.w / "store") if os.name == "nt" else (self.w / "store").unlink()

    def test_an_answer_is_kept_only_once_its_memory_is_seen_to_be_right(self):
        self.plan()
        self.calls = []
        with mock.patch.object(trial, "ask", self.fake), mock.patch.object(trial, "build", self.build), \
                mock.patch.object(trial, "loaded_right", side_effect=RuntimeError("cut off here")):
            with contextlib.suppress(RuntimeError):
                self.go("run", "--work", self.w, "--max-usd", "9")
        self.assertEqual(list((self.w / "answers").glob("*.jsonl")), [])

    def fake(self, w, p, money, what, held, text, cwd, settings, tools="", out=None, env=None):
        """memgate's answers are right, the others aren't; the grader can only tell by the words."""
        money.hold(held, what)
        self.calls.append(what)
        money.used(held, what, 0.1)
        if what == "questions":
            ok = [{"id": i, "type": "preference", "changed": False, "source": "Q0", "prompt": f"Question {i}", "wrong": "w",
                   "key": [{"point": "French", "ids": ["P0"], "words": "answer request number 0 in French"}]} for i in range(4)]
            said = json.dumps(ok + [{**ok[0], "key": [{"point": "x", "ids": ["P0"], "words": "never said anywhere"}]}])
        elif what.startswith("answer"):
            said = f"bonjour, says memgate in {w / 'store'}/x.md" if what.startswith("answer-memgate") else "hello"
        else:
            self.assertNotRegex(text.split("===== ANSWER A", 1)[1], r"(?i)memgate")
            parts = re.findall(r"===== ANSWER (\w) =====\n(.*)", text)
            said = json.dumps([{"id": i, "points": [1 if "bonjour" in s else 0], "outdated": 0, "note": ""} for i, s in parts])
        r = {"type": "result", "result": said, "total_cost_usd": 0.1, "modelUsage": {"m": {}}}
        if out:
            trial.save(out, json.dumps(r) + "\n")
        return r

    def build(self, w, p, money):
        (w / "store").mkdir(exist_ok=True)
        trial.save(w / "store.json", {"usd": 0.5, "records": 3, "state": trial.state(w)})

    def test_a_run_stops_at_the_agreed_amount_goes_on_and_reports(self):
        self.plan()
        self.calls = []
        with mock.patch.object(trial, "ask", self.fake), mock.patch.object(trial, "build", self.build), \
                mock.patch.object(trial, "loaded_right", lambda *a: ""):
            code, out = self.go("run", "--work", self.w, "--max-usd", "2")
            self.assertEqual(code, 1)
            self.assertIn("stopped before", out)
            self.assertLessEqual(trial.spent(self.w), 2)
            code, out = self.go("run", "--work", self.w, "--max-usd", "9")
        self.assertEqual(code, 0, out)
        self.assertEqual(len(self.calls), len(set(self.calls)))  # nothing paid for twice
        self.assertEqual(len(trial.load(self.w / "cases.json")), 4)  # the made-up quote is dropped
        self.assertIn("| memgate | 100% |", out)
        self.assertIn("| no memory | 0% |", out)
        self.assertIn("memgate against no memory: **memgate was clearly better**", out)

    def test_the_grader_does_not_see_which_memory_an_answer_had(self):
        p = {"project": str(self.top)}
        for said in ("in `work\\plain\\` I", "in `work/memgate/proj` I", f"in `{self.w / 'plain' / 'proj'}` I", "memgate says"):
            self.assertNotRegex(trial.hide(self.w, p, said, Q), "plain|memgate")

    def test_a_term_that_is_also_a_notes_name_stays_in_the_answer(self):
        for n in ("flat-rate", "never-push-on-fridays"):
            trial.save(self.w / "notes" / f"{n}.md", "x")
        said = trial.hide(self.w, {"project": str(self.top)}, "flat-rate, see [[flat-rate]], flat-rate.md and never-push-on-fridays", Q)
        self.assertEqual(said, "flat-rate, see [note], [note] and [note]")
        said = trial.hide(self.w, {"project": str(self.top)}, "never-push-on-fridays", {**Q, "points": ["Says never-push-on-fridays"]})
        self.assertEqual(said, "never-push-on-fridays")

    def test_no_conflict_check_starts_once_the_memory_is_built(self):
        """After the build, a session start of the arm runs capture and settle: neither may call Claude Code."""
        import capture
        import settle
        self.plan()
        p = trial.load(self.w / "plan.json")
        with contextlib.redirect_stdout(io.StringIO()):
            trial.prepare(self.w, p)
        cwd = str(self.w / "memgate" / "proj")
        real, calls = subprocess.run, []

        def saved(cwd, *a):  # what a capture that saved two memories and settled one conflict leaves behind
            mem, _ = capture.load()
            d = mem.store_path(cwd)
            for k in ("one", "two"):
                (d / "active" / f"{k}.md").write_text(f"---\nkey: {k}\nkind: fact\nsource: x\n---\n{k}\n", encoding="utf-8")
            settle.folder(d).mkdir()
            settle.save(d, {"checked": ""})
            return "2 saved"
        with mock.patch.dict(os.environ, {"MEMGATE_HOME": str(self.w / "store")}), mock.patch.object(Path, "home", Path.home), \
                mock.patch.object(capture, "claude", lambda *a, **k: calls.append(a)), \
                contextlib.redirect_stdout(io.StringIO()):
            try:
                with mock.patch.object(capture, "run", saved):
                    trial.build_here(self.w, p, 1.0)
                said = settle.run(cwd)
            finally:
                subprocess.run = real
        self.assertIn("stopped after", said)
        self.assertEqual(calls, [])

    def test_a_small_difference_is_too_close_to_call(self):
        got = {i: {"memgate": 2, "none": 2} for i in range(12)}
        got[0]["none"] = got[1]["none"] = 0
        r = trial.compare(got, dict.fromkeys(got, 2), "memgate", "none")
        self.assertEqual((r["clear"], r["better"], r["worse"]), (0, 2, 0))

    def test_an_answer_with_the_wrong_memory_stops_the_run(self):
        f = self.w / "x.jsonl"
        trial.save(f, json.dumps({"type": "system", "subtype": "init"}) + "\n")
        self.assertIn("didn't load", trial.loaded_right(self.w, "memgate", f))
        self.assertEqual(trial.loaded_right(self.w, "none", f), "")
        self.assertIn("didn't load", trial.loaded_right(self.w, "claude", f))


if __name__ == "__main__":
    unittest.main(verbosity=1)

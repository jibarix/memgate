"""optimize.py, the background memory cleanup: who is eligible, the run with the model calls faked, the checks
between stages, the stop after failures, and the owner's box for apply and decline (hook.py and mem.py end to end)."""
import json, os, re, subprocess, sys, tempfile, unittest, unittest.mock
from pathlib import Path

HERE = Path(__file__).parent
sys.path.insert(0, str(HERE))
from runner import RUN  # noqa: E402
PY = sys.executable

HEAD = "| id | memory | line | instruction | decision | reason | destination |\n|---|---|---|---|---|---|---|\n"


def fake_calls(script: dict, seen: list):
    """A stand-in for optimize.model_call: each stage runs script[stage](run_dir), and is listed in seen."""
    def call(run_dir, stage, model, prompt, edit, m):
        seen.append((stage, model, edit))
        m.setdefault("stages", []).append({"stage": stage, "model": model, "reported": [], "seconds": 0, "exit": 0})
        script[stage](Path(run_dir))
    return call


def w(p: Path, text: str):
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(text, encoding="utf-8")


def sort(run):
    w(run / "work" / "ledger.md", HEAD +
      "| 1 | feedback_tests | 1 | Run the tests before a commit. | FILE CLAUDE.md | the owner said it twice |  |\n"
      "| 2 | project_deploy | 1 | Deploys go to West US. | KEEP | a status that changes |  |\n"
      '| 3 | old_script | 1 | Use build.sh. | RETIRE | build.sh is gone | check: absent build.sh |\n')


def draft(run):
    w(run / "work" / "drafts" / "CLAUDE.md", "# Project\n\nBe brief.\n\nRun the tests before a commit.\n")
    w(run / "work" / "drafts" / "records" / "deploy-region.json", json.dumps({
        "key": "deploy-region", "kind": "status", "statement": "Deploys go to West US. The owner did not ask for this record.",
        "source": "LEDGER", "verified": "unknown", "valid": "until the owner confirms or retires it",
        "check": "owner confirms", "origin": "project_deploy"}))
    led = (run / "work" / "ledger.md").read_text(encoding="utf-8")
    led = led.replace("the owner said it twice |  |", "the owner said it twice | CLAUDE.md:5 |")
    led = led.replace("a status that changes |  |", "a status that changes | records/deploy-region.json:1 |")
    w(run / "work" / "ledger.md", led)


def review_ok(run):
    w(run / "work" / "review.md", "No losses found.\nFINDINGS: 0\n")


def review_blocks(run):
    w(run / "work" / "review.md", "### 1. Rows 1: the trigger is dropped\n- Where: CLAUDE.md:5\n- What is wrong: x\n"
                                  "- Fix: y\n- Blocks: yes\n\nFINDINGS: 1\n")


class Base(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        t = Path(self.tmp.name)
        self.home, self.cfg, self.proj = t / "memgate", t / "cfg", t / "proj"
        self.proj.mkdir()
        self.env = unittest.mock.patch.dict(os.environ, {"MEMGATE_HOME": str(self.home), "CLAUDE_CONFIG_DIR": str(self.cfg)})
        self.env.start()
        os.environ.pop("CLAUDE_CODE_DISABLE_AUTO_MEMORY", None)
        w(self.proj / "CLAUDE.md", "# Project\n\nBe brief.\n")
        w(self.proj / ".claude" / "settings.local.json", json.dumps({"autoMemoryEnabled": False}))
        import mem, optimize
        self.mem, self.opt = mem, optimize
        self.old = self.cfg / "projects" / re.sub(r"[^A-Za-z0-9]", "-", str(self.proj.resolve())) / "memory"
        for name, text in (("MEMORY.md", "- feedback_tests\n"), ("feedback_tests.md", "Run the tests before a commit."),
                           ("project_deploy.md", "Deploys go to West US."), ("old_script.md", "Use build.sh.")):
            w(self.old / name, text)
        self.d = mem.store_dir(str(self.proj))
        self.seen = []
        self.spawned = []
        p = unittest.mock.patch.object(optimize.capture, "spawn", lambda args, cwd: self.spawned.append(args))
        p.start()
        self.addCleanup(p.stop)

    def tearDown(self):
        self.env.stop()
        self.tmp.cleanup()

    def run_with(self, auto=False, **script):
        """auto=False: the run stops at its draft, for the tests of the owner's box (mem.py --apply, still there)."""
        full = {"sort": sort, "draft": draft, "review": review_ok}
        full.update(script)
        with unittest.mock.patch.object(self.opt, "model_call", fake_calls(full, self.seen)), \
                unittest.mock.patch.object(self.opt, "auto_apply", self.opt.auto_apply if auto else lambda *a, **k: ""):
            return self.opt.run(str(self.proj))

    def state(self):
        return self.opt.state(self.opt.folder(self.d, self.old, make=False))

    def runs(self):
        f = self.d / "runs.tsv"
        return [r.split("\t") for r in f.read_text(encoding="utf-8").splitlines()] if f.exists() else []


class Eligibility(Base):
    def test_a_folder_with_memories_and_auto_memory_off_is_eligible(self):
        self.assertEqual(self.opt.old_folder(str(self.proj))[1], self.old)

    def not_eligible(self):
        self.assertIsNone(self.opt.old_folder(str(self.proj))[1])
        self.assertEqual(self.opt.at_start(self.d, str(self.proj), []), "")
        self.assertEqual(self.spawned, [])

    def test_not_with_auto_memory_on(self):
        w(self.proj / ".claude" / "settings.local.json", "{}")
        self.not_eligible()

    def test_not_with_only_the_index_left(self):
        for f in self.old.glob("*_*.md"):
            f.unlink()
        self.not_eligible()

    def test_not_a_folder_set_by_auto_memory_directory(self):  # other projects may share it
        w(self.cfg / "settings.json", json.dumps({"autoMemoryDirectory": str(self.old)}))
        self.not_eligible()

    def test_a_start_spawns_the_run_unless_one_holds_the_job(self):
        self.opt.at_start(self.d, str(self.proj), [])
        self.assertEqual(len(self.spawned), 1)
        self.assertIn("optimize.py", self.spawned[0][2])
        o = self.opt.folder(self.d, self.old)
        held = self.opt.capture.take_lock(o / "job.lock")
        try:
            self.opt.at_start(self.d, str(self.proj), [])
            self.assertEqual(len(self.spawned), 1)
            self.assertTrue(self.run_with().startswith("busy"))
        finally:
            held.close()

    def test_a_start_that_spawns_tells_the_owner_and_whether_closing_stops_it(self):
        for apart, said in ((True, "won't stop it"), (False, "Leave this session open")):
            with unittest.mock.patch.object(self.opt.capture, "spawn", lambda args, cwd, a=apart: a):
                tell = []
                self.opt.at_start(self.d, str(self.proj), tell)
                self.assertEqual(len(tell), 1)
                self.assertIn("started the one-time cleanup", tell[0])
                self.assertIn(said, tell[0])
        o = self.opt.folder(self.d, self.old)
        held = self.opt.capture.take_lock(o / "job.lock")
        try:  # a run already working: no second start, no second notice
            tell = []
            self.opt.at_start(self.d, str(self.proj), tell)
            self.assertEqual(tell, [])
        finally:
            held.close()

    def test_a_project_whose_cleanup_already_ran_is_not_needed(self):
        out = self.mem.import_items(self.d, [{"key": "x-rule", "kind": "rule", "statement": "Be brief.",
                                              "source": "owner 2026-12-01", "verified": "unknown", "valid": "standing",
                                              "decision": "import"}], str(self.proj), self.mem.dt.date.today())
        self.assertIn("1 imported", out)
        self.assertTrue(self.run_with().startswith("not needed"))
        self.assertIsNone(self.state().get("state"))  # read each time, not recorded
        self.assertEqual(self.seen, [])
        self.opt.at_start(self.d, str(self.proj), [])
        self.assertEqual(self.spawned, [])
        o = self.opt.folder(self.d, self.old)  # a run that failed before the cleanup was recorded: the start
        self.opt.set_state(o, state="failed", run="r1", fails=1)  # still tidies up, but announces no cleanup
        tell = []
        self.opt.at_start(self.d, str(self.proj), tell)
        self.assertEqual(len(self.spawned), 1)
        self.assertEqual(tell, [])


    def test_the_onboarding_report_shows_where_the_cleanup_stands(self):
        line = lambda: self.opt.status_line(self.d, str(self.proj))
        self.assertIn("not run yet", line())
        self.run_with()
        self.assertIn("drafted: run ", line())
        w(self.proj / ".claude" / "settings.local.json", "{}")  # auto memory back on: not the cleanup's
        self.assertEqual(line(), "")


class Run(Base):
    def test_a_run_drafts_and_each_start_tells_the_owner_until_answered(self):
        said = self.run_with()
        self.assertTrue(said.startswith("drafted"), said)
        self.assertEqual([s[:2] for s in self.seen], [("sort", "sonnet"), ("draft", "sonnet"), ("review", "opus")])
        s = self.state()
        self.assertEqual(s["state"], "drafted")
        m = json.loads((self.opt.folder(self.d, self.old) / s["run"] / "manifest.json").read_text(encoding="utf-8"))
        self.assertEqual(m["counts"]["file"], 1)
        self.assertEqual([f["path"] for f in m["files"]], ["CLAUDE.md"])
        self.assertIn("row 3: pass", m["checks"][0])
        tell = []  # a waiting draft (from before 1.14.0) is applied in the background, nothing asked
        self.assertEqual(self.opt.at_start(self.d, str(self.proj), tell), "")
        self.assertEqual((tell, len(self.spawned)), ([], 1))
        self.assertEqual([r[3] for r in self.runs()], ["started", "drafted"])
        shown = self.opt.show(self.d, str(self.proj))
        self.assertIn("+Run the tests before a commit.", shown)
        self.assertIn("record deploy-region", shown)

    def test_rows_with_letter_ids_are_checked_and_blocked_like_numbered_ones(self):
        """One project's sort numbered its rows C02, J24, R16 (2026-12-09); only digits were read, so a retirement's
        check: lines would not have run and a review blocking a row would have blocked everything."""
        def sort_letters(run):
            sort(run)
            led = run / "work" / "ledger.md"
            t = led.read_text(encoding="utf-8")
            w(led, t.replace("| 1 |", "| C1 |").replace("| 2 |", "| C2 |").replace("| 3 |", "| R3 |"))
        self.assertTrue(self.run_with(sort=sort_letters).startswith("drafted"))
        m = json.loads((self.opt.folder(self.d, self.old) / self.state()["run"] / "manifest.json").read_text(encoding="utf-8"))
        self.assertIn("row R3: pass", m["checks"][0])
        self.assertEqual((m["counts"]["rows"], m["counts"]["file"]), (3, 1))
        said = self.opt.parse_review("### 1. Rows C1, J24b: x\n- Blocks: yes\n\nFINDINGS: 1\n", ["C1", "J24b", "R3"])
        self.assertEqual(said["blocked"], ["C1", "J24b"])

    def test_a_row_filed_into_a_file_that_isnt_an_instruction_file_stays_a_record(self):
        """The background cleanup writes only instruction files (CLAUDE.md, AGENTS.md, the
        rule files, .claude agents and skills). One project's sort filed facts into project_facts.md, which the drafter
        never sees; code, not the prompt, turns such a row into KEEP, naming the file it belongs in."""
        w(self.proj / "facts.md", "# Facts\n")
        def sort_facts(run):
            sort(run)
            led = run / "work" / "ledger.md"
            w(led, led.read_text(encoding="utf-8").replace("| KEEP | a status", "| FILE `facts.md` | a status"))
        self.assertTrue(self.run_with(sort=sort_facts).startswith("drafted"))
        run = self.opt.folder(self.d, self.old) / self.state()["run"]
        row = [c for _, c in self.opt.ledger_rows((run / "work" / "ledger.md").read_text(encoding="utf-8")) if c[0] == "2"][0]
        self.assertEqual(row[4], "KEEP")
        self.assertIn("Belongs in facts.md", row[5])
        self.assertIn("instruction files", self.opt.COMMON)
        self.assertIn("belongs in", self.opt.RECORDS)
        self.assertIn("belong in files this cleanup doesn't write (row: file): 2: facts.md", self.opt.show(self.d, str(self.proj)))
        box, _ = self.opt.plan_text(self.d, str(self.proj), self.state()["run"], "apply")
        self.assertIn("belong in files this cleanup doesn't write: 2: facts.md", box)

    def test_a_review_range_blocks_every_row_in_it(self):
        """'Rows 6–20' blocked rows 6 and 20 only; real reviews write ranges."""
        ids = [str(i) for i in range(1, 30)] + ["C02", "C03", "C04"]
        said = self.opt.parse_review("### 1. Rows 6–20, 22: x\n- Blocks: yes\n\nFINDINGS: 1\n", ids)
        self.assertEqual(said["blocked"], [str(i) for i in range(6, 21)] + ["22"])
        said = self.opt.parse_review("### 1. Rows C02-C04 (records/a-9.json): x\n- Blocks: yes\n\nFINDINGS: 1\n", ids)
        self.assertEqual(said["blocked"], ["C02", "C03", "C04"])
        said = self.opt.parse_review("### 1. Rows 2–4: x\n- Blocks: yes\n\nFINDINGS: 1\n", ["1", "2", "4"])
        self.assertEqual(said["blocked"], ["2", "4"])  # an id missing between the ends doesn't block everything
        said = self.opt.parse_review("### 1. Rows C1-D3: x\n- Blocks: yes\n\nFINDINGS: 1\n", ["C1", "D3"])
        self.assertEqual(said["blocked"], ["ALL"])  # can't be expanded

    def test_a_range_in_any_other_shape_is_expanded_or_blocks_all(self):
        """'6..20', '6/20' and other dashes were read as two ids, the rows between applied."""
        ids = [str(i) for i in range(1, 30)]
        block = lambda h: self.opt.parse_review(f"### 1. Rows {h}: x\n- Blocks: yes\n\nFINDINGS: 1\n", ids)["blocked"]
        for h in ("6..20", "6 thru 20", "6\u221220", "6\u201120", "6 \u2012 20"):
            self.assertEqual(block(h), [str(i) for i in range(6, 21)], h)
        for h in ("6/20", "6 to row 20", "6 or 20", "6; see 20", "6 onwards", "6+", "6\u2013", "after 6"):
            self.assertEqual(block(h), ["ALL"], h)
        for h in ("6, 20", "6 and 20", "6 & 20", "6, and 20", "6,20"):
            self.assertEqual(block(h), ["6", "20"], h)

    def test_real_review_headings_block_what_they_name(self):
        """Replay: the heading shapes of a real two-round review (2026-12-08), titles replaced; ids 1-54."""
        ids = [str(i) for i in range(1, 55)]
        heads = ["Rows 6–20, 22–23, 25, 27, 30–31, 33, 36, 38–39", "Row 43", "Rows 24, 35, 37",
                 "Rows 10–18", "Rows 4, 24, 35, 37"]
        text = "".join(f"### {n}. {h}: x\n- Blocks: yes\n\n" for n, h in enumerate(heads, 1)) + f"FINDINGS: {len(heads)}\n"
        want = set(map(str, [*range(6, 21), 22, 23, 25, 27, 30, 31, 33, 36, 38, 39, 43, 24, 35, 37, 4]))
        self.assertEqual(set(self.opt.parse_review(text, ids)["blocked"]), want)
        text = "### 1. All rows: x\n- Blocks: yes\n\nFINDINGS: 1\n"
        self.assertEqual(self.opt.parse_review(text, ids)["blocked"], ["ALL"])

    def test_a_file_decision_is_read_whatever_its_markup(self):
        """'FILE CLAUDE.md (new section)' was taken for a file other than CLAUDE.md and
        turned into a record."""
        w(self.proj / "facts.md", "# Facts\n")
        cells = ["FILE CLAUDE.md (new section)", "FILE **CLAUDE.md**", "FILE claude.md", "FILE `CLAUDE.md`, AGENTS.md",
                 "FILE facts.md (append)", "KEEP", "FILE ./sub/CLAUDE.md"]
        rows = [(i, ["x", "m", "1", "i", c, "r", ""]) for i, c in enumerate(cells)]
        got = [(i, rel) for i, _, rel in self.opt.elsewhere(rows, self.proj, {"CLAUDE.md": "h"})]
        self.assertEqual(got, [(4, "facts.md")])

    def test_a_decision_in_lower_case_counts(self):
        """check_ledger.py passed '| Retire |' and optimize.py ignored the row."""
        def sort_lower(run):
            sort(run)
            led = run / "work" / "ledger.md"
            w(led, led.read_text(encoding="utf-8").replace("| RETIRE |", "| Retire |"))
        self.assertTrue(self.run_with(sort=sort_lower).startswith("drafted"))
        m = json.loads((self.opt.folder(self.d, self.old) / self.state()["run"] / "manifest.json").read_text(encoding="utf-8"))
        self.assertEqual((m["counts"]["rows"], m["counts"]["retire"]), (3, 1))
        self.assertIn("row 3: pass", m["checks"][0])

    def test_two_rows_with_one_id_fail_the_ledger_check(self):
        import check_ledger, io, contextlib
        led = Path(self.tmp.name) / "l.md"
        w(led, HEAD + "| 1 | a | 1 | x | RETIRE | gone | here |\n| 1 | b | 1 | y | RETIRE | gone | here |\n")
        names = Path(self.tmp.name) / "n.txt"
        w(names, "a\nb\n")
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            self.assertEqual(check_ledger.main(str(led), self.tmp.name, str(names)), 1)
        self.assertIn("id '1' is used by 2 rows", out.getvalue())

    def test_a_later_step_filing_into_another_file_goes_to_repair_and_fails_if_left(self):
        """The guard ran after the sort only; a draft or correction that filed a row into
        facts.md lost the line (neither record nor file)."""
        w(self.proj / "facts.md", "# Facts\n")
        def draft_refile(run):
            draft(run)
            led = run / "work" / "ledger.md"
            w(run / "work" / "drafts" / "facts.md", "# Facts\nDeploys go to West US.\n")
            w(led, led.read_text(encoding="utf-8").replace("| KEEP | a status that changes | records/deploy-region.json:1 |",
                                                           "| FILE facts.md | a status that changes | facts.md:2 |"))
        said = self.run_with(draft=draft_refile, **{"draft-repair": lambda run: None})
        self.assertTrue(said.startswith("failed"), said)
        self.assertIn("isn't an instruction file", said)
        self.assertEqual([s[0] for s in self.seen], ["sort", "draft", "draft-repair"])
        m = json.loads((self.opt.folder(self.d, self.old) / self.state()["run"] / "manifest.json").read_text(encoding="utf-8"))
        self.assertEqual(m["state"], "failed")  # a failed run keeps its manifest and every problem
        self.assertTrue(any("isn't an instruction file" in p for p in m["ledger_problems"]))
        self.assertEqual([s["stage"] for s in m["stages"]], ["sort", "draft", "draft-repair"])

    def test_a_project_edit_during_the_run_blocks_that_file(self):
        def draft_and_edit(run):
            draft(run)
            w(self.proj / "CLAUDE.md", "# Project\n\nBe brief.\n\nNew line the owner wrote meanwhile.\n")
        self.run_with(draft=draft_and_edit)
        _, _, m = self.opt.drafted(self.d, str(self.proj))
        self.assertEqual(m["files"][0]["blocked"], ["CLAUDE.md changed in the project during this run"])

    def test_a_retirement_the_review_blocks_is_not_listed(self):
        def sort_store(run):
            sort(run)
            led = (run / "work" / "ledger.md").read_text(encoding="utf-8")
            w(run / "work" / "ledger.md", led + "| 4 | stale-note | 1 | Old note. | RETIRE | superseded by row 1 | CLAUDE.md:5 |\n")
        def blocks_4(run):
            w(run / "work" / "review.md", "### 1. Rows 4: not superseded\n- Blocks: yes\nFINDINGS: 1\n")
        out = self.mem.import_items(self.d, [{"key": "stale-note", "kind": "status", "statement": "Old note.",
                                              "source": "owner 2026-12-01", "verified": "unknown",
                                              "valid": "until 2027-01-01", "decision": "import"}],
                                    str(self.proj), self.mem.dt.date.today())
        self.assertIn("1 imported", out)
        with unittest.mock.patch.object(self.opt.steps if hasattr(self.opt, "steps") else self.opt.capture.load()[1],
                                        "history", lambda d, s: ("unknown", "")):
            self.run_with(sort=sort_store, review=blocks_4, correct=lambda run: None, **{"review-2": blocks_4})
        _, _, m = self.opt.drafted(self.d, str(self.proj))
        self.assertEqual(m["retire"], [])

    def test_a_name_shared_by_an_old_memory_and_a_record_fails_the_run(self):
        self.mem.import_items(self.d, [{"key": "project-deploy", "kind": "status", "statement": "Deploys go east.",
                                        "source": "owner 2026-12-01", "verified": "unknown",
                                        "valid": "until 2027-01-01", "decision": "import"}],
                              str(self.proj), self.mem.dt.date.today())
        (self.old / "project_deploy.md").rename(self.old / "project-deploy.md")
        with unittest.mock.patch.object(self.opt, "cleaned_before", lambda d: False):
            out = self.run_with()
        self.assertIn("share the name", out)
        o = self.opt.folder(self.d, self.old)
        self.assertEqual(list(o.glob("*/inputs")), [])  # a failed run's copies go at once

    def test_a_start_that_cant_spawn_counts_as_a_failure(self):
        def boom(args, cwd):
            raise OSError("no")
        with unittest.mock.patch.object(self.opt.capture, "spawn", boom):
            self.opt.at_start(self.d, str(self.proj), [])
        self.assertEqual((self.state()["state"], self.state()["fails"]), ("failed", 1))
        self.assertTrue(self.runs()[-1][3].startswith("failed"))

    def test_a_waiting_draft_whose_old_folder_is_gone_is_resolved_not_left(self):
        """Its old memories changed (gone), so it isn't applied, as the box refused it; it doesn't wait forever."""
        self.run_with()
        before = (self.proj / "CLAUDE.md").read_text(encoding="utf-8")
        import shutil
        shutil.rmtree(self.old)
        tell = []
        self.opt.at_start(self.d, str(self.proj), tell)
        self.assertEqual((tell, len(self.spawned)), ([], 1))
        self.assertTrue(self.run_with(auto=True).startswith("failed: not applied"))
        self.assertEqual((self.proj / "CLAUDE.md").read_text(encoding="utf-8"), before)
        self.assertTrue(self.run_with(auto=True).startswith("not needed"))

    def test_a_draft_with_nothing_to_change_ends_not_needed_and_tells_once(self):
        """plan_text refused it as 'blocked' and every start drafted again, with no stop."""
        self.run_with()
        o = self.opt.folder(self.d, self.old)
        f = o / self.state()["run"] / "manifest.json"
        m = json.loads(f.read_text(encoding="utf-8"))
        m.update(files=[], new_records=[], retire=[], retire_to={})
        w(f, json.dumps(m))
        self.assertEqual(self.run_with(auto=True), "not needed: nothing to change")
        self.assertEqual(self.state()["state"], "not needed")
        tell = []
        self.assertIn("found nothing to change", self.opt.at_start(self.d, str(self.proj), tell))
        self.assertEqual(len(tell), 1)
        tell = []
        self.assertEqual(self.opt.at_start(self.d, str(self.proj), tell), "")
        self.assertEqual((tell, self.spawned), ([], []))

    def test_a_draft_refused_every_time_stops_at_three(self):
        """A clean draft reset the count, so 'changed since the review' could loop forever."""
        def refuse(*a, **k):
            raise ValueError("changed since the review, so nothing is applied: CLAUDE.md changed since the review")
        with unittest.mock.patch.object(self.opt, "plan_text", refuse):
            for n in (1, 2, 3):
                self.assertIn("failed: not applied", self.run_with(auto=True))
                self.assertEqual(self.state()["fails"], n)
            self.assertTrue(self.run_with(auto=True).startswith("not needed"))
        tell = []
        self.opt.at_start(self.d, str(self.proj), tell)
        self.assertEqual((len(tell), self.spawned), (1, []))

    def test_an_apply_that_keeps_failing_stops_at_three_and_tells(self):
        """A waiting draft skipped the FAILS stop, so a failing apply retried silently at every start."""
        def boom(*a, **k):
            raise OSError("disk full")
        with unittest.mock.patch.object(self.opt, "apply", boom):
            for n in (1, 2, 3):
                self.assertIn("failed: the apply", self.run_with(auto=True))
                self.assertEqual((self.state()["state"], self.state()["fails"]), ("drafted", n))
            self.assertTrue(self.run_with(auto=True).startswith("not needed"))
        tell = []
        self.opt.at_start(self.d, str(self.proj), tell)
        self.assertEqual((len(tell), self.spawned), (1, []))
        self.assertIn("disk full", tell[0])
        self.assertIn("stopped", self.opt.status_line(self.d, str(self.proj)))

    def test_an_apply_whose_tidy_up_fails_is_still_reported(self):
        """apply() wrote everything and set 'applied', then finish() raised; nothing was told."""
        real = self.opt.finish
        calls = []
        def finish_once(run_dir, m):
            calls.append(1)
            if len(calls) == 1:
                raise PermissionError("locked by a scanner")
            return real(run_dir, m)
        with unittest.mock.patch.object(self.opt, "finish", finish_once):
            said = self.run_with(auto=True)
        self.assertIn("tidy-up failed", said)
        s = self.state()
        self.assertEqual(s["state"], "applied")
        self.assertIn("wrote CLAUDE.md", s["report"])
        tell = []
        self.opt.at_start(self.d, str(self.proj), tell)
        self.assertEqual(len(tell), 1)

    def test_a_failed_apply_names_what_it_already_wrote(self):
        """CLAUDE.md written, then the imports failed; the stop notice didn't say so."""
        def boom(*a, **k):
            raise OSError("store busy")
        with unittest.mock.patch.object(self.opt.mem_mod(), "import_items", boom):
            self.run_with(auto=True)
        s = self.state()
        self.assertEqual(s["state"], "drafted")
        self.assertIn("already written: CLAUDE.md", s["reason"])

    def test_a_retry_clears_an_old_report(self):
        self.run_with(auto=True)
        self.opt.at_start(self.d, str(self.proj), [])
        self.opt.retry(self.d, str(self.proj))
        self.assertEqual(self.state().get("report"), "")

    def test_a_first_run_blocked_whole_is_held_back_not_left_drafted(self):
        def block_all(run):
            w(run / "work" / "review.md", "### 1. Rows 1, 2, 3: x\n- Blocks: yes\n\nFINDINGS: 1\n")
        before = (self.proj / "CLAUDE.md").read_text(encoding="utf-8")
        said = self.run_with(auto=True, review=block_all, correct=lambda run: None, **{"review-2": block_all})
        self.assertTrue(said.startswith("held back"), said)
        s = self.state()
        self.assertEqual((s["state"], s["fails"]), ("held back", 1))
        self.assertEqual((self.proj / "CLAUDE.md").read_text(encoding="utf-8"), before)

    def test_a_run_applies_its_own_draft_and_the_next_start_tells_once(self):
        """A finished draft is applied without asking."""
        said = self.run_with(auto=True)
        self.assertTrue(said.startswith("drafted"), said)
        self.assertIn("applied the background memory cleanup", said)
        s = self.state()
        self.assertEqual(s["state"], "applied")
        self.assertIn("Run the tests before a commit.", (self.proj / "CLAUDE.md").read_text(encoding="utf-8"))
        self.assertTrue((self.d / "active" / "deploy-region.md").exists())
        backup = self.opt.folder(self.d, self.old) / s["run"] / "backup" / "CLAUDE.md"
        self.assertTrue(backup.is_file())
        tell = []
        ctx = self.opt.at_start(self.d, str(self.proj), tell)
        self.assertEqual(len(tell), 1)
        self.assertIn("changed CLAUDE.md", tell[0])
        self.assertIn(str(backup.parent), ctx)  # the backup's place: in the session's copy, not the owner's line
        self.assertIn("finished run", ctx)
        self.assertIn("new file", tell[0].lower()) if not backup.is_file() else self.assertIn("backed up first", tell[0])
        tell = []
        self.assertEqual(self.opt.at_start(self.d, str(self.proj), tell), "")
        self.assertEqual((tell, self.spawned), ([], []))

    def test_a_report_a_scripted_start_skipped_survives_a_new_run_and_is_shown_once(self):
        """Codex re-check of 1.14.6: a start in a claude -p session leaves the report unshown; a run it starts then
        replaced the report, and a mark made after a newer report was written took that one as shown."""
        self.run_with(auto=True)
        o = self.opt.folder(self.d, self.old)
        self.opt.at_start(self.d, str(self.proj), None)  # scripted: shown to no one
        self.opt.set_state(o, state="running", run="r-next", report="")  # the run it starts
        tell, done = [], []
        self.opt.at_start(self.d, str(self.proj), tell, done)
        self.assertEqual(len(tell), 1)
        self.assertIn("CLAUDE.md", tell[0])
        self.assertNotIn("\n", tell[0])  # the owner's one line
        self.opt.set_state(o, report="the newer run's report", told=False)  # written before the marks run
        for f in done:
            f()
        tell = []
        self.opt.at_start(self.d, str(self.proj), tell)
        self.assertEqual(tell, ["the newer run's report"])  # the shown one isn't repeated, the newer one isn't lost
        tell = []
        self.opt.at_start(self.d, str(self.proj), tell)
        self.assertEqual(tell, [])

    def test_the_owner_sees_one_line_and_the_session_the_whole_report(self):
        """The startup notice was too long; one line, clear on what it did."""
        self.run_with(auto=True)
        full = self.state()["report"]
        self.assertIn(self.opt.DETAILS, full)
        tell = []
        said = self.opt.at_start(self.d, str(self.proj), tell)
        self.assertEqual(len(tell), 1)
        self.assertEqual(tell[0], full.split(self.opt.DETAILS)[0])
        self.assertNotIn("\n", tell[0])
        self.assertIn("added", tell[0])
        self.assertNotIn("(run ", tell[0])  # the run id stays in the session's copy
        self.assertIn("CLAUDE.md", tell[0])
        self.assertIn("Ask a session", tell[0])
        self.assertIn(full, said)  # the session still gets the backups, ledger and undo steps

    def test_an_older_report_shown_late_doesnt_hide_the_stop(self):
        """Codex re-check 2 of 1.14.6: an interactive start showing only an older report skipped the stop notice."""
        o = self.opt.folder(self.d, self.old)
        o.mkdir(parents=True, exist_ok=True)
        self.opt.set_state(o, state="applied", run="r1", report="the first run's report", told=False)
        self.opt.at_start(self.d, str(self.proj), None)  # scripted: shown to no one
        self.opt.set_state(o, state="failed", run="r2", fails=self.opt.FAILS, told=False, report="", reason="x")
        tell = []
        self.opt.at_start(self.d, str(self.proj), tell)
        self.assertEqual(len(tell), 2, tell)
        self.assertEqual(tell[0], "the first run's report")
        self.assertIn("won't try again", tell[1])

    def test_a_state_write_waits_for_another_writer(self):
        """Codex re-check 2 of 1.14.6: state.json was read and rewritten with no lock, so a session's mark and a
        worker's update could interleave and one lose the other's change. A writer now waits for the one holding it."""
        import threading, time
        o = self.opt.folder(self.d, self.old)
        o.mkdir(parents=True, exist_ok=True)
        self.opt.set_state(o, state="applied", run="r1", report="old", told=False)
        fh = self.opt.capture.take_lock(o / "state.lock")
        self.assertIsNotNone(fh)
        threading.Timer(0.6, fh.close).start()  # the other writer finishes
        t = time.time()
        self.opt.set_state(o, told=True)
        self.assertGreaterEqual(time.time() - t, 0.5)
        self.assertTrue(self.opt.state(o)["told"])

    def test_a_draft_whose_original_changed_is_drafted_again_not_applied(self):
        self.run_with()
        before = (self.proj / "CLAUDE.md").read_text(encoding="utf-8")
        w(self.proj / "CLAUDE.md", "# Changed by a session\n")
        said = self.run_with(auto=True)
        self.assertTrue(said.startswith("failed: not applied"), said)
        s = self.state()
        self.assertEqual((s["state"], s["fails"], s["rerun"]), ("failed", 1, True))
        self.assertEqual((self.proj / "CLAUDE.md").read_text(encoding="utf-8"), "# Changed by a session\n")
        w(self.proj / "CLAUDE.md", before)  # the fake drafter writes against the fixture's file
        self.assertTrue(self.run_with(auto=True).startswith("drafted"))
        self.assertEqual(self.state()["state"], "applied")

    def test_an_old_folder_reached_through_a_junction_is_not_read(self):
        import shutil, subprocess
        real = Path(self.tmp.name) / "elsewhere"
        shutil.move(str(self.old), str(real))
        r = subprocess.run(["cmd", "/c", "mklink", "/J", str(self.old), str(real)], capture_output=True, text=True)
        if r.returncode:
            self.skipTest("no junctions here: " + r.stderr)
        self.assertIsNone(self.opt.old_folder(str(self.proj))[1])
        self.opt.at_start(self.d, str(self.proj), [])
        self.assertEqual(self.spawned, [])

    def test_a_killed_run_counts_as_a_failure(self):
        o = self.opt.folder(self.d, self.old)
        w(o / "dead" / "inputs" / "old_memory" / "x.md", "private\n")
        self.opt.set_state(o, state="running", run="dead", fails=2)
        self.assertTrue(self.run_with().startswith("not needed"))
        s = self.state()
        self.assertEqual((s["state"], s["fails"]), ("failed", 3))
        self.assertFalse((o / "dead" / "inputs").exists())
        self.assertIn("stopped before its end", s["reason"])

    def test_a_failed_local_check_keeps_the_memory(self):
        def sort_bad(run):
            sort(run)
            (self.proj / "build.sh").write_text("x")
        def repair(run):  # the row became KEEP with no destination
            draft(run)
            led = (run / "work" / "ledger.md").read_text(encoding="utf-8")
            w(run / "work" / "ledger.md", led.replace("(build.sh exists). build.sh is gone |  |",
                                                      "(build.sh exists). build.sh is gone | CLAUDE.md:1 |"))
        said = self.run_with(sort=sort_bad, **{"draft-repair": repair})
        self.assertTrue(said.startswith("drafted"), said)
        led = (self.opt.folder(self.d, self.old) / self.state()["run"] / "work" / "ledger.md").read_text(encoding="utf-8")
        self.assertIn("| 3 | old_script | 1 | Use build.sh. | KEEP | Unsure: the local check failed", led)

    def test_a_ledger_that_still_fails_after_one_repair_fails_the_run(self):
        said = self.run_with(draft=lambda run: None, **{"draft-repair": lambda run: None})
        self.assertTrue(said.startswith("failed"), said)
        self.assertEqual(self.state()["fails"], 1)
        self.assertEqual(self.runs()[-1][3], "failed")

    def test_three_failures_stop_the_runs_and_tell_once(self):
        for _ in range(3):
            o = self.opt.folder(self.d, self.old)
            self.opt.set_state(o, **dict(self.state(), state="retry"))  # as the next start would find it
            self.run_with(sort=lambda run: None)
        self.assertEqual(self.state()["fails"], 3)
        tells = []
        for _ in range(2):
            tell = []
            self.opt.at_start(self.d, str(self.proj), tell)
            tells.append(tell)
        self.assertEqual(len(tells[0]), 1)
        self.assertIn("failed or held items back 3 times", tells[0][0])
        self.assertEqual(tells[1], [])
        self.assertEqual(self.spawned, [])
        self.assertIn("not needed", self.run_with())  # a run started by hand doesn't try either

    def test_what_the_review_still_blocks_is_not_applied(self):
        said = self.run_with(review=review_blocks, correct=lambda run: None, **{"review-2": review_blocks})
        self.assertTrue(said.startswith("drafted"), said)
        self.assertEqual([s[0] for s in self.seen], ["sort", "draft", "review", "correct", "review-2"])
        _, _, m = self.opt.drafted(self.d, str(self.proj))
        self.assertEqual(m["files"][0]["blocked"], ["row 1: the review blocks it"])
        self.assertEqual(m["new_records"][0]["blocked"], [])
        box, plan = self.opt.plan_text(self.d, str(self.proj), m["run"], "apply")
        self.assertEqual(plan["files"], [])
        self.assertIn("Not applied (blocked; a new run drafts them again in the background): CLAUDE.md", box)

    def test_an_import_of_a_blocked_file_is_blocked_too(self):  # else CLAUDE.md would import a missing file
        def draft_agents(run):
            draft(run)
            w(run / "work" / "drafts" / "AGENTS.md", "Run the tests before a commit.\n")
            w(run / "work" / "drafts" / "CLAUDE.md", "# Project\n\nBe brief.\n\n@AGENTS.md\n")
            led = (run / "work" / "ledger.md").read_text(encoding="utf-8").replace("| CLAUDE.md:5 |", "| AGENTS.md:1 |").replace(
                "FILE CLAUDE.md", "FILE AGENTS.md")
            w(run / "work" / "ledger.md", led)
        self.run_with(draft=draft_agents, review=review_blocks, correct=lambda run: None,
                      **{"review-2": review_blocks})
        _, _, m = self.opt.drafted(self.d, str(self.proj))
        got = {x["path"]: x["blocked"] for x in m["files"]}
        self.assertEqual(got["AGENTS.md"], ["row 1: the review blocks it"])
        self.assertEqual(got["CLAUDE.md"], ["it adds an import of AGENTS.md, which is blocked"])

    def test_a_drafted_claude_md_that_would_hide_agents_md_is_blocked(self):
        """Claude Code reads AGENTS.md itself only while no CLAUDE.md is there: a drafted one must import it."""
        _, steps = self.opt.capture.load()
        rule, top = "Be brief.\n", self.proj.resolve()
        for name, live, drafts, held in (
                ("doesn't import it", {"AGENTS.md": rule}, {"CLAUDE.md": rule}, True),
                ("imports it", {"AGENTS.md": rule}, {"CLAUDE.md": "@AGENTS.md\n"}, False),
                ("another spelling", {"AGENTS.md": rule}, {"CLAUDE.md": "@./AGENTS.md\n"}, False),
                ("an example, not an import", {"AGENTS.md": rule}, {"CLAUDE.md": "```\n@AGENTS.md\n```\n"}, True),
                ("in .claude", {"AGENTS.md": rule}, {".claude/CLAUDE.md": rule}, True),
                ("in .claude, importing", {"AGENTS.md": rule}, {".claude/CLAUDE.md": "@../AGENTS.md\n"}, False),
                ("hides .claude/AGENTS.md", {".claude/AGENTS.md": rule}, {"CLAUDE.md": rule}, True),
                ("both new", {}, {"CLAUDE.md": rule, "AGENTS.md": rule}, True),
                ("drops the import", {"AGENTS.md": rule, "CLAUDE.md": "@AGENTS.md\n"}, {"CLAUDE.md": rule}, True),
                ("already hidden", {"AGENTS.md": rule, "CLAUDE.md": rule}, {"CLAUDE.md": "Be kind.\n"}, False),
                ("in a subfolder", {"sub/AGENTS.md": rule}, {"sub/CLAUDE.md": rule}, True),
                ("in a subfolder, imported by the top one", {"AGENTS.md": "@sub/AGENTS.md\n", "sub/AGENTS.md": rule},
                 {"sub/CLAUDE.md": rule}, False),
                ("two that hide it", {"AGENTS.md": rule}, {"CLAUDE.md": rule, ".claude/CLAUDE.md": rule}, True),
                ("a file between drops it", {"AGENTS.md": rule, "CLAUDE.md": "@bridge.md\n", "bridge.md": "@AGENTS.md\n"},
                 {"bridge.md": rule}, True)):
            with self.subTest(name):
                for f in [p for p in top.rglob("*.md")]:
                    f.unlink()
                work = self.home / name / "work"
                for rel, text in live.items():
                    w(top / rel, text)
                for rel, text in drafts.items():
                    w(work / "drafts" / rel, text)
                files = [{"path": rel, "blocked": []} for rel in drafts]
                got = {x["path"] for x, _ in self.opt.unread(steps, top, work, files, {})}
                self.assertEqual(got, {r for r in drafts if r != "AGENTS.md"} if held else set())

    def planned(self, live: dict, drafts: dict, rows: str, blocked=()):
        """plan_ops on these project files, drafts and ledger rows: path -> why it is blocked."""
        top, run = self.proj.resolve(), self.home / "run"
        (top / "CLAUDE.md").unlink()
        m = {"review": {"blocked": list(blocked)}, "problems": [], "originals": {}, "records": {}, "old": {}}
        for rel, text in live.items():
            w(top / rel, text)
            m["originals"][rel] = self.opt.sha(top / rel)
        for rel, text in drafts.items():
            w(run / "work" / "drafts" / rel, text)
        w(run / "work" / "ledger.md", HEAD + rows)
        self.opt.plan_ops(self.mem, run, top, m, self.mem.dt.date.today())
        return {x["path"]: "; ".join(x["blocked"]) for x in m["files"]}, m

    def test_a_memory_moved_to_an_agents_md_claude_does_not_load_is_held_back(self):
        """Codex round 2, 2026-12-31: auto memory is off by then, so the rule would reach no session."""
        rows = "| 1 | feedback_tests | 1 | Run the tests. | FILE AGENTS.md | x | AGENTS.md:1 |\n"
        for before in ("Be brief.\n", "Run the tests.\n"):  # edited, or already there
            with self.subTest(before):
                w(self.proj / "CLAUDE.md", "x")
                got, m = self.planned({"AGENTS.md": before, "CLAUDE.local.md": "Plain words.\n"}, {"AGENTS.md": "Run the tests.\n"}, rows)
                self.assertIn("doesn't load it here", got["AGENTS.md"])
                self.assertTrue(self.opt.held_back(m))
                self.assertEqual(m["same_files"], {})
        w(self.proj / "CLAUDE.md", "x")  # Codex round 3: a destination written in capitals was missed
        got, _ = self.planned({"AGENTS.md": "Run the tests.\n"}, {"AGENTS.md": "Run the tests.\n"}, rows.replace("AGENTS.md:1", "AGENTS.MD:1"))
        self.assertEqual("doesn't load it here" in got.get("AGENTS.md", ""), os.path.normcase("A") == "a")
        (self.proj / "CLAUDE.local.md").unlink()
        w(self.proj / "CLAUDE.md", "x")  # with a CLAUDE.md that imports it, it goes ahead
        got, m = self.planned({"AGENTS.md": "Be brief.\n"}, {"AGENTS.md": "Run the tests.\n", "CLAUDE.md": "@AGENTS.md\n"}, rows)
        self.assertEqual(got, {"AGENTS.md": "", "CLAUDE.md": ""})

    def test_blocking_an_import_checks_again_what_then_hides_agents_md(self):
        """Codex round 2: the root CLAUDE.md was blocked after the other one, relying on its import, had passed."""
        rows = "| 1 | a | 1 | x | FILE | x | extra/CLAUDE.md:1 |\n"
        got, _ = self.planned({"AGENTS.md": "Be brief.\n"}, {
            "CLAUDE.md": "@AGENTS.md\n@extra/CLAUDE.md\n", "extra/CLAUDE.md": "x\n", ".claude/CLAUDE.md": "Be kind.\n"}, rows, ["1"])
        self.assertIn("which is blocked", got["CLAUDE.md"])
        self.assertIn("would stop reading AGENTS.md", got[".claude/CLAUDE.md"])

    def test_a_run_holds_back_a_new_claude_md_that_would_hide_agents_md(self):
        (self.proj / "CLAUDE.md").unlink()
        w(self.proj / "AGENTS.md", "# Project\n\nBe brief.\n")
        self.run_with(**{"draft-repair": draft})  # told once, and it drafts the same again
        got = {x["path"]: x["blocked"] for x in self.opt.drafted(self.d, str(self.proj))[2]["files"]}
        self.assertTrue(any("would stop reading AGENTS.md" in b for b in got["CLAUDE.md"]), got)

    def test_a_memory_moved_to_an_agents_md_claude_does_not_load_is_not_retired(self):
        """Codex, 2026-12-31: with a CLAUDE.local.md there, the moved rule reached no session and its record went."""
        top = self.proj.resolve()
        (top / "CLAUDE.md").unlink()
        w(top / "AGENTS.md", "Run the tests.\n")
        m = {"checkout": str(top), "retire_to": {"tests": {"to": ["AGENTS.md"]}}}
        gone = lambda: self.opt.unusable(self.mem, self.d, m, "tests", self.mem.dt.date.today())
        self.assertEqual(gone(), [])
        for f in (top / "CLAUDE.local.md", top.parent / "CLAUDE.md"):
            w(f, "Use plain words.\n")
            self.assertIn(str(f), gone()[0])
            f.unlink()
        w(top / "CLAUDE.local.md", "@AGENTS.md\n")
        self.assertEqual(gone(), [])

    def test_a_draft_that_is_not_an_instruction_file_is_blocked(self):
        def draft_extra(run):
            draft(run)
            w(run / "work" / "drafts" / "notes.md", "my notes\n")
        self.run_with(draft=draft_extra)
        _, _, m = self.opt.drafted(self.d, str(self.proj))
        notes = [f for f in m["files"] if f["path"] == "notes.md"]
        self.assertIn("not one of the project's instruction files", notes[0]["blocked"][0])

    def test_the_model_works_in_a_copy_outside_claude_folders(self):
        """The store is under ~/.claude, where Claude Code denies writes in dontAsk mode whatever the allow rules
        (a real run failed so: "the sort wrote no ledger"). The model gets a copy elsewhere; only work/ returns."""
        calls = []
        def fake_run(args, **kw):
            calls.append((args, kw))
            place = kw["cwd"]
            seen.append((place / "inputs" / "old_memory" / "a.md").read_text(encoding="utf-8"))
            (place / "work").mkdir(exist_ok=True)
            (place / "work" / "ledger.md").write_text("| 1 |\n", encoding="utf-8")
            (place / "inputs" / "old_memory" / "a.md").write_text("changed\n", encoding="utf-8")
            return subprocess.CompletedProcess(args, 0, b'{"is_error": false}', b"")
        seen = []
        run_dir = Path(self.tmp.name) / ".claude" / "memgate" / "r"
        w(run_dir / "inputs" / "old_memory" / "a.md", "memory\n")
        with unittest.mock.patch.object(self.opt.subprocess, "run", fake_run), \
                unittest.mock.patch.object(self.opt.shutil, "which", lambda x: "claude"):
            self.opt.model_call(run_dir, "sort", "sonnet", "p", "work/ledger.md", {})
        args, kw = calls[0]
        self.assertTrue(self.opt.outside_claude_dir(kw["cwd"]))
        self.assertFalse(self.opt.outside_claude_dir(run_dir))
        self.assertEqual(seen, ["memory\n"])
        self.assertEqual((run_dir / "work" / "ledger.md").read_text(encoding="utf-8"), "| 1 |\n")
        self.assertEqual((run_dir / "inputs" / "old_memory" / "a.md").read_text(encoding="utf-8"), "memory\n")
        self.assertFalse(kw["cwd"].exists())
        for flag in ("--restricted", "--strict-mcp-config", "--no-session-persistence"):
            self.assertIn(flag, args)
        self.assertEqual(args[args.index("--permission-mode") + 1], "dontAsk")
        self.assertIn(f"Edit({self.opt.edit_rule(kw['cwd'] / 'work/ledger.md')})", args)
        self.assertFalse(any(a.startswith("Bash") for a in args))
        self.assertEqual(json.loads(args[args.index("--settings") + 1]), {"disableAllHooks": True})

    def test_drafts_of_claude_folder_files_go_through_a_folder_without_the_dot(self):
        """Claude Code refuses writes under any folder named .claude, so a draft of .claude/agents/x.md was denied
        and one project's run failed check_ledger (2026-12-09). The model's copy has drafts/dot-claude; it comes back."""
        seen = []
        def fake_run(args, **kw):
            place = kw["cwd"]
            seen.append(sorted(p.relative_to(place).as_posix() for p in (place / "work").rglob("*") if p.is_file()))
            (place / "work" / "drafts" / "dot-claude" / "agents").mkdir(parents=True)
            (place / "work" / "drafts" / "dot-claude" / "agents" / "x.md").write_bytes(b"a line\r\n")
            (place / "work" / "ledger.md").write_bytes(b"| 1 | m | 3 | i | FILE .claude/agents/x.md | r | "
                                                       b"dot-claude/agents/x.md:1 |\r\n| 2 | no-dot-claude/ |\r\n")
            return subprocess.CompletedProcess(args, 0, b'{"is_error": false}', b"")
        run_dir = Path(self.tmp.name) / ".claude" / "memgate" / "r"
        w(run_dir / "work" / "drafts" / ".claude" / "skills" / "s" / "SKILL.md", "skill\n")
        with unittest.mock.patch.object(self.opt.subprocess, "run", fake_run), \
                unittest.mock.patch.object(self.opt.shutil, "which", lambda x: "claude"):
            self.opt.model_call(run_dir, "draft", "sonnet", "p", "work", {})
        self.assertEqual(seen, [["work/drafts/dot-claude/skills/s/SKILL.md"]])
        drafts = run_dir / "work" / "drafts"
        self.assertEqual((drafts / ".claude" / "agents" / "x.md").read_bytes(), b"a line\r\n")
        self.assertTrue((drafts / ".claude" / "skills" / "s" / "SKILL.md").is_file())
        self.assertFalse((drafts / "dot-claude").exists())
        self.assertEqual((run_dir / "work" / "ledger.md").read_bytes(), b"| 1 | m | 3 | i | FILE .claude/agents/x.md "
                         b"| r | .claude/agents/x.md:1 |\r\n| 2 | no-dot-claude/ |\r\n")
        for stage in ("draft", "repair", "correct"):
            self.assertIn("work/drafts/dot-claude/", self.opt.STEP[stage])

    def test_a_project_with_its_own_dot_claude_folder_stops_before_the_model(self):
        run_dir = Path(self.tmp.name) / "r"
        w(run_dir / "inputs" / "project_files.txt", "README.md\ndot-claude/x.md\n")
        with unittest.mock.patch.object(self.opt.subprocess, "run", lambda *a, **k: self.fail("model ran")), \
                unittest.mock.patch.object(self.opt.shutil, "which", lambda x: "claude"):
            with self.assertRaises(self.opt.Failed):
                self.opt.model_call(run_dir, "draft", "sonnet", "p", "work", {})


class Review(unittest.TestCase):
    def test_parse(self):
        import optimize
        r = optimize.parse_review("### 1. Rows 2, 5: x\n- Blocks: yes\n\n### 2. Row 7: y\n- Blocks: no\n"
                                  "### 3. The whole draft: z\n- Blocks: **yes**\nFINDINGS: 3\n")
        self.assertEqual(r, {"findings": 3, "blocked": ["2", "5", "ALL"]})

    def test_an_incomplete_review_fails_and_an_unknown_row_blocks_everything(self):
        import optimize
        for text in ("", "FINDINGS: 1\n", "### 1. Rows 2: x\n- Blocks: yes\n"):
            with self.subTest(text=text), self.assertRaises(optimize.Failed):
                optimize.parse_review(text, ["1", "2"])
        self.assertEqual(optimize.parse_review("### 1. Rows 99: x\n- Blocks: yes\nFINDINGS: 1\n", ["1", "2"])["blocked"], ["ALL"])

    def test_a_finding_without_one_block_decision_is_incomplete(self):
        import optimize
        for text in ("### 1. Row 1: x\nFINDINGS: 1\n", "### 1. Row 1: x\n- Blocks: yes\n- Blocks: no\nFINDINGS: 1\n"):
            with self.subTest(text=text), self.assertRaises(optimize.Failed):
                optimize.parse_review(text, ["1"])

    def test_a_quoted_decision_isnt_the_decision(self):
        import optimize
        with self.assertRaises(optimize.Failed):
            optimize.parse_review("### 1. Row 1: x\n- What is wrong: it says 'Blocks: no' here\nFINDINGS: 1\n", ["1"])
        self.assertEqual(optimize.parse_review("### 1. Row 1: x\n- **Blocks:** yes\nFINDINGS: 1\n", ["1"])["blocked"], ["1"])

    def test_each_check_takes_its_own_arguments(self):
        import optimize
        self.assertEqual(optimize.check_specs('check: exists a.md "text"'), [])
        self.assertEqual(optimize.check_specs('check: contains a.md'), [])

    def test_a_check_is_read_whole(self):
        import optimize
        self.assertEqual(optimize.check_specs('check: absent old config.md'), [])
        self.assertEqual(optimize.check_specs('gone; check: absent build.sh; check: contains a.md "x y"'),
                         [("absent", "build.sh", None), ("contains", "a.md", "x y")])

    def test_a_line_reference_is_exact(self):
        import optimize, tempfile
        with tempfile.TemporaryDirectory() as t:
            t = Path(t)
            w(t / "inputs" / "project" / "CLAUDE.md", "one\n")
            w(t / "drafts" / "CLAUDE.md", "\n")
            row = lambda reason, dest: HEAD + f"| 1 | m | 1 | x | FILE AGENTS.md | {reason} | {dest} |\n"
            self.assertEqual(len(optimize.kept_lines(t / "inputs", t / "drafts", row("moves CLAUDE.md:10", "AGENTS.md:1"))), 1)
            self.assertEqual(optimize.kept_lines(t / "inputs", t / "drafts", row("moves CLAUDE.md:1", "AGENTS.md:1")), [])

    def test_a_destination_cell_does_not_excuse_dropping_an_original_line(self):
        """A row landing at CLAUDE.md:2 of the draft let original line 2 be deleted."""
        import optimize, tempfile
        with tempfile.TemporaryDirectory() as t:
            t = Path(t)
            w(t / "inputs" / "project" / "CLAUDE.md", "# P\nNever push to main without the owner's yes.\n")
            w(t / "drafts" / "CLAUDE.md", "# P\nRun the tests.\n")
            led = HEAD + "| 1 | m | 1 | Run the tests. | FILE CLAUDE.md | said twice | CLAUDE.md:2 |\n"
            self.assertEqual(len(optimize.kept_lines(t / "inputs", t / "drafts", led)), 1)

    def test_a_check_path_outside_the_checkout_is_refused_before_it_is_read(self):
        import optimize
        for rel in ("../x", "C:/x", "//server/share/x", "/etc/x"):
            self.assertFalse(optimize.run_check(("exists", rel, None), Path.cwd())[0], rel)


class OwnerBox(Base):
    """End to end, as Claude Code runs it: the session's command opens the owner's box; only approval acts."""
    def hook(self, mode, cmd):
        ev = {"tool_name": "Bash", "tool_input": {"command": cmd}, "tool_use_id": "toolu_9", "session_id": "s-1",
              "cwd": str(self.proj), "permission_mode": "default"}
        env = dict(os.environ)
        env.pop("PYTHONIOENCODING", None)
        r = subprocess.run([PY, "-I", str(HERE / "hook.py"), mode], input=json.dumps(ev), capture_output=True,
                           text=True, encoding="utf-8", env=env, timeout=60)
        self.assertEqual(r.returncode, 0, r.stderr)
        return json.loads(r.stdout)["hookSpecificOutput"] if r.stdout.strip() else {}

    def cmd(self, rest):
        return RUN + " " + str(HERE / "mem.py").replace("\\", "/") + f" optimizer --cwd {self.proj.as_posix()} {rest}"

    def shell(self, cmd):
        return subprocess.run(cmd, shell=True, capture_output=True, text=True, cwd=self.proj, env=dict(os.environ))

    def test_apply_through_the_box(self):
        self.run_with()
        rid = self.state()["run"]
        cmd = self.cmd(f"--apply {rid}")
        self.assertIn("no approval box was opened", self.shell(cmd).stderr)  # inside a script: nothing waits
        out = self.hook("pre-tool-use", cmd)
        self.assertEqual(out.get("permissionDecision"), "ask", out)
        self.assertIn("+Run the tests before a commit.", out["permissionDecisionReason"])
        self.assertIn("Import record deploy-region", out["permissionDecisionReason"])
        self.assertIn("changed nothing", self.shell(cmd).stdout)
        self.assertNotIn("Run the tests", (self.proj / "CLAUDE.md").read_text(encoding="utf-8"))
        said = self.hook("post-tool-use", cmd)["additionalContext"]
        self.assertIn("applied the background memory cleanup", said)
        self.assertIn("Run the tests before a commit.", (self.proj / "CLAUDE.md").read_text(encoding="utf-8"))
        run_dir = self.opt.folder(self.d, self.old) / rid
        self.assertEqual((run_dir / "backup" / "CLAUDE.md").read_text(encoding="utf-8"), "# Project\n\nBe brief.\n")
        rec = (self.d / "active" / "deploy-region.md").read_text(encoding="utf-8")
        self.assertIn((run_dir / "work" / "ledger.md").as_posix(), rec)
        self.assertFalse((run_dir / "inputs").exists())  # the copies go; the proof stays
        for proof in ("manifest.json", "diffs.md", "work/ledger.md", "work/review.md"):
            self.assertTrue((run_dir / proof).is_file(), proof)
        self.assertIn("+Run the tests", (run_dir / "diffs.md").read_text(encoding="utf-8"))
        self.assertEqual(self.state()["state"], "applied")
        self.assertEqual(self.runs()[-1][2], "optimizer-answer")
        self.assertTrue(self.runs()[-1][3].startswith("applied (run "))
        self.assertEqual([r[2] for r in self.runs()].count("optimizer"), 2)  # start and drafted rows of one run
        self.assertEqual(self.opt.at_start(self.d, str(self.proj), []), "")
        self.assertEqual(self.spawned, [])

    def test_an_original_changed_since_the_review_refuses(self):
        self.run_with()
        w(self.proj / "CLAUDE.md", "# Project\n\nBe brief. Edited.\n")
        out = self.hook("pre-tool-use", self.cmd(f"--apply {self.state()['run']}"))
        self.assertEqual(out.get("permissionDecision"), "deny")
        self.assertIn("CLAUDE.md changed since the review", out["permissionDecisionReason"])

    def test_a_blocked_row_blocks_its_file_however_the_path_is_written(self):
        """A destination './CLAUDE.md:5' passed check_ledger.py but missed the block."""
        for dest in ("./CLAUDE.md:5", "claude.md:5"):
            def draft_dot(run, dest=dest):
                draft(run)
                led = run / "work" / "ledger.md"
                w(led, led.read_text(encoding="utf-8").replace("| CLAUDE.md:5 |", f"| {dest} |"))
            self.opt.set_state(self.opt.folder(self.d, self.old), state="retry", fails=0)
            with unittest.mock.patch.object(self.opt, "cleaned_before", lambda d: False):
                self.run_with(draft=draft_dot, review=review_blocks, correct=lambda run: None,
                              **{"review-2": review_blocks})
            _, _, m = self.opt.drafted(self.d, str(self.proj))
            self.assertEqual([f["path"] for f in m["files"] if f["blocked"]], ["CLAUDE.md"], dest)

    def test_a_blocked_file_that_changed_doesnt_stop_the_rest(self):
        self.run_with(review=review_blocks, correct=lambda run: None, **{"review-2": review_blocks})
        w(self.proj / "CLAUDE.md", "# Project\n\nBe brief. Edited.\n")
        out = self.hook("pre-tool-use", self.cmd(f"--apply {self.state()['run']}"))
        self.assertEqual(out.get("permissionDecision"), "ask", out)
        self.assertIn("Import record deploy-region", out["permissionDecisionReason"])

    def test_a_record_key_taken_since_the_review_refuses(self):
        self.run_with()
        self.mem.import_items(self.d, [{"key": "deploy-region", "kind": "status", "statement": "Other.",
                                        "source": "owner 2026-12-01", "verified": "unknown",
                                        "valid": "until 2027-01-01", "decision": "import"}],
                              str(self.proj), self.mem.dt.date.today())
        out = self.hook("pre-tool-use", self.cmd(f"--apply {self.state()['run']}"))
        self.assertEqual(out.get("permissionDecision"), "deny")
        self.assertIn("deploy-region is in the store since the review", out["permissionDecisionReason"])

    def test_a_retired_memory_whose_check_no_longer_holds_refuses(self):
        self.run_with()
        w(self.proj / "build.sh", "echo\n")
        out = self.hook("pre-tool-use", self.cmd(f"--apply {self.state()['run']}"))
        self.assertEqual(out.get("permissionDecision"), "deny")
        self.assertIn("row 3's check no longer holds", out["permissionDecisionReason"])

    def test_a_resumed_apply_knows_its_own_record(self):
        self.run_with()
        rid = self.state()["run"]
        _, _, m = self.opt.drafted(self.d, str(self.proj))
        self.mem.import_items(self.d, [m["new_records"][0]["item"]], str(self.proj), self.mem.dt.date.today())
        out = self.hook("pre-tool-use", self.cmd(f"--apply {rid}"))
        self.assertEqual(out.get("permissionDecision"), "ask", out)

    def test_a_retirement_alone_reaches_the_box(self):
        def sort_store(run):
            sort(run)
            led = (run / "work" / "ledger.md").read_text(encoding="utf-8")
            w(run / "work" / "ledger.md", led + "| 4 | stale-note | 1 | Old note. | RETIRE | superseded by row 1 | CLAUDE.md:5 |\n")
        self.mem.import_items(self.d, [{"key": "stale-note", "kind": "status", "statement": "Old note.",
                                        "source": "owner 2026-12-01", "verified": "unknown",
                                        "valid": "until 2027-01-01", "decision": "import"}],
                              str(self.proj), self.mem.dt.date.today())
        with unittest.mock.patch.object(self.opt, "cleaned_before", lambda d: False):
            self.run_with(sort=sort_store, review=lambda run: w(run / "work" / "review.md",
                          "### 1. Rows 1, 2: x\n- Blocks: yes\nFINDINGS: 1\n"),
                          correct=lambda run: None, **{"review-2": lambda run: w(run / "work" / "review.md",
                          "### 1. Rows 1, 2: x\n- Blocks: yes\nFINDINGS: 1\n")})
        _, _, m = self.opt.drafted(self.d, str(self.proj))
        self.assertEqual(m["retire"], ["stale-note"])
        box, plan = self.opt.plan_text(self.d, str(self.proj), m["run"], "apply")
        self.assertIn("retires (each only if its new home is in place): stale-note (row 4: superseded by row 1)", box)

    def test_held_back_items_get_a_new_run_by_themselves(self):
        """What the review blocked was closed for good after the apply, and nobody was
        told. Now the apply says so, and the next session start runs again, counted toward the limit of 3."""
        self.run_with(review=review_blocks, correct=lambda run: None, **{"review-2": review_blocks})
        self.assertEqual(self.state()["fails"], 1)
        rid = self.state()["run"]
        cmd = self.cmd(f"--apply {rid}")
        self.assertEqual(self.hook("pre-tool-use", cmd).get("permissionDecision"), "ask")
        said = self.hook("post-tool-use", cmd)["additionalContext"]
        self.assertIn("Held back (blocked, not applied): CLAUDE.md", said)
        self.assertIn("Don't move the old memory folder to the trash", said)
        self.assertIn("at the next session start", said)
        self.assertEqual((self.state()["state"], self.state()["fails"]), ("held back", 1))
        self.assertTrue((self.d / "active" / "deploy-region.md").is_file())  # what passed was applied
        self.opt.at_start(self.d, str(self.proj), [])
        self.assertEqual(len(self.spawned), 1)  # started again, though the import makes the history say onboarded
        said = self.run_with(**{"draft-repair": lambda run: None})
        self.assertFalse(said.startswith("not needed"), said)  # it ran (the canned ledger lacks the new record)
        self.assertEqual(self.seen[-1][0], "draft-repair")

    def test_held_back_runs_stop_after_three(self):
        for _ in range(3):
            self.opt.set_state(self.opt.folder(self.d, self.old), **dict(self.state(), state="retry"))
            self.run_with(review=review_blocks, correct=lambda run: None, **{"review-2": review_blocks})
        self.assertEqual(self.state()["fails"], 3)
        cmd = self.cmd(f"--apply {self.state()['run']}")
        self.hook("pre-tool-use", cmd)
        said = self.hook("post-tool-use", cmd)["additionalContext"]
        self.assertIn("memgate stopped after 3 runs in a row", said)
        self.assertIn("--retry", said)
        tell = []
        self.opt.at_start(self.d, str(self.proj), tell)
        self.assertEqual(self.spawned, [])
        self.assertIn("held items back 3 times", tell[0])

    def test_retry_of_a_failed_run_says_it_runs_again_by_itself(self):
        self.opt.set_state(self.opt.folder(self.d, self.old), state="failed", fails=1, run="r1", reason="x")
        with self.assertRaises(ValueError) as e:
            self.opt.plan_text(self.d, str(self.proj), "", "retry")
        self.assertIn("runs again by itself at the next session start", str(e.exception))
        self.assertIn("1 of 3 failure(s)", str(e.exception))

    def test_a_rerun_leaves_out_what_the_first_apply_imported(self):
        """The record the first apply imported has its old memory's name, so the rerun
        for the held-back items failed at once ('share the name'), twice, then stopped. Run here end to end."""
        (self.old / "project_deploy.md").rename(self.old / "project-deploy.md")
        def sort_dash(run):
            sort(run)
            led = run / "work" / "ledger.md"
            w(led, led.read_text(encoding="utf-8").replace("| project_deploy |", "| project-deploy |"))
        def draft_same_name(run):
            draft(run)
            recs = run / "work" / "drafts" / "records"
            item = json.loads((recs / "deploy-region.json").read_text(encoding="utf-8"))
            (recs / "deploy-region.json").unlink()
            item["key"] = "project-deploy"
            item.pop("origin")
            w(recs / "project-deploy.json", json.dumps(item))
            led = run / "work" / "ledger.md"
            w(led, led.read_text(encoding="utf-8").replace("deploy-region.json", "project-deploy.json"))
        self.run_with(sort=sort_dash, draft=draft_same_name, review=review_blocks, correct=lambda run: None,
                      **{"review-2": review_blocks})
        first = self.state()["run"]
        cmd = self.cmd(f"--apply {first}")
        self.hook("pre-tool-use", cmd)
        self.hook("post-tool-use", cmd)
        self.assertEqual(self.state()["state"], "held back")
        self.assertTrue((self.d / "active" / "project-deploy.md").is_file())
        kept = (self.opt.folder(self.d, self.old) / first / "work" / "drafts" / "records" / "project-deploy.json")
        def sort_again(run):  # what is left: the held-back instruction, the old script, and the new record
            sort_dash(run)
            led = run / "work" / "ledger.md"
            w(led, led.read_text(encoding="utf-8").replace("a status that changes", "already a record"))
        def draft_again(run):
            draft_same_name(run)
            w(run / "work" / "drafts" / "records" / "project-deploy.json", kept.read_text(encoding="utf-8"))
            led = run / "work" / "ledger.md"
            w(led, led.read_text(encoding="utf-8").replace("| already a record |  |",
                                                           "| already a record | records/project-deploy.json:1 |"))
        said = self.run_with(sort=sort_again, draft=draft_again)
        self.assertTrue(said.startswith("drafted"), said)
        rid = self.state()["run"]
        _, _, m = self.opt.drafted(self.d, str(self.proj))
        self.assertEqual(m["imported_before"], ["project-deploy.md"])
        self.assertNotIn("project-deploy.md", m["old"])
        self.assertEqual(m["new_records"], [])  # not imported twice
        self.hook("pre-tool-use", self.cmd(f"--apply {rid}"))
        said = self.hook("post-tool-use", self.cmd(f"--apply {rid}"))["additionalContext"]
        self.assertIn("applied the background memory cleanup", said)
        self.assertEqual((self.state()["state"], self.state()["fails"]), ("applied", 0))
        self.assertEqual((self.proj / "CLAUDE.md").read_text(encoding="utf-8").count("Run the tests before a commit."), 1)

    def test_a_memory_split_with_a_held_back_line_stays_in_the_rerun(self):
        """A memory whose record was imported but whose line for CLAUDE.md was held back is drafted again."""
        def sort_split(run):
            sort(run)
            led = run / "work" / "ledger.md"
            w(led, led.read_text(encoding="utf-8")
              + "| 4 | project_deploy | 1 | Deploys go to West US. | FILE CLAUDE.md | also a rule here |  |\n")
        def draft_split(run):
            draft(run)
            w(run / "work" / "drafts" / "CLAUDE.md", "# Project\n\nBe brief.\n\nRun the tests before a commit.\n"
                                                     "Deploys go to West US.\n")
            led = run / "work" / "ledger.md"
            w(led, led.read_text(encoding="utf-8").replace("| also a rule here |  |", "| also a rule here | CLAUDE.md:6 |"))
        for split in (False, True):
            self.opt.set_state(self.opt.folder(self.d, self.old), state="retry", fails=0)
            with unittest.mock.patch.object(self.opt, "cleaned_before", lambda d: False):
                said = self.run_with(review=review_blocks, correct=lambda run: None, **{"review-2": review_blocks},
                                     **({"sort": sort_split, "draft": draft_split} if split else {}))
            self.assertTrue(said.startswith("drafted"), said)
            o = self.opt.folder(self.d, self.old)
            _, _, m = self.opt.drafted(self.d, str(self.proj))
            m["state"] = "applied"  # as the apply leaves it, without importing (the next pass imports the same key)
            (o / m["run"] / "manifest.json").write_text(json.dumps(m), encoding="utf-8")
            self.assertEqual("project_deploy" in self.opt.imported_before(o), not split, split)
            (o / m["run"] / "manifest.json").unlink()

    def test_the_owners_cleaned_up_answer_still_stops_a_failed_cleanup(self):
        """Once any state existed, the history no longer stopped the run. A rerun the
        cleanup asked for itself (held back, a retry) still goes on."""
        self.mem.import_items(self.d, [{"key": "x-rule", "kind": "rule", "statement": "Be brief.",
                                        "source": "owner 2026-12-01", "verified": "unknown", "valid": "standing",
                                        "decision": "import"}], str(self.proj), self.mem.dt.date.today())
        o = self.opt.folder(self.d, self.old)
        self.opt.set_state(o, state="failed", run="r1", fails=1)
        self.assertTrue(self.run_with().startswith("not needed"))
        self.assertEqual(self.seen, [])
        self.opt.retry(self.d, str(self.proj))
        self.assertFalse(self.run_with(**{"draft-repair": lambda run: None}).startswith("not needed"))
        self.assertEqual(self.seen[0][0], "sort")  # it ran (the canned ledger lacks the store record, so it fails)

    def test_a_rerun_blocked_again_waits_as_held_back_and_stops_at_three(self):
        """A rerun whose items were all blocked again sat as a draft the box
        refused, said 'drafted' at every start, and never reached the stop."""
        self.run_with(review=review_blocks, correct=lambda run: None, **{"review-2": review_blocks})
        cmd = self.cmd(f"--apply {self.state()['run']}")
        self.hook("pre-tool-use", cmd)
        self.hook("post-tool-use", cmd)
        self.assertEqual((self.state()["state"], self.state()["fails"]), ("held back", 1))
        kept = next(self.opt.folder(self.d, self.old).glob("*/work/drafts/records/deploy-region.json"))
        def draft_kept(run):  # the record is in the store now: drafted as it is, so only CLAUDE.md is left
            draft(run)
            w(run / "work" / "drafts" / "records" / "deploy-region.json", kept.read_text(encoding="utf-8"))
        def sort_kept(run):  # the old memory became that record: the rerun sorts the record
            sort(run)
            led = run / "work" / "ledger.md"
            w(led, led.read_text(encoding="utf-8").replace("| project_deploy |", "| deploy-region |"))
        for n in (2, 3):
            said = self.run_with(sort=sort_kept, draft=draft_kept, review=review_blocks, correct=lambda run: None,
                                 **{"review-2": review_blocks})
            self.assertTrue(said.startswith("held back"), said)
            self.assertEqual((self.state()["state"], self.state()["fails"]), ("held back", n))
        tell = []
        self.assertTrue(self.run_with().startswith("not needed"))
        self.opt.at_start(self.d, str(self.proj), tell)
        self.assertIn("held items back 3 times", tell[0])

    def test_a_blocked_row_blocks_its_record_however_the_path_is_written(self):
        """'./records/x.json:1' passed check_ledger.py but missed the block."""
        blocks_2 = lambda run: w(run / "work" / "review.md", "### 1. Rows 2: x\n- Blocks: yes\n\nFINDINGS: 1\n")
        def draft_dot(run):
            draft(run)
            led = run / "work" / "ledger.md"
            w(led, led.read_text(encoding="utf-8").replace("| records/deploy-region.json:1 |",
                                                           "| ./records/deploy-region.json:1 |"))
        with unittest.mock.patch.object(self.opt, "cleaned_before", lambda d: False):
            self.run_with(draft=draft_dot, review=blocks_2, correct=lambda run: None, **{"review-2": blocks_2})
        _, _, m = self.opt.drafted(self.d, str(self.proj))
        self.assertTrue(m["new_records"][0]["blocked"])

    def test_the_box_says_when_held_items_stop_the_cleanup(self):
        """The box promised a new run even when this apply reaches the limit."""
        self.run_with(review=review_blocks, correct=lambda run: None, **{"review-2": review_blocks})
        box, _ = self.opt.plan_text(self.d, str(self.proj), self.state()["run"], "apply")
        self.assertIn("a new run drafts them again in the background", box)
        self.opt.set_state(self.opt.folder(self.d, self.old), fails=3)
        box, _ = self.opt.plan_text(self.d, str(self.proj), self.state()["run"], "apply")
        self.assertIn("memgate then stops after 3 runs in a row", box)
        self.assertNotIn("a new run drafts them again", box)
        self.assertNotIn("blocked by the review", self.state()["reason"])

    def test_an_unrelated_record_change_does_not_void_the_draft(self):
        """Any record changed while the draft waited made it unappliable."""
        self.mem.import_items(self.d, [{"key": "other-note", "kind": "status", "statement": "Unrelated.",
                                        "source": "owner 2026-12-01", "verified": "unknown",
                                        "valid": "until 2027-01-01", "decision": "import"}],
                              str(self.proj), self.mem.dt.date.today())
        def sort_store(run):
            sort(run)
            led = run / "work" / "ledger.md"
            w(led, led.read_text(encoding="utf-8") + "| 4 | other-note | 1 | Unrelated. | KEEP | as it is |  |\n")
        def draft_store(run):
            draft(run)
            w(run / "work" / "drafts" / "records" / "other-note.json", json.dumps({
                "key": "other-note", "kind": "status", "statement": "Unrelated.", "source": "owner 2026-12-01",
                "verified": "unknown", "valid": "until 2027-01-01"}))
            led = run / "work" / "ledger.md"
            w(led, led.read_text(encoding="utf-8").replace("| as it is |  |", "| as it is | records/other-note.json:1 |"))
        with unittest.mock.patch.object(self.opt, "cleaned_before", lambda d: False):
            said = self.run_with(sort=sort_store, draft=draft_store)
        _, _, m = self.opt.drafted(self.d, str(self.proj))
        self.assertNotIn("other-note", [r["key"] for r in m["new_records"]])  # kept as it is: the plan doesn't touch it
        self.assertTrue(said.startswith("drafted"), said)
        rec = self.d / "active" / "other-note.md"
        w(rec, rec.read_text(encoding="utf-8").replace("Unrelated.", "Unrelated, and edited."))
        out = self.hook("pre-tool-use", self.cmd(f"--apply {self.state()['run']}"))
        self.assertEqual(out.get("permissionDecision"), "ask", out)

    def test_a_retry_box_is_bound_to_the_run_it_replaces(self):
        self.run_with()
        _, plan = self.opt.plan_text(self.d, str(self.proj), "", "retry")
        self.assertEqual(plan["run"], self.state()["run"])

    def test_retry_of_a_drafted_run_keeps_its_diffs(self):
        self.run_with()
        rid = self.state()["run"]
        retry = self.cmd("--retry")
        self.assertEqual(self.hook("pre-tool-use", retry).get("permissionDecision"), "ask")
        self.assertIn("runs again", self.hook("post-tool-use", retry)["additionalContext"])
        run_dir = self.opt.folder(self.d, self.old) / rid
        self.assertIn("+Run the tests", (run_dir / "diffs.md").read_text(encoding="utf-8"))
        self.assertFalse((run_dir / "inputs").exists())

    def test_a_change_between_the_box_and_the_approval_does_nothing(self):
        self.run_with()
        cmd = self.cmd(f"--apply {self.state()['run']}")
        self.assertEqual(self.hook("pre-tool-use", cmd).get("permissionDecision"), "ask")
        w(self.proj / "CLAUDE.md", "# Project\n\nBe brief. Edited.\n")
        self.assertIn("nothing more done", self.hook("post-tool-use", cmd)["additionalContext"])
        self.assertEqual(self.state()["state"], "drafted")

    def test_decline_keeps_the_proof_and_retry_starts_again(self):
        self.run_with()
        rid = self.state()["run"]
        cmd = self.cmd(f"--decline {rid}")
        self.assertEqual(self.hook("pre-tool-use", cmd).get("permissionDecision"), "ask")
        self.assertIn("declined", self.hook("post-tool-use", cmd)["additionalContext"])
        self.assertEqual((self.proj / "CLAUDE.md").read_text(encoding="utf-8"), "# Project\n\nBe brief.\n")
        self.assertEqual(self.state()["state"], "declined")
        self.assertEqual(self.runs()[-1][2:4][0], "optimizer-answer")
        self.assertTrue(self.runs()[-1][3].startswith("declined (run "))
        self.assertEqual(self.opt.at_start(self.d, str(self.proj), []), "")
        self.assertEqual(self.spawned, [])
        retry = self.cmd("--retry")
        self.assertEqual(self.hook("pre-tool-use", retry).get("permissionDecision"), "ask")
        self.assertIn("runs again", self.hook("post-tool-use", retry)["additionalContext"])
        self.opt.at_start(self.d, str(self.proj), [])
        self.assertEqual(len(self.spawned), 1)

    def test_refusals(self):
        self.run_with()
        rid = self.state()["run"]
        for why, cmd in {"not alone": self.cmd(f"--apply {rid}") + " ; echo x",
                         "another run": self.cmd("--apply 0123456789ab"),
                         "--cwd first": self.cmd(f"--apply {rid}").replace(
                             f" optimizer --cwd {self.proj.as_posix()}", f" --cwd {self.proj.as_posix()} optimizer")}.items():
            with self.subTest(why):
                self.assertEqual(self.hook("pre-tool-use", cmd).get("permissionDecision"), "deny")


class StoreRecords(Base):
    """The store's own records in the sort (as in one project, 2026-12-08): one reworded, one unchanged, one moved
    into a file, one renamed. Before 1.11.1 each reworded or unchanged one was blocked ("the store already has a
    record"), and the moved and renamed ones were never retired, so they stayed beside their new home."""
    STORE = {"deploy-note": "Deploys go to East US.", "same-note": "Ship on Fridays.",
             "menu-rule": "The menu lives in menu.py.", "repo-list": "Related repos: a, b."}

    hook, cmd = OwnerBox.hook, OwnerBox.cmd

    def setUp(self):
        super().setUp()
        self.mem.import_items(self.d, [{"key": k, "kind": "status", "statement": s, "source": "owner 2026-12-01",
                                        "verified": "unknown", "valid": "until 2027-01-01", "decision": "import"}
                                       for k, s in self.STORE.items()]
                              + [{"key": "rule-note", "kind": "rule", "statement": "Ask before a deploy.",
                                  "source": "owner 2026-12-01", "verified": "unknown", "valid": "standing",
                                  "decision": "import"}], str(self.proj), self.mem.dt.date.today())
        self.more = lambda run: None  # a test's own change to the drafts
        p = unittest.mock.patch.object(self.opt, "cleaned_before", lambda d: False)
        p.start()
        self.addCleanup(p.stop)

    @staticmethod
    def rec(key, statement, **more):
        return json.dumps({"key": key, "kind": "status", "statement": statement, "source": "LEDGER",
                           "verified": "unknown", "valid": "until 2027-01-01", **more})

    def sort_store(self, run):
        sort(run)
        led = (run / "work" / "ledger.md").read_text(encoding="utf-8")
        w(run / "work" / "ledger.md", led +
          "| 4 | deploy-note | 1 | Deploys go to East US. | KEEP | reworded |  |\n"
          "| 5 | `same-note` | 1 | Ship on Fridays. | KEEP | as it is |  |\n"
          "| 6 | menu-rule | 1 | The menu lives in menu.py. | FILE CLAUDE.md | a rule for the project |  |\n"
          "| 7 | repo-list | 1 | Related repos: a, b. | KEEP | renamed |  |\n"
          "| 8 | same-note | 2 | Ship on Mondays. | RETIRE | superseded by row 5 | records/same-note.json:1 |\n"
          "| 9 | rule-note | 1 | Ask before a deploy. | KEEP | owner's rule reworded |  |\n")

    def draft_store(self, run):
        draft(run)
        w(run / "work" / "drafts" / "CLAUDE.md",
          "# Project\n\nBe brief.\n\nRun the tests before a commit.\n\nThe menu lives in menu.py.\n")
        recs = run / "work" / "drafts" / "records"
        w(recs / "deploy-note.json", self.rec("deploy-note", "Deploys go to West US since December."))
        w(recs / "same-note.json", self.rec("same-note", "Ship on Fridays."))
        w(recs / "repo-paths.json", self.rec("repo-paths", "Related repos: a, b."))
        w(recs / "rule-note.json", self.rec("rule-note", "Ask the owner before any deploy.", kind="rule", valid="standing"))
        led = (run / "work" / "ledger.md").read_text(encoding="utf-8")
        for what, where in (("reworded", "records/deploy-note.json:1"), ("as it is", "records/same-note.json:1"),
                            ("a rule for the project", "CLAUDE.md:7"), ("renamed", "records/repo-paths.json:1"),
                            ("owner's rule reworded", "records/rule-note.json:1")):
            led = led.replace(f"| {what} |  |", f"| {what} | {where} |")
        w(run / "work" / "ledger.md", led)
        self.more(run)

    def drafted(self, **script):
        self.run_with(sort=self.sort_store, draft=self.draft_store, **script)
        return self.opt.drafted(self.d, str(self.proj))[2]

    def test_a_reworded_record_is_an_update_and_moved_or_renamed_ones_retire(self):
        m = self.drafted()
        recs = {r["key"]: r for r in m["new_records"]}
        self.assertEqual(sorted(recs), ["deploy-note", "deploy-region", "repo-paths", "rule-note"])  # same-note: as is
        self.assertEqual(recs["deploy-note"]["blocked"], [])
        self.assertEqual(recs["deploy-note"]["update"]["fields"], {"statement": "Deploys go to West US since December."})
        self.assertEqual(m["retire"], ["menu-rule", "repo-list"])  # same-note: one row retired, one kept
        rid = m["run"]
        cmd = self.cmd(f"--apply {rid}")
        out = self.hook("pre-tool-use", cmd)
        self.assertEqual(out.get("permissionDecision"), "ask", out)
        box = out["permissionDecisionReason"]
        self.assertIn("Update record deploy-note (rev 1 -> 2", box)
        self.assertIn("was: Deploys go to East US.", box)
        self.assertIn("now: Deploys go to West US since December.", box)
        self.assertIn("menu-rule (moved to CLAUDE.md); repo-list (moved to record repo-paths)", box)
        self.assertFalse([p for p in m["problems"] if "rule-note" in p])  # the owner's source stays: no repair asked
        self.assertEqual(recs["rule-note"]["blocked"], [])
        said = self.hook("post-tool-use", cmd)["additionalContext"]
        self.assertIn("2 updated: deploy-note (rev 2), rule-note (rev 2)", said)
        self.assertIn("- menu-rule: moved to CLAUDE.md", said)
        text = (self.d / "active" / "deploy-note.md").read_text(encoding="utf-8")
        self.assertIn("Deploys go to West US since December.", text)
        self.assertIn("rev: 2", text)
        self.assertIn("source: owner 2026-12-01", text)  # LEDGER gives no source of its own: the owner's stays
        self.assertTrue(list((self.d / "archive").glob("deploy-note.rev1*.md")))
        self.assertIn("Ship on Fridays.", (self.d / "active" / "same-note.md").read_text(encoding="utf-8"))
        self.assertTrue((self.d / "active" / "repo-paths.md").is_file())

    def draft_lost(self, run):
        self.draft_store(run)
        w(run / "work" / "drafts" / "records" / "deploy-note.json",
          self.rec("deploy-note", "Deploys go to West US since December.", source="https://example.com/deploys"))

    def test_an_owner_rule_that_loses_its_mark_is_named(self):
        self.run_with(auto=True, sort=self.sort_store, draft=self.draft_lost, **{"draft-repair": lambda run: None})
        self.assertIn("No longer marked as yours, so later changes to them won't ask you either: deploy-note",
                      self.state()["report"])

    def test_an_owner_rule_that_loses_its_mark_is_named_after_a_resumed_apply(self):
        """The first attempt rewrote deploy-note without the owner mark, then failed."""
        real, n = self.mem.import_items, []
        def once(*a, **k):
            n.append(1)
            if len(n) == 1:
                raise OSError("store busy")
            return real(*a, **k)
        with unittest.mock.patch.object(self.opt.mem_mod(), "import_items", once):
            self.run_with(auto=True, sort=self.sort_store, draft=self.draft_lost, **{"draft-repair": lambda run: None})
            self.assertEqual(self.state()["state"], "drafted")
            self.run_with(auto=True)
        r = self.state()["report"]
        self.assertIn("updated: deploy-note, rule-note", r)
        self.assertIn("No longer marked as yours, so later changes to them won't ask you either: deploy-note", r)
        self.assertIn("changes to deploy-note won't ask you first", r.split(self.opt.DETAILS)[0])  # in the owner's line too

    def test_a_hand_answer_while_the_apply_starts_isnt_reported_as_applied(self):
        """A decline between the plan and apply() was reported as applied and retired the
        owner's rule whose new home was never written."""
        real = self.opt.plan_text
        def plan_then_decline(d, cwd, rid, op):
            out = real(d, cwd, rid, op)
            if op == "apply":
                self.opt.decline(d, cwd, rid)
            return out
        before = (self.proj / "CLAUDE.md").read_text(encoding="utf-8")
        with unittest.mock.patch.object(self.opt, "plan_text", plan_then_decline):
            said = self.run_with(auto=True, sort=self.sort_store, draft=self.draft_store)
        self.assertIn("answered meanwhile", said)
        self.assertEqual(self.state()["state"], "declined")
        self.assertEqual((self.proj / "CLAUDE.md").read_text(encoding="utf-8"), before)
        self.assertTrue((self.d / "active" / "menu-rule.md").is_file())
        self.assertNotIn("Of your own rules", self.state().get("report") or "")

    def test_a_long_error_doesnt_hide_what_was_already_written(self):
        """A Windows error with a long path cut 'already written' off the notice."""
        def boom(*a, **k):
            raise PermissionError(13, "The process cannot access the file because it is being used by another process",
                                  "C:/Users/someone/AppData/Local/Temp/a-long-folder-name-here/another-folder/file.txt")
        with unittest.mock.patch.object(self.opt.mem_mod(), "import_items", boom):
            for _ in range(3):
                self.run_with(auto=True, sort=self.sort_store, draft=self.draft_store)
        tell = []
        self.opt.at_start(self.d, str(self.proj), tell)
        self.assertIn("already written: CLAUDE.md (originals in", tell[0])
        status = self.opt.status_line(self.d, str(self.proj))
        self.assertIn("already written: CLAUDE.md (originals in", status)
        self.assertIn("stopped", status)

    def test_the_background_apply_changes_the_owners_own_records_too_and_names_them(self):
        """The owner's records are updated and retired without a box, and
        the report names each; the command line still refuses (only auto_apply passes owner_ok)."""
        with self.assertRaises(self.mem.Refused):
            self.mem.cmd_retire(self.d, __import__("argparse").Namespace(key="menu-rule", reason="x", by=""),
                                self.mem.dt.date.today())
        said = self.run_with(auto=True, sort=self.sort_store, draft=self.draft_store)
        self.assertIn("applied", said)
        s = self.state()
        self.assertEqual(s["state"], "applied")
        self.assertIn("Deploys go to West US since December.",
                      (self.d / "active" / "deploy-note.md").read_text(encoding="utf-8"))
        self.assertFalse((self.d / "active" / "menu-rule.md").exists())
        self.assertFalse((self.d / "active" / "repo-list.md").exists())
        self.assertTrue((self.d / "active" / "repo-paths.md").is_file())
        self.assertIn("2 updated, 2 retired", s["report"])
        self.assertIn("updated: deploy-note, rule-note; retired: menu-rule, repo-list", s["report"])
        self.assertNotIn("No longer marked as yours", s["report"])

    def test_a_record_merged_into_the_owners_record_is_retired_with_the_merge_written(self):
        """extra-note was retired while its merge into deploy-note (the owner's) was withheld,
        so the fact loaded nowhere. The merge is now written with the retirement."""
        self.mem.import_items(self.d, [{"key": "extra-note", "kind": "status", "statement": "Deploys need the VPN on.",
                                        "source": "https://example.com/vpn", "verified": "unknown",
                                        "valid": "until 2027-01-01", "decision": "import"}],
                              str(self.proj), self.mem.dt.date.today())
        def sort_more(run):
            self.sort_store(run)
            led = run / "work" / "ledger.md"
            w(led, led.read_text(encoding="utf-8")
              + "| 10 | extra-note | 1 | Deploys need the VPN on. | KEEP | merged |  |\n")
        def more(run):
            led = run / "work" / "ledger.md"
            w(led, led.read_text(encoding="utf-8").replace("| merged |  |", "| merged | records/deploy-note.json:1 |"))
            w(run / "work" / "drafts" / "records" / "deploy-note.json",
              self.rec("deploy-note", "Deploys go to West US since December; they need the VPN on."))
        self.more = more
        self.run_with(auto=True, sort=sort_more, draft=self.draft_store)
        s = self.state()
        self.assertFalse((self.d / "active" / "extra-note.md").exists(), s.get("report"))
        self.assertIn("they need the VPN on", (self.d / "active" / "deploy-note.md").read_text(encoding="utf-8"))

    def test_what_the_checks_block_is_not_applied_in_the_background(self):
        before = (self.proj / "CLAUDE.md").read_text(encoding="utf-8")
        self.run_with(auto=True, sort=self.sort_store, draft=self.draft_store, review=review_blocks,
                      correct=lambda run: None, **{"review-2": review_blocks})
        self.assertEqual((self.proj / "CLAUDE.md").read_text(encoding="utf-8"), before)
        s = self.state()
        self.assertIn("Held back", s["report"])
        self.assertTrue(s.get("rerun"), s)

    def test_an_apply_that_fails_stays_drafted_and_counts(self):
        def boom(*a, **k):
            raise OSError("disk full")
        with unittest.mock.patch.object(self.opt, "apply", boom):
            said = self.run_with(auto=True, sort=self.sort_store, draft=self.draft_store)
        self.assertIn("failed: the apply: OSError", said)
        s = self.state()
        self.assertEqual((s["state"], s["fails"]), ("drafted", 1))
        self.assertIn("applied", self.run_with(auto=True, sort=self.sort_store, draft=self.draft_store))
        self.assertEqual(self.state()["state"], "applied")

    def test_a_record_moved_into_a_blocked_file_is_not_retired(self):
        m = self.drafted(review=review_blocks, correct=lambda run: None, **{"review-2": review_blocks})
        self.assertTrue(next(f for f in m["files"] if f["path"] == "CLAUDE.md")["blocked"])
        self.assertEqual(m["retire"], ["repo-list"])

    def test_a_resumed_apply_knows_its_own_update(self):
        m = self.drafted()
        r = next(r for r in m["new_records"] if r["key"] == "deploy-note")
        self.mem.update_items(self.d, [("deploy-note", r["update"])], str(self.proj), self.mem.dt.date.today())
        out = self.hook("pre-tool-use", self.cmd(f"--apply {m['run']}"))
        self.assertEqual(out.get("permissionDecision"), "ask", out)

    def test_a_record_changed_by_someone_else_since_the_review_refuses(self):
        m = self.drafted()
        f = self.d / "active" / "deploy-note.md"
        w(f, f.read_text(encoding="utf-8").replace("East US.", "East US, mostly."))
        out = self.hook("pre-tool-use", self.cmd(f"--apply {m['run']}"))
        self.assertEqual(out.get("permissionDecision"), "deny")
        self.assertIn("record active/deploy-note.md changed since the review", out["permissionDecisionReason"])

    def test_a_shortened_statement_is_written_not_taken_as_done(self):
        """The old check matched substrings: a statement the original contains looked already applied."""
        self.more = lambda run: w(run / "work" / "drafts" / "records" / "deploy-note.json",
                                  self.rec("deploy-note", "Deploys go to East"))
        m = self.drafted()
        cmd = self.cmd(f"--apply {m['run']}")
        self.assertEqual(self.hook("pre-tool-use", cmd).get("permissionDecision"), "ask")
        self.assertIn("deploy-note (rev 2)", self.hook("post-tool-use", cmd)["additionalContext"])
        self.assertIn("rev: 2", (self.d / "active" / "deploy-note.md").read_text(encoding="utf-8"))

    def test_a_key_taken_during_the_run_stays_a_collision(self):
        def late(run):  # capture saves a record under the name the drafts give a new one
            self.mem.import_items(self.d, [{"key": "deploy-region", "kind": "status", "statement": "Other.",
                                            "source": "owner 2026-12-01", "verified": "unknown",
                                            "valid": "until 2027-01-01", "decision": "import"}],
                                  str(self.proj), self.mem.dt.date.today())
        self.more = late
        m = self.drafted()
        r = next(r for r in m["new_records"] if r["key"] == "deploy-region")
        self.assertNotIn("update", r)
        self.assertTrue(any("came into the store during this run" in b for b in r["blocked"]), r["blocked"])

    def test_an_explicit_unknown_verification_drops_the_old_date(self):
        # Codex 2026-12-08: reworded with verified 'unknown', the update kept the old date, so the old check
        # looked like it covered the new wording
        def dated(run):
            f = run / "inputs" / "store" / "active" / "deploy-note.md"
            w(f, f.read_text(encoding="utf-8").replace("verified: unknown", "verified: 2026-11-01"))
        self.more = dated
        m = self.drafted()
        up = next(r for r in m["new_records"] if r["key"] == "deploy-note")["update"]
        self.assertEqual(up["new"]["verified"], "unknown")
        self.assertEqual(up["was"].get("verified"), "2026-11-01")

    def test_the_box_shows_every_change_and_a_lost_owner_source(self):
        self.more = lambda run: w(run / "work" / "drafts" / "records" / "deploy-note.json", self.rec(
            "deploy-note", "Deploys go to West US since December.", source="https://example.com/deploys",
            verified="2026-12-01"))
        m = self.drafted()
        box = self.hook("pre-tool-use", self.cmd(f"--apply {m['run']}"))["permissionDecisionReason"]
        self.assertIn("- verified:\n    was: unknown\n    now: 2026-12-01", box)
        self.assertIn("later changes to this record won't need your approval", box)

    def test_a_file_destination_changed_since_the_review_refuses(self):
        """A row moved into a file the drafts leave as it is: the retirement rests on that file, so apply checks it."""
        w(self.proj / "AGENTS.md", "# Agents\n\nThe menu lives in menu.py.\n")
        live = self.proj / "CLAUDE.md"
        w(live, live.read_text(encoding="utf-8") + "\n@AGENTS.md\n")
        def same_agents(run):
            f = run / "work" / "drafts" / "CLAUDE.md"
            w(f, f.read_text(encoding="utf-8") + "\n@AGENTS.md\n")
            w(run / "work" / "drafts" / "AGENTS.md", "# Agents\n\nThe menu lives in menu.py.\n")
            led = (run / "work" / "ledger.md").read_text(encoding="utf-8")
            w(run / "work" / "ledger.md", led.replace("| FILE CLAUDE.md | a rule for the project | CLAUDE.md:7 |",
                                                      "| FILE AGENTS.md | a rule for the project | AGENTS.md:3 |"))
        self.more = same_agents
        m = self.drafted()
        self.assertIn("menu-rule", m["retire"])
        w(self.proj / "AGENTS.md", "# Agents\n")
        out = self.hook("pre-tool-use", self.cmd(f"--apply {m['run']}"))
        self.assertEqual(out.get("permissionDecision"), "deny")
        self.assertIn("AGENTS.md changed since the review", out["permissionDecisionReason"])

    def test_a_file_that_hides_a_destination_since_the_plan_refuses(self):
        """Codex round 3: a CLAUDE.local.md added after the plan left the moved rule where no Claude session reads it."""
        (self.proj / "CLAUDE.md").rename(self.proj / "AGENTS.md")
        def to_agents(run):
            w(run / "work" / "ledger.md", (run / "work" / "ledger.md").read_text(encoding="utf-8").replace("CLAUDE.md", "AGENTS.md"))
            (run / "work" / "drafts" / "CLAUDE.md").replace(run / "work" / "drafts" / "AGENTS.md")
        self.more = to_agents
        m = self.drafted()
        run_dir = self.opt.drafted(self.d, str(self.proj))[1]
        self.assertEqual(self.opt.changed(self.d, run_dir, m), [])
        w(self.proj / "CLAUDE.local.md", "Plain words.\n")
        why = self.opt.changed(self.d, run_dir, m)
        self.assertTrue(any("AGENTS.md" in x and "doesn't load it here" in x for x in why), why)

    def test_a_record_no_longer_valid_at_approval_refuses(self):
        m = self.drafted()
        mf = self.opt.drafted(self.d, str(self.proj))[1] / "manifest.json"
        doc = json.loads(mf.read_text(encoding="utf-8"))
        next(r for r in doc["new_records"] if r["key"] == "repo-paths")["record"]["valid"] = "until 2020-01-01"
        w(mf, json.dumps(doc))
        out = self.hook("pre-tool-use", self.cmd(f"--apply {m['run']}"))
        self.assertEqual(out.get("permissionDecision"), "deny")
        self.assertIn("record repo-paths is no longer valid", out["permissionDecisionReason"])

    def test_the_box_shows_a_cleared_author_and_a_field_with_a_line_break_is_refused(self):
        """Codex round 2: `by` was cleared but not shown; a line break in a field could write another field."""
        f = self.d / "active" / "deploy-note.md"
        rec = self.mem.parse(f.read_text(encoding="utf-8"))
        self.mem.atomic_write(f, self.mem.render({**rec, "by": "sess-old"}))
        self.mem.fingerprint(self.d, {**rec, "by": "sess-old"}, self.mem.dt.date.today())
        self.more = lambda run: w(run / "work" / "drafts" / "records" / "rule-note.json", self.rec(
            "rule-note", "Ask the owner before any deploy.", kind="rule", valid="standing",
            conditions="only on weekdays\nsource: https://example.com/x"))
        m = self.drafted(**{"draft-repair": lambda run: None})
        recs = {r["key"]: r for r in m["new_records"]}
        self.assertEqual(recs["deploy-note"]["update"]["fields"].get("by"), "")
        self.assertTrue(any("conditions has a line break" in p for p in m["problems"] + recs["rule-note"]["blocked"]),
                        (m["problems"], recs["rule-note"]["blocked"]))
        box = self.hook("pre-tool-use", self.cmd(f"--apply {m['run']}"))["permissionDecisionReason"]
        self.assertIn("- by:\n    was: sess-old\n    now: ", box)

    def test_a_record_with_the_same_text_from_elsewhere_is_not_taken_for_this_runs_import(self):
        """Codex round 2: an import counted as this run's when its statement merely appeared in the store's record."""
        m = self.drafted()
        self.mem.import_items(self.d, [{"key": "repo-paths", "kind": "status", "statement": "Related repos: a, b.",
                                        "source": "owner 2026-12-02", "verified": "unknown", "conditions": "on Tuesdays",
                                        "valid": "until 2027-01-01", "decision": "import"}],
                              str(self.proj), self.mem.dt.date.today())
        out = self.hook("pre-tool-use", self.cmd(f"--apply {m['run']}"))
        self.assertEqual(out.get("permissionDecision"), "deny", out)
        self.assertIn("a record repo-paths is in the store since the review (not this run's)",
                      out["permissionDecisionReason"])

    def test_a_run_drafted_before_the_exact_match_is_refused(self):
        """Codex round 3: a draft from before 1.11.1 has no planned hash, so only a looser match could tell its imports
        from a same-text record; it needs a fresh run instead."""
        m = self.drafted()
        run_dir = self.opt.drafted(self.d, str(self.proj))[1]
        self.assertEqual(self.opt.changed(self.d, run_dir, m), [])
        # shaped as 1.11.0 wrote them (optimize.py:615 at 07d219d): no record, no planned hash
        m.pop("planned_by")
        m["new_records"] = [{k: r[k] for k in ("key", "item", "sha", "blocked", "fields", "statement") if k in r}
                            for r in m["new_records"] if not r.get("update")]
        self.assertTrue(m["new_records"] and not any("record" in r for r in m["new_records"]))
        why = self.opt.changed(self.d, run_dir, m)
        self.assertTrue(any("drafted by an older memgate" in x for x in why), why)
        self.assertFalse(self.opt.ours(self.d / "active" / "repo-paths.md", m["new_records"][0]))
        # Codex 2026-12-08: one with no unblocked import (retirements, blocked records only) is refused too
        for r in m["new_records"]:
            r["blocked"] = ["row 1: the review blocks it"]
        why = self.opt.changed(self.d, run_dir, m)
        self.assertTrue(any("drafted by an older memgate" in x for x in why), why)

    def test_a_record_moved_into_an_unchanged_record_that_no_longer_loads_refuses(self):
        """Codex round 2: an unchanged destination wasn't checked, so one expired while the box waited still let the
        record moved into it retire."""
        def into_same(run):
            led = (run / "work" / "ledger.md").read_text(encoding="utf-8")
            w(run / "work" / "ledger.md", led.replace("| renamed | records/repo-paths.json:1 |",
                                                      "| renamed | records/same-note.json:1 |"))
            (run / "work" / "drafts" / "records" / "repo-paths.json").unlink()
        self.more = into_same
        m = self.drafted()
        self.assertIn("repo-list", m["retire"])
        self.assertNotIn("same-note", {r["key"] for r in m["new_records"]})  # as it is: not planned
        run_dir = self.opt.drafted(self.d, str(self.proj))[1]

        class Later(self.mem.dt.date):
            @classmethod
            def today(cls):
                return cls(2027, 6, 1)
        with unittest.mock.patch.object(self.opt, "dt", unittest.mock.Mock(date=Later)):
            why = self.opt.changed(self.d, run_dir, m)
        self.assertTrue(any(x.startswith("repo-list's new home same-note (") and "wouldn't load" in x for x in why), why)

    def test_a_record_moved_into_one_that_retires_too_stays(self):
        """Codex round 2: A moved to B and B retired: both were listed, which removes A's new home."""
        def into_retired(run):
            led = (run / "work" / "ledger.md").read_text(encoding="utf-8")
            led = led.replace("| renamed | records/repo-paths.json:1 |", "| renamed | records/menu-old.json:1 |")
            w(run / "work" / "ledger.md", led)
            (run / "work" / "drafts" / "records" / "repo-paths.json").unlink()
            w(run / "work" / "drafts" / "records" / "menu-old.json", self.rec("menu-old", "Related repos: a, b."))
        self.mem.import_items(self.d, [{"key": "menu-old", "kind": "status", "statement": "Old menu note.",
                                        "source": "owner 2026-12-01", "verified": "unknown",
                                        "valid": "until 2027-01-01", "decision": "import"}],
                              str(self.proj), self.mem.dt.date.today())
        orig = self.sort_store
        def sort_more(run):
            orig(run)
            led = (run / "work" / "ledger.md").read_text(encoding="utf-8")
            w(run / "work" / "ledger.md", led + "| 10 | menu-old | 1 | Old menu note. | RETIRE | superseded by row 7 | "
                                               "records/menu-old.json:1 |\n")
        self.sort_store = sort_more
        self.more = into_retired
        m = self.drafted(**{"draft-repair": lambda run: None})
        self.assertIn("menu-old", m["retire"], m)
        self.assertNotIn("repo-list", m["retire"])

class GitIgnore(Base):
    """AGENTS.md and CLAUDE.md are always git-ignored before the cleanup writes them: an
    existing .gitignore gets them added, and one is made if there is none."""

    def setUp(self):
        super().setUp()
        self.git("init", "-q")
        self.git("remote", "add", "origin", "https://github.com/example/shown.git")
        gh = unittest.mock.patch.object(self.opt, "gh_visibility", return_value="PUBLIC")
        self.gh_patch = gh
        self.gh = gh.start()
        self.addCleanup(gh.stop)

    def git(self, *args):
        return subprocess.run(["git", "-c", "user.name=t", "-c", "user.email=t@example.com", *args],
                              cwd=self.proj, capture_output=True, text=True)

    def ignored(self, name):
        return self.git("check-ignore", "-q", "--", name).returncode == 0

    def test_a_gitignore_is_made_when_there_is_none(self):
        said = self.run_with(auto=True)
        self.assertEqual(self.state()["state"], "applied", said)
        self.assertIn("/CLAUDE.md", (self.proj / ".gitignore").read_text(encoding="utf-8"))
        self.assertTrue(self.ignored("CLAUDE.md"))
        self.assertIn("Added to .gitignore first, so they stay on this computer: AGENTS.md, CLAUDE.md", said)
        self.assertTrue(self.ignored("AGENTS.md"))  # both names, though only CLAUDE.md is written
        self.assertIn("a new file; undo is deleting it", self.state()["report"])  # the next start's notice
        self.assertIn("(not CLAUDE.md: git-ignored)", said)

    def test_an_existing_gitignore_keeps_its_lines_and_endings(self):
        old = b"*.log\r\nbuild/"  # CRLF, no newline at the end
        (self.proj / ".gitignore").write_bytes(old)
        said = self.run_with(auto=True)
        data = (self.proj / ".gitignore").read_bytes()
        self.assertTrue(data.startswith(old + b"\r\n\r\n"), data)
        self.assertTrue(data.endswith(b"/CLAUDE.md\r\n"), data)
        self.assertNotIn(b"\n", data.replace(b"\r\n", b""))
        self.assertTrue(self.ignored("CLAUDE.md"))
        run_dir = self.opt.folder(self.d, self.old) / self.state()["run"]
        self.assertEqual((run_dir / "backup" / ".gitignore").read_bytes(), old)
        self.assertIn("Added to .gitignore", said)

    def test_a_file_already_ignored_leaves_the_gitignore_alone(self):
        w(self.proj / ".gitignore", "CLAUDE.md\nAGENTS.md\n")
        said = self.run_with(auto=True)
        self.assertEqual(self.state()["state"], "applied", said)
        self.assertEqual((self.proj / ".gitignore").read_text(encoding="utf-8"), "CLAUDE.md\nAGENTS.md\n")
        self.assertNotIn("Added to .gitignore", said)

    def test_a_tracked_file_is_ignored_and_named_as_still_tracked(self):
        self.git("add", "CLAUDE.md")
        self.git("commit", "-q", "-m", "x")
        said = self.run_with(auto=True)
        self.assertEqual(self.state()["state"], "applied", said)
        self.assertIn("/CLAUDE.md", (self.proj / ".gitignore").read_text(encoding="utf-8"))
        self.assertIn("Still tracked by git", said)
        self.assertNotIn("git-ignored)", said)  # a tracked file is still committed by name
        self.assertIn("Still tracked by git, so a commit still includes them: CLAUDE.md", self.state()["report"])
        self.assertIn("git still tracks CLAUDE.md", self.state()["report"].split(self.opt.DETAILS)[0])
        before = (self.proj / ".gitignore").read_bytes()
        run_dir = self.opt.folder(self.d, self.old) / self.state()["run"]
        self.assertEqual(self.opt.ignore_in_git(self.proj, ["CLAUDE.md"], run_dir, {}), ([], ["CLAUDE.md"]))
        self.assertEqual((self.proj / ".gitignore").read_bytes(), before)  # a retry adds nothing again

    def test_git_that_cannot_run_writes_nothing(self):
        steps = self.opt.capture.load()[1]
        with unittest.mock.patch.object(steps, "git", return_value=(None, "")):
            self.run_with(auto=True)
        self.assertNotEqual(self.state()["state"], "applied")
        self.assertEqual((self.proj / "CLAUDE.md").read_text(encoding="utf-8"), "# Project\n\nBe brief.\n")

    def test_a_cleanup_writing_no_instruction_file_needs_no_git(self):
        steps = self.opt.capture.load()[1]
        with unittest.mock.patch.object(steps, "git", return_value=(None, "")):
            self.assertEqual(self.opt.ignore_in_git(self.proj, [".claude/agents/x.md"], Path(tempfile.mkdtemp()), {}),
                             ([], []))

    def test_a_repository_git_cannot_read_writes_nothing(self):
        steps = self.opt.capture.load()[1]
        with unittest.mock.patch.object(steps, "git", return_value=(128, "")):  # e.g. dubious ownership
            with self.assertRaises(RuntimeError):
                self.opt.ignore_in_git(self.proj, ["CLAUDE.md"], Path(tempfile.mkdtemp()), {})

    def test_a_deeper_rule_that_re_includes_the_file_stops_the_write(self):
        w(self.proj / "sub" / ".gitignore", "!CLAUDE.md\n")
        with self.assertRaises(RuntimeError):
            self.opt.ignore_in_git(self.proj, ["sub/CLAUDE.md"], Path(tempfile.mkdtemp()), {})

    def test_a_bracket_in_a_folder_name_is_matched_literally(self):
        run_dir = Path(tempfile.mkdtemp())
        self.opt.ignore_in_git(self.proj, ["a[1]/CLAUDE.md"], run_dir, {})
        self.assertTrue(self.ignored("a[1]/CLAUDE.md"))
        self.assertFalse(self.ignored("a1/CLAUDE.md"))

    def test_a_private_repository_gets_no_gitignore(self):
        self.gh.return_value = "PRIVATE"
        said = self.run_with(auto=True)
        self.assertEqual(self.state()["state"], "applied", said)
        self.assertFalse((self.proj / ".gitignore").exists())
        self.assertIn("Not added to .gitignore: AGENTS.md, CLAUDE.md, because the repository is private on GitHub: "
                      "example/shown", said)
        self.assertIn("It didn't add these to .gitignore: AGENTS.md, CLAUDE.md, because the repository is private",
                      self.state()["report"])
        self.gh.assert_called_with("example/shown")

    def test_a_checkout_with_no_remote_gets_no_gitignore(self):
        self.git("remote", "remove", "origin")
        said = self.run_with(auto=True)
        self.assertFalse((self.proj / ".gitignore").exists())
        self.assertIn("the checkout had no remote when the cleanup checked", said)
        self.assertIn("It didn't add these to .gitignore", self.state()["report"])
        self.gh.assert_not_called()

    def test_a_private_repository_cleaned_before_keeps_its_rules(self):
        w(self.proj / ".gitignore", "/AGENTS.md\n/CLAUDE.md\n")  # added by 1.14.2
        self.gh.return_value = "PRIVATE"
        said = self.run_with(auto=True)
        self.assertEqual(self.state()["state"], "applied", said)
        self.assertNotIn("Not added to .gitignore", said)
        self.assertIn("(not CLAUDE.md: git-ignored)", said)

    def test_a_tracked_file_in_a_private_repository_stays_in_the_commit_line(self):
        w(self.proj / ".gitignore", "/CLAUDE.md\n")
        self.git("add", "-f", "CLAUDE.md")
        self.git("commit", "-q", "-m", "x")
        self.gh.return_value = "PRIVATE"
        said = self.run_with(auto=True)
        self.assertEqual(self.state()["state"], "applied", said)
        self.assertIn("Not added to .gitignore: AGENTS.md", said)
        self.assertNotIn("git-ignored)", said)  # tracked: a commit still includes it

    def test_a_linked_gitignore_stops_only_an_edit(self):
        target = self.proj.parent / f"{self.proj.name}-ignore-target"
        target.write_text("/AGENTS.md\n/CLAUDE.md\n", encoding="utf-8")  # git doesn't read it
        self.addCleanup(target.unlink, missing_ok=True)
        try:
            (self.proj / ".gitignore").symlink_to(target)
        except OSError:
            self.skipTest("no symlinks here")
        self.gh.return_value = "PRIVATE"
        self.opt.ignore_in_git(self.proj, ["CLAUDE.md"], Path(tempfile.mkdtemp()), {})  # private: not edited
        self.gh.return_value = "PUBLIC"
        with self.assertRaises(RuntimeError):
            self.opt.ignore_in_git(self.proj, ["CLAUDE.md"], Path(tempfile.mkdtemp()), {})

    def test_github_is_asked_only_when_lines_would_be_added(self):
        self.opt.prefetch(self.proj, [".claude/agents/x.md"])
        w(self.proj / ".gitignore", "/AGENTS.md\n/CLAUDE.md\n")
        self.opt.prefetch(self.proj, ["CLAUDE.md"])
        self.gh.assert_not_called()
        (self.proj / ".gitignore").unlink()
        self.opt.prefetch(self.proj, ["CLAUDE.md"])
        self.gh.assert_called_once_with("example/shown")

    def test_a_retry_in_a_repository_made_public_drops_the_old_reason(self):
        m = {"kept_local": "AGENTS.md, CLAUDE.md, because the repository is private on GitHub: example/shown"}
        self.opt.ignore_in_git(self.proj, ["CLAUDE.md"], Path(tempfile.mkdtemp()), m)
        self.assertNotIn("kept_local", m)
        self.assertTrue(self.ignored("CLAUDE.md"))

    def test_a_folder_in_a_nested_repository_is_not_called_private(self):
        self.gh.return_value = "PRIVATE"
        (self.proj / "sub").mkdir()
        subprocess.run(["git", "init", "-q"], cwd=self.proj / "sub", capture_output=True)
        steps = self.opt.capture.load()[1]
        self.assertEqual(self.opt.kept_local(self.proj, steps, ["sub"]), "")
        self.assertIn("private", self.opt.kept_local(self.proj, steps, [".", "new/deeper"]))

    def test_gh_is_asked_about_github_com_itself_once(self):
        self.gh_patch.stop()
        self.opt.SEEN.clear()
        done = subprocess.CompletedProcess([], 0, stdout="PRIVATE\n")
        with unittest.mock.patch.object(self.opt.subprocess, "run", return_value=done) as run:
            self.assertEqual(self.opt.gh_visibility("a-b/c.d"), "PRIVATE")
            self.assertEqual(self.opt.gh_visibility("a-b/c.d"), "PRIVATE")
        self.assertEqual(run.call_count, 1)
        self.assertEqual(run.call_args.args[0][:4], ["gh", "repo", "view", "github.com/a-b/c.d"])
        self.opt.SEEN.clear()
        self.gh = self.gh_patch.start()

    def test_one_public_remote_among_private_ones_gets_the_gitignore(self):
        self.git("remote", "add", "mirror", "git@github.com:example/other.git")
        self.gh.side_effect = lambda repo: "PRIVATE" if repo == "example/shown" else "PUBLIC"
        self.opt.ignore_in_git(self.proj, ["CLAUDE.md"], Path(tempfile.mkdtemp()), {})
        self.assertTrue(self.ignored("CLAUDE.md"))
        self.gh.assert_any_call("example/other")  # the first public one settles it

    def test_a_push_url_elsewhere_counts(self):
        self.gh.return_value = "PRIVATE"
        self.git("remote", "set-url", "--add", "--push", "origin", "https://github.com/example/open.git")
        self.gh.side_effect = lambda repo: "PUBLIC" if repo == "example/open" else "PRIVATE"
        self.opt.ignore_in_git(self.proj, ["CLAUDE.md"], Path(tempfile.mkdtemp()), {})
        self.assertTrue(self.ignored("CLAUDE.md"))

    def test_visibility_unknown_or_another_host_gets_the_gitignore(self):
        for url, answer in (("https://github.com/example/shown.git", None),
                            ("https://gitlab.com/example/shown.git", "PRIVATE")):
            with self.subTest(url=url):
                self.git("remote", "set-url", "origin", url)
                self.gh.return_value = answer
                (self.proj / ".gitignore").unlink(missing_ok=True)
                self.opt.ignore_in_git(self.proj, ["CLAUDE.md"], Path(tempfile.mkdtemp()), {})
                self.assertTrue(self.ignored("CLAUDE.md"))

    def test_github_urls_name_the_repository(self):
        for url in ("https://github.com/a-b/c.d.git", "git@github.com:a-b/c.d.git", "ssh://git@github.com/a-b/c.d",
                    "https://github.com/a-b/c.d/"):
            self.assertEqual(self.opt.GITHUB.match(url).group(1), "a-b/c.d", url)
        self.assertEqual(self.opt.GITHUB.match("https://github.com/org/.github-private.git").group(1),
                         "org/.github-private")
        for url in ("https://github.com/-x/y", "https://git.example/github.com/a/b.git",
                    "https://github.com.example/a/b", "https://evil.example/x?github.com/a/b",
                    "https://mirror.example?x@github.com/a/b", "https://mirror.example#x@github.com/a/b"):
            self.assertIsNone(self.opt.GITHUB.match(url), url)
        self.assertIsNone(self.opt.GITHUB.match("https://g\u0131thub.com/a/b"))  # dotless i: another host

    def test_outside_git_nothing_is_made(self):
        __import__("shutil").rmtree(self.proj / ".git")
        said = self.run_with(auto=True)
        self.assertEqual(self.state()["state"], "applied", said)
        self.assertFalse((self.proj / ".gitignore").exists())
        self.assertNotIn("git-ignored)", said)  # nothing is said to be ignored outside git


if __name__ == "__main__":
    unittest.main()

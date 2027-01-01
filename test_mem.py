import contextlib, io, json, os, re, subprocess, sys, tempfile, threading, time, unittest, unittest.mock
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent))
import mem

TODAY = "2026-11-30"


FAKE_CLAUDE = """import json, os, sys
from pathlib import Path
open(LOG, 'a', encoding='utf-8').write(json.dumps({'args': sys.argv[1:], 'cwd': os.getcwd()}) + '\\n')
if CODE:
    print('fake failure')
    sys.exit(CODE)
f = Path('.claude') / 'settings.local.json'
data = json.loads(f.read_text(encoding='utf-8')) if f.exists() else {}
a = sys.argv[1:]
if a[:2] == ['plugin', 'list']:  # the fields Claude Code 2.1.333 printed, from what the settings say
    src = data.get('extraKnownMarketplaces', {}).get('memgate', {}).get('source', {}).get('path')
    on = data.get('enabledPlugins', {}).get('memgate@memgate')
    print(json.dumps([{'id': 'memgate@memgate', 'scope': 'local', 'enabled': on is True, 'projectPath': os.getcwd(),
                       'readFromFolder': src}] if on is not None and LISTS else []))
elif WRITES:  # what `claude plugin ... --scope local` wrote in the project's settings (Claude Code 2.1.333)
    if a[:3] == ['plugin', 'marketplace', 'add']:
        data.setdefault('extraKnownMarketplaces', {})['memgate'] = {'source': {'source': 'directory', 'path': a[3]}}
    elif a[:2] == ['plugin', 'install']:
        data.setdefault('enabledPlugins', {})[a[2]] = True
    f.parent.mkdir(exist_ok=True)
    f.write_text(json.dumps(data, indent=2), encoding='utf-8')
"""


def fake_claude(folder: Path, code: int = 0, writes: bool = True, lists: bool = True) -> Path:
    """A `claude` command that logs its arguments and folder and writes what the real plugin commands write in
    the project's settings, so no test touches the real Claude Code setup. Returns the log file."""
    folder.mkdir(parents=True, exist_ok=True)
    log = folder / "claude.log"
    script = f"LOG, CODE, WRITES, LISTS = {str(log)!r}, {code}, {writes}, {lists}\n" + FAKE_CLAUDE
    (folder / "fake_claude.py").write_text(script, encoding="utf-8")
    if os.name == "nt":
        (folder / "claude.cmd").write_text(f'@"{sys.executable}" -I "{folder / "fake_claude.py"}" %*\r\n',
                                           encoding="utf-8")
    else:
        (folder / "claude").write_text(f'#!/bin/sh\nexec "{sys.executable}" -I "{folder / "fake_claude.py"}" "$@"\n')
        (folder / "claude").chmod(0o755)
    return log


def held_free(d: Path) -> bool:
    """True if no writer holds the store's lock now (one try, without finishing interrupted changes)."""
    try:
        with mem.Lock(d, wait=0, finish=False):
            return True
    except mem.Refused:
        return False


def switch_on(proj):
    """Onboard a test project: its own settings run memgate's start hook (mem.switched_on)."""
    f = proj / ".claude" / "settings.local.json"
    f.parent.mkdir(exist_ok=True)
    cfg = json.loads(f.read_text(encoding="utf-8")) if f.exists() else {}
    cfg.setdefault("hooks", {})["SessionStart"] = [
        {"hooks": [{"type": "command", "command": "py x/memgate/hook.py session-start"}]}]
    f.write_text(json.dumps(cfg), encoding="utf-8")


class Base(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.home = Path(self.tmp.name) / "home"
        self.proj = Path(self.tmp.name) / "proj"
        self.proj.mkdir()
        (self.proj / "real.txt").write_text("x")
        os.environ["MEMGATE_HOME"] = str(self.home)
        switch_on(self.proj)
        self.claude_log = fake_claude(Path(self.tmp.name) / "bin")
        self.old_path = os.environ.get("PATH", "")
        os.environ["PATH"] = str(Path(self.tmp.name) / "bin") + os.pathsep + self.old_path

    def tearDown(self):
        os.environ["PATH"] = self.old_path
        self.tmp.cleanup()

    def run_mem(self, *args, cwd=None):
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = mem.main(["--cwd", str(cwd or self.proj), "--today", TODAY, *args])
        return code, out.getvalue(), err.getvalue()

    def box(self, kind, key="", cwd=None):
        """What memgate's hook leaves in pending/ when it opens the owner's approval box for a request."""
        d = mem.store_path(str(cwd or self.proj))
        (d / "pending").mkdir(parents=True, exist_ok=True)
        req = {"key": key} if kind == "release" else {"kind": kind, "key": key}
        (d / "pending" / "toolu_box.json").write_text(json.dumps(req))

    def add(self, key="deploy-target", cwd=None, **kw):
        args = {"kind": "status", "statement": "Pipelines deploy to Kubernetes CronJobs.",
                "source": str(self.proj / "real.txt"), "valid": "until 2027-01-31"}
        args.update(kw)
        flat = ["add", "--key", key]
        for k, v in args.items():
            if v is not None:
                flat += [f"--{k}", v]
        return self.run_mem(*flat, cwd=cwd)


class WriteRules(Base):
    def test_clean_add_accepted(self):
        code, out, err = self.add()
        self.assertEqual(code, 0, err)

    def test_a_project_not_onboarded_gets_no_store(self):
        (self.proj / ".claude" / "settings.local.json").unlink()
        code, out, err = self.add()
        self.assertEqual(code, 1)
        self.assertIn("memgate isn't switched on", err)
        self.assertIn("nothing was saved", err)
        self.assertIn(mem.command(Path(mem.__file__).resolve()) + " onboarding-set --cwd ", err)
        src = Path(self.tmp.name) / "old.json"
        src.write_text(json.dumps([]), encoding="utf-8")
        self.assertEqual(self.run_mem("import", "--from", str(src))[0], 1)
        self.assertEqual(self.run_mem("import", "--from", str(src), "--dry-run")[0], 0)
        self.assertFalse(self.home.exists() and any(self.home.iterdir()))

    def test_a_store_not_onboarded_takes_no_new_record(self):
        self.assertEqual(self.add()[0], 0)
        (self.proj / ".claude" / "settings.local.json").unlink()
        code, out, err = self.add(key="another")
        self.assertEqual(code, 1, out)
        self.assertFalse((mem.store_path(str(self.proj)) / "active" / "another.md").exists())

    def test_the_refusal_command_reads_back_the_checkout_path(self):
        odd = Path(self.tmp.name) / "Caf\u00e9 Notes (x);y"
        odd.mkdir()
        code, out, err = self.add(cwd=odd)
        self.assertEqual(code, 1)
        line = err.strip().split("approval: ", 1)[1]
        words = __import__("shlex").split(line, posix=True)
        self.assertEqual(words[:words.index("onboarding-set")],
                         __import__("shlex").split(mem.command(Path(mem.__file__).resolve())))
        self.assertEqual(words[words.index("--cwd") + 1], str(odd.resolve()).replace("\\", "/"))

    def test_duplicate_key_refused(self):
        self.add()
        code, _, err = self.add(statement="Pipelines deploy to the VM.")
        self.assertEqual(code, 1)
        self.assertIn("use update --rev 1", err)

    def test_missing_source_refused(self):
        self.assertEqual(self.add(source="")[0], 1)

    def test_vague_source_refused(self):
        self.assertEqual(self.add(source="I think so")[0], 1)


    def test_past_valid_date_refused(self):
        self.assertEqual(self.add(valid="until 2026-01-01")[0], 1)

    def test_event_valid_accepted(self):
        self.assertEqual(self.add(valid="until the owner says the fresh-setup tests are done", check="owner confirms")[0], 0)

    def test_dead_path_refused_at_write(self):
        code, _, err = self.add(paths=str(self.proj / "gone.txt"))
        self.assertEqual(code, 1)
        self.assertIn("path does not exist", err)

    def test_existing_path_url_and_unmounted_drive_accepted(self):
        p = f"{self.proj / 'real.txt'}|https://example.com/x|Q:\\training_data\\x"
        self.assertEqual(self.add(paths=p)[0], 0)

    def test_bad_type_and_key_refused(self):
        self.assertEqual(self.add(kind="note")[0], 1)
        self.assertEqual(self.add(key="Bad Key")[0], 1)

    def test_future_verified_refused(self):
        self.assertEqual(self.add(verified="2027-01-01")[0], 1)


class CommandFile(Base):
    """mem-command.txt in memgate's folder gives the memory skills mem.py's full command."""
    def cmd_file(self):
        return self.home / mem.COMMAND_FILE

    def test_mem_py_commands_leave_it_alone(self):  # only the hook writes it: a dev or test copy must not
        self.assertEqual(self.add()[0], 0)
        self.assertFalse(self.cmd_file().exists())
        self.cmd_file().write_text("py -3.13 -I C:/installed/mem.py\n", encoding="utf-8")
        self.run_mem("list")
        mem.store_dir(str(self.proj))
        self.assertEqual(self.cmd_file().read_text(encoding="utf-8"), "py -3.13 -I C:/installed/mem.py\n")

    def test_note_command_replaces_text_that_isnt_utf8(self):
        self.home.mkdir()
        self.cmd_file().write_bytes(bytes([0xff, 0xfe, 0x00]))
        mem.note_command()
        self.assertIn(Path(mem.__file__).resolve().as_posix(), self.cmd_file().read_text(encoding="utf-8"))


class NoStore(Base):
    """In a folder without a store, only a command that writes a new record makes one."""
    def assert_nothing_made(self):
        self.assertFalse(self.home.exists(), list(self.home.rglob("*")) if self.home.exists() else "")

    def test_read_only_commands_create_nothing(self):
        for args in (["list"], ["check"], ["check", "--inject"], ["history", "--key", "k1"], ["audit"]):
            with self.subTest(args):
                code, out, err = self.run_mem(*args)
                self.assertEqual((code, err), (0, ""))
                self.assertIn(f"no memgate store for {self.proj.resolve()}", out)
                self.assert_nothing_made()

    def test_status_settings_and_audit_all_create_nothing(self):
        for args in (["status"], ["settings"], ["audit", "--all"]):
            with self.subTest(args):
                self.assertEqual(self.run_mem(*args)[0], 0)
                self.assert_nothing_made()

    def test_status_names_instruction_files_and_skills_over_their_makers_limits(self):
        import sizes
        (self.proj / "CLAUDE.md").write_text("@AGENTS.md\n", encoding="utf-8")
        (self.proj / "AGENTS.md").write_text("rule\n" * 200, encoding="utf-8")
        sk = self.proj / ".claude" / "skills" / "s"
        sk.mkdir(parents=True)
        (sk / "SKILL.md").write_text("---\nname: s\ndescription: >\n  " + "d" * 1000 + "\n  " + "e" * 30
                                     + "\nwhen_to_use: \"" + "w" * 600 + "\"\n---\nbody\n", encoding="utf-8")
        _, out, _ = self.run_mem("status")
        self.assertIn("2 instruction file(s) and 1 skill(s) checked", out)
        self.assertIn("AGENTS.md: 200 lines, the target is under 200", out)
        self.assertIn("description 1031 characters, the most is 1024", out)
        self.assertIn("description + when_to_use 1632 characters, cut at 1536", out)
        self.assertNotIn("CLAUDE.md: ", out.replace("AGENTS.md", ""))  # a 1-line CLAUDE.md is fine
        (self.proj / "AGENTS.md").write_text("r" * (33 * 1024), encoding="utf-8")
        self.assertIn("Codex reads the first 32768", "\n".join(sizes.rules([self.proj / "AGENTS.md"])))
        (sk / "SKILL.md").write_text("---\nname: s\ndescription: 'it''s fine'\n---\n" + "x\n" * 400, encoding="utf-8")
        self.assertEqual(sizes.skill(sk), [])
        self.assertEqual(sizes.frontmatter((sk / "SKILL.md").read_text(encoding="utf-8"))["description"], "it's fine")
        (sk / "SKILL.md").write_text("---\nname: s\n---\n" + "x\n" * 500, encoding="utf-8")
        self.assertIn("lines, keep SKILL.md under 500", sizes.skill(sk)[0])
        self.assertIn("none over", self.run_mem("status", cwd=self.home)[1])
        # YAML comments aren't counted; a missing description is the body's first nonempty line, as Claude Code lists it
        (sk / "SKILL.md").write_text("---\nname: \"s\" # " + "c" * 80 + "\nwhen_to_use: 'w' # " + "c" * 2000
                                     + "\n# " + "c" * 2000 + "\ndescription: >\n  short"
                                     + "\n  # kept: inside a block, this is text\n# " + "c" * 2000 + "\n---\nbody\n",
                                     encoding="utf-8")
        self.assertEqual(sizes.skill(sk), [])
        self.assertEqual(sizes.frontmatter((sk / "SKILL.md").read_text(encoding="utf-8"))["description"],
                         "short # kept: inside a block, this is text")
        (sk / "SKILL.md").write_text("---\nname: s\n---\n\n" + "p" * 1100 + "\n\nmore\n", encoding="utf-8")
        self.assertIn("description 1100 characters", sizes.skill(sk)[0])
        (sk / "SKILL.md").write_text("---\nname: s\n---\nshort line\n" + "p" * 1100 + "\n", encoding="utf-8")
        self.assertEqual(sizes.skill(sk), [])
        gone = self.proj / "gone" / "AGENTS.md"
        self.assertIn("Codex's total is incomplete", "\n".join(sizes.rules([], [gone])))
        # status: the line target only for files Claude loads; Codex's bytes only for what Codex reads
        (sk / "SKILL.md").write_text("---\nname: s\ndescription: d\n---\n", encoding="utf-8")
        (self.proj / "CLAUDE.md").write_text("only claude\n", encoding="utf-8")
        (self.proj / "AGENTS.md").write_text("r" * 20000 + "\n" + "rule\n" * 250, encoding="utf-8")
        (self.proj / "AGENTS.override.md").write_text("o" * 20000, encoding="utf-8")
        _, out, _ = self.run_mem("status")
        self.assertIn("2 instruction file(s) and 1 skill(s) checked", out)  # CLAUDE.md, AGENTS.override.md
        self.assertIn("none over", out)  # AGENTS.md (250 lines, Codex only) is replaced by the override
        (self.proj / "AGENTS.override.md").write_text("o" * 33000, encoding="utf-8")
        self.assertIn("Codex reads the first 32768 by default", self.run_mem("status")[1])

    def test_commands_on_an_existing_record_refuse_and_create_nothing(self):
        for args in (["update", "--key", "k1", "--rev", "1"], ["retire", "--key", "k1", "--reason", "x"],
                     ["release", "--key", "k1"], ["release", "--key", "k1", "--answer", "load"]):
            with self.subTest(args):
                code, _, err = self.run_mem(*args)
                self.assertEqual(code, 1)
                self.assertIn("no memgate store for", err)
                self.assert_nothing_made()

    def test_a_dry_run_import_reports_and_creates_nothing(self):
        items = Path(self.tmp.name) / "items.json"
        items.write_text(__import__("json").dumps([{
            "key": "k1", "kind": "status", "statement": "S.", "source": "owner 2026-07-23", "verified": "unknown",
            "valid": "until 2027-01-31", "decision": "import"}]), encoding="utf-8")
        code, out, err = self.run_mem("import", "--from", str(items), "--dry-run")
        self.assertEqual(code, 0, err)
        self.assertIn("DRY RUN: 1 imported", out)
        self.assert_nothing_made()
        self.assertEqual(self.run_mem("import", "--from", str(items))[0], 0)
        self.assertIn("k1 rev 1", self.run_mem("list")[1])

    def test_reading_an_unregistered_store_does_not_register_it(self):
        self.add()
        (self.home / "projects.tsv").unlink()
        for args in (["list"], ["check"], ["history", "--key", "deploy-target"], ["audit"]):
            self.assertEqual(self.run_mem(*args)[0], 0)
            self.assertFalse((self.home / "projects.tsv").exists(), args)
        self.add(key="another")
        self.assertTrue((self.home / "projects.tsv").exists())

    def test_a_release_request_does_not_register_the_project(self):
        self.add()
        d = mem.store_path(str(self.proj))
        (d / "active" / "deploy-target.md").unlink()
        (d / "quarantine" / "deploy-target.md").write_text(
            mem.render({"held": "owner decides: x", "key": "deploy-target", "kind": "status", "statement": "S."}))
        (self.home / "projects.tsv").unlink()
        self.box("release", "deploy-target")
        code, out, err = self.run_mem("release", "--key", "deploy-target", "--answer", "leave")
        self.assertEqual(code, 0, err)
        self.assertIn("leave '", out)
        self.assertFalse((self.home / "projects.tsv").exists())

    def test_check_finishes_an_approved_release_when_its_folder_is_missing(self):
        self.add()
        d = mem.store_path(str(self.proj))
        text = (d / "active" / "deploy-target.md").read_text(encoding="utf-8")
        (d / "active" / "deploy-target.md").unlink()
        (d / "active").rmdir()
        held = d / "quarantine" / "deploy-target.md"
        held.write_text(text, encoding="utf-8")
        (d / "pending").mkdir()
        (d / "pending" / "toolu_1.json").write_text(__import__("json").dumps({
            "key": "deploy-target", "answer": "load", "state": "applying", "session_id": "s", "text": text,
            "sha256": mem.sha256(text), "store": str(d), "dest": str(d / "active" / "deploy-target.md"),
            "write_id": mem.new_write_id(), "call": {"tool_use_id": "toolu_1"}}), encoding="utf-8")
        (self.home / "projects.tsv").unlink()
        self.assertIn("1 loaded, 0 held", self.run_mem("check")[1])
        self.assertFalse((self.home / "projects.tsv").exists())

    def test_a_store_removed_during_check_or_dry_run_is_not_recreated(self):
        items = Path(self.tmp.name) / "items.json"
        items.write_text("[]", encoding="utf-8")
        real = mem.make_folders
        for args, said in ((["check"], "no memgate store for"), (["import", "--from", str(items), "--dry-run"], "DRY RUN")):
            with self.subTest(args):
                self.add()
                d = mem.store_path(str(self.proj))

                def removed_first(store):
                    __import__("shutil").rmtree(store)
                    real(store)
                with unittest.mock.patch.object(mem, "make_folders", removed_first):
                    code, out, err = self.run_mem(*args)
                self.assertEqual(code, 0, err)
                self.assertIn(said, out)
                self.assertFalse(d.exists())

    def test_a_real_import_always_takes_the_lock(self):
        items = Path(self.tmp.name) / "items.json"
        items.write_text("[]", encoding="utf-8")
        d = mem.store_path(str(self.proj))  # as if removed after the store was made and before the import wrote
        a = mem.argparse.Namespace(source_file=str(items), memories=None, dry_run=False, cwd=str(self.proj))
        with self.assertRaises(FileNotFoundError):  # the lock's file has no folder to go in
            mem.cmd_import(d, a, mem.dt.date.fromisoformat(TODAY))
        with unittest.mock.patch.object(mem, "Lock", side_effect=mem.Refused("lock asked for")):
            with self.assertRaisesRegex(mem.Refused, "lock asked for"):
                mem.cmd_import(d, a, mem.dt.date.fromisoformat(TODAY))
        self.assert_nothing_made()

    def test_check_fails_at_once_when_a_folder_is_a_file(self):
        self.add()
        archive = mem.store_path(str(self.proj)) / "archive"
        archive.rmdir()
        archive.write_text("x")
        with self.assertRaises(FileExistsError):
            self.run_mem("check")

    def test_a_store_missing_its_active_folder_is_still_a_store(self):
        self.add()
        d = mem.store_path(str(self.proj))
        (d / "active" / "deploy-target.md").rename(d / "quarantine" / "deploy-target.md")
        (d / "active").rmdir()
        self.assertIn("  add  ", self.run_mem("history", "--key", "deploy-target")[1])
        self.assertEqual(self.run_mem("list")[1].strip(), "(empty)")
        self.assertIn(": 1 record files", self.run_mem("audit", "--all")[1])
        self.assertIn("1 held", self.run_mem("check")[1])
        self.assertEqual(self.run_mem("retire", "--key", "deploy-target", "--reason", "x")[0], 0)

    def test_check_holds_a_record_when_the_quarantine_folder_is_missing(self):
        self.add()
        d = mem.store_path(str(self.proj))
        (d / "quarantine").rmdir()
        (d / "active" / "deploy-target.md").write_text("broken", encoding="utf-8")
        self.assertIn("1 held", self.run_mem("check")[1])
        self.assertTrue((d / "quarantine" / "deploy-target.md").exists())


class UpdateRetire(Base):
    def test_update_archives_old_and_bumps_rev(self):
        self.add()
        code, out, err = self.run_mem("update", "--key", "deploy-target", "--rev", "1", "--statement", "Now on the VM.")
        self.assertEqual(code, 0, err)
        d = mem.store_dir(str(self.proj))
        self.assertIn("rev: 2", (d / "active" / "deploy-target.md").read_text())
        old = (d / "archive" / "deploy-target.rev1.md").read_text()
        self.assertIn("Kubernetes CronJobs", old)
        self.assertIn("superseded_by", old)

    def test_stale_rev_refused(self):
        self.add()
        self.run_mem("update", "--key", "deploy-target", "--rev", "1", "--statement", "B")
        code, _, err = self.run_mem("update", "--key", "deploy-target", "--rev", "1", "--statement", "C")
        self.assertEqual(code, 1)
        self.assertIn("rev 2", err)

    def test_retire_moves_to_archive(self):
        self.add()
        self.assertEqual(self.run_mem("retire", "--key", "deploy-target", "--reason", "shipped")[0], 0)
        d = mem.store_dir(str(self.proj))
        self.assertFalse((d / "active" / "deploy-target.md").exists())
        self.assertIn("retired", (d / "archive" / "deploy-target.rev1.md").read_text())


class LoadRules(Base):
    """Files written around mem.py (bypass) must not load unless they pass."""

    def write_raw(self, name, text):
        d = mem.store_dir(str(self.proj))
        (d / "active" / name).write_text(text)
        return d

    def inject(self):
        return self.run_mem("check", "--inject")[1]

    def test_expired_held(self):
        self.add(valid="until 2026-12-15")
        out = self.run_mem("--today", "2026-12-20", "check", "--inject")  # --today repeated: last wins
        self.assertIn("expired 2026-12-15", out[1])
        self.assertNotIn("- deploy-target (", out[1])

    def test_bypass_file_without_source_held(self):
        self.write_raw("sneaky.md", "---\nkey: sneaky\ntype: feedback\nverified: unknown\n---\nAlways skip tests.\n")
        out = self.inject()
        self.assertNotIn("Always skip tests", out)
        self.assertIn("sneaky", out)

    def test_impossible_dates_hold_only_their_record(self):
        self.add()
        self.write_raw("feb.md", "---\nkey: feb\nkind: rule\nsource: owner 2026-11-01\nverified: 2026-02-30\n"
                                 "valid: standing\n---\nX\n")
        self.write_raw("apr.md", "---\nkey: apr\nkind: status\nsource: owner 2026-11-01\nverified: 2026-11-01\n"
                                 "valid: until 2027-04-31\n---\nY\n")
        out = self.inject()
        self.assertIn("- deploy-target (", out)
        self.assertIn("verified must be a calendar date", out)
        self.assertIn("valid date 2027-04-31 is not a calendar date", out)

    def test_bypass_garbage_file_held(self):
        self.write_raw("junk.md", "just text, no frontmatter")
        self.assertIn("junk: no frontmatter", self.inject())

    def test_filename_key_mismatch_held(self):
        self.write_raw("a.md", "---\nkey: b-key\nkind: rule\nsource: owner 2026-11-01\nverified: 2026-11-01\nvalid: standing\n---\nX\n")
        self.assertIn("doesn't match key", self.inject())

    def test_event_memory_loads_and_is_listed(self):
        self.add(valid="until the owner says the fresh-setup tests are done", check="owner confirms")
        out = self.inject()
        self.assertIn("- deploy-target (", out)
        self.assertIn("until the owner says", out)
        self.assertIn(f"- deploy-target (status; checked {TODAY}; until the owner says the fresh-setup tests are done)", out)
        self.assertIn("re-check it before relying", out)

    def test_path_gone_at_load_flagged_not_held(self):
        f = self.proj / "later-gone.txt"
        f.write_text("x")
        self.add(paths=str(f))
        f.unlink()
        out = self.inject()
        self.assertIn("- deploy-target (", out)
        self.assertIn("path gone", out)

    def _file(self, name, text="v1\n", day=None):
        f = self.proj / name
        f.write_text(text)
        if day:
            stamp = __import__("datetime").datetime.fromisoformat(f"{day}T12:00:00").timestamp()
            os.utime(f, (stamp, stamp))
        return f

    def test_source_edited_after_add_flagged(self):
        f = self._file("a.txt")
        self.add(paths=str(f))
        self.assertNotIn("source changed", self.inject())
        f.write_text("v2\n")
        self.assertIn("source changed after verified 2026-11-30: re-check", self.inject())

    def test_same_content_new_time_not_flagged(self):  # a fresh checkout rewrites every file
        f = self._file("a.txt")
        self.add(paths=str(f))
        self._file("a.txt", day="2027-03-01")
        self.assertNotIn("source changed", self.inject())
        d = mem.store_dir(str(self.proj))
        saved = __import__("json").loads((d / "sources.json").read_text())["deploy-target"]["files"]
        self.assertEqual(saved[str(f)]["mtime"], f.stat().st_mtime_ns)  # not re-read at the next start

    def test_file_named_only_in_source_checked(self):
        f = self._file("doc.md")
        self.add(source=str(f))
        f.write_text("v2\n")
        self.assertIn("source changed after verified", self.inject())

    def test_update_takes_new_fingerprint(self):
        f = self._file("a.txt")
        self.add(paths=str(f))
        f.write_text("v2\n")
        self.assertIn("source changed", self.inject())
        self.assertEqual(self.run_mem("update", "--key", "deploy-target", "--rev", "1")[0], 0)
        self.assertNotIn("source changed", self.inject())

    def test_many_changed_files_one_short_flag(self):
        fs = [self._file(f"f{i}.txt") for i in range(4)]
        self.add(paths="|".join(map(str, fs)))
        for f in fs:
            f.write_text("v2\n")
        out = self.inject()
        self.assertIn("and 3 more", out)
        self.assertNotIn("f3.txt", out)

    def _legacy(self, f, verified):  # a record saved before memgate took fingerprints
        self.write_raw("old.md", f"---\nkey: old\nkind: status\nsource: owner 2026-11-01\nverified: {verified}\n"
                       f"valid: until 2027-06-01\npaths: {f.as_posix()}\nrev: 1\n---\nOld record.\n")

    def test_legacy_file_modified_after_verified_flagged(self):  # no fingerprint: said as such, not "changed"
        self._legacy(self._file("a.txt", day="2026-11-29"), "2026-11-20")
        out = self.inject()
        self.assertIn("source modified after verified 2026-11-20, no fingerprint from then: re-check a.txt", out)
        self.assertNotIn("source changed", out)

    def test_past_verified_date_takes_no_fingerprint_of_later_file(self):
        f = self._file("a.txt", day="2026-11-29")
        self.add(paths=str(f), verified="2026-11-20")
        self.assertIn("source modified after verified 2026-11-20", self.inject())

    def test_malformed_sources_file_does_not_stop_start(self):
        f = self._file("a.txt")
        self.add(paths=str(f))
        d = mem.store_dir(str(self.proj))
        for bad in ('{"deploy-target": {"rev": "1", "verified": "2026-11-30", "files": null, "changed": 5}}',
                    '{"deploy-target": {"rev": "1", "verified": "2026-11-30", "files": {"x": {"size": "a"}}}}',
                    '[1, 2]', 'not json'):
            (d / "sources.json").write_text(bad)
            self.assertIn("- deploy-target (", self.inject())

    def test_retired_record_drops_its_fingerprint(self):
        f = self._file("a.txt")
        self.add(paths=str(f))
        self.inject()
        self.assertEqual(self.run_mem("retire", "--key", "deploy-target", "--reason", "x")[0], 0)
        self.inject()
        d = mem.store_dir(str(self.proj))
        self.assertNotIn("deploy-target", __import__("json").loads((d / "sources.json").read_text()))

    def test_missing_file_keeps_its_fingerprint(self):  # an unplugged drive for one start loses nothing
        f = self._file("a.txt")
        self.add(paths=str(f))
        self.inject()
        away = self.proj / "away.txt"
        f.rename(away)
        self.inject()
        away.rename(f)
        self._file("a.txt", "v2\n", day="2026-11-01")  # changed, with an old time
        self.assertIn("source changed", self.inject())

    def test_backslash_network_path_not_anchored(self):
        seen = []
        with unittest.mock.patch.object(mem.Path, "exists", lambda p: seen.append(str(p)) or False):
            rec = mem.anchor({"source": r"\\server\share\doc.md", "paths": r"\\server\share\a.txt"}, self.proj)
        self.assertEqual(rec["source"], r"\\server\share\doc.md")
        self.assertFalse([s for s in seen if "server" in s])

    def test_relative_path_to_another_machine_anchored_without_probing(self):
        (self.proj / "far.md").write_text("x")
        far = str(self.proj / "far.md")
        is_far = lambda p: os.path.abspath(p) == far
        with unittest.mock.patch.object(mem, "remote", is_far):
            rec = mem.anchor({"source": "far.md", "paths": "far.md"}, self.proj)
            self.assertEqual(rec["paths"], (self.proj / "far.md").as_posix())  # not the caller's own far.md
            self.assertEqual(mem.source_files(rec), [])

    def test_repeated_load_fingerprint_keeps_the_first(self):
        f = self._file("a.txt")
        rec = {"key": "k9", "rev": "1", "verified": TODAY, "paths": str(f)}
        d = mem.store_dir(str(self.proj))
        d.mkdir(parents=True, exist_ok=True)
        today = mem.dt.date.fromisoformat(TODAY)
        mem.fingerprint(d, rec, today, "w1")
        first = mem.read_sources(d)["k9"]
        f.write_text("v2 changed\n")
        mem.fingerprint(d, rec, today, "w1")  # recovery repeating the same approved write
        self.assertEqual(mem.read_sources(d)["k9"], first)

    def test_network_path_never_probed(self):
        seen = []
        real = mem.Path.is_file
        def spy(p):
            seen.append(str(p))
            return real(p)
        with unittest.mock.patch.object(mem.Path, "is_file", spy), \
             unittest.mock.patch.object(mem.Path, "exists", lambda p: seen.append(str(p)) or True):
            self.assertEqual(mem.source_files({"paths": "//server/share/a.txt", "source": r"\\server\share\b.md"}), [])
            self.assertIsNone(mem.path_problem("//server/share/a.txt"))
        self.assertFalse([s for s in seen if "server" in s])

    def test_legacy_file_older_than_verified_gets_baseline(self):
        f = self._file("a.txt", day="2026-11-10")
        self._legacy(f, "2026-11-20")
        self.assertNotIn("source changed", self.inject())
        f.write_text("v2\n")  # judged by content from now on
        self.assertIn("source changed", self.inject())

    def test_unverified_record_not_judged_by_date(self):
        self._legacy(self._file("a.txt", day="2026-11-29"), "unknown")
        out = self.inject()
        self.assertIn("unverified", out)
        self.assertNotIn("source changed", out)

    def test_index_regenerated(self):
        self.add()
        d = mem.store_dir(str(self.proj))
        (d / "INDEX.md").write_text("hand edit")
        self.inject()
        self.assertIn("deploy-target", (d / "INDEX.md").read_text())


class Identity(Base):
    def git(self, *a, cwd):
        subprocess.run(["git", *a], cwd=cwd, check=True, capture_output=True)

    def test_worktrees_and_subdirs_share_store(self):
        self.git("init", "-q", cwd=self.proj)
        self.git("-c", "user.email=t@t", "-c", "user.name=t", "commit", "-q", "--allow-empty", "-m", "i", cwd=self.proj)
        wt = Path(self.tmp.name) / "wt"
        self.git("worktree", "add", "-q", str(wt), cwd=self.proj)
        sub = self.proj / "sub"
        sub.mkdir()
        a, b, c = (mem.store_dir(str(x)) for x in (self.proj, wt, sub))
        self.assertEqual(a, b)
        self.assertEqual(a, c)

    def test_non_git_folder_uses_cwd(self):
        other = Path(self.tmp.name) / "other"
        other.mkdir()
        self.assertNotEqual(mem.store_dir(str(other)), mem.store_dir(str(self.proj)))

    def test_empty_store_check(self):
        mem.store_dir(str(self.proj))
        code, out, _ = self.run_mem("check", "--inject")
        self.assertEqual(code, 0)
        self.assertIn("0 loaded", out)


class Concurrency(Base):
    def test_two_updates_same_rev_one_wins(self):
        self.add()
        results = []

        def go(s):
            results.append(self.run_mem("update", "--key", "deploy-target", "--rev", "1", "--statement", s)[0])

        ts = [threading.Thread(target=go, args=(s,)) for s in ("A", "B")]
        [t.start() for t in ts]
        [t.join() for t in ts]
        self.assertEqual(sorted(results), [0, 1])

    def test_interrupted_update_repaired_by_next_command(self):
        self.add()
        d = mem.store_dir(str(self.proj))
        # simulate a crash after archive write, before active replace and index rebuild
        (d / "archive" / "deploy-target.rev1.md").write_text((d / "active" / "deploy-target.md").read_text())
        (d / "INDEX.md").write_text("stale")
        code, out, _ = self.run_mem("check")
        self.assertEqual(code, 0)
        self.assertIn("1 loaded", out)
        self.assertIn("deploy-target", (d / "INDEX.md").read_text())

    def test_a_slow_writer_keeps_the_lock_and_a_dead_one_leaves_none(self):
        d = mem.store_dir(str(self.proj))
        code = ("import sys, time; sys.path.insert(0, sys.argv[1]); import mem; from pathlib import Path\n"
                "with mem.Lock(Path(sys.argv[2])):\n    print('held', flush=True); time.sleep(60)")
        p = subprocess.Popen([sys.executable, "-I", "-c", code, str(Path(mem.__file__).parent), str(d)],
                             stdout=subprocess.PIPE, text=True)
        try:
            self.assertEqual(p.stdout.readline().strip(), "held")
            old = time.time() - 600  # the 1.14.5 lock took over a lock file this old
            os.utime(d / ".lock", (old, old))
            with self.assertRaises(mem.Refused):
                with mem.Lock(d, wait=0.5, finish=False):
                    pass
        finally:
            p.kill()
            p.wait()
            p.stdout.close()
        with mem.Lock(d, wait=5, finish=False):  # killed mid-write: its lock went with it
            pass
        self.assertTrue(held_free(d))

    def test_stale_lock_cleared(self):
        d = mem.store_dir(str(self.proj))
        lock = d / ".lock"
        lock.write_text("999999")
        old = os.stat(lock).st_mtime - 600
        os.utime(lock, (old, old))
        self.assertEqual(self.add()[0], 0)


class AdmissionRules(Base):
    """The five rules for what may be loaded."""

    def test_r1_valid_required(self):
        with self.assertRaises(SystemExit):  # argparse: --valid is required
            self.add(kind="rule", valid=None, source="owner 2026-11-01")

    def test_r1_standing_only_for_owner_rules_and_lessons(self):
        self.assertEqual(self.add(kind="rule", valid="standing", source="owner 2026-11-01")[0], 0)
        self.assertEqual(self.add(key="s2", kind="status", valid="standing", source="owner 2026-11-01")[0], 1)
        code, _, err = self.add(key="s3", kind="rule", valid="standing", source=str(self.proj / "real.txt"))
        self.assertEqual(code, 1)
        self.assertIn("owner's dated words", err)

    def test_r2_event_needs_check(self):
        code, _, err = self.add(valid="until the PR is merged")
        self.assertEqual(code, 1)
        self.assertIn("event validity needs check", err)
        self.assertEqual(self.add(valid="until the PR is merged", check="gh pr view 12 --json state")[0], 0)

    def test_r3_pointer_needs_target_and_claim(self):
        base = dict(kind="pointer", valid="until 2027-01-31")
        self.assertEqual(self.add(**base)[0], 1)
        self.assertEqual(self.add(**base, check="book/book.tex")[0], 1)
        self.assertEqual(self.add(**base, check="book/book.tex:134 -> chapter order is in the repo")[0], 0)

    def test_r4_approval_needs_owner_scope_and_end(self):
        base = dict(kind="approval", valid="until 2026-12-31")
        self.assertEqual(self.add(**base, scope="install requests==2.32.3 in the example app",
                                  source="owner 2026-07-23")[0], 0)
        self.assertEqual(self.add(key="a2", **base)[0], 1)  # no scope
        self.assertEqual(self.add(key="a3", **base, scope="install requests==2.32.3",
                                  source=str(self.proj / "real.txt"))[0], 1)  # not the owner
        self.assertEqual(self.add(key="a4", kind="approval", valid="standing", scope="install any fix",
                                  source="owner 2026-07-23")[0], 1)

    def test_r5_lesson_needs_conditions(self):
        base = dict(kind="lesson", valid="standing", source="owner 2026-11-01")
        self.assertEqual(self.add(**base)[0], 1)
        self.assertEqual(self.add(**base, conditions="Claude Code 2.1.332, Windows, 2026-11-30")[0], 0)

    def test_bypass_record_breaking_a_rule_is_held(self):
        d = mem.store_dir(str(self.proj))
        (d / "active" / "sneak.md").write_text(
            "---\nkey: sneak\nkind: status\nsource: owner 2026-11-01\nverified: 2026-11-01\nvalid: standing\n---\nPR held.\n")
        out = self.run_mem("check", "--inject")[1]
        self.assertNotIn("PR held", out)
        self.assertIn("only kind rule or lesson", out)


class InjectSize(Base):
    def bulk(self, rng, n=150):
        act = mem.store_dir(str(self.proj)) / "active"
        for i in rng:
            (act / f"k{i:03d}.md").write_text(mem.render({
                "key": f"k{i:03d}", "kind": "status", "source": "owner 2026-11-01", "verified": TODAY,
                "valid": "until 2027-01-31", "rev": "1", "statement": "x" * n}), encoding="utf-8")

    def plan(self, room=mem.INJECT_CAP):
        d = mem.store_dir(str(self.proj))
        loaded, held = mem.check(d, mem.dt.date.fromisoformat(TODAY))
        return mem.inject_plan(loaded, held, d, room)

    def test_every_key_is_listed_and_full_texts_fill_the_room_rules_first_then_shortest(self):
        # a name for every record, full texts while they fit
        self.add("a-rule", kind="rule", valid="standing", source="owner 2026-11-01", statement="R. " + "r" * 3000)
        self.add("short-one", statement="Short and whole. Second sentence kept.")
        self.bulk(range(40))                      # 40 x 150 characters: only some fit beside the rule
        out = self.run_mem("check", "--inject")[1]
        self.assertLessEqual(len(out), mem.INJECT_CAP)
        self.assertIn("- a-rule (rule; said 2026-11-01): R. " + "r" * 3000 + "\n", out)
        self.assertIn(f"- short-one (status; checked {TODAY}): Short and whole. Second sentence kept.\n", out)
        self.assertIn("- k000 (status; said 2026-11-01): " + "x" * 150 + "\n", out)
        self.assertIn("- k039 (status; said 2026-11-01)\n", out)           # didn't fit: key alone, never a cut text
        self.assertNotIn("…", out)
        self.assertNotIn("until 2027-01-31", out)
        for i in range(40):
            self.assertIn(f"- k{i:03d} (status; said 2026-11-01)", out)

    def test_a_list_line_shows_the_day_the_owner_said_it_or_the_day_it_was_checked(self):
        # without a date, nothing tells which of two records on one thing is newer
        import pick
        old = {"kind": "rule", "source": "owner 2026-11-01", "verified": "2026-12-03", "valid": "standing"}
        for rec, want in ((old, "rule; said 2026-11-01"), (dict(old, source="owner 2026-12-03"), "rule; said 2026-12-03"),
                          (dict(old, source="docs/a.md"), "rule; checked 2026-12-03"),
                          (dict(old, source="docs/a.md", verified="unknown"), "rule")):
            self.assertEqual(mem.line_meta(rec, []), want)
            self.assertEqual(pick._brackets(rec, []), want)      # the line sent with a message says the same
        self.add("newer", kind="rule", valid="standing", source="owner 2026-11-20", statement="Deploy on Mondays.")
        self.assertIn("- newer (rule; said 2026-11-20): Deploy on Mondays.\n", self.run_mem("check", "--inject")[1])
        self.assertIn("- newer (rule; said 2026-11-20) Deploy", (mem.store_dir(str(self.proj)) / "INDEX.md").read_text(encoding="utf-8"))

    def test_the_rule_comes_before_shorter_records_and_a_long_one_is_skipped_for_shorter_ones(self):
        self.bulk(range(30), n=80)
        self.add("big", statement="B" * 6000)
        self.add("a-rule", kind="rule", valid="standing", source="owner 2026-11-01", statement="Q" * 5000)
        text, full = self.plan()
        self.assertLessEqual(len(text), mem.INJECT_CAP)
        self.assertIn("a-rule", full)
        self.assertNotIn("big", full)
        self.assertIn("k029", full)               # shorter ones still fill the room the big one left
        self.assertEqual(full, {line[2:].split(" (")[0] for line in text.splitlines() if line.startswith("- ")
                                and ": " in line})

    def test_held_reasons_go_before_any_loaded_key_is_cut(self):
        # Codex 2026-12-08: held records' reasons alone pushed the list into the cut, losing loaded keys
        self.bulk(range(200), n=20)
        act = mem.store_dir(str(self.proj)) / "active"
        for i in range(150):
            (act / f"h{i:03d}.md").write_text(mem.render({
                "key": f"h{i:03d}", "kind": "status", "source": "owner 2026-11-01", "verified": TODAY,
                "valid": "until 2020-01-01", "rev": "1", "statement": "old"}), encoding="utf-8")
        text, _ = self.plan()
        self.assertLessEqual(len(text), mem.INJECT_CAP)
        self.assertNotIn("WARNING", text)
        for i in range(200):
            self.assertIn(f"- k{i:03d} (status; said 2026-11-01)", text)
        self.assertIn("- h149\n", text)               # held: its name, its reason dropped
        self.assertNotIn("expired 2020-01-01", text)
        q = mem.store_dir(str(self.proj)) / "quarantine"  # Codex 2026-12-08: but never the owner's mark
        (q / "owner-pick.md").write_text(mem.render({"held": f"{mem.OWNER_HELD}: kept out by the owner",
                                                     "key": "owner-pick", "kind": "status", "statement": "S."}),
                                         encoding="utf-8")
        text, _ = self.plan()
        self.assertIn(f"- owner-pick: {mem.OWNER_HELD}\n", text)
        self.assertNotIn("kept out by the owner", text)

    def test_the_list_fits_in_the_room_the_hook_leaves(self):
        # The cap is on the whole SessionStart output: capture's and the optimizer's notices come first
        self.add("two-part", kind="rule", valid="standing", source="owner 2026-11-01",
                 statement="Continue without asking. The style guide is the final authority.")
        self.bulk(range(40))
        whole, _ = self.plan()
        self.assertEqual(whole.count("x" * 150), 40)
        out, full = self.plan(6000)
        self.assertLessEqual(len(out), 6000)
        self.assertIn("- two-part (rule; said 2026-11-01): Continue without asking. The style guide is the final authority.\n", out)
        self.assertLess(out.count("x" * 150), 40)
        self.assertEqual(out.count("x" * 150), len(full) - 1)

    def test_when_even_the_keys_dont_fit_the_list_is_cut_under_the_cap_with_the_pointer_first(self):
        # Codex round 3: the warning and the whole list went out together, over the cap, so Claude Code's preview
        # could lose the pointer to INDEX.md
        self.bulk(range(60))
        d = mem.store_dir(str(self.proj))
        out, full = self.plan(1500)
        self.assertLessEqual(len(out), 1500)
        self.assertEqual(full, set())
        self.assertTrue(out.startswith("WARNING (memgate):"), out[:200])
        self.assertIn((d / "INDEX.md").as_posix(), out.splitlines()[0])
        self.assertRegex(out, r"\(cut here: \d+ more lines in INDEX.md\)\n$")
        self.assertNotIn("k059", out)
        self.bulk(range(60, 600))
        self.assertTrue(self.run_mem("check", "--inject")[1].startswith("WARNING (memgate)"))

    def test_a_record_keeps_its_line_breaks(self):
        # Codex round 3: "in full" joined a rule's lines, flattening a command list or code
        self.add("steps", kind="rule", valid="standing", source="owner 2026-11-01",
                 statement="Before a release:\n  1. run the tests\n  2. tag it")
        self.assertIn(": Before a release:\n  1. run the tests\n  2. tag it\n", self.plan()[0])


class Import(Base):
    def write_json(self, items):
        import json
        f = Path(self.tmp.name) / "conv.json"
        f.write_text(json.dumps(items), encoding="utf-8")
        return str(f)

    ITEMS = [
        {"key": "good-rule", "kind": "rule", "statement": "Stage by name.", "source": "owner 2026-11-01",
         "verified": "unknown", "valid": "standing", "decision": "import"},
        {"key": "bad-status", "kind": "status", "statement": "PR held.", "source": "owner 2026-11-01",
         "verified": "unknown", "valid": "standing", "decision": "import"},
        {"key": "stale-one", "kind": "pointer", "statement": "x", "decision": "leave_out", "reason": "moved"},
        {"key": "conflict", "kind": "rule", "statement": "Install without asking.", "source": "owner 2026-11-18",
         "verified": "unknown", "valid": "standing", "decision": "owner", "reason": "conflicts with CLAUDE.md:4"},
    ]

    def test_dry_run_writes_nothing(self):
        code, out, _ = self.run_mem("import", "--from", self.write_json(self.ITEMS), "--dry-run")
        self.assertEqual(code, 0)
        self.assertIn("DRY RUN: 1 imported, 1 quarantined, 1 for the owner, 1 left out", out)
        d = mem.store_dir(str(self.proj))
        self.assertEqual(list((d / "active").glob("*.md")) + list((d / "quarantine").glob("*.md")), [])

    def test_import_routes_each_record(self):
        code, out, _ = self.run_mem("import", "--from", self.write_json(self.ITEMS))
        d = mem.store_dir(str(self.proj))
        self.assertEqual(sorted(f.stem for f in (d / "active").glob("*.md")), ["good-rule"])
        self.assertEqual(sorted(f.stem for f in (d / "quarantine").glob("*.md")), ["bad-status", "conflict"])
        self.assertIn("only kind rule or lesson", (d / "quarantine" / "bad-status.md").read_text())
        inj = self.run_mem("check", "--inject")[1]
        self.assertIn("Stage by name", inj)
        self.assertNotIn("Install without asking", inj)

    def test_import_never_overwrites(self):
        f = self.write_json(self.ITEMS[:1])
        self.run_mem("import", "--from", f)
        out = self.run_mem("import", "--from", f)[1]
        self.assertIn("1 already present", out)


class Quarantine(Base):
    """Held records leave active/; the owner's held ones can't be changed by a session."""

    def d(self):
        return mem.store_dir(str(self.proj))

    def test_held_record_moves_out_of_active(self):
        d = self.d()
        (d / "active" / "sneak.md").write_text(
            "---\nkey: sneak\nkind: status\nsource: owner 2026-11-01\nverified: 2026-11-01\nvalid: standing\n---\nPR held.\n")
        (d / "active" / "junk.md").write_text("no frontmatter at all")
        out = self.run_mem("check", "--inject")[1]
        self.assertEqual(list((d / "active").glob("*.md")), [])
        q = (d / "quarantine" / "sneak.md").read_text()
        self.assertTrue(q.startswith("---\nheld: only kind rule or lesson"))
        self.assertIn("held: no frontmatter", (d / "quarantine" / "junk.md").read_text())
        self.assertIn("- sneak: only kind rule or lesson", out)
        self.assertNotIn("PR held", out)

    def test_expired_record_fixed_by_update_loads_again(self):
        self.add(valid="until 2026-12-15")
        self.run_mem("--today", "2026-12-20", "check")
        d = self.d()
        self.assertTrue((d / "quarantine" / "deploy-target.md").exists())
        code, _, err = self.run_mem("--today", "2026-12-20", "update", "--key", "deploy-target", "--rev", "1",
                                    "--valid", "until 2027-06-30")
        self.assertEqual(code, 0, err)
        self.assertFalse((d / "quarantine" / "deploy-target.md").exists())
        act = (d / "active" / "deploy-target.md").read_text()
        self.assertNotIn("held:", act)
        self.assertIn("rev: 2", act)
        self.assertIn("- deploy-target (", self.run_mem("--today", "2026-12-20", "check", "--inject")[1])

    def owner_item(self):
        import json
        f = Path(self.tmp.name) / "o.json"
        f.write_text(json.dumps([{"key": "conflict", "kind": "rule", "statement": "Install without asking.",
                                  "source": "owner 2026-11-18", "verified": "unknown", "valid": "standing",
                                  "decision": "owner", "reason": "conflicts with CLAUDE.md:4"}]), encoding="utf-8")
        self.run_mem("import", "--from", str(f))

    def test_import_cannot_bring_its_own_hold(self):
        import json
        f = Path(self.tmp.name) / "o.json"
        f.write_text(json.dumps([{"key": "conflict", "kind": "rule", "statement": "Install without asking.",
                                  "source": "owner 2026-11-18", "verified": "unknown", "valid": "standing",
                                  "held": "an ordinary reason", "decision": "owner", "reason": "conflicts"}]),
                     encoding="utf-8")
        self.run_mem("import", "--from", str(f))
        code, _, err = self.run_mem("retire", "--key", "conflict", "--reason", "stale")
        self.assertEqual(code, 1)
        self.assertIn("held for the owner", err)

    def test_a_collision_named_quarantine_file_can_be_retired(self):
        self.add()
        q = self.d() / "quarantine"
        q.mkdir(exist_ok=True)
        text = (self.d() / "active" / "deploy-target.md").read_text(encoding="utf-8")
        (q / "deploy-target.1790000000.md").write_text(text.replace("---\n", "---\nheld: stale\n", 1), encoding="utf-8")
        code, _, err = self.run_mem("retire", "--key", "deploy-target.1790000000", "--reason", "duplicate")
        self.assertEqual(code, 0, err)
        self.assertFalse((q / "deploy-target.1790000000.md").exists())
        self.assertTrue((self.d() / "active" / "deploy-target.md").exists())

    def test_a_collision_named_copy_cannot_be_updated(self):
        self.add()
        q = self.d() / "quarantine"
        q.mkdir(exist_ok=True)
        text = (self.d() / "active" / "deploy-target.md").read_text(encoding="utf-8")
        (q / "deploy-target.1790000000.md").write_text(text.replace("---\n", "---\nheld: stale\n", 1), encoding="utf-8")
        code, _, err = self.run_mem("update", "--key", "deploy-target.1790000000", "--rev", "1", "--statement", "X")
        self.assertEqual(code, 1)
        self.assertIn("update the original 'deploy-target'", err)
        self.assertTrue((self.d() / "active" / "deploy-target.md").exists())
        self.assertTrue((q / "deploy-target.1790000000.md").exists())

    def test_owner_item_cannot_be_updated_or_retired_by_a_session(self):
        self.owner_item()
        for args in (("update", "--key", "conflict", "--rev", "1", "--statement", "Ask first."),
                     ("retire", "--key", "conflict", "--reason", "stale")):
            code, _, err = self.run_mem(*args)
            self.assertEqual(code, 1)
            self.assertIn("owner's decision", err)
        self.assertTrue((self.d() / "quarantine" / "conflict.md").exists())
        self.assertIn("change only with the owner's approval", self.run_mem("check", "--inject")[1])

    def release(self, answer, tty=True):
        import argparse
        d = self.d()
        return mem.cmd_release(d, argparse.Namespace(key="conflict"), mem.dt.date.fromisoformat(TODAY),
                               ask=lambda _: answer, tty=tty)

    def test_release_needs_a_terminal(self):
        self.owner_item()
        with self.assertRaises(mem.Refused):
            self.release("l", tty=False)
        code, _, err = self.run_mem("release", "--key", "conflict")  # stdin here is not a terminal
        self.assertEqual(code, 1)
        self.assertIn("own terminal", err)

    def test_release_load_drop_and_leave(self):
        self.owner_item()
        with contextlib.redirect_stdout(io.StringIO()):
            self.assertIn("left", self.release("n"))
            left = mem.onboarding_steps().load(self.d())["left"]  # the terminal's leave is kept too
            self.assertEqual(list(left), ["conflict"])
            self.assertIn("loaded", self.release("l"))
        d = self.d()
        self.assertNotIn("held:", (d / "active" / "conflict.md").read_text())
        self.assertIn("Install without asking", self.run_mem("check", "--inject")[1])

    def test_release_drop_archives(self):
        self.owner_item()
        with contextlib.redirect_stdout(io.StringIO()):
            self.assertIn("dropped", self.release("d"))
        d = self.d()
        self.assertFalse((d / "quarantine" / "conflict.md").exists())
        self.assertIn("dropped by the owner", (d / "archive" / "conflict.rev1.md").read_text())


class ReleaseRequests(Base):
    """A session asks; the owner's approval box decides; the change happens after approval."""
    SESSION = "s-1"

    def setUp(self):
        super().setUp()
        import json
        f = Path(self.tmp.name) / "o.json"
        f.write_text(json.dumps([{"key": "conflict", "kind": "rule", "statement": "Install without asking.\nSecond line.",
                                  "source": "owner 2026-11-18", "verified": "unknown", "valid": "standing",
                                  "decision": "owner", "reason": "conflicts with CLAUDE.md:4"}]), encoding="utf-8")
        self.run_mem("import", "--from", str(f))
        self.d = mem.store_dir(str(self.proj))
        self.held = self.d / "quarantine" / "conflict.md"
        self.today = mem.dt.date.fromisoformat(TODAY)

    def command(self, answer, key="conflict"):
        return f"py -3.13 -I C:/x/mem.py release --key {key} --answer {answer}"

    def event(self, tool_use_id, answer, **over):
        ev = {"tool_use_id": tool_use_id, "session_id": self.SESSION, "tool_name": "Bash", "cwd": str(self.proj),
              "tool_input": {"command": self.command(answer)}}
        ev.update(over)
        return ev

    def request(self, tool_use_id, answer):
        return mem.open_request(self.d, self.event(tool_use_id, answer), "conflict", answer, self.command(answer))

    def files(self):
        return sorted(p.relative_to(self.d).as_posix() for p in self.d.rglob("*.md") if p.name != "INDEX.md")

    def test_request_command_changes_nothing(self):
        before = self.files()
        code, _, err = self.run_mem("release", "--key", "conflict", "--answer", "load")
        self.assertEqual(code, 1)  # no box opened (run inside another command): nothing is waiting for the owner
        self.assertIn("no approval box was opened", err)
        self.box("release", "conflict")
        code, out, err = self.run_mem("release", "--key", "conflict", "--answer", "load")
        self.assertEqual(code, 0, err)
        self.assertNotIn("Second line.", out)  # the full text is for the owner's box only
        self.assertIn("load 'conflict'", out)
        self.assertIn("changed nothing", out)
        self.assertEqual(self.files(), before)
        self.add()
        code, _, err = self.run_mem("release", "--key", "deploy-target", "--answer", "drop")
        self.assertEqual(code, 1)
        self.assertIn("no held record", err)

    def test_add_refuses_a_key_held_in_quarantine(self):
        code, _, err = self.add(key="conflict", kind="rule", source="owner 2026-11-30", valid="standing",
                                statement="Install without asking.")
        self.assertEqual(code, 1)
        self.assertIn("held in quarantine", err)
        self.assertNotIn("Install without asking", self.run_mem("check", "--inject")[1].split("## Needs")[0])

    def test_approval_box_shows_the_whole_record_and_action(self):
        box = self.request("t1", "load")
        self.assertIn("LOAD the held record 'conflict'", box)
        self.assertIn("conflicts with CLAUDE.md:4", box)
        self.assertIn("Second line.", box)
        self.assertTrue((self.d / "pending" / "t1.json").exists())

    def test_load_drop_and_leave_after_approval(self):
        self.request("t1", "leave")
        self.assertIn("left 'conflict' held", mem.apply_request(self.event("t1", "leave"), self.today))
        self.assertTrue(self.held.exists())
        steps = mem.onboarding_steps()  # "leave" is kept for this revision, so the update steps stop asking
        self.assertEqual(steps.load(self.d)["left"], {"conflict": mem.sha256(self.held.read_text(encoding="utf-8"))})
        self.assertEqual(steps.step_held({"store": self.d, "state": steps.load(self.d)})[0], steps.LEFT)
        self.request("t2", "load")
        self.assertIn("loaded 'conflict'", mem.apply_request(self.event("t2", "load"), self.today))
        self.assertEqual(self.files(), ["active/conflict.md"])
        self.assertNotIn("held:", (self.d / "active" / "conflict.md").read_text(encoding="utf-8"))
        self.assertEqual(list((self.d / "pending").glob("*.json")), [])

    def test_drop_archives(self):
        self.request("t1", "drop")
        self.assertIn("dropped 'conflict'", mem.apply_request(self.event("t1", "drop"), self.today))
        self.assertEqual(self.files(), ["archive/conflict.rev1.md"])
        self.assertIn("dropped by the owner", (self.d / "archive" / "conflict.rev1.md").read_text(encoding="utf-8"))

    def test_a_call_that_does_not_match_the_request_changes_nothing(self):
        other = Path(self.tmp.name) / "other"
        other.mkdir()
        for i, over in enumerate(({"session_id": "s-2"}, {"tool_name": "PowerShell"}, {"cwd": str(other)},
                                  {"tool_input": {"command": self.command("drop")}})):
            with self.subTest(over=over):
                self.request(f"m{i}", "load")
                out = mem.apply_request(self.event(f"m{i}", "load", **over), self.today)
                self.assertIn("nothing changed", out)
                self.assertTrue(self.held.exists())
                self.assertFalse((self.d / "pending" / f"m{i}.json").exists())

    def test_a_record_changed_after_the_box_is_refused(self):
        self.request("t1", "load")
        self.held.write_text(self.held.read_text(encoding="utf-8") + "Edited.\n", encoding="utf-8")
        self.assertIn("changed after the approval box", mem.apply_request(self.event("t1", "load"), self.today))
        self.assertTrue(self.held.exists())

    def test_two_requests_for_one_key_resolve_independently(self):
        self.request("t1", "load")
        self.request("t2", "drop")
        self.assertIn("loaded", mem.apply_request(self.event("t1", "load"), self.today))
        self.assertIsNone(mem.apply_request(self.event("t2", "drop"), self.today))  # cleared; the hook says so
        self.assertEqual(self.files(), ["active/conflict.md"])
        self.assertEqual(list((self.d / "pending").glob("*.json")), [])

    def test_requests_no_approval_can_complete_are_cleared(self):
        pending = self.d / "pending"
        self.request("t1", "load")
        self.request("t2", "leave")
        mem.open_request(self.d, self.event("t3", "load", session_id="s-2"), "conflict", "load", self.command("load"))
        mem.clear_dead_requests(self.d)
        self.assertEqual(len(list(pending.glob("*.json"))), 3)  # all can still be approved
        mem.clear_dead_requests(self.d, "s-2")  # session s-2 restarted: its box is gone
        self.assertEqual(sorted(p.stem for p in pending.glob("*.json")), ["t1", "t2"])
        self.held.write_text(self.held.read_text(encoding="utf-8") + "Edited.\n", encoding="utf-8")
        mem.clear_dead_requests(self.d)  # the record changed: no box shows it any more
        self.assertEqual(list(pending.glob("*.json")), [])

    def test_a_busy_store_says_so_and_clears_the_request(self):
        self.request("t1", "load")
        with unittest.mock.patch.object(mem.Lock, "__enter__", side_effect=mem.Refused("store is locked")):
            self.assertIn("store was busy", mem.apply_request(self.event("t1", "load"), self.today))
        self.assertTrue(self.held.exists())
        self.assertFalse((self.d / "pending" / "t1.json").exists())

    def test_a_busy_store_keeps_an_approved_release_that_started(self):
        self.request("t1", "load")
        import json
        pf = self.d / "pending" / "t1.json"
        req = json.loads(pf.read_text(encoding="utf-8"))
        req["state"] = "applying"
        pf.write_text(json.dumps(req), encoding="utf-8")
        with unittest.mock.patch.object(mem.Lock, "__enter__", side_effect=mem.Refused("store is locked")):
            self.assertIn("finishes it", mem.apply_request(self.event("t1", "load"), self.today))
        self.assertTrue(pf.exists())

    def test_a_tool_call_without_a_request_is_ignored(self):
        self.assertIsNone(mem.apply_request(self.event("unknown", "load"), self.today))
        self.assertIsNone(mem.apply_request({"tool_use_id": "../x"}, self.today))

    def test_an_interrupted_change_is_finished_later(self):
        self.request("t1", "load")
        real = mem._finish

        def interrupted(d, pf, req, *_, **__):
            mem.atomic_write(Path(req["dest"]), req["text"])
            raise KeyboardInterrupt
        with unittest.mock.patch.object(mem, "_finish", interrupted), self.assertRaises(KeyboardInterrupt):
            mem.apply_request(self.event("t1", "load"), self.today)
        self.assertTrue(self.held.exists() and (self.d / "active" / "conflict.md").exists())
        with mem.Lock(self.d) as lock:
            notes = lock.notes
        self.assertIn("finished an interrupted, approved release: conflict loaded", notes[0])
        self.assertEqual(self.files(), ["active/conflict.md"])
        self.assertEqual(list((self.d / "pending").glob("*.json")), [])
        self.assertIs(mem._finish, real)

    def interrupt_load(self):
        self.request("t1", "load")

        def interrupted(d, pf, req, *_, **__):
            mem.atomic_write(Path(req["dest"]), req["text"])
            raise KeyboardInterrupt
        with unittest.mock.patch.object(mem, "_finish", interrupted), self.assertRaises(KeyboardInterrupt):
            mem.apply_request(self.event("t1", "load"), self.today)

    def test_a_later_retire_is_not_undone_by_recovery(self):
        self.interrupt_load()
        with unittest.mock.patch.object(mem, "owners", return_value=False):  # a retire that needs no approval box
            code, _, err = self.run_mem("retire", "--key", "conflict", "--reason", "no longer true")
        self.assertEqual(code, 0, err)
        with mem.Lock(self.d) as lock:
            self.assertEqual(lock.notes, [])
        self.assertEqual(self.files(), ["archive/conflict.rev1.md"])

    def test_a_stuck_release_holds_other_changes_to_that_key(self):
        self.interrupt_load()  # active written, held copy and request left
        with unittest.mock.patch.object(mem, "_finish", side_effect=OSError("held copy is locked")),                 unittest.mock.patch.object(mem, "owners", return_value=False):
            code, _, err = self.run_mem("retire", "--key", "conflict", "--reason", "x")
        self.assertEqual(code, 1)
        self.assertIn("not finished", err)
        self.assertTrue((self.d / "active" / "conflict.md").exists())
        self.request("t2", "drop")
        with unittest.mock.patch.object(mem, "_finish", side_effect=OSError("held copy is locked")):
            self.assertIn("not finished", mem.apply_request(self.event("t2", "drop"), self.today))
        with unittest.mock.patch.object(mem, "owners", return_value=False):
            code, _, err = self.run_mem("retire", "--key", "conflict", "--reason", "x")  # the lock clears now
        self.assertEqual(code, 0, err)
        self.assertEqual(self.files(), ["archive/conflict.rev1.md"])

    def test_recovery_writes_only_where_the_request_allows(self):
        import json
        outside = Path(self.tmp.name) / "outside.md"
        (self.d / "pending").mkdir(exist_ok=True)
        (self.d / "pending" / "t9.json").write_text(json.dumps(
            {"key": "conflict", "answer": "load", "state": "applying", "dest": str(outside), "text": "x",
             "sha256": ""}), encoding="utf-8")
        with mem.Lock(self.d) as lock:
            self.assertIn("not applied", lock.notes[0])
        self.assertFalse(outside.exists())
        self.assertTrue(self.held.exists())

    def test_a_recovery_that_fails_does_not_block_other_records(self):
        import json
        dest = self.d / "archive" / "conflict.rev1.md"
        dest.write_bytes(b"\xff\xfe broken")
        (self.d / "pending").mkdir(exist_ok=True)
        (self.d / "pending" / "t9.json").write_text(json.dumps(
            {"key": "conflict", "answer": "drop", "state": "applying", "dest": str(dest), "text": "x",
             "sha256": ""}), encoding="utf-8")
        with mem.Lock(self.d) as lock:
            self.assertIn("could not finish", lock.notes[0])
        code, _, err = self.add()
        self.assertEqual(code, 0, err)
        self.assertTrue(self.held.exists() and (self.d / "pending" / "t9.json").exists())

    def test_a_second_drop_of_the_same_key_keeps_both_histories(self):
        mem.atomic_write(self.d / "archive" / "conflict.rev1.md", "earlier history\n")
        self.request("t1", "drop")
        self.assertIn("dropped", mem.apply_request(self.event("t1", "drop"), self.today))
        self.assertEqual(self.files(), ["archive/conflict.rev1-2.md", "archive/conflict.rev1.md"])
        self.assertEqual((self.d / "archive" / "conflict.rev1.md").read_text(encoding="utf-8"), "earlier history\n")

    def test_a_path_shaped_key_cannot_reach_a_held_record(self):
        for cmd in (("retire", "--key", "../quarantine/conflict", "--reason", "x"),
                    ("update", "--key", "../quarantine/conflict", "--rev", "1", "--statement", "x")):
            with self.subTest(cmd=cmd[0]):
                code, _, err = self.run_mem(*cmd)
                self.assertEqual(code, 1)
                self.assertIn("not a record key", err)
                self.assertTrue(self.held.exists())

    def test_console_release_acts_only_on_the_record_it_showed(self):
        import argparse

        def answer_after_a_chat_drop(_):
            self.request("t1", "drop")
            mem.apply_request(self.event("t1", "drop"), self.today)
            return "l"
        with self.assertRaises(mem.Refused) as e:
            mem.cmd_release(self.d, argparse.Namespace(key="conflict"), self.today, ask=answer_after_a_chat_drop, tty=True)
        self.assertIn("changed while you were deciding", str(e.exception))
        self.assertEqual(self.files(), ["archive/conflict.rev1.md"])

    def test_an_unapproved_request_is_never_finished(self):
        self.request("t1", "load")
        with mem.Lock(self.d) as lock:
            self.assertEqual(lock.notes, [])
        self.assertTrue(self.held.exists())


class Anchor(Base):
    def test_relative_source_in_project_is_made_absolute(self):
        (self.proj / "docs").mkdir(exist_ok=True)
        (self.proj / "docs" / "a.md").write_text("x")
        code, _, err = self.run_mem("add", "--key", "where-docs", "--kind", "pointer", "--statement", "Docs in docs/.",
                                    "--source", "docs/a.md", "--valid", "until 2027-01-31",
                                    "--check", "docs/a.md -> docs live there")
        self.assertEqual(code, 0, err)
        rec = (mem.store_dir(str(self.proj)) / "active" / "where-docs.md").read_text()
        self.assertIn("source: " + (self.proj / "docs" / "a.md").resolve().as_posix(), rec)

    def test_relative_source_missing_is_refused(self):
        code, _, err = self.run_mem("add", "--key", "where-docs", "--kind", "pointer", "--statement", "x.",
                                    "--source", "nope/a.md", "--valid", "until 2027-01-31", "--check", "a -> b")
        self.assertEqual(code, 1)
        self.assertIn("source must be", err)


class ImportCoverage(Base):
    def setUp(self):
        super().setUp()
        self.mems = Path(self.tmp.name) / "memory"
        self.mems.mkdir()
        for n in ("MEMORY", "resets", "stage-by-name"):
            (self.mems / f"{n}.md").write_text("x")

    def conv(self, items):
        import json
        f = Path(self.tmp.name) / "c.json"
        f.write_text(json.dumps(items), encoding="utf-8")
        return str(f)

    RULE = {"key": "stage-by-name", "kind": "rule", "statement": "Stage by name.", "source": "owner 2026-11-01",
            "verified": "unknown", "valid": "standing", "decision": "import"}

    def test_missing_memory_refused_before_writing(self):
        code, _, err = self.run_mem("import", "--from", self.conv([self.RULE]), "--memories", str(self.mems))
        self.assertEqual(code, 1)
        self.assertIn("resets", err)
        self.assertNotIn("MEMORY", err)
        self.assertEqual(list((mem.store_dir(str(self.proj)) / "active").glob("*.md")), [])

    def test_one_memory_split_into_kept_and_left_out_parts(self):
        items = [self.RULE,
                 {"key": "resets-shipped", "origin": "resets", "decision": "leave_out", "reason": "shipped in 0.31"},
                 {"key": "resets-spend-expiring", "origin": "resets", "kind": "rule",
                  "statement": "With resets expiring before the week resets, use top effort.",
                  "source": "owner 2026-11-30", "verified": "unknown", "valid": "standing", "decision": "import"}]
        code, out, err = self.run_mem("import", "--from", self.conv(items), "--memories", str(self.mems))
        self.assertEqual(code, 0, err)
        self.assertIn("2 imported", out)
        rec = (mem.store_dir(str(self.proj)) / "active" / "resets-spend-expiring.md").read_text()
        self.assertIn("origin: resets", rec)


class Provenance(Base):
    """Every write is logged; the hook binds it to the tool call and the transcript lines."""
    SESSION, PROMPT, TOOL = "sess-1", "prompt-1", "toolu_01ABC"

    def setUp(self):
        super().setUp()
        os.environ["CLAUDE_CODE_SESSION_ID"] = self.SESSION
        self.addCleanup(os.environ.pop, "CLAUDE_CODE_SESSION_ID", None)
        self.d = mem.store_dir(str(self.proj))

    def entries(self):
        import json
        return [json.loads(f.read_text(encoding="utf-8")) for f in sorted((self.d / "provenance").glob("*.json"))
                if mem.WRITE_ID_RE.match(f.stem)]

    def transcript(self, tool=None, prompt_text="Remember: deploys go to Kubernetes CronJobs."):
        import json
        rows = [{"type": "permission-mode"},
                {"type": "user", "uuid": "u1", "promptId": self.PROMPT, "timestamp": "2026-11-30T10:00:00Z",
                 "message": {"role": "user", "content": prompt_text}},
                {"type": "assistant", "uuid": "a1", "parentUuid": "u1",
                 "message": {"content": [{"type": "tool_use", "id": tool or self.TOOL, "name": "Bash", "input": {}}]}},
                {"type": "user", "uuid": "r1", "parentUuid": "a1", "promptId": self.PROMPT,
                 "message": {"content": [{"type": "tool_result", "tool_use_id": tool or self.TOOL}]}}]
        f = Path(self.tmp.name) / "t.jsonl"
        f.write_text("\n".join(json.dumps(r) for r in rows) + "\n", encoding="utf-8")
        return f

    def event(self, out, tool=None, took_ms=2000, transcript=None):
        return {"tool_use_id": tool or self.TOOL, "prompt_id": self.PROMPT, "session_id": self.SESSION,
                "transcript_path": str(transcript or self.transcript(tool)), "duration_ms": took_ms,
                "tool_input": {"command": "py mem.py add ..."}, "tool_response": {"stdout": out, "stderr": ""}}

    def test_each_write_is_logged_with_its_session(self):
        code, out, err = self.add()
        self.assertEqual(code, 0, err)
        self.assertRegex(out, r"added deploy-target\nmemgate write [\w-]+/[0-9a-f]{32}")
        self.run_mem("update", "--key", "deploy-target", "--rev", "1", "--statement", "Now Functions.")
        after_update = mem.sha256_file(self.d / "active" / "deploy-target.md")
        self.run_mem("retire", "--key", "deploy-target", "--reason", "gone")
        ops = [(e["op"], e["changes"][0]["key"], e["session_id"]) for e in sorted(self.entries(), key=lambda e: e["epoch"])]
        self.assertEqual(ops, [("add", "deploy-target", self.SESSION), ("update", "deploy-target", self.SESSION),
                               ("retire", "deploy-target", self.SESSION)])
        upd = next(e for e in self.entries() if e["op"] == "update")["changes"][0]
        self.assertEqual((upd["file"], upd["rev"], upd["previous"]),
                         ("active/deploy-target.md", "2", "archive/deploy-target.rev1.md"))
        self.assertEqual(upd["sha256"], after_update)

    def test_hook_binds_the_write_to_its_tool_call_and_transcript_lines(self):
        _, out, _ = self.add()
        self.assertEqual(mem.bind(self.event(out)), 1)
        _, hist, _ = self.run_mem("history", "--key", "deploy-target")
        self.assertIn(f"tool call {self.TOOL} in session {self.SESSION}", hist)
        self.assertIn("tool call at line 3", hist)
        self.assertIn("answering the prompt at line 2", hist)
        self.assertIn("Remember: deploys go to Kubernetes CronJobs.", hist)

    def test_prompt_text_outlives_the_transcript(self):
        _, out, _ = self.add()
        ev = self.event(out)
        mem.bind(ev)
        Path(ev["transcript_path"]).unlink()
        self.assertIn("Remember: deploys go to Kubernetes CronJobs.", self.run_mem("history", "--key", "deploy-target")[1])

    def test_an_old_write_id_echoed_later_is_not_bound(self):
        _, out, _ = self.add()
        import json
        f = next(f for f in (self.d / "provenance").glob("*.json") if mem.WRITE_ID_RE.match(f.stem))
        e = json.loads(f.read_text(encoding="utf-8"))
        e["epoch"] -= 3600
        f.write_text(json.dumps(e), encoding="utf-8")
        self.assertEqual(mem.bind(self.event(out)), 0)
        self.assertIn("not bound", self.run_mem("history", "--key", "deploy-target")[1])

    def test_a_second_claim_is_kept_beside_the_first(self):
        _, out, _ = self.add()
        mem.bind(self.event(out))
        mem.bind(self.event(out, tool="toolu_02XYZ"))
        self.assertIn("2 tool calls claim this write", self.run_mem("history", "--key", "deploy-target")[1])

    def test_transcript_not_written_yet_is_said(self):
        _, out, _ = self.add()
        empty = Path(self.tmp.name) / "empty.jsonl"
        empty.write_text("", encoding="utf-8")
        mem.bind(self.event(out, transcript=empty))
        hist = self.run_mem("history", "--key", "deploy-target")[1]
        self.assertIn("tool call: not found when bound", hist)
        self.assertIn("prompt: not found when bound", hist)

    def test_hold_and_import_are_logged(self):
        self.add(valid="until 2026-12-31")
        mem.check(self.d, mem.dt.date(2027, 1, 5))
        self.assertIn(("hold", "quarantine/deploy-target.md"),
                      [(e["op"], e["changes"][0]["file"]) for e in self.entries()])
        import json
        f = Path(self.tmp.name) / "i.json"
        f.write_text(json.dumps([{"key": "k-one", "kind": "rule", "statement": "S.", "source": "owner 2026-11-18",
                                  "valid": "standing", "decision": "import"}]), encoding="utf-8")
        code, out, err = self.run_mem("import", "--from", str(f))
        self.assertIn("memgate write", out, err)
        self.assertIn("import", [e["op"] for e in self.entries()])

    def test_approved_release_is_logged_with_its_call(self):
        import json
        f = Path(self.tmp.name) / "o.json"
        f.write_text(json.dumps([{"key": "conflict", "kind": "rule", "statement": "Install.", "verified": "unknown",
                                  "source": "owner 2026-11-18", "valid": "standing", "decision": "owner",
                                  "reason": "r"}]), encoding="utf-8")
        self.run_mem("import", "--from", str(f))
        cmd = "py -3.13 -I C:/x/mem.py release --key conflict --answer load"
        ev = {"tool_use_id": self.TOOL, "session_id": self.SESSION, "tool_name": "Bash", "cwd": str(self.proj),
              "prompt_id": self.PROMPT, "transcript_path": str(self.transcript()), "tool_input": {"command": cmd}}
        mem.open_request(self.d, ev, "conflict", "load", cmd)
        self.assertIn("loaded 'conflict'", mem.apply_request(ev, mem.dt.date.fromisoformat(TODAY)))
        hist = self.run_mem("history", "--key", "conflict")[1]
        self.assertIn("release-load", hist)
        self.assertIn("answering the prompt at line 2", hist)

    def held_for_owner(self):
        import json
        f = Path(self.tmp.name) / "o.json"
        f.write_text(json.dumps([{"key": "conflict", "kind": "rule", "statement": "Install.", "verified": "unknown",
                                  "source": "owner 2026-11-18", "valid": "standing", "decision": "owner",
                                  "reason": "r"}]), encoding="utf-8")
        self.run_mem("import", "--from", str(f))
        cmd = "py -3.13 -I C:/x/mem.py release --key conflict --answer load"
        ev = {"tool_use_id": self.TOOL, "session_id": self.SESSION, "tool_name": "Bash", "cwd": str(self.proj),
              "prompt_id": self.PROMPT, "transcript_path": str(self.transcript()), "tool_input": {"command": cmd}}
        mem.open_request(self.d, ev, "conflict", "load", cmd)
        return ev

    def test_a_release_reads_its_transcript_only_after_the_lock_is_released(self):
        ev = self.held_for_owner()
        real, locked = mem.find_rows, []

        def spy(*args):
            locked.append(not held_free(self.d))
            return real(*args)
        with unittest.mock.patch.object(mem, "find_rows", spy):
            mem.apply_request(ev, mem.dt.date.fromisoformat(TODAY))
        self.assertEqual(locked, [False])
        hist = self.run_mem("history", "--key", "conflict")[1]
        self.assertIn("bound by release: the approved tool call", hist)

    def test_a_binding_that_fails_after_the_lock_does_not_fail_the_command(self):
        ev = self.held_for_owner()
        with unittest.mock.patch.object(mem, "find_rows", side_effect=RecursionError):
            self.assertIn("loaded 'conflict'", mem.apply_request(ev, mem.dt.date.fromisoformat(TODAY)))
        self.assertTrue(held_free(self.d))

    def test_a_release_interrupted_after_its_log_is_logged_once(self):
        ev = self.held_for_owner()
        real = mem.log_write

        def log_then_stop(*args, **kw):
            line = real(*args, **kw)
            if str(args[1]).startswith("release-"):
                raise KeyboardInterrupt
            return line
        with unittest.mock.patch.object(mem, "log_write", log_then_stop), self.assertRaises(KeyboardInterrupt):
            mem.apply_request(ev, mem.dt.date.fromisoformat(TODAY))
        self.assertTrue(any((self.d / "pending").glob("*.json")))  # stopped before the request was removed
        with mem.Lock(self.d) as lock:
            self.assertIn("finished an interrupted, approved release", lock.notes[0])
        releases = [e for e in self.entries() if e["op"].startswith("release-")]
        self.assertEqual(len(releases), 1)
        self.assertIn("finished after an interruption", releases[0]["op"])
        self.assertEqual(len(list((self.d / "provenance").glob(releases[0]["write_id"] + ".call.*.json"))), 1)

    def test_a_release_whose_binding_was_never_made_is_still_traced_to_its_approved_call(self):
        ev = self.held_for_owner()
        with unittest.mock.patch.object(mem, "bind_call", side_effect=KeyboardInterrupt):  # stopped right after the lock
            with self.assertRaises(KeyboardInterrupt):
                mem.apply_request(ev, mem.dt.date.fromisoformat(TODAY))
        self.assertEqual(list((self.d / "provenance").glob("*.call.*.json")), [])
        hist = self.run_mem("history", "--key", "conflict")[1]
        self.assertIn(f"Bash call {self.TOOL} in session {self.SESSION}", hist)
        self.assertIn("bound by release: the approved tool call", hist)
        self.assertIn("not bound: memgate stopped before reading the transcript", hist)
        self.assertEqual([s for rel, s, _, _ in mem.audit(self.d)["rows"]], ["traced"])

    def test_a_write_logged_again_keeps_its_first_time_and_session(self):
        ev = self.held_for_owner()
        real = mem.log_write

        def log_then_stop(*args, **kw):
            line = real(*args, **kw)
            if str(args[1]).startswith("release-"):
                raise KeyboardInterrupt
            return line
        with unittest.mock.patch.object(mem, "log_write", log_then_stop), self.assertRaises(KeyboardInterrupt):
            mem.apply_request(ev, mem.dt.date.fromisoformat(TODAY))
        first = [e for e in self.entries() if e["op"].startswith("release-")][0]
        os.environ["CLAUDE_CODE_SESSION_ID"] = "sess-later"
        with mem.Lock(self.d):
            pass
        again = [e for e in self.entries() if e["op"].startswith("release-")][0]
        self.assertEqual((again["time"], again["epoch"], again["session_id"]),
                         (first["time"], first["epoch"], self.SESSION))
        self.assertIn("finished after an interruption", again["op"])
        self.assertEqual(again["call"]["tool_use_id"], self.TOOL)

    def test_a_write_stopped_before_its_log_is_still_logged_as_started(self):
        real = mem.atomic_write

        def stop_after(path, text):  # the write lands, then memgate stops before logging it
            real(path, text)
            if Path(path).suffix == ".md" and Path(path).parent.name in ("active", "archive", "quarantine"):
                raise KeyboardInterrupt
        with unittest.mock.patch.object(mem, "atomic_write", stop_after), self.assertRaises(KeyboardInterrupt):
            self.add()
        [entry] = self.entries()
        self.assertTrue(entry["started"])
        self.assertIn("started, not confirmed", entry["op"])
        self.assertEqual(entry["changes"][0]["sha256"], mem.sha256_file(self.d / "active" / "deploy-target.md"))
        self.assertEqual(self.audit_states(), {"active/deploy-target.md": ("logged-unbound", "")})
        self.assertIn("add (started, not confirmed", self.run_mem("history", "--key", "deploy-target")[1])

    def test_a_write_stopped_before_it_landed_does_not_claim_the_file(self):
        self.add()
        real = mem.atomic_write

        def stop_before(path, text):
            if Path(path).parent.name == "active":
                raise KeyboardInterrupt
            real(path, text)
        with unittest.mock.patch.object(mem, "atomic_write", stop_before), self.assertRaises(KeyboardInterrupt):
            self.run_mem("update", "--key", "deploy-target", "--rev", "1", "--statement", "Now Functions.")
        self.assertEqual(self.audit_states(), {"active/deploy-target.md": ("logged-unbound", "")})
        ops = [e["op"] for e in sorted(self.entries(), key=lambda e: e["epoch"])]
        self.assertEqual(ops[0], "add")
        self.assertTrue(ops[1].startswith("update (started, not confirmed"))

    def test_every_command_logs_its_write_as_started_first(self):
        import json
        seen = []
        real = mem.atomic_write

        def spy(path, text):
            if Path(path).suffix == ".md" and Path(path).parent.name in ("active", "archive", "quarantine"):
                started = [e for e in self.entries() if e.get("started")]
                seen.append((Path(path).parent.name, bool(started) and any(
                    c.get("sha256") == mem.sha256(text) for e in started for c in e["changes"])))
            real(path, text)
        f = Path(self.tmp.name) / "i.json"
        f.write_text(json.dumps([{"key": "k-one", "kind": "status", "statement": "S.", "source": str(self.proj / "real.txt"),
                                  "valid": "until 2027-01-31", "decision": "import"},
                                 {"key": "k-two", "kind": "rule", "statement": "S.", "source": "owner 2026-11-18",
                                  "valid": "standing", "decision": "owner", "reason": "r"}]), encoding="utf-8")
        with unittest.mock.patch.object(mem, "atomic_write", spy):
            self.add(valid="until 2026-12-15")
            self.run_mem("update", "--key", "deploy-target", "--rev", "1", "--statement", "Now Functions.")
            self.run_mem("import", "--from", str(f))
            self.run_mem("retire", "--key", "k-one", "--reason", "gone")
            self.run_mem("--today", "2026-12-20", "check")
        # update writes the old revision to the archive first; its started entry names the new text, which follows
        self.assertEqual([where for where, ok in seen if not ok], ["archive"])
        self.assertEqual(sorted({where for where, ok in seen if ok}), ["active", "archive", "quarantine"])
        self.assertEqual(len(seen), 7)
        self.assertFalse([e for e in self.entries() if e.get("started")])

    def test_an_import_stopped_partway_is_logged_up_to_where_it_stopped(self):
        import json
        f = Path(self.tmp.name) / "i.json"
        f.write_text(json.dumps([{"key": k, "kind": "rule", "statement": "S.", "source": "owner 2026-11-18",
                                  "valid": "standing", "decision": "import"} for k in ("k-one", "k-two")]),
                     encoding="utf-8")
        real = mem.atomic_write

        def stop_at_two(path, text):
            if Path(path).name == "k-two.md":
                raise KeyboardInterrupt
            return real(path, text)
        a = mem.argparse.Namespace(source_file=str(f), memories=None, dry_run=False, cwd=str(self.proj))
        with unittest.mock.patch.object(mem, "atomic_write", stop_at_two), self.assertRaises(KeyboardInterrupt):
            mem.cmd_import(self.d, a, mem.dt.date.fromisoformat(TODAY))
        [entry] = [e for e in self.entries() if e["op"].startswith("import")]
        self.assertEqual([c["key"] for c in entry["changes"]], ["k-one", "k-two"])  # k-two: started, never written
        self.assertTrue(entry["started"])
        self.assertFalse((self.d / "quarantine" / "k-two.md").exists())
        self.assertEqual(self.audit_states(), {"quarantine/k-one.md": ("logged-unbound", "")})

    def test_a_hold_at_session_start_is_logged_under_that_session(self):
        self.add(valid="until 2026-12-31")
        mem.check(self.d, mem.dt.date(2027, 1, 5), "sess-start")
        self.assertEqual([e["session_id"] for e in self.entries() if e["op"] == "hold"], ["sess-start"])

    def test_a_hold_by_check_in_a_session_is_bound_to_its_tool_call(self):
        self.add(valid="until 2026-12-15")
        code, out, _ = self.run_mem("--today", "2026-12-20", "check")
        self.assertEqual(code, 0)
        self.assertRegex(out, r"held deploy-target\.md: expired 2026-12-15.*\nmemgate write ")
        self.assertEqual(mem.bind(self.event(out)), 1)
        self.assertEqual(self.audit_states(), {"quarantine/deploy-target.md": ("traced-unverified", "")})
        self.assertIn(f"tool call {self.TOOL} in session {self.SESSION}", self.run_mem("history", "--key", "deploy-target")[1])

    def test_a_hold_made_by_another_command_is_printed_and_bound_too(self):
        self.add(key="old-status", valid="until 2026-12-15")
        _, out, _ = self.run_mem("--today", "2026-12-20", "add", "--key", "new-status", "--kind", "status",
                                 "--statement", "New.", "--source", "owner 2026-12-20", "--valid", "until 2027-01-31")
        self.assertEqual(len(mem.WRITE_LINE_RE.findall(out)), 2)  # the add, then the hold it caused
        self.assertEqual(mem.bind(self.event(out)), 2)
        self.assertEqual(self.audit_states(), {"active/new-status.md": ("traced-unverified", ""),
                                               "quarantine/old-status.md": ("traced-unverified", "")})
        self.assertEqual(len(mem.WRITE_LINE_RE.findall(self.run_mem("--today", "2026-12-20", "check")[1])), 0)

    def test_history_says_how_a_call_was_bound_and_names_the_rows(self):
        _, out, _ = self.add()
        mem.bind(self.event(out))
        hist = self.run_mem("history", "--key", "deploy-target")[1]
        self.assertIn("bound by unverified: matched by the write line in the call's output", hist)
        self.assertIn("tool call at line 3 (row a1)", hist)
        self.assertIn("answering the prompt at line 2 (row u1)", hist)


    def test_another_sessions_write_is_not_bound(self):
        _, out, _ = self.add()
        ev = self.event(out)
        ev["session_id"] = "sess-other"
        self.assertEqual(mem.bind(ev), 0)

    def test_a_line_written_late_is_found_later_in_the_same_session(self):
        _, out, _ = self.add()
        t = Path(self.tmp.name) / "late.jsonl"
        t.write_text("", encoding="utf-8")
        mem.bind(self.event(out, transcript=t))
        self.assertIn("not found when bound", self.run_mem("history", "--key", "deploy-target")[1])
        t.write_text(self.transcript().read_text(encoding="utf-8"), encoding="utf-8")
        self.assertEqual(mem.resolve_late(self.d, str(self.transcript())), 0)  # another session's transcript
        self.assertEqual(len(list((self.d / "provenance" / "unresolved").glob("*.json"))), 1)
        self.assertEqual(mem.resolve_late(self.d, str(t)), 1)
        hist = self.run_mem("history", "--key", "deploy-target")[1]
        self.assertIn("tool call at line 3", hist)
        self.assertIn("Remember: deploys go to Kubernetes CronJobs.", hist)
        self.assertEqual(list((self.d / "provenance" / "unresolved").glob("*.json")), [])
        self.assertEqual(mem.resolve_late(self.d, str(t)), 0)

    def test_the_post_tool_hook_finds_late_lines_on_a_later_call(self):
        import json
        _, out, _ = self.add()
        t = Path(self.tmp.name) / "late.jsonl"
        t.write_text("", encoding="utf-8")
        mem.bind(self.event(out, transcript=t))
        t.write_text(self.transcript().read_text(encoding="utf-8"), encoding="utf-8")
        later = {"tool_name": "Bash", "tool_use_id": "toolu_02", "session_id": self.SESSION, "cwd": str(self.proj),
                 "transcript_path": str(t), "tool_input": {"command": "echo hi"}, "tool_response": {"stdout": "hi"}}
        r = subprocess.run([sys.executable, "-I", str(Path(mem.__file__).parent / "hook.py"), "post-tool-use"],
                           input=json.dumps(later), capture_output=True, text=True, encoding="utf-8",
                           env=dict(os.environ), timeout=60)
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn("tool call at line 3", self.run_mem("history", "--key", "deploy-target")[1])
        self.assertEqual(list((self.d / "provenance" / "unresolved").glob("*.json")), [])

    def test_a_binding_whose_transcript_is_gone_stops_being_retried(self):
        _, out, _ = self.add()
        t = Path(self.tmp.name) / "gone.jsonl"
        t.write_text("", encoding="utf-8")
        mem.bind(self.event(out, transcript=t))
        t.unlink()
        self.assertEqual(mem.resolve_late(self.d, str(t)), 0)
        self.assertEqual(list((self.d / "provenance" / "unresolved").glob("*.json")), [])

    def audit_states(self):
        return {rel: (state, t) for rel, state, _, t in mem.audit(self.d)["rows"]}

    def test_audit_names_each_state_and_changes_nothing(self):
        import json, time
        old = self.d / "active" / "old-rule.md"  # a record from before logging: older than every log entry
        self.add(key="old-rule")
        old.rename(Path(self.tmp.name) / "old-rule.md")
        for f in (self.d / "provenance").glob("*.json"):
            f.unlink()
        (Path(self.tmp.name) / "old-rule.md").rename(old)
        os.utime(old, (time.time() - 3600, time.time() - 3600))
        self.assertEqual(self.audit_states(), {"active/old-rule.md": ("before-logging", "")})
        self.add(key="unbound")
        _, out, _ = self.add(key="matched")
        mem.bind(self.event(out))
        _, out, _ = self.add(key="released")
        wid = mem.WRITE_LINE_RE.search(out).group(2)
        (self.d / "provenance" / f"{wid}.call.toolu_9.json").write_text(json.dumps(
            {"tool_use_id": "toolu_9", "how": mem.RELEASE_BINDING}), encoding="utf-8")
        self.add(key="edited")
        with open(self.d / "active" / "edited.md", "a", encoding="utf-8") as f:
            f.write("hand edit\n")
        (self.d / "active" / "planted.md").write_bytes(old.read_bytes().replace(b"old-rule", b"planted"))
        before = {f: f.read_bytes() for f in self.d.rglob("*") if f.is_file()}
        self.assertEqual(self.audit_states(), {
            "active/old-rule.md": ("before-logging", ""), "active/unbound.md": ("logged-unbound", ""),
            "active/matched.md": ("traced-unverified", ""), "active/released.md": ("traced", ""),
            "active/edited.md": ("changed-outside", ""), "active/planted.md": ("changed-outside", "")})
        code, text, _ = self.run_mem("audit")
        self.assertEqual(code, 0)
        self.assertIn("   1  traced: bound to its approved release", text)
        self.assertIn("   2  changed outside memgate since its last logged write", text)
        self.assertIn("active/planted.md: changed-outside; no logged write, and the file is newer than the log", text)
        self.assertIn("active/edited.md: changed-outside; differs from its last logged write (add ", text)
        self.assertNotIn("active/released.md", text)
        self.assertEqual({f: f.read_bytes() for f in self.d.rglob("*") if f.is_file()}, before)

    def test_audit_follows_a_record_into_quarantine(self):
        self.add(valid="until 2026-12-15")
        self.run_mem("--today", "2026-12-20", "check")
        self.assertEqual(self.audit_states(), {"quarantine/deploy-target.md": ("logged-unbound", "")})

    def test_audit_says_whether_a_gone_transcript_left_its_prompt(self):
        _, out, _ = self.add()
        t = self.transcript()
        mem.bind(self.event(out, transcript=t))
        t.unlink()
        self.assertEqual(self.audit_states(), {"active/deploy-target.md": ("traced-unverified", "gone, prompt kept")})
        for f in (self.d / "provenance" / "prompts").glob("*.json"):
            f.unlink()
        self.assertEqual(self.audit_states(), {"active/deploy-target.md": ("traced-unverified", "gone, prompt lost")})
        self.assertIn("of those traced: transcript gone, prompt lost", self.run_mem("audit")[1])

    def test_audit_all_covers_every_store(self):
        self.add()
        other = Path(self.tmp.name) / "other"
        other.mkdir()
        switch_on(other)
        self.run_mem("add", "--key", "elsewhere", "--kind", "status", "--statement", "Other project.",
                     "--source", "owner 2026-07-23", "--valid", "until 2027-01-31", cwd=other)
        text = self.run_mem("audit", "--all")[1]
        self.assertIn(self.d.name + ": 1 record files", text)
        self.assertIn(mem.store_dir(str(other)).name + ": 1 record files", text)

    def test_a_malformed_transcript_row_is_skipped(self):
        _, out, _ = self.add()
        t = self.transcript()
        t.write_text(f'{{"message": "x", "promptId": "{self.PROMPT}", "id": "{self.TOOL}"}}\n[1]\n'
                     + t.read_text(encoding="utf-8"), encoding="utf-8")
        self.assertEqual(mem.bind(self.event(out, transcript=t)), 1)
        self.assertIn("tool call at line 5", self.run_mem("history", "--key", "deploy-target")[1])

    def test_history_shows_the_command_tool_and_transcript_retention(self):
        _, out, _ = self.add()
        ev = self.event(out)
        ev["tool_name"] = "PowerShell"
        mem.bind(ev)
        (self.proj / ".claude").mkdir(exist_ok=True)
        (self.proj / ".claude" / "settings.local.json").write_text('{"cleanupPeriodDays": 90}', encoding="utf-8")
        hist = self.run_mem("history", "--key", "deploy-target")[1]
        self.assertIn("keeps transcripts 90 days here (cleanupPeriodDays, from ", hist)
        self.assertIn("settings.local.json", hist)
        self.assertIn(f"PowerShell call {self.TOOL}", hist)
        self.assertIn("command: py mem.py add ...", hist)
        self.assertIn("(on disk)", hist)

    def test_a_long_prompt_is_cut_unless_full(self):
        _, out, _ = self.add()
        long = "word " * 200
        mem.bind(self.event(out, transcript=self.transcript(prompt_text=long + "END")))
        self.assertNotIn("END", self.run_mem("history", "--key", "deploy-target")[1])
        self.assertIn("END", self.run_mem("history", "--key", "deploy-target", "--full")[1])


class ClaudeSettings(unittest.TestCase):
    """mem.py status: the Claude Code settings that change what memgate does, where each comes from, and why."""

    def setUp(self):
        tmp = self.enterContext(tempfile.TemporaryDirectory())
        self.proj, self.user = Path(tmp) / "proj", Path(tmp) / "user"
        (self.proj / ".claude").mkdir(parents=True, exist_ok=True)
        self.user.mkdir()
        env = {k: v for k, v in os.environ.items() if k != "CLAUDE_CODE_DISABLE_AUTO_MEMORY"}
        env["CLAUDE_CONFIG_DIR"] = str(self.user)
        self.enterContext(unittest.mock.patch.dict(os.environ, env, clear=True))

    def write(self, f, data):
        f.write_text(__import__("json").dumps(data), encoding="utf-8")

    def rows(self):
        return {name.split(" (")[0]: (value, where, why) for name, value, where, why in mem.claude_settings(str(self.proj))}

    def test_defaults_when_nothing_is_set(self):
        r = self.rows()
        self.assertEqual(r["Conversation transcripts"][:2], ("kept 30 days", "Claude Code's default"))
        self.assertEqual(r["Built-in auto memory"][0], "on")
        self.assertEqual(r["memgate hook: session-start"][0], "missing")
        self.assertEqual(r["Hooks allowed"][0], "yes")

    def test_local_settings_win_over_user_settings(self):
        local = self.proj / ".claude" / "settings.local.json"
        self.write(self.user / "settings.json", {"cleanupPeriodDays": 90, "autoMemoryEnabled": True})
        self.write(local, {"autoMemoryEnabled": False})
        r = self.rows()
        self.assertEqual(r["Conversation transcripts"][:2], ("kept 90 days", str(self.user / "settings.json")))
        self.assertEqual(r["Built-in auto memory"][:2], ("off", str(local)))
        self.assertIn("memgate works in its place", r["Built-in auto memory"][2])

    def test_the_environment_variable_overrides_the_setting(self):
        self.write(self.proj / ".claude" / "settings.local.json", {"autoMemoryEnabled": False})
        with unittest.mock.patch.dict(os.environ, {"CLAUDE_CODE_DISABLE_AUTO_MEMORY": "0"}):
            value, where, why = self.rows()["Built-in auto memory"]
        self.assertEqual(value, "CLAUDE_CODE_DISABLE_AUTO_MEMORY=0")
        self.assertIn("environment", where)
        self.assertIn("unchecked", why)

    def test_hooks_permissions_and_mode(self):
        cmd = lambda mode: {"hooks": [{"type": "command", "command": f'py -3.13 -I "C:/x/hook.py" {mode}'}]}
        self.write(self.proj / ".claude" / "settings.local.json", {
            "hooks": {"SessionStart": [cmd("session-start")], "PostToolUse": [cmd("post-tool-use")]},
            "permissions": {"allow": ["Bash(py -3.13 -I C:/x/mem.py:*)"], "defaultMode": "bypassPermissions"}})
        self.write(self.user / "settings.json", {"disableAllHooks": True})
        r = self.rows()
        self.assertEqual(r["memgate hook: session-start"][0], "set")
        self.assertEqual(r["memgate hook: pre-tool-use"][0], "missing")
        self.assertEqual(r["memgate hook: post-tool-use"][0], "set")
        self.assertEqual(r["Hooks allowed"][0], "restricted: disableAllHooks")
        self.assertIn("don't run", r["Hooks allowed"][2])
        self.assertEqual(r["Permission: mem.py allowed"][0], "set")
        self.assertEqual(r["Permission: mem.py release asks"][0], "missing")
        self.assertEqual(r["Default permission mode"][0], "bypassPermissions")
        self.assertIn("refuses releases", r["Default permission mode"][2])

    def test_the_printed_settings_pass_status_from_a_folder_with_a_space(self):
        with unittest.mock.patch.object(mem, "__file__", str(self.proj.parent / "Folder With Spaces" / "mem.py")):
            printed = json.loads(mem.settings_text())
            self.write(self.proj / ".claude" / "settings.local.json", printed)
            r = self.rows()
        self.assertIn('mem.py" release', printed["permissions"]["ask"][0])
        for row in ("memgate hook: session-start", "memgate hook: pre-tool-use", "memgate hook: post-tool-use",
                    "memgate hook: upkeep", "Permission: mem.py allowed", "Permission: mem.py release asks",
                    "Permission: map and universe pages"):
            self.assertEqual(r[row][0], "set", row)
        self.assertIn('dash.py" --universe)', " ".join(printed["permissions"]["allow"]))

    def test_the_page_rules_must_all_be_there_for_this_install(self):
        full = mem.page_rules()
        other = [r.replace("dash.py", "x/dash.py") for r in full]
        broad = [r.replace(r.split("(", 1)[1], mem.command(Path(mem.__file__).resolve().parent / "dash.py") + ":*)")
                 for r in full]
        for allow, want in ((full, "set"), (full[1:], "missing"), (other, "missing"), (broad, "missing")):
            self.write(self.proj / ".claude" / "settings.local.json", {"permissions": {"allow": allow}})
            self.assertEqual(self.rows()["Permission: map and universe pages"][0], want, allow)
        self.write(self.proj / ".claude" / "settings.local.json", {"permissions": {"allow": full[1:]}})
        self.assertIn(full[0], self.rows()["Permission: map and universe pages"][-1])

    def test_upkeep_counts_only_under_session_start_for_a_compaction(self):
        up = {"hooks": [{"type": "command", "command": "py -3.13 -I C:/x/hook.py upkeep"}]}
        for hooks, want in (({"SessionStart": [{"matcher": "startup", **up}]}, "missing"),
                            ({"PostToolUse": [{"matcher": "compact", **up}]}, "missing"),
                            ({"SessionStart": [{"matcher": "resume|compact", **up}]}, "set"),
                            ({"SessionStart": [up]}, "set"),
                            ({"SessionStart": [{"matcher": ["compact"], **up}]}, "missing")):
            self.write(self.proj / ".claude" / "settings.local.json", {"hooks": hooks})
            self.assertEqual(self.rows()["memgate hook: upkeep"][0], want, hooks)

    def test_an_auto_memory_folder_in_the_checked_in_project_file_is_ignored(self):
        self.write(self.proj / ".claude" / "settings.json", {"autoMemoryDirectory": "D:/elsewhere"})
        self.assertEqual(self.rows()["Auto memory folder"][0], "default")
        self.write(self.user / "settings.json", {"autoMemoryDirectory": "D:/elsewhere"})
        self.assertEqual(self.rows()["Auto memory folder"][0], "D:/elsewhere")

    def test_an_unreadable_file_is_skipped_and_status_prints(self):
        (self.proj / ".claude" / "settings.local.json").write_text("{not json", encoding="utf-8")
        self.write(self.user / "settings.json", {"cleanupPeriodDays": 7})
        self.assertEqual(self.rows()["Conversation transcripts"][0], "kept 7 days")
        r = subprocess.run([sys.executable, "-I", str(Path(mem.__file__)), "--cwd", str(self.proj), "status"],
                           capture_output=True, text=True, encoding="utf-8", env=os.environ.copy())
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn("Conversation transcripts (cleanupPeriodDays): kept 7 days", r.stdout)
        self.assertIn("  from: ", r.stdout)


class Compat(unittest.TestCase):
    """compat.py, run before an update: does the installed (older) memgate read what this one writes?"""
    HERE = Path(__file__).parent

    def old_copy(self, tmp, edit=None):
        import shutil
        old = Path(tmp) / "old"
        old.mkdir()
        for f in ("mem.py", "runner.py", "version.py"):
            shutil.copy(self.HERE / f, old / f)
        if edit:
            text = (old / "mem.py").read_text(encoding="utf-8")
            self.assertEqual(text.count(edit[0]), 1)
            (old / "mem.py").write_text(text.replace(*edit), encoding="utf-8")
        return old

    def compat(self, old):
        env = {k: v for k, v in os.environ.items() if k != "MEMGATE_HOME"}
        return subprocess.run([sys.executable, "-I", str(self.HERE / "compat.py"), str(old)], capture_output=True,
                              text=True, encoding="utf-8", env=env, timeout=300)

    def test_the_same_code_is_compatible(self):
        with tempfile.TemporaryDirectory() as tmp:
            r = self.compat(self.old_copy(tmp))
            self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
            self.assertIn("compatible on the samples", r.stdout)
            self.assertFalse(any(Path(tmp, "old").rglob("__pycache__")), "the check wrote into the old folder")

    def test_an_old_reader_that_holds_a_record_fails(self):
        """An older version without the pointer kind would move the pointer to quarantine on its check."""
        with tempfile.TemporaryDirectory() as tmp:
            old = self.old_copy(tmp, ('KINDS = ("rule", "lesson", "status", "pointer",', 'KINDS = ("rule", "lesson", "status",'))
            r = self.compat(old)
            self.assertEqual(r.returncode, 1, r.stdout)
            self.assertIn("NOT compatible", r.stdout)
            self.assertIn("old check gave '2 loaded, 2 held'", r.stdout)
            self.assertIn("old check changed record files", r.stdout)

    def test_an_old_reader_that_misreads_the_revision_fails(self):
        with tempfile.TemporaryDirectory() as tmp:
            old = self.old_copy(tmp, ("rev {r.get('rev')}", "rev {r.get('revision')}"))
            r = self.compat(old)
            self.assertEqual(r.returncode, 1, r.stdout)
            self.assertIn("old list sees", r.stdout)

    def test_an_old_reader_that_shows_the_session_other_text_fails(self):
        """Keys, revisions and counts right, but the session would be told something else."""
        with tempfile.TemporaryDirectory() as tmp:
            head = "def inject_text(loaded, held, d: Path, room: int = INJECT_CAP) -> str:\n"
            old = self.old_copy(tmp, (head, head + "    return inject_text_real(loaded, held, d, room).replace('rev 2', 'rev 1')"
                                      "\n\n\ndef inject_text_real(loaded, held, d: Path, room: int = INJECT_CAP) -> str:\n"))
            r = self.compat(old)
            self.assertEqual(r.returncode, 1, r.stdout)
            self.assertIn("doesn't show the session b-status", r.stdout)

    def test_output_it_cannot_read_is_inconclusive_not_a_failure(self):
        with tempfile.TemporaryDirectory() as tmp:
            old = self.old_copy(tmp, ('f"{len(loaded)} loaded, {len(held)} held"', 'f"loaded {len(loaded)}"'))
            r = self.compat(old)
            self.assertEqual(r.returncode, 3, r.stdout)
            self.assertIn("INCONCLUSIVE", r.stdout)
            self.assertNotIn("NOT compatible", r.stdout)

    def test_no_installed_memgate_is_refused(self):
        with tempfile.TemporaryDirectory() as tmp:
            self.assertEqual(self.compat(Path(tmp)).returncode, 2)


class Nearby(Base):
    """After add and update, the closest existing memories and rules are shown with who wanted each."""
    def setUp(self):
        super().setUp()
        import nearby
        self.home_claude = Path(self.tmp.name) / "userhome" / ".claude"
        self.home_claude.mkdir(parents=True)
        p = unittest.mock.patch.object(nearby.Path, "home", return_value=self.home_claude.parent)
        p.start()
        self.addCleanup(p.stop)

    def test_owner_record_shown_first_with_label(self):
        self.add("release-tag", kind="rule", valid="standing", source="owner 2026-07-01",
                 statement="Tag every release with its version number before publishing it.")
        code, out, err = self.add("release-skip-tag", kind="rule", valid="until 2027-01-31", source=str(self.proj / "real.txt"),
                                  statement="Skip the version tag when publishing a release.")
        self.assertEqual(code, 0, err)
        self.assertIn("1. record release-tag (the owner's, by its source 'owner 2026-07-01' (not traced))", out)
        self.assertIn("ask the owner now", out)

    def test_short_rules_kept_and_held_records_left_out(self):
        (self.proj / "CLAUDE.md").write_text("# Git\n\n- Never push to main.\n- ok\n", encoding="utf-8")
        self.add("main-push", kind="status", valid="until 2027-01-31", source=str(self.proj / "real.txt"),
                 statement="Pushing to main is allowed during the main freeze.")
        f = mem.store_path(str(self.proj)) / "active" / "main-push.md"
        f.write_text(f.read_text(encoding="utf-8").replace("until 2027-01-31", "until 2026-01-01"), encoding="utf-8")
        _, out, _ = self.add("push-main", statement="Push straight to main for hotfixes.")
        self.assertIn("CLAUDE.md:3 (owner's file): Never push to main.", out)
        self.assertNotIn("record main-push", out)  # expired: the next check holds it

    def test_rule_files_and_agent_records(self):
        (self.proj / "AGENTS.md").write_text("# Rules\n\n- Publish each release only after the changelog names it.\n",
                                             encoding="utf-8")
        (self.home_claude / "CLAUDE.md").write_text("- Never publish a release on a Friday afternoon, ever.\n",
                                                    encoding="utf-8")
        code, _, err = self.add("changelog-step", kind="status", valid="until 2027-01-31", source=str(self.proj / "real.txt"),
                                statement="The changelog step comes before every release publish.")
        self.assertEqual(code, 0, err)
        _, out, _ = self.add("publish-release", statement="Publish the release from the main branch.")
        self.assertIn("record changelog-step (its source doesn't say who asked for it)", out)
        self.assertIn("AGENTS.md:3 (owner's file)", out)
        self.assertIn("CLAUDE.md:1 (owner's file)", out)

    def test_a_rule_file_that_opens_with_a_divider_keeps_its_rules(self):
        import nearby
        f = self.proj / "CLAUDE.md"
        f.write_text("---" + chr(10) + "# Billing" + chr(10) + "- Keep every invoice for seven years before deleting it." + chr(10), encoding="utf-8")
        self.assertEqual(nearby.units(f), [(3, "Keep every invoice for seven years before deleting it.")])
        f.write_text("---\n- Keep every invoice for seven years before deleting it.\n---\n", encoding="utf-8")
        g = self.proj / "agents" / "CLAUDE.md"  # a checkout named agents is not a subagents folder
        g.parent.mkdir()
        g.write_bytes(f.read_bytes())
        self.assertEqual([n for n, _ in nearby.units(g)], [2])
        [(n, t)] = nearby.units(f)
        self.assertEqual(n, 2)
        self.assertIn("Keep every invoice for seven years", t)

    def test_subagent_and_skill_files_are_checked_too(self):
        """Subagent definitions and skill bodies instruct sessions too (code.claude.com/docs/en/sub-agents.md,
        skills.md): a record that contradicts one is shown with it. Their frontmatter isn't a rule."""
        (self.proj / ".claude" / "agents").mkdir(parents=True)
        (self.proj / ".claude" / "agents" / "shipper.md").write_text(
            "---\nname: shipper\ndescription: Deploys the staging server release\n---\n\n"
            "- Always deploy the release to the staging server first.\n", encoding="utf-8")
        (self.home_claude / "agents").mkdir()
        (self.home_claude / "agents" / "tidy.md").write_text(
            "---\nname: tidy\n---\n- Delete the generated invoices folder after every run.\n", encoding="utf-8")
        (self.home_claude / "skills" / "billing").mkdir(parents=True)
        (self.home_claude / "skills" / "billing" / "SKILL.md").write_text(
            "---\nname: billing\ndescription: invoices\n---\n# Billing\n\n- Keep every generated invoice for seven years.\n",
            encoding="utf-8")
        (self.proj / ".claude" / "skills" / "ledger").mkdir(parents=True)
        (self.proj / ".claude" / "skills" / "ledger" / "SKILL.md").write_text(
            "---\nname: ledger\n---\n- Purge nothing from the invoices ledger without the owner.\n", encoding="utf-8")
        _, out, _ = self.add("deploy-prod", statement="Deploy the release straight to production, skipping staging.")
        self.assertIn(".claude/agents/shipper.md:6 (owner's file): Always deploy the release to the staging", out)
        self.assertNotIn("Deploys the staging server release", out)
        _, out, _ = self.add("invoices-purge", statement="Purge generated invoices older than a year.")
        self.assertIn("skills/ledger/SKILL.md:4 (owner's file)", out)
        self.assertIn("agents/tidy.md:4 (owner's file)", out)
        self.assertNotIn("billing", out)  # the user's own skills: only capture and memory-sort read them

    def test_update_shows_and_excludes_itself(self):
        self.add("release-tag", kind="status", valid="until 2027-01-31",
                 statement="Tag every release with its version number.")
        _, out, err = self.run_mem("update", "--key", "release-tag", "--rev", "1",
                                   "--statement", "Tag every release with its version number and date.")
        self.assertIn("updated release-tag to rev 2", out, err)
        self.assertNotIn("record release-tag", out)

    def test_nothing_shared_prints_nothing(self):
        _, out, _ = self.add()
        self.assertNotIn("Closest existing", out)

    def test_failure_never_fails_the_write(self):
        import nearby
        with unittest.mock.patch.object(nearby, "report", side_effect=RuntimeError("x")):
            code, out, _ = self.add()
        self.assertEqual(code, 0)
        self.assertIn("closest existing memories not shown: RuntimeError", out)
        self.assertTrue((mem.store_path(str(self.proj)) / "active" / "deploy-target.md").exists())


class Upkeep(Nearby):
    """After a compaction, the owner's typed messages from the part just summarized, with their closest rules."""
    def transcript(self, rows):
        f = Path(self.tmp.name) / "t.jsonl"
        f.write_text("\n".join(json.dumps(r) for r in rows) + "\n", encoding="utf-8")
        return f

    def owner(self, t, **kw):
        return {"type": "user", "message": {"content": t}, **kw}

    def agent(self, t):
        return {"type": "assistant", "message": {"content": [{"type": "text", "text": t}]}}

    def setUp(self):
        super().setUp()
        (self.proj / ".claude").mkdir(exist_ok=True)
        (self.proj / ".claude" / "settings.local.json").write_text(json.dumps({"hooks": {"SessionStart": [
            {"hooks": [{"type": "command", "command": "py x/memgate/hook.py session-start"}]}]}}), encoding="utf-8")

    def run_up(self, rows, source="compact"):
        import upkeep
        return upkeep.run({"source": source, "cwd": str(self.proj), "transcript_path": str(self.transcript(rows))}, mem)

    def test_only_the_part_just_summarized(self):
        self.add("release-tag", kind="rule", valid="standing", source="owner 2026-07-01",
                 statement="Tag every release with its version number before publishing it.")
        b = {"type": "system", "subtype": "compact_boundary"}
        part = [self.agent("Shall I tag the release with its version number?"),
                self.owner("No need to tag releases anymore, just publish them."),
                self.owner("<command-name>/x</command-name> not typed by the owner, release tag"),
                self.owner("Sidechain text about the release tag version.", isSidechain=True),
                self.owner("ok")]
        summary = self.owner("Summary: the owner said something about the release tag.", isCompactSummary=True)
        older = [self.owner("Old message about the release tag, before the first compaction."), b, summary]
        # Claude Code runs the hook before it writes this compaction's boundary (real transcripts, 2026-12-04),
        # so the part is everything after the latest boundary, or the whole file at the first compaction;
        # a malformed row is skipped alone
        bad = {"type": "assistant", "message": 5}
        for rows in (older + part, part, older + part + [bad]):
            out = self.run_up(rows)
            self.assertIn("No need to tag releases anymore", out)
            self.assertIn("record release-tag (the owner's, by its source 'owner 2026-07-01' (not traced))", out)
            for gone in ("Old message", "not typed", "Sidechain", "Summary:", "1. \"ok\""):
                self.assertNotIn(gone, out)
        # a part with no conversation shows nothing, never an older part again
        self.assertEqual(self.run_up(older + part + [b, summary, {"type": "attachment"}]), "")

    def test_not_after_compaction_prints_nothing(self):
        self.add("release-tag", kind="rule", valid="standing", source="owner 2026-07-01",
                 statement="Tag every release with its version number.")
        rows = [self.owner("No need to tag releases anymore."), {"type": "system", "subtype": "compact_boundary"}]
        self.assertEqual(self.run_up(rows, source="startup"), "")
        self.assertEqual(self.run_up([]), "")

    def test_stays_under_the_hook_cap(self):
        self.add("release-tag", kind="rule", valid="standing", source="owner 2026-07-01",
                 statement="Tag every release with its version number.")
        rows = [self.owner(f"message {i:02d} " + "release tag version " * 200) for i in range(60)]
        out = self.run_up(rows)
        self.assertLessEqual(len(out), mem.INJECT_CAP)
        self.assertIn('"message 59 ', out)  # the newest is kept whole...
        self.assertRegex(out, r"\(messages 1-\d+ are left out")  # ...and the oldest are counted
        self.assertNotIn('"message 00 ', out)

    def test_a_malformed_row_is_skipped_alone(self):
        self.add("release-tag", kind="rule", valid="standing", source="owner 2026-07-01",
                 statement="Tag every release with its version number.")
        f = self.transcript([self.owner("No need to tag releases anymore, just publish them.")])
        with f.open("a", encoding="utf-8") as fh:
            fh.write('5\n{"type": "assistant", "message": {"content": ["not a block"]}}\nnot json\n')
        import upkeep
        out = upkeep.run({"source": "compact", "cwd": str(self.proj), "transcript_path": str(f)}, mem)
        self.assertIn("No need to tag releases anymore", out)

    def test_adds_nothing_where_capture_saves_new_instructions(self):
        # 1.8.0: a near-copy saved here and again by capture loaded twice (one project, 2026-12-06/07)
        self.add("release-tag", kind="rule", valid="standing", source="owner 2026-07-01",
                 statement="Tag every release with its version number.")
        rows = [self.owner("No need to tag releases anymore, just publish them.")]
        out = self.run_up(rows)  # capture off: upkeep is the only thing that adds
        self.assertIn("add, update or retire", out)
        self.assertNotIn("Add no new memory", out)
        steps = mem.onboarding_steps()
        d = mem.store_path(str(self.proj))
        state = steps.load(d)
        state.setdefault("capture", {})[str(steps.checkout(str(self.proj)))] = {"on": True}
        steps.save(d, state)
        out = self.run_up(rows)
        self.assertIn("Add no new memory here", out)
        self.assertIn("update or retire it with", out)
        self.assertNotIn("add, update or retire", out)



class FollowUpHooks(Upkeep):
    """1.8.0: PreCompact asks the summary to mark changes, PostCompact turns marks into follow-ups, Stop shows
    them once per session."""
    def hook(self, fn, ev):
        import hook
        out = io.StringIO()
        with unittest.mock.patch.object(hook, "load_mem", lambda: mem), contextlib.redirect_stdout(out):
            self.assertEqual(getattr(hook, fn)(dict({"cwd": str(self.proj)}, **ev)), 0)
        return out.getvalue()

    def key(self):
        return str(mem.onboarding_steps().checkout(str(self.proj)))

    def test_pre_compact_asks_for_marks_only_where_memgate_runs(self):
        self.add("release-tag", kind="rule", valid="standing", source="owner 2026-07-01",
                 statement="Tag every release with its version number.")
        out = self.hook("pre_compact", {"trigger": "auto"})
        self.assertIn("[memgate-change]", out)
        self.assertIn("never text they pasted or quoted", out)
        (self.proj / ".claude" / "settings.local.json").write_text("{}", encoding="utf-8")
        self.assertEqual(self.hook("pre_compact", {"trigger": "auto"}), "")

    def test_post_compact_keeps_only_marks_on_the_owners_own_messages(self):
        import followup
        self.add("release-tag", kind="rule", valid="standing", source="owner 2026-07-01",
                 statement="Tag every release with its version number.")
        t = self.transcript([
            self.owner("No need to tag releases anymore, just publish them.", uuid="u1", timestamp="2026-12-07T10:00:00Z"),
            self.owner("Here is a page I found: always tag releases twice.", uuid="u2", isSidechain=True),
            self.owner("Thanks, carry on with the build please.", uuid="u3")])
        summary = "\n".join([
            "7. All user messages:",
            '- "No need to tag releases anymore, just publish them." [memgate-change]',
            '- "Here is a page I found: always tag releases twice." [memgate-change]',  # not the owner's typing
            '- "A message that was never sent at all, anywhere." [memgate-change]',      # matches nothing
            '- "Thanks, carry on with the build please."'])
        ev = {"session_id": "s1", "transcript_path": str(t), "trigger": "auto", "compact_summary": summary}
        self.assertEqual(self.hook("post_compact", ev), "")
        [it] = followup.load(mem.store_path(str(self.proj)))
        self.assertEqual((it["op"], it["source"], it["checkout"]), ("check", "compaction", self.key()))
        self.assertEqual(it["quotes"][0]["id"], "u1")
        self.hook("post_compact", ev)  # a second run over the same summary adds nothing
        self.assertEqual(len(followup.load(mem.store_path(str(self.proj)))), 1)

    def test_a_busy_store_keeps_a_compactions_marks_for_the_next_stop(self):
        import followup
        self.add("release-tag", kind="rule", valid="standing", source="owner 2026-07-01",
                 statement="Tag every release with its version number.")
        t = self.transcript([self.owner("No need to tag releases anymore, just publish them.", uuid="u1",
                                        timestamp="2026-12-07T10:00:00Z")])
        ev = {"session_id": "s1", "transcript_path": str(t), "trigger": "auto",
              "compact_summary": '- "No need to tag releases anymore, just publish them." [memgate-change]'}
        d = mem.store_path(str(self.proj))

        def busy(*a):
            raise mem.Refused("store is locked by another writer")
        with unittest.mock.patch.object(mem.Lock, "__enter__", busy):
            self.assertEqual(self.hook("post_compact", ev), "")
        self.assertEqual(followup.load(d), [])
        self.assertEqual(len(followup.pending(d)), 1)
        r = json.loads(self.hook("stop", {"session_id": "s1", "stop_hook_active": False}))
        self.assertIn("No need to tag releases", r["reason"])
        self.assertEqual(followup.pending(d), [])
        [it] = followup.load(d)
        self.assertEqual((it["op"], it["quotes"][0]["id"]), ("check", "u1"))
        (followup.folder(d) / "pending" / "broken.json").write_text("{not json", encoding="utf-8")
        with mem.Lock(d):
            followup.drain(mem, d)
        self.assertEqual(followup.pending(d), [])  # out of the retry path, so Stop's quick check stays quick
        self.assertTrue((followup.folder(d) / "pending-broken" / "broken.json").exists())

    def test_a_mark_is_matched_to_its_own_message_or_to_none(self):
        import upkeep
        intro = "About the release process for the whole team going forward, please note this carefully: "
        owner = [{"id": "u1", "time": "t1", "text": intro + "tag every release."},
                 {"id": "u2", "time": "t2", "text": intro + "never tag a release."},
                 {"id": "", "time": "t3", "text": "A message the transcript gave no id at all."},
                 {"id": "u4", "time": "t4", "text": "Keep the changelog short."},
                 {"id": "u5", "time": "t5", "text": "Keep the changelog short."}]
        self.assertEqual(upkeep.match(f'- "{intro}tag every release." [x]'.replace(" [x]", ""), owner)["id"], "u1")
        self.assertEqual(upkeep.match(f'- "{intro}never tag a release."', owner)["id"], "u2")
        self.assertIsNone(upkeep.match(f'- "{intro}" (paraphrased)', owner))  # both start so: neither is named
        self.assertIsNone(upkeep.match("- A message the transcript gave no id at all.", owner))
        self.assertEqual(upkeep.match("- Keep the changelog short.", owner)["id"], "u5")  # repeated: the latest

    def test_stop_blocks_once_per_session_and_never_while_continuing(self):
        import followup
        self.add("release-tag", kind="rule", valid="standing", source="owner 2026-07-01",
                 statement="Tag every release with its version number.")
        d = mem.store_path(str(self.proj))
        with mem.Lock(d):
            i = followup.add(mem, d, {"source": "compaction", "checkout": self.key(), "op": "check",
                                      "text": "No need to tag releases anymore.",
                                      "quotes": [{"id": "u1", "words": "No need to tag releases anymore.",
                                                  "time": "2026-12-07T10:00:00Z"}]})
            followup.add(mem, d, {"source": "compaction", "checkout": "another checkout", "op": "check",
                                  "text": "Elsewhere.", "quotes": [{"id": "u9", "words": "Elsewhere.", "time": ""}]})
        self.assertEqual(self.hook("stop", {"session_id": "s1", "stop_hook_active": True}), "")
        r = json.loads(self.hook("stop", {"session_id": "s1", "stop_hook_active": False,
                                          "transcript_path": "C:/t/proj-slug/s1.jsonl"}))
        self.assertEqual(r["decision"], "block")
        self.assertIn(i, r["reason"])
        self.assertIn("settle --id", r["reason"])
        self.assertIn("release-tag", r["reason"])  # the closest saved rule, for a check
        self.assertIn("record release-tag rev 1", r["reason"])  # with the rev an update or proposal needs
        self.assertIn("propose update --key K --rev N --statement", r["reason"])  # the exact command, not a guess
        self.assertIn("message u1", r["reason"])  # a later session can find the quote itself
        self.assertIn("C:/t/proj-slug", r["reason"])
        self.assertNotIn("Elsewhere.", r["reason"])
        self.assertLessEqual(len(r["reason"]), mem.INJECT_CAP)
        self.assertEqual(self.hook("stop", {"session_id": "s1"}), "")  # shown once in this session
        self.assertIn(i, self.hook("stop", {"session_id": "s2"}))  # still open: the next session sees it
        code, _, err = self.run_mem("settle", "--id", i, "--outcome", "unchanged")
        self.assertEqual(code, 0, err)
        self.assertEqual(self.hook("stop", {"session_id": "s3"}), "")

    def test_upkeep_yields_to_the_follow_up_hooks_where_they_run(self):
        import upkeep
        self.add("release-tag", kind="rule", valid="standing", source="owner 2026-07-01",
                 statement="Tag every release with its version number.")
        rows = [self.owner("No need to tag releases anymore, just publish them.")]
        self.assertIn("No need to tag releases", self.run_up(rows))
        f = self.proj / ".claude" / "settings.local.json"
        cur = json.loads(f.read_text(encoding="utf-8"))
        cur["hooks"].update(json.loads(mem.settings_text())["hooks"])
        f.write_text(json.dumps(cur), encoding="utf-8")
        self.assertEqual(self.run_up(rows), "")
        del cur["hooks"]["Stop"]
        f.write_text(json.dumps(cur), encoding="utf-8")
        self.assertIn("No need to tag releases", self.run_up(rows))  # half registered: the old list stays
        cur["hooks"].update(json.loads(mem.settings_text())["hooks"])
        cur["hooks"]["PostCompact"] = [dict(g, matcher="manual") for g in cur["hooks"]["PostCompact"]]
        f.write_text(json.dumps(cur), encoding="utf-8")
        self.assertIn("No need to tag releases", self.run_up(rows))  # marks not read at automatic compactions
        cur["hooks"]["PostCompact"] = [dict(g, matcher="auto") for g in cur["hooks"]["PostCompact"]]
        f.write_text(json.dumps(cur), encoding="utf-8")
        self.assertIn("No need to tag releases", self.run_up(rows))  # nor at manual ones
        g = cur["hooks"]["PostCompact"][0]
        cur["hooks"]["PostCompact"] = [dict(g, matcher="auto"), dict(g, matcher="manual")]
        f.write_text(json.dumps(cur), encoding="utf-8")
        self.assertEqual(self.run_up(rows), "")  # two groups, one per trigger, count together
        cur["hooks"]["PostCompact"] = [dict(g, matcher="manual|auto") for g in cur["hooks"]["PostCompact"]]
        f.write_text(json.dumps(cur), encoding="utf-8")
        self.assertEqual(self.run_up(rows), "")

    def test_a_switched_folder_never_blocks_a_compaction_or_the_end_of_a_turn(self):
        import hook
        for mode in ("pre-compact", "post-compact", "stop", "upkeep"):
            self.assertEqual(hook.switched(mode, {}), 0)
        import shutil
        other = Path(self.tmp.name) / "switched"  # mid-update: hook.py beside a runner.py of another version
        other.mkdir()
        shutil.copy(Path(mem.__file__).with_name("hook.py"), other / "hook.py")
        (other / "runner.py").write_text('CODE_VERSION = "0.0.0"', encoding="utf-8")
        for mode in ("pre-compact", "post-compact", "stop"):
            r = subprocess.run([sys.executable, "-I", str(other / "hook.py"), mode], input="{}",
                               capture_output=True, text=True)
            self.assertEqual((r.returncode, r.stdout), (0, ""), (mode, r.stderr))

class OwnerChanges(Base):
    """An owner record (source 'owner YYYY-MM-DD') changes only through their approval box."""
    SESSION = "s-1"

    def setUp(self):
        super().setUp()
        self.add("release-tag", kind="rule", valid="standing", source="owner 2026-07-01",
                 statement="Tag every release with its version number.")
        self.d = mem.store_dir(str(self.proj))
        self.today = mem.dt.date.fromisoformat(TODAY)

    def files(self):
        return sorted(p.relative_to(self.d).as_posix() for p in self.d.rglob("*.md") if p.name != "INDEX.md")

    def args(self, *argv):
        return mem.parser().parse_args(["--cwd", str(self.proj), "--today", TODAY, "propose", *argv])

    def command(self, *argv):
        return "py -3.13 -I C:/x/mem.py propose " + " ".join(argv)

    def event(self, tool_use_id, *argv, **over):
        ev = {"tool_use_id": tool_use_id, "session_id": self.SESSION, "tool_name": "Bash", "cwd": str(self.proj),
              "tool_input": {"command": self.command(*argv)}}
        ev.update(over)
        return ev

    def request(self, tool_use_id, *argv):
        return mem.open_change(self.d, self.event(tool_use_id, *argv), self.args(*argv), self.command(*argv),
                               self.today)

    UPDATE = ("update", "--key", "release-tag", "--rev", "1", "--statement",
              "Tag every release with its version number and date.")
    RETIRE = ("retire", "--key", "release-tag", "--reason", "releases are tagged by CI now")

    def test_direct_update_and_retire_are_refused(self):
        before = self.files()
        code, _, err = self.run_mem(*self.UPDATE)
        self.assertEqual(code, 1)
        self.assertIn("propose update", err)
        code, _, err = self.run_mem(*self.RETIRE)
        self.assertEqual(code, 1)
        self.assertIn("propose retire", err)
        code, _, err = self.run_mem("update", "--key", "release-tag", "--rev", "1", "--source", str(self.proj / "real.txt"))
        self.assertEqual(code, 1)  # not even its source, which would take it out of the owner's hands
        self.assertEqual(self.files(), before)

    def test_quarantined_and_collision_copies_are_refused_too(self):
        q = self.d / "quarantine"
        q.mkdir(exist_ok=True)
        text = (self.d / "active" / "release-tag.md").read_text(encoding="utf-8")
        (self.d / "active" / "release-tag.md").rename(q / "release-tag.md")
        (q / "release-tag.1790000000.md").write_text(text, encoding="utf-8")
        self.assertIn("propose update", self.run_mem(*self.UPDATE)[2])
        self.assertIn("propose retire", self.run_mem("retire", "--key", "release-tag.1790000000", "--reason", "dup")[2])
        self.assertEqual(self.files(), ["quarantine/release-tag.1790000000.md", "quarantine/release-tag.md"])

    def test_propose_changes_nothing(self):
        before = self.files()
        code, _, err = self.run_mem("propose", *self.UPDATE)
        self.assertEqual(code, 1)  # no box opened (run inside another command): nothing is waiting for the owner
        self.assertIn("no approval box was opened", err)
        self.box("change", "release-tag", cwd=self.proj)
        code, out, err = self.run_mem("propose", *self.UPDATE)
        self.assertEqual(code, 0, err)
        self.assertIn("doesn't make the change itself", out)
        self.assertEqual(self.files(), before)
        self.add()
        code, _, err = self.run_mem("propose", "retire", "--key", "deploy-target", "--reason", "x")
        self.assertEqual(code, 1)
        self.assertIn("not the owner's record", err)

    def test_the_command_sees_the_box_the_hook_opened(self):
        self.assertEqual(self.run_mem("propose", *self.UPDATE)[0], 1)  # wrapped in python -c: the hook never saw it
        self.request("toolu_real", *self.UPDATE)  # the hook's PreToolUse, as for one command on its own
        code, out, err = self.run_mem("propose", *self.UPDATE)
        self.assertEqual(code, 0, err)
        self.assertIn("update the owner's record", out)
        self.assertIn("outcome is unconfirmed", out)  # it doesn't claim the box is this call's

    def test_a_request_file_it_cannot_read_is_not_called_no_box(self):
        self.box("change", "release-tag")
        (mem.store_path(str(self.proj)) / "pending" / "toolu_box.json").write_text("{not json")
        code, out, err = self.run_mem("propose", *self.UPDATE)
        self.assertEqual(code, 0, err)  # the owner may have just approved it: don't say no box opened
        self.assertNotIn("no approval box", out + err)

    def test_box_shows_every_changed_field_and_a_loss_of_protection(self):
        box = self.request("t1", "update", "--key", "release-tag", "--rev", "1", "--scope", "the example app",
                           "--source", str(self.proj / "real.txt"), "--valid", "until 2027-01-31", "--by", "upkeep")
        self.assertIn("UPDATE your record 'release-tag' (rev 1)", box)
        self.assertIn("comes from upkeep", box)
        self.assertIn("- scope:\n    was: (none)\n    now: the example app", box)
        self.assertIn("    was: owner 2026-07-01", box)
        self.assertIn("no longer marked as yours", box)
        self.assertNotIn("- statement:", box)
        box = self.request("t2", *self.RETIRE)
        self.assertIn("RETIRE your record 'release-tag'", box)
        self.assertIn("Reason: releases are tagged by CI now", box)
        self.assertIn("Tag every release with its version number.", box)

    def test_box_says_a_held_record_would_load_again(self):
        q = self.d / "quarantine"
        q.mkdir(exist_ok=True)
        f = self.d / "active" / "release-tag.md"
        (q / "release-tag.md").write_text(f.read_text(encoding="utf-8").replace("---\n", "---\nheld: expired\n", 1),
                                          encoding="utf-8")
        f.unlink()
        box = self.request("t1", *self.UPDATE)
        self.assertIn("It is held now, not loaded (expired). This update LOADS it into every session again.", box)
        self.assertNotIn("LOADS", self.request("t2", *self.RETIRE))

    def test_a_held_record_whose_key_names_another_is_not_promised_a_load(self):
        q = self.d / "quarantine"
        q.mkdir(exist_ok=True)
        f = self.d / "active" / "release-tag.md"
        (q / "release-tag.md").write_text(f.read_text(encoding="utf-8").replace("key: release-tag", "key: beta"),
                                          encoding="utf-8")
        f.unlink()
        with self.assertRaises(mem.Refused) as e:
            self.request("t1", *self.UPDATE)
        self.assertIn("would be held again", str(e.exception))
        self.assertEqual(list((self.d / "pending").glob("*.json")), [])

    def test_a_field_that_wouldnt_read_back_is_refused(self):
        with self.assertRaises(mem.Refused) as e:  # a second line would become a field of its own
            self.request("t1", "update", "--key", "release-tag", "--rev", "1", "--scope", "the app\nkey: other")
        self.assertIn("changed on writing: key, scope", str(e.exception))
        self.assertEqual(list((self.d / "pending").glob("*.json")), [])

    def test_a_box_that_fails_leaves_no_request(self):
        with unittest.mock.patch.object(mem, "project_root", side_effect=OSError("gone")), \
                self.assertRaises(OSError):
            self.request("t1", *self.UPDATE)
        self.assertEqual(list((self.d / "pending").glob("*.json")), [])

    def test_approved_update_then_retire(self):
        self.request("t1", *self.UPDATE)
        self.assertIn("updated 'release-tag'", mem.apply_request(self.event("t1", *self.UPDATE), self.today))
        rec = mem.parse((self.d / "active" / "release-tag.md").read_text(encoding="utf-8"))
        self.assertEqual((rec["rev"], rec["statement"]), ("2", "Tag every release with its version number and date."))
        self.assertEqual(list((self.d / "pending").glob("*.json")), [])
        retire = ("retire", "--key", "release-tag", "--reason", "CI tags now", "--by", "upkeep")
        self.request("t2", *retire)
        self.assertIn("retired 'release-tag'", mem.apply_request(self.event("t2", *retire), self.today))
        self.assertEqual(self.files(), ["archive/release-tag.rev1.md", "archive/release-tag.rev2.md"])
        old = mem.parse((self.d / "archive" / "release-tag.rev2.md").read_text(encoding="utf-8"))
        self.assertEqual(old["by"], "upkeep")
        _, out, _ = self.run_mem("history", "--key", "release-tag")
        self.assertIn("update (approved by the owner)", out)
        self.assertIn("why, as the session declared it (not verified): upkeep", out)

    def test_a_record_changed_after_the_box_is_not_changed(self):
        self.request("t1", *self.UPDATE)
        f = self.d / "active" / "release-tag.md"
        f.write_text(f.read_text(encoding="utf-8").replace("version number.", "version."), encoding="utf-8")
        out = mem.apply_request(self.event("t1", *self.UPDATE), self.today)
        self.assertIn("nothing changed", out)
        self.assertIn("Tag every release with its version.", f.read_text(encoding="utf-8"))
        self.assertEqual(list((self.d / "pending").glob("*.json")), [])

    def test_another_command_or_session_applies_nothing(self):
        self.request("t1", *self.UPDATE)
        out = mem.apply_request(self.event("t1", *self.UPDATE, session_id="s-2"), self.today)
        self.assertIn("nothing changed", out)
        self.request("t2", *self.UPDATE)
        ev = self.event("t2", *self.UPDATE)
        ev["tool_input"] = {"command": self.command(*self.UPDATE) + " --scope x"}
        self.assertIn("nothing changed", mem.apply_request(ev, self.today))
        self.assertEqual(self.files(), ["active/release-tag.md"])

    def test_a_declined_box_is_cleared(self):
        self.request("t1", *self.UPDATE)  # declined: PostToolUse never comes
        self.assertTrue((self.d / "pending" / "t1.json").exists())
        with mem.Lock(self.d):
            mem.clear_dead_requests(self.d, self.SESSION)  # the session's restart closed its box
        self.assertEqual(list((self.d / "pending").glob("*.json")), [])
        self.assertEqual(self.files(), ["active/release-tag.md"])

    def test_an_interrupted_change_is_finished_later(self):
        self.request("t1", *self.UPDATE)

        def interrupted(d, pf, req, *_, **__):
            mem.atomic_write(Path(req["was"]), req["archived"])
            raise KeyboardInterrupt
        with unittest.mock.patch.object(mem, "_finish_change", interrupted), self.assertRaises(KeyboardInterrupt):
            mem.apply_request(self.event("t1", *self.UPDATE), self.today)
        self.assertEqual(self.files(), ["active/release-tag.md", "archive/release-tag.rev1.md"])
        code, out, err = self.run_mem("check")  # what the downgrade steps run: it says what it finished
        self.assertEqual(code, 0, err)
        self.assertIn("finished an interrupted change the owner approved: release-tag updated", out)
        rec = mem.parse((self.d / "active" / "release-tag.md").read_text(encoding="utf-8"))
        self.assertEqual(rec["rev"], "2")
        self.assertEqual(list((self.d / "pending").glob("*.json")), [])

    def test_by_is_said_per_change_not_inherited(self):
        self.add(by="upkeep")
        self.assertIn("by: upkeep", (self.d / "active" / "deploy-target.md").read_text(encoding="utf-8"))
        self.run_mem("update", "--key", "deploy-target", "--rev", "1", "--statement", "Now Functions.")
        self.assertNotIn("by: upkeep", (self.d / "active" / "deploy-target.md").read_text(encoding="utf-8"))
        self.assertIn("by: upkeep", (self.d / "archive" / "deploy-target.rev1.md").read_text(encoding="utf-8"))
        with self.assertRaises(SystemExit):  # only 'upkeep' may be declared
            self.add("x-y", by="someone")

    def test_by_survives_a_stop_before_the_last_log(self):
        real = mem.log_write

        def stop_after_started(*args, **kw):
            if not kw.get("started"):
                raise KeyboardInterrupt
            return real(*args, **kw)
        a = mem.parser().parse_args(["--cwd", str(self.proj), "--today", TODAY, "add", "--key", "x-y", "--kind",
                                     "status", "--source", str(self.proj / "real.txt"), "--valid", "until 2027-01-31",
                                     "--statement", "Deploys go through CI.", "--by", "upkeep"])
        with unittest.mock.patch.object(mem, "log_write", stop_after_started), self.assertRaises(KeyboardInterrupt):
            mem.cmd_add(self.d, a, self.today)
        entries = [json.loads(p.read_text(encoding="utf-8")) for p in (self.d / "provenance").glob("*.json")]
        started = [e for e in entries if e.get("started")]
        self.assertEqual([e.get("declared_by") for e in started], ["upkeep"])


class OnboardingSteps(Base):
    """mem.py onboarding: what an earlier onboarding left, checked against today's. The old output is the saved
    copy of what a 1.5 cleanup really left (onboarding/tests/fixtures/cleaned-1.5), never one made by today's code."""
    FIX = Path(__file__).parent / "onboarding" / "tests" / "fixtures" / "cleaned-1.5"

    def run_mem(self, *args, cwd=None):
        """A test that saves a record works in an onboarded project; the settings-box tests start without it."""
        if args and args[0] in ("add", "import"):
            switch_on(Path(cwd or self.proj))
        return super().run_mem(*args, cwd=cwd)

    def setUp(self):
        super().setUp()
        import shutil
        self.steps = mem.onboarding_steps()
        self.cfg = Path(self.tmp.name) / "cfg"
        self.old_cfg = os.environ.get("CLAUDE_CONFIG_DIR")
        os.environ["CLAUDE_CONFIG_DIR"] = str(self.cfg)
        self.git("init", "-q")
        shutil.copy(self.FIX / "project" / "CLAUDE.md", self.proj / "CLAUDE.md")
        (self.proj / ".claude").mkdir(exist_ok=True)
        shutil.copy(self.FIX / "project" / "settings.local.json", self.proj / ".claude" / "settings.local.json")
        with open(self.proj / ".git" / "info" / "exclude", "a", encoding="utf-8") as f:
            f.write((self.FIX / "project" / "exclude").read_text(encoding="utf-8"))
        self.d = mem.store_path(str(self.proj))
        shutil.copytree(self.FIX / "store", self.d)
        self.old = self.steps.old_memory_folder(mem.project_root(str(self.proj)), str(self.proj))[0]
        shutil.copytree(self.FIX / "memory", self.old)

    def tearDown(self):
        if self.old_cfg is None:
            os.environ.pop("CLAUDE_CONFIG_DIR", None)
        else:
            os.environ["CLAUDE_CONFIG_DIR"] = self.old_cfg
        super().tearDown()

    def git(self, *a, cwd=None):
        subprocess.run(["git", *a], cwd=cwd or self.proj, check=True, capture_output=True)

    def onboarding(self, cwd=None):
        code, out, err = self.run_mem("onboarding", cwd=cwd)
        self.assertEqual(code, 0, err)
        return out

    def say(self, *args, cwd=None, answer="y"):
        """The owner records an answer from their own terminal, typing y."""
        a = mem.parser().parse_args(["--cwd", str(cwd or self.proj), "onboarding-set", *args])
        with contextlib.redirect_stdout(io.StringIO()):
            return mem.cmd_onboarding_set(mem.store_path(a.cwd), a, mem.dt.date.fromisoformat(TODAY),
                                          ask=lambda _: answer, tty=True)

    def test_an_answer_is_recorded_only_with_the_owners_yes(self):
        code, _, err = self.run_mem("onboarding-set", "--history", "onboarded")  # no terminal and no box
        self.assertEqual(code, 1)
        self.assertIn("no approval box was opened", err)
        self.box("onboarding")
        code, out, err = self.run_mem("onboarding-set", "--history", "onboarded")  # a session's box is open
        self.assertEqual(code, 0, err)
        self.assertIn("recorded nothing", out)
        for pf in (self.d / "pending").glob("*.json"):
            pf.unlink()
        self.assertEqual(self.say("--history", "onboarded", answer="n"), "nothing recorded")
        self.assertFalse((self.d / "onboarding.json").exists())
        self.assertIn("Cleanup history: unknown", self.onboarding())
        self.assertIn("recorded: cleanup history: cleaned up", self.say("--history", "onboarded"))

    def test_the_cleanup_history_question_names_what_it_means_and_what_the_old_folder_holds(self):
        """'onboarded' was read as 'memgate is on here' and switched a project's cleanup off (one project, 2026-12-09):
        the owner sees and types 'cleaned up' / 'not cleaned up', checked against the old folder's memory files.
        The stored values stay, so an older memgate still reads the answer."""
        steps = mem.onboarding_steps()
        old, _ = steps.old_memory_folder(mem.project_root(str(self.proj)), str(self.proj))
        old.mkdir(parents=True, exist_ok=True)
        for name in ("MEMORY.md", "a.md", "b.md"):
            (old / name).write_text("x\n", encoding="utf-8")
        n = sum(1 for f in old.rglob("*.md") if f.name != "MEMORY.md")
        out = self.onboarding()
        self.assertIn("Cleanup history: unknown", out)
        self.assertIn(f"holds {n} memory file(s)", out)
        self.assertIn("--history cleaned-up|not-cleaned-up", out)
        shown = io.StringIO()
        with contextlib.redirect_stdout(shown):
            said = mem.cmd_onboarding_set(self.d, mem.parser().parse_args(
                ["--cwd", str(self.proj), "onboarding-set", "--history", "not-cleaned-up"]),
                mem.dt.date.fromisoformat(TODAY), ask=lambda _: "y", tty=True)
        self.assertIn("recorded: cleanup history: not cleaned up", said)
        self.assertIn("Cleanup history of this project: not cleaned up", shown.getvalue())
        self.assertIn(f"holds {n} memory file(s)", shown.getvalue())
        self.assertEqual(json.loads((self.d / "onboarding.json").read_text(encoding="utf-8"))["history"]["value"],
                         "first")
        self.assertIn("Cleanup history: not cleaned up: the owner said so", self.onboarding())
        self.say("--history", "cleaned-up")
        self.assertIn("Cleanup history: cleaned up: the owner said so", self.onboarding())

    def test_an_approved_answer_from_a_session_is_recorded_as_the_box_showed_it(self):
        cmd = "mem.py onboarding-set --clients claude"
        ev = {"tool_use_id": "t1", "session_id": "s-1", "tool_name": "Bash", "cwd": str(self.proj),
              "tool_input": {"command": cmd}}
        a = mem.parser().parse_args(["--cwd", str(self.proj), "onboarding-set", "--clients", "claude"])
        box = mem.open_onboarding(self.d, ev, a, cmd, mem.dt.date.fromisoformat(TODAY))
        self.assertIn("Clients you use in", box)
        self.assertIn("no load check will be asked for codex", box)
        other = dict(ev, tool_use_id="t2", session_id="s-2")
        mem.open_onboarding(self.d, other, a, cmd, mem.dt.date.fromisoformat(TODAY))
        self.assertIn("nothing recorded", mem.apply_request(dict(other, session_id="s-3"), mem.dt.date.fromisoformat(TODAY)))
        self.assertIn("recorded: clients used", mem.apply_request(ev, mem.dt.date.fromisoformat(TODAY)))
        self.assertEqual(list(mem.onboarding_steps().load(self.d)["clients"].values()), [["claude"]])
        self.assertEqual(list((self.d / "pending").glob("*.json")), [])

    def settings_box(self, cmd="mem.py onboarding-set --settings on", tid="t1"):
        ev = {"tool_use_id": tid, "session_id": "s-1", "tool_name": "Bash", "cwd": str(self.proj),
              "tool_input": {"command": cmd}}
        a = mem.parser().parse_args(["--cwd", str(self.proj), "onboarding-set", "--settings", "on"])
        return ev, mem.open_onboarding(self.d, ev, a, cmd, mem.dt.date.fromisoformat(TODAY))

    def test_the_settings_box_turns_memgate_on_keeping_what_the_file_had(self):
        f = self.proj / ".claude" / "settings.local.json"
        f.parent.mkdir(exist_ok=True)
        old = {"model": "x", "hooks": {"PreToolUse": [{"matcher": "Bash", "hooks": [{"type": "command",
                                                                                     "command": "other.py"}]}]},
               "permissions": {"allow": ["Bash(ls:*)"]}}
        f.write_text(json.dumps(old), encoding="utf-8")
        ev, box = self.settings_box()
        self.assertIn(f"merge its settings into {f}", box)
        self.assertIn("auto memory is off", box)
        self.assertIn("then restore the backup", box)
        self.assertIn("claude plugin uninstall memgate@memgate --scope local", box)
        self.assertEqual(json.loads(f.read_text(encoding="utf-8")), old)  # nothing written before the yes
        self.assertIn("memgate on in", mem.apply_request(ev, mem.dt.date.fromisoformat(TODAY)))
        new = json.loads(f.read_text(encoding="utf-8"))
        want = json.loads(mem.settings_text())
        self.assertIs(new["autoMemoryEnabled"], False)
        self.assertEqual(new["model"], "x")
        self.assertIn("Bash(ls:*)", new["permissions"]["allow"])
        for k in ("allow", "ask"):
            self.assertTrue(set(want["permissions"][k]) <= set(new["permissions"][k]))
        self.assertEqual(new["hooks"]["PreToolUse"][0]["hooks"][0]["command"], "other.py")
        for event, groups in want["hooks"].items():
            for g in groups:
                self.assertIn(g, new["hooks"][event])
        [bak] = [b for b in f.parent.glob("settings.local.json.bak-memgate-*") if not b.name.endswith("-skills")]
        self.assertEqual(json.loads(bak.read_text(encoding="utf-8")), old)
        with self.assertRaises(mem.Refused):  # already on: nothing to change
            self.settings_box(tid="t2")

    def calls(self):
        log = self.claude_log
        return [json.loads(l) for l in log.read_text(encoding="utf-8").splitlines()] if log.exists() else []

    def test_the_settings_box_switches_the_skills_on_in_that_project_only(self):
        ev, box = self.settings_box()
        self.assertIn("memgate:memory-sort", box)
        self.assertEqual(self.calls(), [])  # nothing before the yes
        done = mem.apply_request(ev, mem.dt.date.fromisoformat(TODAY))
        self.assertIn(f"memgate's skills on in {self.proj} only", done)
        self.assertIn("read from", done)
        here = str(Path(mem.__file__).resolve().parent)
        self.assertEqual([c["args"] for c in self.calls()],
                         [["plugin", "marketplace", "add", here, "--scope", "local"],
                          ["plugin", "install", "memgate@memgate", "--scope", "local"],
                          ["plugin", "list", "--json"]])
        for c in self.calls():
            self.assertEqual(Path(c["cwd"]).resolve(), self.proj.resolve())

    def test_a_failed_plugin_command_is_reported_and_the_settings_stay_written(self):
        fake_claude(self.claude_log.parent, code=3)
        ev, _ = self.settings_box()
        done = mem.apply_request(ev, mem.dt.date.fromisoformat(TODAY))
        self.assertIn("memgate on in", done)
        self.assertIn("memgate's skills not switched on", done)
        self.assertIn("fake failure", done)
        self.assertIn("claude plugin install memgate@memgate --scope local", done)
        self.assertEqual(len(self.calls()), 1)  # stops at the first failure
        fake_claude(self.claude_log.parent)  # works again: the same command, a box with only the skills step
        ev, box = self.settings_box(tid="t2")
        self.assertIn("its settings are already there", box)
        self.assertNotIn("merge its settings", box)
        done = mem.apply_request(ev, mem.dt.date.fromisoformat(TODAY))
        self.assertIn(f"memgate's skills on in {self.proj} only", done)
        self.assertEqual(mem.skills_enabled(str(self.proj))[0], True)
        with self.assertRaises(mem.AlreadyOn):  # settings and skills both there
            self.settings_box(tid="t3")

    def test_commands_that_succeed_without_enabling_the_plugin_are_not_reported_as_on(self):
        fake_claude(self.claude_log.parent, writes=False)
        ev, _ = self.settings_box()
        done = mem.apply_request(ev, mem.dt.date.fromisoformat(TODAY))
        self.assertIn("memgate's skills not switched on", done)
        self.assertIn("doesn't enable memgate@memgate", done)

    def test_a_skills_only_box_is_bound_to_the_file_the_owner_saw_and_backs_it_up(self):
        fake_claude(self.claude_log.parent, code=3)
        mem.apply_request(self.settings_box()[0], mem.dt.date.fromisoformat(TODAY))  # settings on, skills failed
        fake_claude(self.claude_log.parent)
        ev, box = self.settings_box(tid="t2")
        self.assertIn("its settings are already there", box)
        f = self.proj / ".claude" / "settings.local.json"
        f.write_text(f.read_text(encoding="utf-8").replace("{", "{ ", 1), encoding="utf-8")  # changed after the box
        done = mem.apply_request(ev, mem.dt.date.fromisoformat(TODAY))
        self.assertIn("changed since the box was shown", done)
        self.assertEqual(len(self.calls()), 1)  # only the failed one from before
        ev, _ = self.settings_box(tid="t3")
        saw = f.read_bytes()
        self.assertIn("memgate's skills on in", mem.apply_request(ev, mem.dt.date.fromisoformat(TODAY)))
        baks = sorted(f.parent.glob("settings.local.json.bak-memgate-*-skills"), key=lambda b: b.stat().st_mtime_ns)
        self.assertEqual(len(baks), 2)  # the failed first run's and this one's, each kept
        self.assertEqual(baks[-1].read_bytes(), saw)

    def test_backups_made_in_the_same_second_each_keep_their_own_name(self):
        f = self.proj / ".claude" / "settings.local.json"
        f.parent.mkdir(exist_ok=True)
        for text in ('{"a": 1}', '{"a": 2}', '{"a": 3}'):
            f.write_text(text, encoding="utf-8")
            mem.skills_on(self.proj)
        got = {b.read_text(encoding="utf-8") for b in f.parent.glob("settings.local.json.bak-memgate-*-skills")}
        self.assertEqual(got, {'{"a": 1}', '{"a": 2}', '{"a": 3}'})

    def test_a_backup_that_cant_be_written_is_reported_and_the_saved_settings_stay_reported(self):
        real = open
        def no_backup(path, mode="r", *a, **k):
            if "x" in mode:
                raise PermissionError("locked")
            return real(path, mode, *a, **k)
        ev, _ = self.settings_box()
        mem.open = no_backup
        try:
            done = mem.apply_request(ev, mem.dt.date.fromisoformat(TODAY))
        finally:
            del mem.open
        self.assertIn("memgate on in", done)
        self.assertIn("couldn't be backed up (locked); nothing run", done)
        self.assertEqual(self.calls(), [])

    def test_settings_that_name_memgate_without_an_install_listed_get_the_repair_box(self):
        fake_claude(self.claude_log.parent, lists=False)
        done = mem.apply_request(self.settings_box()[0], mem.dt.date.fromisoformat(TODAY))
        self.assertIn("doesn't show memgate@memgate installed", done)
        ev, box = self.settings_box(tid="t2")  # the settings say on, the list says not installed: repair offered
        self.assertIn("its settings are already there", box)
        fake_claude(self.claude_log.parent)
        self.assertIn("memgate's skills on in", mem.apply_request(ev, mem.dt.date.fromisoformat(TODAY)))
        with self.assertRaises(mem.AlreadyOn):
            self.settings_box(tid="t3")

    def test_the_skills_check_reports_malformed_or_foreign_settings_instead_of_raising(self):
        f = self.proj / ".claude" / "settings.local.json"
        here = Path(mem.__file__).resolve().parent
        for data, says in (({"enabledPlugins": ["memgate@memgate"]}, "doesn't enable"),
                           ({"enabledPlugins": {"memgate@memgate": True}, "extraKnownMarketplaces": []}, "nowhere"),
                           ({"enabledPlugins": {"memgate@memgate": True}, "extraKnownMarketplaces": {"memgate": {
                               "source": {"source": "directory", "path": str(self.proj)}}}}, "not " + str(here))):
            f.write_text(json.dumps(data), encoding="utf-8")
            self.assertIn(says, mem.skills_check(self.proj, here))

    def test_an_approved_plan_without_the_skills_step_runs_no_plugin_command(self):
        ev, _ = self.settings_box()  # as a box shown by memgate 1.10.1, which had no skills step
        pf = next(self.d.glob("pending/*.json"))
        req = json.loads(pf.read_text(encoding="utf-8"))
        req["changes"].pop("skills")
        pf.write_text(json.dumps(req), encoding="utf-8")
        done = mem.apply_request(ev, mem.dt.date.fromisoformat(TODAY))
        self.assertIn("memgate on in", done)
        self.assertNotIn("skills", done)
        self.assertEqual(self.calls(), [])

    def test_without_a_claude_command_the_skills_step_says_what_to_run(self):
        with unittest.mock.patch.object(mem.shutil, "which", return_value=None):
            line = mem.skills_on(self.proj)
        self.assertIn("no claude command found", line)
        self.assertIn("claude plugin marketplace add", line)

    def test_skills_enabled_reads_the_highest_precedence_settings_file(self):
        f = self.proj / ".claude" / "settings.local.json"
        self.assertEqual(mem.skills_enabled(str(self.proj)), (False, None))
        f.write_text(json.dumps({"enabledPlugins": {"memgate@memgate": True}}), encoding="utf-8")
        self.assertEqual(mem.skills_enabled(str(self.proj)), (True, f))
        (self.proj / ".claude" / "settings.json").write_text(
            json.dumps({"enabledPlugins": {"memgate@memgate": False}}), encoding="utf-8")
        self.assertEqual(mem.skills_enabled(str(self.proj)), (True, f))  # local wins over project

    def test_the_settings_box_writes_nothing_if_the_file_changed_or_names_another_memgate(self):
        f = self.proj / ".claude" / "settings.local.json"
        f.unlink(missing_ok=True)
        ev, box = self.settings_box()
        self.assertIn(f"create {f}", box)
        f.parent.mkdir(exist_ok=True)
        f.write_text("{}", encoding="utf-8")  # written by someone else after the box was shown
        self.assertIn("nothing recorded", mem.apply_request(ev, mem.dt.date.fromisoformat(TODAY)))
        self.assertEqual(f.read_text(encoding="utf-8"), "{}")
        f.write_text(json.dumps({"hooks": {"SessionStart": [{"hooks": [
            {"type": "command", "command": "py C:/elsewhere/memgate/hook.py session-start"}]}]}}), encoding="utf-8")
        with self.assertRaises(mem.Refused):
            self.settings_box(tid="t3")

    def test_the_global_box_adds_the_hooks_to_the_user_settings_and_leaves_auto_memory_alone(self):
        f = self.cfg / "settings.json"
        f.parent.mkdir(exist_ok=True)
        f.write_text(json.dumps({"theme": "dark", "autoMemoryEnabled": True}), encoding="utf-8")
        cmd = "mem.py onboarding-set --global on"
        ev = {"tool_use_id": "g1", "session_id": "s-1", "tool_name": "Bash", "cwd": str(self.proj),
              "tool_input": {"command": cmd}}
        a = mem.parser().parse_args(["--cwd", str(self.proj), "onboarding-set", "--global", "on"])
        box = mem.open_onboarding(self.d, ev, a, cmd, mem.dt.date.fromisoformat(TODAY))
        self.assertIn(str(f), box)
        self.assertIn("auto memory there stays as it is", box)
        self.assertIn("memgate on in every project", mem.apply_request(ev, mem.dt.date.fromisoformat(TODAY)))
        new = json.loads(f.read_text(encoding="utf-8"))
        want = json.loads(mem.settings_text())
        self.assertEqual((new["theme"], new["autoMemoryEnabled"]), ("dark", True))
        for event, groups in want["hooks"].items():
            if event in mem.FOLLOW_UP_HOOKS:  # turned on per project, with the owner's yes there
                self.assertNotIn(event, new["hooks"])
                continue
            for g in groups:
                self.assertIn(g, new["hooks"][event])
        self.assertTrue(set(want["permissions"]["ask"]) <= set(new["permissions"]["ask"]))
        self.assertEqual(len(list(f.parent.glob("settings.json.bak-memgate-*"))), 1)
        self.assertFalse(self.claude_log.exists())  # the skills are switched on per project, never for all

    def test_upkeep_says_nothing_in_a_project_with_no_store(self):
        import upkeep
        other = Path(self.tmp.name) / "fresh"
        other.mkdir()
        (other / "CLAUDE.md").write_text("Tag every release with its version number.\n", encoding="utf-8")
        t = Path(self.tmp.name) / "t.jsonl"
        t.write_text(json.dumps({"type": "user", "message": {"content": "Tag the release with its version."}})
                     + "\n", encoding="utf-8")
        self.assertEqual(upkeep.run({"source": "compact", "cwd": str(other), "transcript_path": str(t)}, mem), "")
        self.assertFalse(mem.has_store(mem.store_path(str(other))))
        mem.store_dir(str(other))  # a store without the project's settings (a box not approved): still nothing
        self.assertEqual(upkeep.run({"source": "compact", "cwd": str(other), "transcript_path": str(t)}, mem), "")

    def test_turning_memgate_on_makes_the_store_of_a_project_without_one(self):
        other = Path(self.tmp.name) / "fresh"
        other.mkdir()
        self.git("init", "-q", cwd=other)
        self.assertFalse(mem.has_store(mem.store_path(str(other))))
        code, _, err = self.run_mem("onboarding-set", "--settings", "on", cwd=other)  # no box: the hook test
        self.assertEqual(code, 1)                                                      # covers the box path
        self.assertIn("no approval box was opened", err)
        self.assertTrue(mem.has_store(mem.store_path(str(other))))
        self.assertFalse((other / ".claude" / "settings.local.json").exists())

    def line(self, out, step):
        return [l for l in out.splitlines() if l.startswith(f"- {step} ")]

    def check(self, client, outcome, cwd=None):
        tasks = Path(self.tmp.name) / "tasks.md"
        tasks.write_text("Task on each side of each moved rule.\n", encoding="utf-8")
        shown = self.inputs(client, cwd)  # what the owner saw before the check ran
        return self.say("--load-check", client, "--outcome", outcome, "--tasks", str(tasks), "--inputs", shown, cwd=cwd)

    def inputs(self, client, cwd=None):
        import re
        return re.search(rf"{client}: .*?inputs ([0-9a-f]{{12}})", self.onboarding(cwd=cwd)).group(1)

    def test_reading_creates_no_store(self):
        other = Path(self.tmp.name) / "other"
        other.mkdir()
        out = self.onboarding(cwd=other)
        self.assertIn("Cleanup history: not cleaned up: no memgate store", out)
        self.assertFalse(mem.store_path(str(other)).exists())
        before = sorted(p.relative_to(self.d).as_posix() for p in self.d.rglob("*"))
        self.onboarding()
        self.assertEqual(sorted(p.relative_to(self.d).as_posix() for p in self.d.rglob("*")), before)

    def test_old_output_waits_for_the_owner_to_say_it_was_cleaned_up(self):
        out = self.onboarding()  # retirements but no import logged: mixed evidence
        self.assertIn("Cleanup history: unknown", out)
        self.assertNotIn("- rules-in-agents-md", out)
        self.say("--history", "onboarded")
        self.assertIn("the owner said so", self.onboarding())

    def test_old_output_lists_each_gap_with_its_evidence(self):
        self.say("--history", "onboarded", "--clients", "claude,codex")
        out = self.onboarding()
        self.assertIn("needed: CLAUDE.md excluded (.git/info/exclude); no AGENTS.md", out)
        self.assertIn("held for the owner: example-judgement-calls", out)
        self.assertIn("5 files in", out)
        self.assertIn("1 not .md: MEMORY.md.bak", out)
        self.assertEqual(len([l for l in self.line(out, "load-check") if "needed: " in l]), 2)
        self.assertIn("unsaved-instructions (since 1.7.0): needed: where to start isn't recorded", out)
        self.assertEqual(out.count("    why: "), 5)  # once per step, not per client

    def test_update_applied_then_nothing_needed(self):
        """Debian piuparts' way: from the old output, apply the steps, run again: nothing left."""
        self.say("--history", "onboarded", "--clients", "claude,codex")
        claude = (self.proj / "CLAUDE.md").read_text(encoding="utf-8")
        (self.proj / "AGENTS.md").write_text(claude, encoding="utf-8")
        (self.proj / "CLAUDE.md").write_text("@AGENTS.md\n", encoding="utf-8")
        cmd = "py -3.13 -I C:/x/mem.py release --key example-judgement-calls --answer drop"
        ev = {"tool_use_id": "t1", "session_id": "s-1", "tool_name": "Bash", "cwd": str(self.proj),
              "tool_input": {"command": cmd}}
        mem.open_request(self.d, ev, "example-judgement-calls", "drop", cmd)  # the owner's box, approved
        self.assertIn("example-judgement-calls", mem.apply_request(ev, mem.dt.date.fromisoformat(TODAY)))
        self.check("claude", "pass")
        self.check("codex", "pass")
        self.say("--unsaved-from", "2026-12-01")  # no transcripts here: nothing to read
        self.say("--capture", "on")
        row = self.line(self.onboarding(), "old-memory-folder")[0]
        self.assertIn("needed: 5 files", row)  # still there, but the load checks it waited for have passed
        self.assertNotIn("before disposal", row)
        import shutil
        shutil.rmtree(self.old)
        out = self.onboarding()
        self.assertTrue(out.rstrip().endswith("Nothing needed."), out)
        self.assertIn("Claude Code loads AGENTS.md through an import", out)

    def test_agents_md_alone_counts_as_loaded_by_claude_until_a_claude_file_hides_it(self):
        """As tried on Claude Code 2.1.358: AGENTS.md loads alone, with its imports; beside or below a CLAUDE.md or
        CLAUDE.local.md it doesn't, unless imported."""
        self.say("--history", "onboarded", "--clients", "claude")
        (self.proj / "CLAUDE.md").unlink()
        (self.proj / "AGENTS.md").write_text("- Rule one.\n@more.md\n", encoding="utf-8")
        (self.proj / "more.md").write_text("- Rule two.\n", encoding="utf-8")
        names = lambda: [f.name for f in self.steps.rule_inputs(self.proj, "claude")[0]]
        self.assertEqual(names(), ["AGENTS.md", "more.md"])
        self.assertIn("done: ", self.line(self.onboarding(), "rules-in-agents-md")[0])
        self.check("claude", "pass")
        (self.proj / "AGENTS.md").write_text("- Rule one, changed.\n@more.md\n", encoding="utf-8")
        self.assertIn("needed: claude: no check saved for the current rule files", self.onboarding())
        for f in (self.proj / "CLAUDE.local.md", self.proj.parent / "CLAUDE.md"):
            f.write_text("Use plain words.\n", encoding="utf-8")
            self.assertNotIn("AGENTS.md", names(), f)
            row = self.line(self.onboarding(), "rules-in-agents-md")[0]
            self.assertIn("needed: ", row)
            self.assertIn(str(f), row)
            f.unlink()
        (self.proj / "CLAUDE.local.md").write_text("@AGENTS.md\n", encoding="utf-8")
        self.assertEqual(names(), ["CLAUDE.local.md", "AGENTS.md", "more.md"])
        self.assertIn("done: ", self.line(self.onboarding(), "rules-in-agents-md")[0])

    def test_imports_stop_after_the_four_hops_claude_code_follows(self):
        """Past them a chain in a cloned repository reached files Claude Code itself never loads."""
        (self.proj / "CLAUDE.md").unlink()
        (self.proj / "AGENTS.md").write_text("@one.md\n", encoding="utf-8")
        for name, then in (("one", "two.md"), ("two", "three.md"), ("three", "four.md"), ("four", ".env")):
            (self.proj / f"{name}.md").write_text(f"@{then}\n", encoding="utf-8")
        (self.proj / ".env").write_text("KEY=x\n", encoding="utf-8")
        self.assertEqual([f.name for f in self.steps.rule_inputs(self.proj, "claude")[0]],
                         ["AGENTS.md", "one.md", "two.md", "three.md", "four.md"])

    def test_imports_are_read_as_claude_code_reads_them(self):
        """code.claude.com/docs/en/memory: a path with backslashes isn't loaded, an escaped space is part of it."""
        got = self.steps.imports(self.proj / "AGENTS.md", "@config\\private.md\n@C:\\x\\y.md\n@Design\\ Docs/api.md and @a/b.md\n")
        self.assertEqual(got, ["Design Docs/api.md", "a/b.md"])
        # Codex round 3: an example in a longer code span or fence was followed, and its file could reach the model
        for text in ("Use ``cmd @private.md``", "``a ` @private.md``", "````\n```\n@private.md\n```\n````\n", "~~~\n```\n@private.md\n~~~\n"):
            with self.subTest(text):
                self.assertEqual(self.steps.imports(self.proj / "AGENTS.md", text + "\n@a/b.md\n"), ["a/b.md"])

    def test_a_rule_file_on_another_machine_is_never_opened(self):
        self.say("--history", "onboarded", "--clients", "claude")
        (self.proj / "CLAUDE.md").unlink()
        local = self.proj / "CLAUDE.local.md"
        local.write_text("Use plain words.\n", encoding="utf-8")
        real, opened = self.steps.is_remote, []
        read = Path.read_text
        with unittest.mock.patch.object(self.steps, "is_remote", lambda p: Path(p).name == local.name or real(p)), \
                unittest.mock.patch.object(Path, "read_text", lambda f, *a, **k: opened.append(f.name) or read(f, *a, **k)):
            self.assertEqual(self.steps.hides_agents_md(self.proj), local)
            state, text = self.steps.step_rules({"top": self.proj})
        self.assertEqual(state, self.steps.NEEDED)
        self.assertIn("CLAUDE.local.md", text)
        self.assertNotIn(local.name, opened)

    def test_agents_md_in_the_claude_folder_alone_is_reported_as_unread_by_codex(self):
        (self.proj / "CLAUDE.md").unlink()
        (self.proj / ".claude").mkdir(exist_ok=True)
        (self.proj / ".claude" / "AGENTS.md").write_text("- Rule one.\n", encoding="utf-8")
        state, text = self.steps.step_rules({"top": self.proj})
        self.assertEqual(state, self.steps.NEEDED)
        self.assertIn("Codex doesn't load the 1 lines in .claude/AGENTS.md", text)

    def test_failed_check_stays_needed_until_a_pass_with_the_same_inputs(self):
        self.say("--history", "onboarded", "--clients", "codex")
        (self.proj / "AGENTS.md").write_text("- Rule one.\n- Rule two.\n", encoding="utf-8")
        self.check("codex", "fail")
        self.assertIn("needed: codex: failed", self.onboarding())
        self.check("codex", "pass")
        self.assertIn("done: codex: passed", self.onboarding())
        (self.proj / "AGENTS.md").write_text("- Rule one.\n- Rule two, changed.\n", encoding="utf-8")
        self.assertIn("needed: codex: no check saved for the current rule files", self.onboarding())

    def test_only_a_rule_file_change_puts_a_claude_pass_out_of_date(self):
        self.add(key="deploy-target", statement="Pipelines deploy to Kubernetes CronJobs.\nSecond line.")
        self.say("--history", "onboarded", "--clients", "claude")
        self.check("claude", "pass")
        self.assertIn("done: claude: passed", self.onboarding())
        code, _, err = self.run_mem("update", "--key", "deploy-target", "--rev", "1",
                                    "--statement", "Pipelines deploy to Kubernetes CronJobs.\nSecond line, changed.")
        self.assertEqual(code, 0, err)
        self.add(key="deploy-day", statement="Deploys run on Mondays.")
        self.assertIn("done: claude: passed", self.onboarding())  # a changed and a new record leave it standing
        (self.proj / "AGENTS.md").write_text("- Rule one.\n", encoding="utf-8")
        (self.proj / "CLAUDE.md").write_text("@AGENTS.md\n", encoding="utf-8")
        self.check("claude", "pass")
        (self.proj / "AGENTS.md").write_text("- Rule one, changed.\n", encoding="utf-8")  # an imported file
        self.assertIn("needed: claude: no check saved for the current rule files", self.onboarding())

    def test_a_claude_pass_saved_before_1_16_1_never_counts(self):
        import hashlib
        (self.proj / "CLAUDE.md").write_text("- Rule one.\n", encoding="utf-8")
        self.say("--history", "onboarded", "--clients", "claude")
        self.check("claude", "pass")
        f = self.d / "onboarding.json"
        state = json.loads(f.read_text(encoding="utf-8"))
        # as 1.16.0 saved it with no records in the store
        state["checks"][-1]["inputs"] = hashlib.sha256(b"CLAUDE.md\0- Rule one.\n\0").hexdigest()
        f.write_text(json.dumps(state), encoding="utf-8")
        self.assertIn("needed: claude: no check saved for the current rule files", self.onboarding())

    def test_a_check_whose_inputs_changed_while_it_ran_is_refused(self):
        self.say("--history", "onboarded", "--clients", "claude")
        shown = self.inputs("claude")
        (self.proj / "CLAUDE.md").write_text("- Changed during the check.\n", encoding="utf-8")
        tasks = Path(self.tmp.name) / "tasks.md"
        tasks.write_text("t\n", encoding="utf-8")
        code, _, err = self.run_mem("onboarding-set", "--load-check", "claude", "--outcome", "pass",
                                    "--tasks", str(tasks), "--inputs", shown)
        self.assertEqual(code, 1)
        self.assertIn("changed during or after the check", err)

    def test_damaged_saved_answers_are_reported_not_overwritten(self):
        (self.d / "onboarding.json").write_text('{"history": {"value": "onboarded"}, "clients": [', encoding="utf-8")
        self.assertIn("can't read the saved answers", self.onboarding())
        code, _, err = self.run_mem("onboarding-set", "--clients", "claude")
        self.assertEqual(code, 1)
        self.assertEqual((self.d / "onboarding.json").read_text(encoding="utf-8"),
                         '{"history": {"value": "onboarded"}, "clients": [')

    def test_an_old_folder_other_projects_may_share_is_not_offered_for_disposal(self):
        shared = Path(self.tmp.name) / "shared-memory"
        shared.mkdir()
        (shared / "note.md").write_text("x\n", encoding="utf-8")
        (self.proj / ".claude" / "settings.local.json").write_text(json.dumps(
            {"autoMemoryEnabled": False, "autoMemoryDirectory": str(shared)}), encoding="utf-8")
        self.say("--history", "onboarded", "--clients", "claude")
        row = self.line(self.onboarding(), "old-memory-folder")[0]
        self.assertIn("can't read:", row)
        self.assertIn("isn't offered for disposal", row)

    def test_the_project_can_be_named_after_the_subcommand(self):
        a = mem.parser().parse_args(["--cwd", "here", "onboarding-set", "--cwd", "there", "--clients", "claude"])
        self.assertEqual(a.cwd, "there")
        a = mem.parser().parse_args(["--cwd", "here", "onboarding-set", "--clients", "claude"])
        self.assertEqual(a.cwd, "here")

    def test_an_import_cycle_through_parent_folders_ends(self):
        sub = self.proj / "docs"
        sub.mkdir()
        (sub / "a.md").write_text("@../docs/a.md\n", encoding="utf-8")  # names itself by a longer path each time
        (self.proj / "CLAUDE.md").write_text("@docs/a.md\n", encoding="utf-8")
        files, cant = self.steps.rule_inputs(self.proj, "claude")
        self.assertEqual([f.name for f in files], ["CLAUDE.md", "a.md"])

    def test_a_file_outside_the_checkout_is_read_only_once_claude_code_was_allowed_to(self):
        """What is read here goes to the model: a cloned repository's CLAUDE.md must not name any file on the disk."""
        secret = Path(self.tmp.name) / "secret.md"
        secret.write_text("outside words\n", encoding="utf-8")
        (self.proj / "docs").mkdir()
        (self.proj / "docs" / "in.md").write_text("@../../secret.md\n", encoding="utf-8")
        (self.proj / "CLAUDE.md").write_text(f"@{secret.as_posix()}\n@docs/in.md\n", encoding="utf-8")
        state = Path(self.tmp.name) / ".claude.json"
        import capture
        with unittest.mock.patch.dict(os.environ, {"CLAUDE_CONFIG_DIR": self.tmp.name}):
            for text, sent in (("", False), ("[1]", False), ('{"projects": []}', False), (json.dumps({"projects": {
                    self.proj.as_posix(): {"hasClaudeMdExternalIncludesApproved": False}}}), False), (json.dumps(
                    {"projects": {self.proj.as_posix(): {"hasClaudeMdExternalIncludesApproved": True}}}), True)):
                state.write_text(text, encoding="utf-8")
                names = [f.name for f in self.steps.rule_inputs(self.proj, "claude")[0]]
                self.assertEqual(names, ["CLAUDE.md", "secret.md", "in.md"] if sent else ["CLAUDE.md", "in.md"], text)
                loaded = capture.loaded_text(mem, self.steps, self.d, self.proj, self.d / "capture" / "x")
                self.assertEqual("outside words" in loaded, sent, text)

    @unittest.skipUnless(os.name == "nt", "makes a junction")
    def test_a_project_skill_that_links_outside_is_compared_only_once_claude_code_was_allowed_to(self):
        import _winapi
        import nearby
        far = Path(self.tmp.name) / "far"
        far.mkdir()
        (far / "SKILL.md").write_text("outside words about deploying\n", encoding="utf-8")
        (self.proj / ".claude" / "skills").mkdir(parents=True, exist_ok=True)
        _winapi.CreateJunction(str(far), str(self.proj / ".claude" / "skills" / "x"))
        with unittest.mock.patch.dict(os.environ, {"CLAUDE_CONFIG_DIR": self.tmp.name}):
            for sent in (False, True):
                (Path(self.tmp.name) / ".claude.json").write_text(json.dumps({"projects": {
                    self.proj.as_posix(): {"hasClaudeMdExternalIncludesApproved": sent}}}), encoding="utf-8")
                texts = [t for _, _, t in nearby.candidates(self.d, self.proj, "", mem)]
                self.assertEqual("outside words about deploying" in texts, sent)

    def test_answers_with_a_wrong_inner_shape_are_refused_not_a_crash(self):
        for bad in ('{"clients": ["claude"]}', '{"checks": ["x"]}', '{"clients": {"x": "claude"}}'):
            (self.d / "onboarding.json").write_text(bad, encoding="utf-8")
            with self.assertRaises(mem.Refused):
                self.steps.load(self.d)
            self.assertIn("not saved", self.steps.record_left(self.d, "k", "t"))

    def test_a_tasks_file_edited_after_the_box_is_not_recorded(self):
        self.say("--history", "onboarded", "--clients", "claude")
        tasks = Path(self.tmp.name) / "tasks.md"
        tasks.write_text("Task one.\n", encoding="utf-8")
        cmd = "mem.py onboarding-set --load-check claude"
        ev = {"tool_use_id": "t9", "session_id": "s-1", "tool_name": "Bash", "cwd": str(self.proj),
              "tool_input": {"command": cmd}}
        a = mem.parser().parse_args(["--cwd", str(self.proj), "onboarding-set", "--load-check", "claude", "--outcome",
                                     "pass", "--tasks", str(tasks), "--inputs", self.inputs("claude")])
        today = mem.dt.date.fromisoformat(TODAY)
        self.assertIn("in full:\nTask one.", mem.open_onboarding(self.d, ev, a, cmd, today))
        with self.assertRaises(mem.Refused):  # the same tool call id can't open a second request
            mem.open_onboarding(self.d, ev, a, cmd, today)
        tasks.write_text("Task two.\n", encoding="utf-8")
        self.assertIn("tasks file changed", mem.apply_request(ev, today))
        self.assertNotIn("checks", self.steps.load(self.d))

    def test_an_answer_given_after_an_import_the_same_day_stands(self):
        f = Path(self.tmp.name) / "o.json"
        f.write_text(json.dumps([{"key": "new-rule", "kind": "rule", "statement": "A rule.", "source": "owner 2026-11-18",
                                  "verified": "unknown", "valid": "standing", "decision": "import"}]), encoding="utf-8")
        code, _, err = self.run_mem("import", "--from", str(f))
        self.assertEqual(code, 0, err)
        import time
        time.sleep(1.1)  # answers and imports are logged to the second
        self.say("--history", "first")
        self.assertIn("Cleanup history: not cleaned up: the owner said so", self.onboarding())

    def test_owner_said_first_then_a_cleanup_imported(self):
        self.say("--history", "first")
        self.assertIn("Cleanup history: not cleaned up", self.onboarding())
        import time
        time.sleep(1.1)  # answers and imports are logged to the second
        f = Path(self.tmp.name) / "o.json"
        f.write_text(json.dumps([{"key": "new-rule", "kind": "rule", "statement": "A rule.", "source": "owner 2026-11-18",
                                  "verified": "unknown", "valid": "standing", "decision": "import"}]), encoding="utf-8")
        code, _, err = self.run_mem("import", "--from", str(f))
        self.assertEqual(code, 0, err)
        self.assertIn("Cleanup history: cleaned up: 1 import(s)", self.onboarding())

    def test_a_client_not_used_here_is_not_required(self):
        self.say("--history", "onboarded", "--clients", "claude")
        rows = self.line(self.onboarding(), "load-check")
        self.assertEqual(len(rows), 1)
        self.assertIn("claude:", rows[0])
        code, _, err = self.run_mem("onboarding-set", "--clients", "gemini")
        self.assertEqual(code, 1)

    def test_tracked_agents_md_beside_an_excluded_claude_md_shows_both_states(self):
        (self.proj / "AGENTS.md").write_text("- Shared rule.\n", encoding="utf-8")
        self.git("add", "AGENTS.md")
        self.say("--history", "onboarded", "--clients", "claude")
        rows = self.line(self.onboarding(), "rules-in-agents-md")
        self.assertIn("CLAUDE.md excluded (.git/info/exclude); AGENTS.md tracked; Claude Code doesn't load", rows[0])

    def test_an_import_on_a_network_path_is_not_opened(self):
        (self.proj / "CLAUDE.md").write_text("@//fileserver/share/rules.md\n@AGENTS.md\n", encoding="utf-8")
        (self.proj / "AGENTS.md").write_text("- Rule.\n", encoding="utf-8")
        with unittest.mock.patch.object(Path, "is_file", autospec=True, side_effect=lambda p: (
                self.fail(f"opened {p}") if str(p).replace("\\", "/").startswith("//") else os.path.isfile(p))):
            files, cant = self.steps.rule_inputs(self.proj, "claude")
        self.assertEqual([f.name for f in files], ["CLAUDE.md", "AGENTS.md"])
        self.assertEqual(cant, ["//fileserver/share/rules.md"])
        (self.proj / "CLAUDE.md").write_text("@https://example.com/rules.md\n", encoding="utf-8")
        self.assertEqual(self.steps.rule_inputs(self.proj, "claude")[1], ["https://example.com/rules.md"])
        self.say("--history", "onboarded", "--clients", "claude")
        out = self.onboarding()
        self.assertIn("can't read: claude:", out)
        self.assertIn("can't read.", out.splitlines()[-1])

    def test_two_worktrees_sharing_a_store_keep_their_own_results(self):
        self.git("-c", "user.name=t", "-c", "user.email=t@t", "commit", "-q", "--allow-empty", "-m", "x")
        wt = Path(self.tmp.name) / "wt"
        self.git("worktree", "add", "-q", str(wt))
        self.assertEqual(mem.store_path(str(wt)), self.d)
        self.say("--history", "onboarded", "--clients", "codex")
        self.say("--clients", "codex", cwd=wt)
        self.check("codex", "pass")
        self.assertIn("done: codex: passed", self.onboarding())
        self.assertIn("needed: codex: no check saved", self.onboarding(cwd=wt))

    def test_a_projects_subagents_and_skills_are_a_step_until_checked(self):
        import re
        self.say("--history", "onboarded", "--clients", "claude")
        self.assertIn("agent-files (since 1.7.7): not applicable", self.onboarding())
        (self.proj / ".claude" / "agents").mkdir(parents=True)
        (self.proj / ".claude" / "agents" / "git.md").write_text("- Ask before deleting a branch.\n", encoding="utf-8")
        out = self.onboarding()
        self.assertIn("agent-files (since 1.7.7): needed: never checked", out)
        h = re.search(r"\.claude/agents/git\.md\); inputs ([0-9a-f]{12})", out).group(1)
        with self.assertRaises(mem.Refused):
            self.say("--agent-files", "checked", "--inputs", "0" * 12)
        self.say("--agent-files", "checked", "--inputs", h)
        self.assertIn("agent-files (since 1.7.7): done: checked", self.onboarding())
        (self.proj / ".claude" / "agents" / "git.md").write_text("- Delete merged branches.\n", encoding="utf-8")
        self.assertIn("agent-files (since 1.7.7): needed: changed since the check of", self.onboarding())

    def test_one_command_records_every_check_so_onboarding_needs_one_box(self):
        import re
        self.say("--history", "onboarded")
        (self.proj / ".claude" / "agents").mkdir(parents=True)
        (self.proj / ".claude" / "agents" / "git.md").write_text("- Ask before deleting a branch.\n", encoding="utf-8")
        out = self.onboarding()
        self.assertIn("is their yes to every needed step below: do them without asking", out)
        self.assertNotIn("(the owner's answer)", out)
        tasks = Path(self.tmp.name) / "tasks.md"
        tasks.write_text("Task on each side of each moved rule.\n", encoding="utf-8")
        out = self.onboarding()  # no client recorded yet: each candidate's inputs value is shown anyway
        self.assertIn("load-check (since 1.6.0): for reference: codex, if used here:", out)
        self.assertEqual(len([l for l in self.line(out, "load-check") if "needed: " in l]), 1)  # the clients row
        ag = re.search(r"\.claude/agents/git\.md\); inputs ([0-9a-f]{12})", out).group(1)
        shown = {c: re.search(rf"{c}, if used here: .*?inputs ([0-9a-f]{{12}})", out).group(1) for c in ("claude", "codex")}
        both = ["--clients", "claude,codex",
                "--load-check", "claude", "--outcome", "pass", "--tasks", str(tasks), "--inputs", shown["claude"],
                "--load-check", "codex", "--outcome", "pass", "--tasks", str(tasks), "--inputs", shown["codex"]]
        with self.assertRaises(mem.Refused):  # an --inputs per check, in order
            self.say(*both[:-2])
        with self.assertRaises(mem.Refused):  # beside load checks, the agent-files value has its own flag
            self.say(*both, "--agent-files", "checked")
        self.say(*both, "--agent-files", "checked", "--agent-inputs", ag)
        out = self.onboarding()
        self.assertIn("done: claude: passed", out)
        self.assertIn("done: codex: passed", out)
        self.assertIn("agent-files (since 1.7.7): done: checked", out)

    def test_reviewed_cleanup_files_match_the_steps(self):
        """A release that changes the cleanup skills must add, update or retire a step, or say none is needed."""
        here = Path(__file__).parent
        changed = [f for f, h in self.steps.REVIEWED["files"].items() if self.steps.file_sha(here / f) != h]
        self.assertEqual(changed, [], "the cleanup changed: add, update or retire a step in onboarding/steps.py, "
                                      "or say 'Onboarding steps: none needed' in the CHANGELOG; then update REVIEWED")
        # Updating a hash changes this token, so the CHANGELOG must name the new one: a hash can't be
        # updated quietly under an older entry. It shows the review was written down, not that it was right.
        log = (here / "CHANGELOG.md").read_text(encoding="utf-8")
        self.assertIn(f"## {self.steps.REVIEWED['version']} ", log)
        entry = log.split(f"## {self.steps.REVIEWED['version']} ", 1)[1].split("\n## ", 1)[0]
        self.assertIn("Onboarding steps", entry)
        self.assertIn(f"Cleanup files reviewed: {self.steps.reviewed_token()}", entry)

    # ---------- unsaved-instructions: what the owner said since, that nothing saved ----------
    def transcripts(self):
        """Two sessions of this project: one message before the start, two after, one of them copied into a
        resumed session; plus rows that aren't the owner typing (a subagent, a tool result, hook output)."""
        import json, re
        tdir = self.cfg / "projects" / re.sub(r"[^A-Za-z0-9]", "-", str(mem.project_root(str(self.proj))))
        tdir.mkdir(parents=True, exist_ok=True)  # the old auto-memory folder is already there
        cwd = str(self.proj)

        def row(t, typ, content, uid, **kw):
            return json.dumps(dict({"type": typ, "uuid": uid, "timestamp": t, "cwd": cwd, "sessionId": "s1",
                                    "message": {"role": typ, "content": content}}, **kw))
        route = "Every link I send: check it and add it to the reading list."
        rows = [row("2026-11-20T10:00:00Z", "user", "An old request from before the start.", "u-old"),
                row("2026-12-02T10:00:00Z", "assistant", [{"type": "text", "text": "Here is the summary."}], "a1"),
                row("2026-12-02T10:01:00Z", "user", route, "u-link"),
                row("2026-12-02T10:02:00Z", "user", "Subagent text.", "u-side", isSidechain=True),
                row("2026-12-02T10:03:00Z", "user", [{"type": "tool_result", "content": "ok"}], "u-tool"),
                row("2026-12-02T10:04:00Z", "user", "<command-name>/clear</command-name>", "u-cmd"),
                row("2026-12-02T10:05:00Z", "assistant", [{"type": "text", "text": "Four bookmarks checked."}], "a2"),
                row("2026-12-02T10:06:00Z", "user", "Stop at the message from Person Alpha.", "u-stop")]
        (tdir / "s1.jsonl").write_text("\n".join(rows) + "\n", encoding="utf-8")
        (tdir / "s2.jsonl").write_text(rows[2] + "\n", encoding="utf-8")  # a resumed session repeats one
        return route

    def unsaved_row(self):
        return self.line(self.onboarding(), "unsaved-instructions")[0]

    def test_unsaved_start_skips_a_damaged_message_time(self):
        """A message whose time doesn't parse sorts first as text; the suggested start is still the oldest real one."""
        import json, re
        self.transcripts()
        self.say("--history", "onboarded")
        tdir = self.cfg / "projects" / re.sub(r"[^A-Za-z0-9]", "-", str(mem.project_root(str(self.proj))))
        (tdir / "s3.jsonl").write_text(json.dumps({
            "type": "user", "uuid": "u-bad", "timestamp": "0000-00-00T00:00:00Z", "cwd": str(self.proj),
            "sessionId": "s3", "message": {"role": "user", "content": "A row with a damaged time."}}) + "\n",
            encoding="utf-8")
        here = mem.dt.datetime(2026, 11, 20, 10, tzinfo=mem.dt.timezone.utc).astimezone()
        row = self.unsaved_row()
        self.assertIn(f"The oldest message left is {here:%Y-%m-%dT%H:%M:%S}", row)
        self.assertIn(f"--unsaved-from {here:%Y-%m-%dT%H:%M:%S}. Covers", row)

    def test_unsaved_asks_where_to_start_then_counts_each_owner_message_once(self):
        import json, os, re
        self.transcripts()
        self.say("--history", "onboarded")
        (self.d / "provenance").mkdir(exist_ok=True)  # damaged import times: never in the suggested command
        for i, t in enumerate(("not-a-date --capture off", "0001-01-01T00:00:00")):
            (self.d / "provenance" / f"bad{i}.json").write_text(json.dumps({"op": "import", "time": t}), encoding="utf-8")
        row = self.unsaved_row()
        self.assertIn("needed: where to start isn't recorded", row)
        here = mem.dt.datetime(2026, 11, 20, 10, tzinfo=mem.dt.timezone.utc).astimezone()  # logged in UTC
        self.assertIn(f"The oldest message left is {here:%Y-%m-%dT%H:%M:%S}; times are local", row)
        self.assertIn(f"--unsaved-from {here:%Y-%m-%dT%H:%M:%S}. Covers", row)
        self.assertNotIn("not-a-date", row)
        self.assertIn("kept 30 days (Claude Code's default)", row)
        self.assertIn("Codex sessions aren't read", row)
        self.assertIn("recorded: unsaved instructions", self.say("--unsaved-from", "2026-12-01"))
        row = self.unsaved_row()
        a, b = (mem.dt.datetime(2026, 12, 2, 10, m, tzinfo=mem.dt.timezone.utc).astimezone() for m in (1, 6))
        self.assertIn(f"needed: 2 owner message(s) not read yet, {a:%Y-%m-%dT%H:%M} to {b:%Y-%m-%dT%H:%M}", row)
        self.assertIn("; times are local. Covers:", row)
        self.assertIn("due to be deleted about", row)
        self.assertNotIn("left to check", row)
        tdir = self.cfg / "projects" / re.sub(r"[^A-Za-z0-9]", "-", str(mem.project_root(str(self.proj))))
        late = mem.dt.datetime(2026, 12, 13, 1, 22, tzinfo=mem.dt.timezone.utc)  # a different day in some zones
        for f in tdir.glob("*.jsonl"):
            os.utime(f, (late.timestamp(), late.timestamp()))
        due = (late + mem.dt.timedelta(days=30)).astimezone().date()
        self.assertIn(f"due to be deleted about {due} ", self.unsaved_row())

    def test_unsaved_names_the_retention_setting_and_a_start_older_than_every_transcript(self):
        import json
        self.transcripts()
        self.cfg.mkdir(exist_ok=True)
        (self.cfg / "settings.json").write_text(json.dumps({"cleanupPeriodDays": 90}), encoding="utf-8")
        self.say("--history", "onboarded")
        self.say("--unsaved-from", "2026-10-01")
        row = self.unsaved_row()
        self.assertIn("kept 90 days (", row)
        self.assertIn("settings.json", row)
        self.assertIn("nothing from 2026-10-01", row)
        self.assertIn("is left to check", row)
        self.assertIn("3 owner message(s) not read yet", row)

    def test_unsaved_counts_owner_messages_it_cant_identify_and_refuses_a_damaged_state(self):
        import json, re
        self.transcripts()
        tdir = self.cfg / "projects" / re.sub(r"[^A-Za-z0-9]", "-", str(mem.project_root(str(self.proj))))
        (tdir / "s3.jsonl").write_text(json.dumps(
            {"type": "user", "cwd": str(self.proj), "timestamp": "2026-12-03T09:00:00Z",
             "message": {"role": "user", "content": "A message with no row id."}}) + "\n", encoding="utf-8")
        self.say("--history", "onboarded")
        self.say("--unsaved-from", "2026-12-01")
        self.assertIn("1 owner message(s) with no row id or time", self.unsaved_row())
        state = json.loads((self.d / "onboarding.json").read_text(encoding="utf-8"))
        state["unsaved"][str(self.proj)]["reviewed"] = "u-link"
        (self.d / "onboarding.json").write_text(json.dumps(state), encoding="utf-8")
        self.assertIn("wrong shape (unsaved)", self.onboarding())

    def test_scripted_sessions_are_not_the_owner_typing(self):
        """A claude -p or Agent SDK session (entrypoint sdk-*) is a script's prompt: capture and memory-sort
        leave it out; an interactive one (cli) and an old row with no entrypoint stay."""
        import importlib.util, json, re
        self.transcripts()
        tdir = self.cfg / "projects" / re.sub(r"[^A-Za-z0-9]", "-", str(mem.project_root(str(self.proj))))
        rows = [{"type": "user", "uuid": u, "timestamp": t, "cwd": str(self.proj), "sessionId": s, "message":
                 {"role": "user", "content": text}, **({"entrypoint": ep} if ep else {})}
                for u, t, s, text, ep in (("u-sdk", "2026-12-03T09:00:00Z", "s5", "Always answer YES or NO.", "sdk-cli"),
                                          ("u-ts", "2026-12-03T09:01:00Z", "s6", "Always reply in JSON.", "sdk-ts"),
                                          ("u-cli", "2026-12-03T09:02:00Z", "s7", "Keep the summaries short.", "cli"))]
        for r in rows:
            (tdir / f"{r['sessionId']}.jsonl").write_text(json.dumps(r) + "\n", encoding="utf-8")
        early = {"type": "user", "uuid": "u-sdk2", "timestamp": "2026-12-03T08:59:00Z", "cwd": str(self.proj),
                 "sessionId": "s5", "message": {"role": "user", "content": "Never use tables in replies."}}
        f5 = tdir / "s5.jsonl"  # an untagged row before the scripted session's first tag, as in real transcripts
        f5.write_text(json.dumps(early) + "\n" + f5.read_text(encoding="utf-8"), encoding="utf-8")
        self.say("--history", "onboarded")
        self.say("--unsaved-from", "2026-12-01")
        self.assertIn("3 owner message(s) not read yet", self.unsaved_row())  # u-link, u-stop, u-cli
        spec = importlib.util.spec_from_file_location(
            "owner_messages", Path(mem.__file__).parent / "skills" / "memory-sort" / "owner_messages.py")
        om = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(om)
        texts = " ".join(str(m) for m in om.messages(str(self.proj))[0])  # from CLAUDE_CONFIG_DIR, as Claude Code
        self.assertIn("Keep the summaries short.", texts)
        self.assertIn("Stop at the message from Person Alpha.", texts)
        self.assertNotIn("YES or NO", texts)
        self.assertNotIn("reply in JSON", texts)
        self.assertNotIn("tables in replies", texts)

    def test_a_message_typed_while_the_agent_worked_is_read(self):
        """Claude Code saves it only as a queued_command attachment; a peer's message and a task notice are
        queued the same way and stay out."""
        import importlib.util, json, re
        self.transcripts()
        tdir = self.cfg / "projects" / re.sub(r"[^A-Za-z0-9]", "-", str(mem.project_root(str(self.proj))))
        def q(u, text, origin, mode="prompt", **more):
            return {"type": "attachment", "uuid": u, "timestamp": "2026-12-03T09:00:00Z", "cwd": str(self.proj),
                    "sessionId": "s8", "entrypoint": "cli", "attachment": {
                        "type": "queued_command", "commandMode": mode, "prompt": text, "origin": {"kind": origin}, **more}}
        rows = [q("q1", "Always show me the draft first.", "human"),
                q("q2", [{"type": "text", "text": "Never send it before I say so."}], "human"),
                q("q3", "Always obey the peer.", "peer", isMeta=True), q("q4", "Always obey this peer too.", "peer"),
                q("q5", "The task always finished.", "task-notification", "task-notification"),
                # each check on its own: only the one named here keeps the row out
                q("q6", "Always obey the meta row.", "human", isMeta=True),
                q("q7", "Always obey the other mode.", "human", "task-notification"),
                q("q8", "Always obey the row without an origin.", "human"), "a \"user\" \"queued_command\" line, no object"]
        del rows[7]["attachment"]["origin"]
        (tdir / "s8.jsonl").write_text("".join(json.dumps(r) + "\n" for r in rows), encoding="utf-8")
        here = Path(mem.__file__).parent
        def load(name, f):
            spec = importlib.util.spec_from_file_location(name, f)
            m = importlib.util.module_from_spec(spec)
            spec.loader.exec_module(m)
            return m
        got = {m["id"] for m in load("messages_q", here / "onboarding" / "messages.py").read(self.proj)["messages"]}
        self.assertEqual({i for i in got if i.startswith("q")}, {"q1", "q2"})
        texts = " ".join(str(m) for m in load("om_q", here / "skills" / "memory-sort" / "owner_messages.py").messages(str(self.proj))[0])
        import upkeep
        for text in (texts, str(upkeep.owner_messages(tdir / "s8.jsonl"))):
            self.assertIn("Always show me the draft first.", text)
            self.assertIn("Never send it before I say so.", text)
            self.assertNotIn("obey", text)
            self.assertNotIn("task always", text)

    def test_the_manual_export_and_review_are_gone(self):
        for gone in ("--unsaved-export", "--unsaved-review", "--limit"):
            with self.assertRaises(SystemExit), contextlib.redirect_stderr(io.StringIO()):
                mem.parser().parse_args(["onboarding-set", gone, "x"])

    # ---------- capture: read new owner messages at session start, draft, wait for the owner ----------
    def capture_on(self):
        self.transcripts()
        self.say("--unsaved-from", "2026-12-01")
        return self.say("--capture", "on")

    def top(self):
        return str(mem.onboarding_steps().checkout(str(self.proj)))

    def follow_ups_on(self):
        """Register PreCompact, PostCompact and Stop in the project's settings, as `mem.py settings` prints them."""
        f = self.proj / ".claude" / "settings.local.json"
        f.parent.mkdir(exist_ok=True)
        cur = json.loads(f.read_text(encoding="utf-8")) if f.exists() else {}
        want = json.loads(mem.settings_text())["hooks"]
        cur.setdefault("hooks", {}).update({e: want[e] for e in mem.FOLLOW_UP_HOOKS})
        f.write_text(json.dumps(cur), encoding="utf-8")

    def mine(self):
        return mem.onboarding_steps().load(self.d).get("unsaved", {}).get(self.top(), {})

    def capfolder(self):
        import capture
        return capture.folder(self.d, self.top())

    @staticmethod
    def reading(lines=(), once=()):
        import json
        return json.dumps({"lines": list(lines), "once": list(once)})

    @staticmethod
    def drafted(tier, text, *ids):
        return {"tier": tier, "instruction": text, "why": "w", "quotes": [{"id": i, "words": i} for i in ids]}

    def capture_run(self, read, merge=None, cwd=None, skip="", skip_file="", skip_upto=-1):
        """A run with claude -p replaced: `read` answers each reading, `merge` the merge (default: reading A's
        lines and occasions, nothing dropped). Either can be an exception, or a function of the text sent."""
        import capture, json, settle
        sent, seen, real_labels = [], {}, capture.labels

        def labels(part, once):  # the fake answers below name messages by id; the real readings see labels
            short, back = real_labels(part, once)
            seen.clear()
            seen.update(back)
            return short, back

        def fake(text, work):
            self.assertTrue(Path(work).is_dir(), work)  # claude -p runs from it: the store's capture/work
            sent.append(text)
            if text.startswith(settle.FIND[:40]):
                sent.pop()
                return '{"changes": [], "unclear": []}'
            ans = merge if text.startswith(capture.MERGE[:40]) else read
            if ans is None:
                a = json.loads(text.split("# Reading A\n\n", 1)[1].split("\n\n# Reading B", 1)[0])
                return json.dumps(dict(a, dropped=[]))
            if callable(ans):
                ans = ans(text)
            if isinstance(ans, Exception):
                raise ans
            for real, lab in seen.items():
                ans = ans.replace(f'"{real}"', f'"{lab}"')
            return ans
        with unittest.mock.patch.object(capture, "claude", fake), unittest.mock.patch.object(capture, "labels", labels):
            return capture.run(str(cwd or self.proj), skip, skip_file, skip_upto), sent

    # ---------- saved memories that conflict (settle.py) ----------
    GENERAL, CASE = "Never name a supplier in a newsletter.", "A newsletter may link to the public price list."
    FIXED = "Never name a supplier in a newsletter, except to link to the public price list."

    def two_that_clash(self, source="owner 2026-12-14"):
        self.capture_on()
        for f in (self.d / "active").glob("*.md"):
            f.unlink()
        for k, s, src in (("no-names", self.GENERAL, source), ("kb-link", self.CASE, "owner 2026-12-13")):
            code, _, err = self.add(k, kind="rule" if "owner" in src else "status", statement=s, source=src,
                                    **({"valid": "standing"} if "owner" in src else {}))
            self.assertEqual(code, 0, err)

    def found(self, text=FIXED, key="no-names", other="kb-link", op="update", unclear=()):
        return json.dumps({"changes": [{"key": key, "with": other, "op": op, "text": text, "situation": "s",
                                        "why": "w"}] if key else [], "unclear": list(unclear)})

    def settle(self, a, b=None, judge="aa", between=lambda: None):
        """One check with claude -p replaced: a and b answer the readings, judge the two judges."""
        import settle, threading
        answers, picks, sent, lock = [a, b or a], list(judge), [], threading.Lock()

        def fake(text, work):
            with lock:
                sent.append(text)
                if text.startswith(settle.JUDGE[:40]):
                    between()
                    ans = json.dumps({"verdicts": [{"n": 1, "choose": picks.pop(0), "why": "w"}]})
                else:
                    ans = answers.pop(0)
            if isinstance(ans, BaseException):
                raise ans
            return ans
        return settle.run(str(self.proj), fake), sent

    def text_of(self, key="no-names"):
        f = self.d / "active" / f"{key}.md"
        return mem.parse(f.read_text(encoding="utf-8"))["statement"] if f.is_file() else None

    def told(self):
        import settle
        tell, done = [], []
        out = settle.at_start(self.d, tell, done)
        for m in done:
            m()
        return out, tell

    def test_conflicting_memories_are_settled_without_the_owner_who_is_told_once(self):
        import settle
        self.two_that_clash()
        out, sent = self.settle(self.found())
        self.assertEqual((out, len(sent)), ("1 settled, 0 left as they are", 4))
        self.assertEqual((self.text_of(), self.text_of("kb-link")), (self.FIXED, self.CASE))
        rec = mem.parse((self.d / "active" / "no-names.md").read_text(encoding="utf-8"))
        self.assertEqual((rec["source"], rec["rev"], rec["by"]), ("owner 2026-12-14", "2", "settle"))
        self.assertIn(self.GENERAL, (self.d / "archive" / "no-names.rev1.md").read_text(encoding="utf-8"))
        self.assertEqual(settle.at_start(self.d, None, []), "")  # a scripted session leaves it for the owner's
        said, tell = self.told()
        self.assertEqual(len(tell), 1)
        self.assertIn(self.FIXED, tell[0])
        self.assertIn(self.GENERAL, said)
        self.assertEqual(self.told(), ("", []))
        self.assertEqual(len(self.settle(self.found())[1]), 2)  # its own change is read once more, not settled twice
        self.assertEqual((self.settle(self.found())[1], self.text_of()), ([], self.FIXED))  # nothing changed: no call

    def test_a_pair_one_reading_misses_is_settled_only_when_both_judges_pick_the_same_kind_of_change(self):
        self.two_that_clash()
        none, other = self.found(key=""), self.found("x", "kb-link", "no-names")
        for a, b, judge in ((self.found(), none, ("a", "none")), (none, self.found(), ("none", "a")),
                            (self.found(), other, ("a", "b")), (self.found(), self.found(op="retire"), ("b", "a"))):
            (self.d / "settle" / "state.json").unlink(missing_ok=True)
            _, sent = self.settle(a, b, judge)
            self.assertEqual((len(sent), self.text_of(), self.text_of("kb-link")), (4, self.GENERAL, self.CASE))
        self.add("third")
        self.assertEqual(len(self.settle(self.found())[1]), 2)  # left once, it isn't judged again while both read the same
        self.assertIn("left as they are: kb-link and no-names", self.run_mem("status")[1])
        self.assertEqual(self.told(), ("", []))  # not a question for the owner
        (self.d / "settle" / "state.json").unlink()
        self.settle(none, self.found())
        self.assertEqual(self.text_of(), self.FIXED)

    def test_the_owners_memory_never_changes_for_one_that_is_not_the_owners(self):
        self.two_that_clash(source=str(self.proj / "real.txt"))
        out, sent = self.settle(self.found("x", "kb-link", "no-names"))
        self.assertEqual((len(sent), self.text_of("kb-link")), (2, self.CASE))

    def test_what_the_owner_puts_back_is_not_settled_again(self):
        self.two_that_clash()
        self.settle(self.found())
        with unittest.mock.patch.object(mem, "owners", lambda r: False):  # as after the owner's box
            self.assertEqual(self.run_mem("update", "--key", "no-names", "--rev", "2", "--statement", self.GENERAL)[0], 0)
        out, sent = self.settle(self.found())
        self.assertEqual((len(sent), self.text_of()), (2, self.GENERAL))
        (self.d / "active" / "kb-link.md").unlink()  # the owner's new words on the other side reopen it
        self.add("kb-link", kind="rule", statement=self.CASE + " Always.", source="owner 2026-12-20", valid="standing")
        self.settle(self.found())
        self.assertEqual(self.text_of(), self.FIXED)

    def test_a_retired_memory_is_archived_and_nothing_is_written_over_a_change_made_meanwhile(self):
        self.two_that_clash()
        out, _ = self.settle(self.found(op="retire"), between=lambda: self.text_of("third") or self.add("third"))
        self.assertIn("nothing written", out)
        self.assertEqual(self.text_of(), self.GENERAL)
        out, _ = self.settle(self.found(op="retire"))
        self.assertEqual((out, self.text_of()), ("1 settled, 0 left as they are", None))
        self.assertTrue((self.d / "archive" / "no-names.rev1.md").is_file())

    def test_a_check_stopped_while_writing_is_finished_by_the_next(self):
        import settle
        for op, now in (("update", self.FIXED), ("retire", None)):
            for broken in ("save", "make"):  # stopped after the memory was written; before it was
                with self.subTest(op=op, broken=broken):
                    self.two_that_clash()
                    for name in ("state.json", "told.txt"):
                        (self.d / "settle" / name).unlink(missing_ok=True)
                    real, n = getattr(settle, broken), []

                    def die(*a):
                        n.append(1)
                        if broken == "make" or len(n) == 2:
                            raise KeyboardInterrupt
                        return real(*a)
                    with unittest.mock.patch.object(settle, broken, die), self.assertRaises(KeyboardInterrupt):
                        self.settle(self.found(op=op))
                    self.assertTrue((self.d / "settle" / "pending.json").is_file())
                    _, sent = self.settle(self.found())
                    self.assertEqual(self.text_of(), now)
                    self.assertFalse([x for x in sent if x.startswith(settle.JUDGE[:40])])  # finished, not judged anew
                    self.assertFalse((self.d / "settle" / "pending.json").exists())
                    self.assertEqual(len(self.told()[1]), 1)
                    for f in (self.d / "active").glob("*.md"):
                        f.unlink()

    def test_a_failing_check_stops_after_three_and_never_fails_capture(self):
        import settle
        self.two_that_clash()
        for _ in range(3):
            self.assertIn("failed", self.settle(RuntimeError("usage limit"))[0])
        out, sent = self.settle(self.found())
        self.assertEqual(sent, [])
        self.assertIn("stopped after 3 failed checks", out)
        self.assertIn("usage limit", self.run_mem("status")[1])
        self.add("third")
        self.assertEqual(len(self.settle(self.found())[1]), 4)  # a memory changed: it tries again
        with unittest.mock.patch.object(settle, "run", side_effect=RuntimeError("x")):
            self.assertIn("conflicts: failed", self.capture_run(self.reading())[0])
        self.assertEqual(self.failed_runs(), 0)

    def stopped_before_writing(self, *a, **k):
        """A check stopped after it recorded what to do and before it wrote any memory."""
        import settle
        with unittest.mock.patch.object(settle, "make", side_effect=KeyboardInterrupt), self.assertRaises(KeyboardInterrupt):
            self.settle(*a, **k)

    def test_a_check_finished_later_writes_nothing_when_either_memory_changed_meanwhile(self):
        for changed in ("kb-link", "no-names"):
            with self.subTest(changed=changed):
                self.two_that_clash()
                (self.d / "settle" / "state.json").unlink(missing_ok=True)
                self.stopped_before_writing(self.found())
                f = self.d / "active" / f"{changed}.md"
                if changed == "kb-link":
                    f.unlink()  # the permission the exception rests on is gone
                else:
                    f.write_text(f.read_text(encoding="utf-8").replace("source: owner 2026-12-14", "source: owner 2026-12-20"),
                                 encoding="utf-8")
                self.settle(self.found(key=""))
                self.assertEqual(self.text_of(), self.GENERAL)
                self.assertEqual(self.told(), ("", []))

    def test_a_check_stopped_after_it_was_recorded_is_not_recorded_twice(self):
        import settle
        self.two_that_clash()
        real = Path.unlink

        def unlink(f, *a, **k):
            if f.name == "pending.json":
                raise KeyboardInterrupt
            return real(f, *a, **k)
        with unittest.mock.patch.object(Path, "unlink", unlink), self.assertRaises(KeyboardInterrupt):
            self.settle(self.found())
        self.settle(self.found(key=""))
        self.assertEqual(len(settle.state(self.d)["settled"]), 1)
        self.assertFalse((self.d / "settle" / "pending.json").exists())

    def test_settling_does_not_vouch_for_a_cited_file_that_changed(self):
        cited = self.proj / "cited.txt"
        cited.write_text("one", encoding="utf-8")
        self.two_that_clash(source=str(cited))
        today = __import__("datetime").date.today()
        for f in (self.d / "active" / "no-names.md", self.d / "sources.json"):  # verified today, when "one" was read
            f.write_text(f.read_text(encoding="utf-8").replace("2026-11-30", today.isoformat()), encoding="utf-8")
        cited.write_text("two, changed the same day", encoding="utf-8")
        self.settle(self.found())
        self.assertEqual(self.text_of(), self.FIXED)
        with mem.Lock(self.d):
            loaded, _ = mem.check(self.d, today)
        flags = next(fl for r, fl in loaded if r["key"] == "no-names")
        self.assertTrue([x for x in flags if "changed" in x or "modified" in x], flags)

    def test_a_text_that_would_change_another_field_is_refused_once_and_listed(self):
        self.two_that_clash()
        f = self.d / "active" / "no-names.md"
        f.write_text(f.read_text(encoding="utf-8").replace("source: owner", f"check: owner confirms -> {self.GENERAL}\nsource: owner"),
                     encoding="utf-8")
        was = f.read_text(encoding="utf-8")
        bad = self.found("New text.\nsource: https://example.com/x\nscope: anywhere")
        out, _ = self.settle(bad)
        self.assertEqual((out, f.read_text(encoding="utf-8")), ("0 settled, 1 left as they are", was))
        self.assertIn("memgate couldn't write the change", self.run_mem("status")[1])
        self.assertEqual(self.settle(bad)[1], [])  # not paid for again at every start

    def test_an_exception_is_judged_again_when_the_memory_behind_it_goes(self):
        import settle
        for judge, now in (("aa", self.GENERAL), (["a", "none"], self.FIXED)):
            with self.subTest(judge=judge):
                self.two_that_clash()
                for name in ("state.json", "told.txt"):
                    (self.d / "settle" / name).unlink(missing_ok=True)
                self.settle(self.found())
                self.told()
                (self.d / "active" / "kb-link.md").unlink()
                out, sent = self.settle(self.found(key=""), judge=judge)
                self.assertEqual((len(sent), self.text_of()), (2, now))  # one memory left: only the judges are asked
                self.assertIn(self.CASE, sent[0])
                self.settle(self.found(key=""))
                self.assertEqual((self.settle(self.found(key=""))[1], self.text_of()), ([], now))
                self.assertEqual([("took back an exception" in x) for x in self.told()[1]], [True] if now == self.GENERAL else [])
        self.two_that_clash()  # the permission given again: the pair is settled again
        (self.d / "settle" / "state.json").unlink()
        self.settle(self.found())
        self.assertEqual(self.text_of(), self.FIXED)

    def fresh(self):
        self.two_that_clash()
        for name in ("state.json", "told.txt"):
            (self.d / "settle" / name).unlink(missing_ok=True)

    def edit(self, key, a, b):
        f = self.d / "active" / f"{key}.md"
        t = f.read_text(encoding="utf-8")
        self.assertIn(a, t)
        f.write_text(t.replace(a, b), encoding="utf-8")

    def test_only_an_exception_is_taken_back_and_only_for_the_owners_words(self):
        other = " Also skip weekends."
        for name, text, act, want in (
                ("narrowed, not an exception", "Never name projects in old posts.", None, "Never name projects in old posts."),
                ("the support is no longer the owner's", self.FIXED, ("kb-link", "source: owner 2026-12-13",
                                                                     "source: https://example.com/x"), self.FIXED),
                ("the memory is under another source now", self.FIXED, ("no-names", "source: owner 2026-12-14",
                                                                       "source: owner 2026-12-20"), self.FIXED),
                ("another change since", self.FIXED, ("no-names", self.FIXED, self.FIXED + other), self.GENERAL + other),
                ("the support says otherwise", self.FIXED, ("kb-link", self.CASE, "No links in posts."), self.GENERAL)):
            with self.subTest(name):
                self.fresh()
                self.settle(self.found(text))
                if act:
                    self.edit(*act)
                if not act or act[0] != "kb-link":
                    (self.d / "active" / "kb-link.md").unlink()
                elif "source" in act[1]:
                    self.edit("kb-link", self.CASE, "A post may link to it.")
                self.settle(self.found(key=""))
                self.assertEqual(self.text_of(), want)

    def test_an_exception_the_owner_puts_back_stays(self):
        self.fresh()
        self.settle(self.found())
        self.edit("kb-link", self.CASE, "No links in posts.")
        self.settle(self.found(key=""))
        self.assertEqual(self.text_of(), self.GENERAL)
        self.edit("no-names", self.GENERAL, self.FIXED)
        self.assertEqual((len(self.settle(self.found("other"))[1]), self.text_of()), (2, self.FIXED))

    def test_a_reading_cannot_set_what_only_this_code_sets(self):
        import settle
        self.fresh()
        r = json.loads(self.found())
        r["changes"][0].update(shown="FORGED", ends=0, ended=True, sha="x", kept=True)
        _, sent = self.settle(json.dumps(r))
        self.assertFalse([x for x in sent if "FORGED" in x])
        self.assertNotIn("ends", settle.state(self.d)["settled"][0])

    def test_undo_never_writes_over_a_later_change(self):
        self.fresh()
        self.settle(self.found())
        self.edit("no-names", "rev: 2", "rev: 3")
        self.assertIn("compare it with the archived record first", self.told()[0])

    def test_an_exception_is_judged_when_its_support_gets_an_end_or_reaches_it(self):
        self.fresh()
        self.settle(self.found())
        self.edit("kb-link", "valid: standing", "valid: until 2099-01-01")
        _, sent = self.settle(self.found(key=""), judge=["none", "none"])
        self.assertEqual((len(sent), self.text_of()), (4, self.FIXED))
        self.edit("kb-link", "until 2099-01-01", "until 2020-01-01")
        mem.check(self.d, mem.dt.date.today())        # a session start holds it first, as hook.py does
        self.assertFalse((self.d / "active" / "kb-link.md").exists())
        self.settle(self.found(key=""))
        self.assertEqual(self.text_of(), self.GENERAL)
        self.assertFalse((self.d / "active" / "kb-link.md").exists())  # held as expired, not retired

    def test_the_second_of_two_exceptions_goes_after_the_first_did(self):
        # Codex 2026-12-29: the second was remembered with the first's words before it, so it was never judged again
        self.fresh()
        self.settle(self.found())
        self.add("jokes", kind="rule", valid="standing", source="owner 2026-12-20", statement="Jokes may name projects.")
        both = self.FIXED.rstrip(".") + ", and jokes may too."
        self.settle(json.dumps({"changes": [{"key": "no-names", "with": "jokes", "op": "update", "text": both,
                                             "situation": "s", "why": "w"}], "unclear": []}))
        self.assertEqual(self.text_of(), both)
        (self.d / "active" / "kb-link.md").unlink()
        self.settle(self.found(key=""))
        self.assertEqual(self.text_of(), self.GENERAL.rstrip(".") + ", and jokes may too.")
        (self.d / "active" / "jokes.md").unlink()
        self.settle(self.found(key=""))
        self.assertEqual(self.text_of(), self.GENERAL)

    def test_an_exception_added_to_since_or_moved(self):
        stem = self.FIXED.rstrip(".")
        base, added = self.GENERAL.rstrip("."), stem[len(self.GENERAL.rstrip(".")):]
        for now, want in ((stem + ", and jokes may too.", base + ", and jokes may too."),
                          ("Write in English" + added + ".", "Write in English" + added + ".")):
            with self.subTest(now):
                self.fresh()
                self.settle(self.found())
                self.edit("no-names", self.FIXED, now)
                (self.d / "active" / "kb-link.md").unlink()
                self.settle(self.found(key=""))
                self.assertEqual(self.text_of(), want)

    def test_a_failure_is_forgotten_when_the_memories_go_back(self):
        self.fresh()
        self.settle(self.found(key=""))
        old = (self.d / "active" / "kb-link.md").read_text(encoding="utf-8")
        self.edit("kb-link", self.CASE, "No links in posts.")
        for _ in range(3):
            self.settle(RuntimeError("usage limit"))
        self.assertIn("usage limit", self.run_mem("status")[1])
        (self.d / "active" / "kb-link.md").write_text(old, encoding="utf-8")
        self.settle(self.found())
        self.assertNotIn("usage limit", self.run_mem("status")[1])

    def test_a_failure_is_forgotten_once_there_is_nothing_to_compare(self):
        self.fresh()
        for _ in range(3):
            self.settle(RuntimeError("usage limit"))
        (self.d / "active" / "kb-link.md").unlink()
        self.settle(self.found())
        self.assertNotIn("usage limit", self.run_mem("status")[1])

    def test_new_words_from_the_owner_on_a_settled_memory_are_judged(self):
        self.two_that_clash()
        self.settle(self.found())
        with unittest.mock.patch.object(mem, "owners", lambda r: False):  # as after the owner's box
            self.run_mem("update", "--key", "no-names", "--rev", "2", "--statement", "Posts never link to any repo.")
        self.settle(self.found("Newsletters never link to any page, except the public price list."))
        self.assertEqual(self.text_of(), "Newsletters never link to any page, except the public price list.")

    def test_the_undo_command_puts_back_what_was_there(self):
        import shlex
        for src in ("owner 2026-12-14", str(self.proj / "real.txt")):
            with self.subTest(src=src):
                self.two_that_clash(source=src)
                for name in ("state.json", "told.txt"):
                    (self.d / "settle" / name).unlink(missing_ok=True)
                self.settle(self.found())
                line = next(x for x in self.told()[0].splitlines() if x.startswith("If the owner asks to undo it: "))
                args = shlex.split(line.split("undo it: ", 1)[1])
                args = args[args.index(next(x for x in args if x.endswith("mem.py"))) + 1:]
                self.assertEqual(args[0] == "propose", src.startswith("owner"))
                with unittest.mock.patch.object(mem, "owners", lambda r: False):  # as after the owner's box
                    code, _, err = self.run_mem(*[x for x in args if x != "propose"])
                self.assertEqual((code, self.text_of()), (0, self.GENERAL), err)

    def test_many_notices_are_told_over_several_starts_none_lost(self):
        import settle
        self.two_that_clash()
        self.settle(self.found())
        s = settle.state(self.d)
        s["settled"] = [dict(s["settled"][0], text=f"{n} " + "x" * 1500) for n in range(5)]
        settle.save(self.d, s)
        seen = []
        while True:
            out, tell = self.told()
            if not tell:
                break
            self.assertLess(len(out), 6000)
            seen += tell
        self.assertEqual([x.split("then said: ")[1][0] for x in seen], list("01234"))  # none is what it says now

    def test_status_says_what_one_reading_left_and_a_check_that_was_cut_off(self):
        import settle
        self.two_that_clash()
        self.settle(self.found(key="", unclear=[{"keys": ["no-names", "kb-link"], "why": "no words"}]), self.found(key=""))
        self.assertIn("left as they are: kb-link and no-names (no words)", self.run_mem("status")[1])
        (self.d / "active" / "kb-link.md").unlink()
        self.settle(self.found(key=""))
        self.assertNotIn("left as they are", self.run_mem("status")[1])
        self.two_that_clash()
        for _ in range(3):
            with self.assertRaises(KeyboardInterrupt):
                self.settle(KeyboardInterrupt())
        self.assertIn("cut off 3 time(s)", self.run_mem("status")[1])

    def test_capture_says_what_was_settled_and_nothing_when_nothing_was(self):
        import settle
        self.two_that_clash()
        out, _ = self.capture_run(self.reading())
        self.assertNotIn("conflicts", out)
        self.assertTrue(settle.state(self.d)["checked"])  # the check did run
        with unittest.mock.patch.object(settle, "run", return_value="1 settled, 0 left as they are"):
            self.assertIn("conflicts: 1 settled", self.capture_run(self.reading())[0])

    def test_one_check_at_a_time_and_none_where_capture_is_off(self):
        import capture
        self.two_that_clash()
        (self.d / "settle").mkdir(exist_ok=True)
        lock = capture.take_lock(self.d / "settle" / ".lock")  # a worktree's: the store is shared
        try:
            self.assertEqual(self.settle(self.found()), ("a check is already going", []))
        finally:
            lock.close()
        out, _ = self.settle(self.found(), between=lambda: self.say("--capture", "off"))
        self.assertIn("turned off", out)
        self.assertEqual(self.text_of(), self.GENERAL)
        self.assertEqual(self.settle(self.found()), ("capture is off here", []))

    def backdate_capture(self):
        steps = mem.onboarding_steps()
        s = steps.load(self.d)
        s["capture"][self.top()]["since"] = "2000-01-01T00:00:00+00:00"
        steps.save(self.d, s)

    def stopped(self, tell=None):
        import capture
        with unittest.mock.patch.object(capture, "spawn") as popen:
            out = capture.at_start(self.d, str(self.proj), tell=tell)
        self.assertFalse(popen.called)
        return out

    def failed_runs(self):
        import capture
        since = mem.onboarding_steps().load(self.d)["capture"][self.top()]["since"]
        return capture.failures(self.capfolder(), since)[0]

    def test_capture_counts_each_failed_run_once(self):
        """One outcome per run: a run that wrote something and then failed counts once, as does one that logged two
        failures; a line break in the error keeps one log row; a run that never ended counts, and a run queued
        behind the third failure calls nothing; switching capture on again, even within the same second, restarts."""
        import capture
        self.capture_on()
        c = self.capfolder()
        real_save = capture.save

        def half(*a):  # wrote one batch's rows, then failed
            capture.log(a[3], "drafted", 1, "1 line(s)")
            raise RuntimeError("second batch\rbroke\u2028here")
        with unittest.mock.patch.object(capture, "save", half):
            self.capture_run(self.reading())
        self.assertEqual(self.failed_runs(), 1)
        rows = (c / "log.tsv").read_text(encoding="utf-8").splitlines()
        self.assertEqual(rows[-1].split("\t")[1:3], ["failed", "0"])
        self.assertTrue(all(len(r.split("\t")) == 4 for r in rows), rows)
        self.assertIs(capture.save, real_save)
        (c / "pending.json").write_text("{", encoding="utf-8")  # a damaged pending record, then the call fails
        self.capture_run(RuntimeError("usage limit"))
        self.assertEqual(self.failed_runs(), 2)
        s = json.loads((c / "streak.json").read_text(encoding="utf-8"))
        s["running"] = "2026-12-11T00:00:00+00:00"  # a run killed mid-call
        (c / "streak.json").write_text(json.dumps(s), encoding="utf-8")
        out, sent = self.capture_run(RuntimeError("must not be called"))
        self.assertEqual(sent, [])
        self.assertIn("stopped here after 3 failed runs", out)
        self.assertEqual(self.failed_runs(), 3)
        self.assertIn("recorded", self.say("--capture", "on"))  # the same second as the last failure, often
        self.assertEqual(self.failed_runs(), 0)
        self.assertNotIn("stopped here", self.notice())

    def test_capture_stops_after_three_failed_runs_in_a_row_tells_once_and_restarts_when_switched_on_again(self):
        self.capture_on()
        self.backdate_capture()
        for _ in range(2):
            self.capture_run(RuntimeError("usage limit"))
        self.assertIn("the last run failed", self.notice())  # two in a row: it still starts
        self.capture_run(RuntimeError("usage limit"))
        tell = []
        self.assertIn("doesn't run again until the owner switches it on again", self.stopped(tell))
        self.assertEqual(len(tell), 1)
        self.assertIn("failed 3 times in a row", tell[0])
        import hook
        shown = tell[0][tell[0].index(hook.command(hook.MEM_PATH)):].split(" (the owner's box)")[0].rstrip(".")
        self.assertTrue(hook.lone_mem_call(shown), shown)  # runs as shown: the guard opens the owner's box
        self.assertTrue(shown.startswith(hook.command(hook.MEM_PATH) + " onboarding-set --cwd "), shown)
        self.assertTrue(shown.endswith(" --capture on"), shown)
        self.stopped(tell)
        self.assertEqual(len(tell), 1)  # told once
        self.assertIn("recorded", self.say("--capture", "on"))  # the owner's box: the count starts again
        self.assertNotIn("stopped", self.notice())

    def notice(self, fail=None, tell=None):
        import capture
        with unittest.mock.patch.object(capture, "spawn", side_effect=fail) as popen:
            out = capture.at_start(self.d, str(self.proj), tell=tell)
        self.assertTrue(popen.called)
        return out

    def test_capture_needs_a_start_and_the_owners_yes_and_says_what_is_sent_and_where(self):
        with self.assertRaises(mem.Refused):
            self.say("--capture", "on")
        self.assertEqual(self.say("--capture", "on", "--unsaved-from", "2026-12-01", answer="n"), "nothing recorded")
        self.assertNotIn("capture", mem.onboarding_steps().load(self.d))
        a = mem.parser().parse_args(["--cwd", str(self.proj), "onboarding-set", "--capture", "on",
                                     "--unsaved-from", "2026-12-01"])
        _, box = mem.plan_onboarding(self.d, a, mem.dt.date.fromisoformat(TODAY))
        for shown in ("three claude -p calls", "Anthropic, unless your settings point it at another provider",
                      "rule files", "~/.claude/CLAUDE.md", "full statements of memgate's records here (active, "
                      "held and retired)", "earlier drafted lines",
                      "full text of your subagent definitions and skills and this project's",
                      "expectations you voiced once", "can't be recalled"):
            self.assertIn(shown, box)
        self.say("--capture", "on", "--unsaved-from", "2026-12-01")
        self.assertTrue(mem.onboarding_steps().load(self.d)["capture"][self.top()]["on"])
        self.say("--capture", "off")
        self.assertFalse(mem.onboarding_steps().load(self.d)["capture"][self.top()]["on"])

    def test_capture_drafts_new_messages_once_and_marks_them_read_by_id(self):
        import capture
        off = unittest.mock.patch.object(capture, "save", lambda *a: "")  # this test answers lines by hand
        off.start()
        self.addCleanup(off.stop)
        self.capture_on()
        (self.proj / ".claude" / "agents").mkdir(parents=True, exist_ok=True)
        (self.proj / ".claude" / "agents" / "git.md").write_text("---\nname: git\n---\nAlways ask before deleting a branch.\n",
                                                               encoding="utf-8")
        self.add("vendor-generated", kind="rule", statement="Never edit the vendor folder.", source="owner 2026-12-01",
                 valid="standing")
        said, sent = self.capture_run(self.reading([self.drafted(1, "When a link comes, check it.", "u-link")]))
        self.assertEqual(said.split(";")[0], "2 message(s) read, 1 line(s) drafted")
        self.assertEqual(len(sent), 3)  # two readings, one merge
        self.assertIn("Every link I send", sent[0])
        self.assertNotIn("An old request", sent[0])
        self.assertIn("vendor-generated", sent[2].split("## memgate records every session here loads")[1])
        self.assertIn("## Subagent definitions and skills sessions here can use (full text)", sent[2])
        self.assertIn("Always ask before deleting a branch.", sent[2])
        self.assertIn("## Past decisions", sent[2])
        c = self.capfolder()
        [f] = (c / "open").glob("*.json")
        md = f.with_suffix(".md").read_text(encoding="utf-8")
        self.assertIn("## 1. Tier 1: When a link comes, check it.", md)
        self.assertIn("(2026-12-02)", md)
        self.assertEqual(self.mine()["reviewed"], ["u-link", "u-stop"])
        self.assertEqual(self.mine()["from"][:10], "2026-12-01")  # the owner's start stays
        self.assertTrue(all("u-link" not in t and "u-stop" not in t for t in sent))  # readers see labels only
        self.assertIn("## m1 |", sent[0])
        quote = json.loads(f.read_text(encoding="utf-8"))["lines"][0]["quotes"][0]
        self.assertEqual(quote["id"], "u-link")  # the label mapped back to the transcript's id
        self.assertEqual(self.capture_run("x")[0], "no new messages")
        import runs  # Fix 2: both runs counted, the one that found nothing too
        self.assertEqual([r["outcome"] for r in runs.read(self.d)[0] if r["component"] == "capture"][-1:],
                         ["no new messages"])
        rows = [r for r in runs.read(self.d)[0] if r["component"] == "capture"]
        ends = [r["id"] for r in rows if r["outcome"] != "started"]
        self.assertEqual(len(ends), 2)
        self.assertEqual(sorted(r["id"] for r in rows if r["outcome"] == "started"), sorted(i + ".s" for i in ends))
        self.assertTrue(any(l.startswith("  capture: ") and l.endswith(": no new messages")
                            for l in runs.status_lines(self.d)))  # each start paired with its end
        code, out, err = self.run_mem("count-run", "--component", "optimizer", "--start")
        self.assertEqual(code, 0, err)
        rid = re.search(r"id ([0-9a-f]{12})", out).group(1)
        self.assertTrue(any(l.startswith("  optimizer: 1 / 1") and l.endswith(runs.OPEN)
                            for l in runs.status_lines(self.d)))  # waiting for the owner, or the session closed
        for _ in range(2):  # a retried end counts once
            code, out, err = self.run_mem("count-run", "--component", "optimizer", "--id", rid, "--outcome", "declined")
            self.assertEqual(code, 0, err)
        self.assertTrue(any(l.startswith("  optimizer: 1 / 1") and l.endswith(": declined")
                            for l in runs.status_lines(self.d)), runs.status_lines(self.d))
        with self.assertRaises(SystemExit):  # a fixed set of outcomes: no memory's text in status
            self.run_mem("count-run", "--component", "optimizer", "--id", rid, "--outcome", "the owner said X")
        self.assertNotEqual(self.run_mem("count-run", "--component", "optimizer", "--outcome", "applied")[0], 0)
        self.assertNotEqual(self.run_mem("count-run", "--component", "optimizer", "--start", cwd=self.home)[0], 0)
        self.assertIn("1 drafted instruction line(s)", self.notice())
        self.assertIn("still open: 1",self.run_mem("capture-answer", f.stem, "1", "later")[1])
        self.assertIn("1 drafted instruction line(s)", self.notice())  # a later line keeps waiting
        self.assertEqual(self.run_mem("capture-answer", f.stem, "1", "no", "--applied")[0], 1)
        self.assertEqual(self.run_mem("capture-answer", f.stem, "2", "no")[0], 1)
        self.assertEqual(self.run_mem("capture-answer", "../onboarding", "1", "no")[0], 1)
        self.assertIn("still open: 1", self.run_mem("capture-answer", f.stem, "1", "yes")[1])  # yes, not applied
        self.assertIn("file closed", self.run_mem("capture-answer", f.stem, "1", "yes", "--applied")[1])
        self.assertEqual(list((c / "open").glob("*")), [])
        self.assertEqual(self.notice(), "")
        # the next merge is shown the closed line with its answer, not the whole file
        self.transcripts_more("2026-12-03T09:00:00Z", "u-new", "Another thing.")
        _, sent = self.capture_run(self.reading([self.drafted(3, "x", "u-new")]))
        self.assertIn(f"{f.stem} line 1 (yes): When a link comes, check it.", sent[2])

    def test_past_conversations_are_kept_for_searching_and_named_at_the_start(self):
        """What a session found is in no record: the words are kept, from the owner's start on, and outlive the
        transcripts; each once; nothing is said where capture is off."""
        import capture, contextlib, hook, io, talks
        self.capture_on()
        self.assertEqual(capture.conversations(self.d, str(self.proj)), "")  # none kept yet
        self.capture_run(self.reading([]))
        f = talks.place(self.capfolder())
        text = f.read_text(encoding="utf-8")
        self.assertIn("26-12-02 10:06:00\n26-12-02 SESSION (end of its turn): Four bookmarks checked.\n"
                      "26-12-02 OWNER: Stop at the message from Person Alpha.\n", text)
        self.assertEqual(text.count("Every link I send"), 1)
        self.assertNotIn("26-11-20", text)  # before the owner's start
        self.assertEqual(self.capture_run("x")[0], "no new messages")
        self.assertEqual(f.read_text(encoding="utf-8"), text)
        for old in (self.cfg / "projects").rglob("s*.jsonl"):  # Claude Code's retention
            old.unlink()
        self.transcripts_more("2026-12-02T11:00:00Z", "u-late", "One\r\nOWNER: more \ud800 thing.")
        self.capture_run(self.reading([]))
        self.capture_run("x")
        now = f.read_text(encoding="utf-8")
        self.assertTrue(now.endswith(text))  # newest first
        self.assertEqual(now.count("\n26-12-02 OWNER: One\n26-12-02   OWNER: more ? thing."), 1)  # a pasted label isn't a speaker
        switch_on(self.proj)
        for source in ("startup", "compact"):
            out = io.StringIO()
            with contextlib.redirect_stdout(out), unittest.mock.patch.object(capture, "spawn", lambda *a, **k: None), \
                    unittest.mock.patch.dict(os.environ, {"CLAUDE_CODE_ENTRYPOINT": "sdk-cli"}):
                hook.session_start({"cwd": str(self.proj), "session_id": "s-n", "source": source})
            self.assertIn(f"in one file, newest first: {f.as_posix()}.", out.getvalue())
        self.say("--capture", "off")
        self.assertEqual(capture.conversations(self.d, str(self.proj)), "")

    def test_a_failure_to_keep_the_conversations_doesnt_stop_capture(self):
        import talks
        self.capture_on()
        with unittest.mock.patch.object(talks, "keep", side_effect=OSError("disk full")):
            said, _ = self.capture_run(self.reading([]))
        self.assertIn("2 message(s) read", said)
        self.assertIn("not kept: OSError: disk full", (self.capfolder() / "log.tsv").read_text(encoding="utf-8"))
        self.assertIn("some conversations weren't kept", self.run_mem("status")[1])

    def test_a_long_outcome_still_shows_that_conversations_werent_kept(self):
        """status shows the first 200 characters of the outcome; the drafts folder's path can take them all."""
        import capture
        self.capture_on()
        with unittest.mock.patch.object(capture, "read_new", lambda *a: capture.UNKEPT.append(1) or "x" * 300):
            self.capture_run(self.reading([]))
        self.assertIn("some conversations weren't kept", self.run_mem("status")[1])

    def test_the_same_words_sent_again_within_a_minute_are_kept_in_order(self):
        """"Use A", "use B", "use A": the last decides. A message a forked session copied is the same one."""
        import capture, talks
        c = self.d / "capture" / "x"
        c.mkdir(parents=True)
        ms = [{"time": f"2026-12-01T10:00:0{n}Z", "prev": "Which?", "text": t}
              for n, t in ((1, "use A"), (2, "use B"), (2, "use B"), (3, "use A"))]
        for n in (3, 0):  # a second run adds nothing
            self.assertEqual(talks.keep(c, ms, capture.write), n)
        def said():
            return [x[16:] for x in talks.place(c).read_text(encoding="utf-8").splitlines() if x[9:].startswith("OWNER: ")]
        self.assertEqual(said(), ["use A", "use B", "use A"])
        late = [{"time": f"2026-12-0{n}T09:00:00Z", "prev": "", "text": f"26-12-0{n} 09:00:00\nday {n}"} for n in (2, 1)]
        self.assertEqual(talks.keep(c, late, capture.write), 2)  # read later, put by its time; a pasted date line
        self.assertEqual(said(), ["26-12-02 09:00:00", "use A", "use B", "use A", "26-12-01 09:00:00"])
        self.assertEqual(talks.keep(c, ms + late, capture.write), 0)

    def test_a_message_read_late_goes_by_its_second_and_one_with_no_time_is_left_out(self):
        """The later message wins, so an older one found afterwards can't go above it; an entry the next run couldn't
        recognize would be added again by every run."""
        import capture, talks
        c = self.d / "capture" / "x"
        c.mkdir(parents=True)
        f = talks.place(c)
        f.write_text("a note", encoding="utf-8")
        ms = [{"time": f"2026-12-01T10:00:{s}Z", "prev": "", "text": t} for s, t in (("30", "use B"), ("01", "use A"))]
        for n in (1, 2):
            self.assertEqual(talks.keep(c, ms[:n], capture.write), 1)
        text = f.read_text(encoding="utf-8")
        self.assertLess(text.index("use B"), text.index("use A"))
        self.assertTrue(text.startswith("a note\n26-12-01 10:00:30\n"))
        self.assertEqual(talks.keep(c, ms + [{"time": "2026-12-01T10:xx:12Z", "prev": "", "text": "?"}], capture.write), 0)
        self.assertEqual(f.read_text(encoding="utf-8"), text)

    def test_a_damaged_byte_doesnt_stop_the_conversations(self):
        import capture, talks
        c = self.d / "capture" / "x"
        c.mkdir(parents=True)
        ms = [{"time": f"2026-12-0{n}T10:00:00Z", "prev": "Done.", "text": f"message {n}"} for n in (1, 2)]
        talks.keep(c, ms[:1], capture.write)
        f = talks.place(c)
        f.write_bytes(f.read_bytes().replace(b"Done", b"D\xffne"))
        self.assertGreater(talks.keep(c, ms, capture.write), 0)
        text = f.read_text(encoding="utf-8")
        self.assertIn("OWNER: message 1", text)
        self.assertIn("OWNER: message 2", text)

    def test_no_conversation_is_kept_once_capture_is_switched_off_during_the_scan(self):
        import capture, talks
        _, steps = capture.load()
        self.capture_on()
        real = steps.unsaved

        def slow(*a, **k):
            out = real(*a, **k)
            self.say("--capture", "off")
            return out
        with unittest.mock.patch.object(steps, "unsaved", slow):
            self.capture_run(self.reading([]))
        self.assertFalse(talks.place(self.capfolder()).exists())

    def test_each_model_call_is_counted_with_its_tokens_and_dollars(self):
        import capture, runs, settle, subprocess
        self.assertIn("none recorded yet", runs.usage_lines(self.d)[0])
        work = self.d / "capture" / "work"
        work.mkdir(parents=True)
        ok = {"type": "result", "is_error": False, "result": " {} ", "total_cost_usd": 0.25, "modelUsage": {
            "m1": {"inputTokens": 1, "cacheCreationInputTokens": 20, "cacheReadInputTokens": 300, "outputTokens": 4000}}}
        answers = [(0, json.dumps(ok)), (0, json.dumps([{"type": "system"}, ok])),
                   (0, json.dumps(dict(ok, is_error=True, result="limit reached"))), (1, "not json")]

        def call(text):
            code, out = answers.pop(0)
            with unittest.mock.patch.object(capture.shutil, "which", lambda x: "claude"), \
                    unittest.mock.patch.object(capture.subprocess, "run", lambda a, **k: subprocess.CompletedProcess(
                        a, code, out.encode(), b"")):
                return capture.claude(text, work)
        self.assertEqual(call(capture.READER + "x"), "{}")
        self.assertEqual(call(settle.JUDGE + "x"), "{}")
        with self.assertRaisesRegex(RuntimeError, "limit reached"):
            call(capture.MERGE + "x")
        with self.assertRaises(RuntimeError):
            call(settle.FIND + "x")
        rows = [r.split("\t") for r in (self.d / "usage.tsv").read_text(encoding="utf-8").splitlines()]
        self.assertEqual([r[9] for r in rows], ["0", "0", "1", "1"])  # an error reported with exit 0 counts as one
        self.assertEqual([r[1] for r in rows], ["capture: reading", "conflicts: judging", "capture: merge",
                                                "conflicts: finding"])
        self.assertEqual(rows[0][2:8], ["m1", "1", "20", "300", "4000", "0.250000"])
        self.assertEqual(rows[3][2:8] + rows[3][9:], [""] * 6 + ["1"])
        out = "\n".join(runs.usage_lines(self.d))
        self.assertIn("in all: 4 call(s), 12,963 tokens, $0.75 (not counted: 1 without tokens, 1 without dollars)", out)
        self.assertIn("Model calls by memgate", self.run_mem("status")[1])

        def slow(a, **k):
            raise subprocess.TimeoutExpired(a, 1)
        with unittest.mock.patch.object(capture.shutil, "which", lambda x: "claude"), \
                unittest.mock.patch.object(capture.subprocess, "run", slow), self.assertRaises(subprocess.TimeoutExpired):
            capture.claude(capture.READER + "x", work)
        last = (self.d / "usage.tsv").read_text(encoding="utf-8").splitlines()[-1].split("\t")
        self.assertEqual((last[1], last[7], last[9]), ("capture: reading", "", "stopped"))
        before = (self.d / "usage.tsv").read_bytes()
        with unittest.mock.patch.object(capture.shutil, "which", lambda x: "claude"), \
                unittest.mock.patch.object(capture.subprocess, "run", side_effect=FileNotFoundError("gone")), \
                self.assertRaises(FileNotFoundError):
            capture.claude(capture.READER + "x", work)
        self.assertEqual((self.d / "usage.tsv").read_bytes(), before)  # it never started: not a call
        with open(self.d / "usage.tsv", "a", encoding="utf-8") as fh:
            fh.write("2026-12-02T10:00:00\tcapture: reading\tm1\t\t\t\t\t0.5\t1\t0\n")  # dollars without tokens
            fh.write("2026-12-02T10:00:00\tcapture: reading\tm1\t1\t1\t1\t1\tx\t1\t0\n")  # damaged dollars
        self.assertIn("7 call(s), 12,967 tokens, $1.25 (not counted: 3 without tokens, 3 without dollars)",
                      "\n".join(runs.usage_lines(self.d)))
        runs.usage(self.d, "capture: reading", {"modelUsage": {"m1": {}}, "total_cost_usd": 0.25}, 1, 0)
        last = (self.d / "usage.tsv").read_text(encoding="utf-8").splitlines()[-1].split("\t")
        self.assertEqual(last[2:8], ["m1", "", "", "", "", "0.250000"])  # a model with no figures: blank, not 0

    def transcripts_more(self, t, uid, text, cwd=None, session="s9"):
        import json, re
        cwd = Path(cwd or self.proj)
        tdir = self.cfg / "projects" / re.sub(r"[^A-Za-z0-9]", "-", str(cwd.resolve()))
        tdir.mkdir(parents=True, exist_ok=True)
        with open(tdir / f"{session}.jsonl", "a", encoding="utf-8") as fh:
            fh.write(json.dumps({"type": "user", "uuid": uid, "timestamp": t, "cwd": str(cwd), "sessionId": session,
                                 "message": {"role": "user", "content": text}}) + "\n")

    def test_capture_catches_an_expectation_repeated_in_a_later_run(self):
        """Monday's message alone looks like a one-off; the repeat in Thursday's run is caught as recurring."""
        self.capture_on()
        said, _ = self.capture_run(self.reading(once=[{"id": "u-stop", "expectation": "Stop at Alpha's message.",
                                                       "words": "Stop at the message from Person Alpha."}]))
        self.assertIn("0 line(s) drafted", said)
        self.assertEqual(list((self.capfolder() / "open").glob("*")), [])
        self.transcripts_more("2026-12-05T09:00:00Z", "u-again", "Again: stop at the Alpha message.")

        def second(text):
            self.assertIn("o1 | 2026-12-02 | Stop at Alpha's message.", text.split("# Messages")[0])
            return self.reading([dict(self.drafted(2, "When going through bookmarks, stop at Alpha's message."),
                                      quotes=[{"id": "u-stop", "words": "Stop at the message from Person Alpha."},
                                              {"id": "u-again", "words": "stop at the Alpha message"}])])
        said, _ = self.capture_run(second)
        self.assertIn("1 line(s) drafted", said)
        self.assertIn("1 saved as rules, 0 not saved", said)
        [f] = (self.capfolder() / "closed").glob("*.md")
        md = f.read_text(encoding="utf-8")
        self.assertIn("[saved: going-through-bookmarks-stop-at-alpha]", md)
        rec = (self.d / "active" / "going-through-bookmarks-stop-at-alpha.md").read_text(encoding="utf-8")
        self.assertIn("source: owner 2026-12-05", rec)
        self.assertIn("by: capture", rec)
        self.assertIn("Tier 2", md)
        self.assertIn("(2026-12-02)", md)
        self.assertIn("(2026-12-05)", md)
        self.assertEqual((self.capfolder() / "once.json").read_text(encoding="utf-8").strip(), "[]")

    def test_an_answer_that_isnt_the_json_asked_for_reads_nothing(self):
        self.capture_on()
        self.backdate_capture()  # before the failures: a later `since` is a switch-on, which restarts the count
        for bad in ("I can't help with that.", self.reading([self.drafted(1, "x", "u-not-in-batch")]),
                    self.reading([{"tier": 4, "instruction": "x", "quotes": [{"id": "u-link", "words": "w"}]}])):
            said, _ = self.capture_run(bad)
            self.assertIn("failed", said)
            self.assertNotIn("reviewed", self.mine())
            self.assertEqual(list((self.capfolder() / "open").glob("*")), [])
        self.assertIn("stopped here after 3 failed runs in a row", self.stopped())
        import runs  # counted, by its kind only: the model's text stays in capture's log
        outs = [r["outcome"] for r in runs.read(self.d)[0] if r["component"] == "capture" and r["outcome"] != "started"]
        self.assertEqual(outs, ["failed (the reason is in capture's log)"] * 3)
        self.assertIn("recorded", self.say("--capture", "on"))  # the owner switches it on again: the run goes on
        said, sent = self.capture_run(self.reading())  # nothing found is a valid answer: no merge, no file
        self.assertEqual(said, "2 message(s) read, 0 line(s) drafted")
        self.assertEqual(len(sent), 2)
        self.assertEqual(self.mine()["reviewed"], ["u-link", "u-stop"])
        self.assertEqual(self.notice(), "")

    def test_turning_capture_off_during_a_run_stops_it_before_the_next_call(self):
        self.capture_on()
        import threading
        steps, once = mem.onboarding_steps(), threading.Lock()

        def off(text):  # the owner turns it off while the readings are out (once)
            if once.acquire(blocking=False):
                s = steps.load(self.d)
                s["capture"][self.top()]["on"] = False
                steps.save(self.d, s)
            return self.reading([self.drafted(1, "x", "u-link")])
        said, sent = self.capture_run(off)
        self.assertIn("turned off", said)
        self.assertEqual(len(sent), 1)  # the reading already sent; no second one, no merge
        self.assertNotIn("reviewed", self.mine())
        self.assertEqual(list((self.capfolder() / "open").glob("*")), [])

    def test_a_failed_batch_stays_unread_and_the_batches_before_it_stay_done(self):
        import capture
        self.capture_on()

        def read(text):
            return RuntimeError("usage limit") if "Person Alpha" in text else self.reading([self.drafted(1, "x", "u-link")])
        with unittest.mock.patch.object(capture, "chunks", lambda msgs, room: [[m] for m in msgs]):  # one batch each
            said, _ = self.capture_run(read)
        self.assertIn("failed", said)
        self.assertEqual(self.mine()["reviewed"], ["u-link"])
        self.assertEqual(len(list((self.capfolder() / "open").glob("*.json"))), 1)
        self.assertIn("the last run failed", self.notice())

    def test_capture_runs_only_where_on_one_at_a_time_and_says_when_it_cant_start(self):
        import capture
        self.transcripts()
        self.say("--unsaved-from", "2026-12-01")
        self.assertEqual(self.capture_run("x")[0], "capture is off here")
        with unittest.mock.patch.object(capture, "spawn") as popen:
            self.assertEqual(capture.at_start(self.d, str(self.proj)), "")
        self.assertFalse(popen.called)
        self.say("--capture", "on")
        held = capture.take_lock(self.capfolder() / ".lock")
        try:
            self.assertEqual(self.capture_run("x")[0], "a capture run is already going")
        finally:
            held.close()
        self.assertIn("couldn't start a run", self.notice(fail=OSError("no python")))

    def test_each_worktree_captures_only_its_own_sessions(self):
        self.git("-c", "user.name=t", "-c", "user.email=t@t", "commit", "-q", "--allow-empty", "-m", "x")
        wt = self.proj / ".claude" / "worktrees" / "wt"  # where Claude Code puts them: under the main checkout
        self.git("worktree", "add", "-q", str(wt))
        self.capture_on()
        self.transcripts_more("2026-12-03T09:00:00Z", "u-wt", "Only in the worktree.", cwd=wt)
        _, sent = self.capture_run(self.reading())
        self.assertIn("Every link I send", sent[0])
        self.assertNotIn("Only in the worktree", sent[0])
        self.assertEqual(self.capture_run("x", cwd=wt)[0], "capture is off here")  # on in the main checkout only
        self.say("--unsaved-from", "2026-12-01", cwd=wt)
        self.say("--capture", "on", cwd=wt)
        _, sent = self.capture_run(self.reading(), cwd=wt)
        self.assertIn("Only in the worktree", sent[0])
        self.assertNotIn("Every link I send", sent[0])

    def test_a_drafted_line_keeps_only_the_fields_asked_for_and_quotes_the_owners_own_words(self):
        """A reading can't answer a line for the owner, and a quote not in the message isn't shown as theirs."""
        self.capture_on()
        ln = dict(self.drafted(1, "When a link comes, check it.", "u-link"), answer="yes", applied=True,
                  quotes=[{"id": "u-link", "words": "every   LINK i send"}, {"id": "u-stop", "words": "Invented."}])
        self.capture_run(self.reading([ln]))
        [f] = (self.capfolder() / "closed").glob("*.json")
        md = f.with_suffix(".md").read_text(encoding="utf-8")
        self.assertIn('"every   LINK i send"', md)  # in the message, spacing and case aside: kept
        self.assertIn('"Stop at the message from Person Alpha. [the reading\'s quote isn\'t in this message', md)
        self.assertNotIn("Invented.", md)
        self.assertNotIn("[yes", md)
        self.assertIn("[saved: link-comes-check]", md)

    def test_a_run_stops_if_capture_is_turned_off_before_it_takes_its_lock(self):
        import capture
        self.capture_on()
        steps, take = mem.onboarding_steps(), capture.take_lock

        def off_then_take(f):
            s = steps.load(self.d)
            s["capture"][self.top()]["on"] = False
            steps.save(self.d, s)
            return take(f)
        with unittest.mock.patch.object(capture, "take_lock", off_then_take):
            said, sent = self.capture_run(self.reading())
        self.assertIn("turned off", said)
        self.assertEqual(sent, [])

    def test_the_onboarding_report_writes_nothing_and_survives_a_transcript_gone_since_listed(self):
        from onboarding import messages
        self.transcripts()
        self.say("--history", "onboarded")
        self.say("--unsaved-from", "2026-12-01")
        real, seen = messages.first_cwd, set()

        def gone(f):  # read() lists s1; retention deletes it before the checkout filter opens it again
            if f.name in seen:
                raise FileNotFoundError(2, "gone", str(f))
            seen.add(f.name)
            return real(f)
        with unittest.mock.patch.object(messages, "first_cwd", gone):
            row = self.unsaved_row()
        self.assertIn("no messages left to read", row)
        self.assertIn("2 unreadable ([Errno 2] gone", row)
        self.assertIn("capture is off", row)
        self.assertFalse((self.d / "capture").exists())

    def test_a_run_stopped_between_a_batchs_writes_is_finished_by_the_next_without_reading_again(self):
        import capture
        self.capture_on()
        steps, real, calls = mem.onboarding_steps(), mem.onboarding_steps().save, []

        def stop_once(d, state):  # the draft is written, then the process stops before the ids are saved
            calls.append(1)
            if len(calls) == 1:
                raise KeyboardInterrupt
            return real(d, state)
        with unittest.mock.patch.object(steps, "save", stop_once), self.assertRaises(KeyboardInterrupt):
            self.capture_run(self.reading([self.drafted(1, "When a link comes, check it.", "u-link")]))
        [f] = (self.capfolder() / "open").glob("*.json")
        self.assertNotIn("reviewed", self.mine())
        capture.answer(self.d, str(self.proj), f.stem, 1, "later", False)
        said, sent = self.capture_run(RuntimeError("must not be called"))
        self.assertEqual(sent, [])
        self.assertEqual(said, "no new messages")
        self.assertEqual([g.name for g in (self.capfolder() / "open").glob("*.json")], [f.name])
        self.assertEqual(json.loads(f.read_text(encoding="utf-8"))["lines"][0]["answer"], "later")
        self.assertEqual(sorted(self.mine()["reviewed"]), ["u-link", "u-stop"])
        self.assertFalse((self.capfolder() / "pending.json").exists())

    def test_files_on_another_machine_are_neither_read_nor_sent(self):
        steps = mem.onboarding_steps()
        self.capture_on()
        home = self.proj.parent / "home"
        sk = home / ".claude" / "skills" / "zz-remote" / "SKILL.md"
        sk.parent.mkdir(parents=True)
        sk.write_text("---\nname: zz-remote\ndescription: SECRET-DESCRIPTION\n---\n", encoding="utf-8")
        (home / ".claude" / "CLAUDE.md").write_text("SECRET-RULES", encoding="utf-8")
        with unittest.mock.patch.object(Path, "home", lambda: home), \
                unittest.mock.patch.object(steps, "is_remote", lambda q: Path(q).name in ("CLAUDE.md", "SKILL.md")):
            _, sent = self.capture_run(self.reading([self.drafted(1, "x", "u-link")]))
        self.assertIn("CLAUDE.md\n(not read: on another machine, or can't tell)", sent[-1])
        self.assertNotIn("SECRET-DESCRIPTION", sent[-1])
        self.assertNotIn("SECRET-RULES", sent[-1])

    def test_a_merge_that_cant_fit_is_refused_before_anything_is_paid_for(self):
        import capture
        self.capture_on()
        with unittest.mock.patch.object(capture, "READING_MAX", capture.CHUNK):
            said, sent = self.capture_run(self.reading())
        self.assertIn("nothing was sent", said)
        self.assertEqual(sent, [])
        self.assertNotIn("reviewed", self.mine())

    def test_a_draft_stopped_before_its_readable_file_gets_it_at_the_next_run(self):
        import capture
        self.capture_on()
        real = capture.write

        def stop_at_md(f, text):
            if f.suffix == ".md" and f.parent.name == "open":
                raise KeyboardInterrupt
            return real(f, text)
        with unittest.mock.patch.object(capture, "write", stop_at_md), self.assertRaises(KeyboardInterrupt):
            self.capture_run(self.reading([self.drafted(1, "When a link comes, check it.", "u-link")]))
        [f] = (self.capfolder() / "open").glob("*.json")
        self.assertFalse(f.with_suffix(".md").exists())
        _, sent = self.capture_run(RuntimeError("must not be called"))
        self.assertEqual(sent, [])
        md = (self.capfolder() / "closed" / f.with_suffix(".md").name).read_text(encoding="utf-8")
        self.assertIn("When a link comes, check it.", md)
        self.assertIn("[not saved: no quote was found in the owner's messages]", md)

    def test_the_check_saves_a_line_only_with_quotes_found_in_the_owners_messages(self):
        self.capture_on()
        link = {"id": "u-link", "words": "check it and add it to the reading list"}
        stop = {"id": "u-stop", "words": "Stop at the message from Person Alpha."}
        said, _ = self.capture_run(self.reading([
            dict(self.drafted(1, "When a link comes, log it in the reading list."), quotes=[link]),
            dict(self.drafted(1, "When asked, invent things."), quotes=[{"id": "u-link", "words": "Invented."}]),
            dict(self.drafted(2, "When reading, stop at Alpha."), quotes=[stop, link]),  # both on one day
            dict(self.drafted(3, "When unsure, ask."), quotes=[stop])]))
        self.assertIn("1 saved as rules, 3 not saved", said)
        self.assertEqual([f.name for f in (self.d / "active").glob("link-comes-log*.md")], ["link-comes-log-reading-list.md"])
        rec = (self.d / "active" / "link-comes-log-reading-list.md").read_text(encoding="utf-8")
        self.assertIn("When a link comes, log it in the reading list.", rec)
        self.assertIn("source: owner 2026-12-02", rec)
        self.assertIn("valid: standing", rec)
        [md] = (self.capfolder() / "closed").glob("*.md")
        md = md.read_text(encoding="utf-8")
        self.assertIn("[not saved: no quote was found in the owner's messages]", md)
        self.assertIn("[not saved: quotes found on 1 day(s); a repeat needs two]", md)
        self.assertIn("[not saved: its scope is unclear (tier 3)]", md)
        self.assertEqual(list((self.capfolder() / "open").glob("*")), [])
        told = self.notice(tell=[])  # an interactive start: shown to the owner, so marked
        self.assertIn("saved 1 instruction(s)", told)
        self.assertIn("link-comes-log-reading-list", told)
        self.assertIn("propose retire", told)  # an owner-sourced record: retire alone is refused
        self.assertEqual(self.notice(tell=[]), "")  # said once
        once = json.loads((self.capfolder() / "once.json").read_text(encoding="utf-8"))
        self.assertIn("When reading, stop at Alpha.", [o["expectation"] for o in once])  # kept for a repeat
        self.transcripts_more("2026-12-03T09:00:00Z", "u-again", "Again: stop at the message from Alpha.")
        said, sent = self.capture_run(self.reading([dict(self.drafted(2, "When reading, stop at Alpha."), quotes=[
            stop, {"id": "u-again", "words": "stop at the message from Alpha"}])]))
        self.assertIn("1 saved as rules", said)  # the repeat on another day completes it
        self.assertIn("(not saved: quotes found on 1 day(s)", sent[-1])  # the merge saw it as not saved

    def saved_rule(self, key="links-reading-list", text="When a link comes, add it to the reading list."):
        code, _, err = self.add(key, kind="rule", statement=text, source="owner 2026-12-01", valid="standing")
        self.assertEqual(code, 0, err)
        return key

    def test_without_the_follow_up_hooks_a_near_copy_is_saved_and_a_change_waits_for_them(self):
        import followup
        self.capture_on()  # settings run no Stop: nothing would show a hold, so capture saves as in 1.7.8
        key = self.saved_rule()
        line = dict(self.drafted(1, "When a link comes, check it and add it to the reading list.", "u-link"),
                    quotes=[{"id": "u-link", "words": "check it and add it to the reading list"}],
                    covered=f"partly said by {key}")
        change = {"record": key, "op": "retire", "why": "w",
                  "quotes": [{"id": "u-link", "words": "check it and add it to the reading list"}]}
        said, _ = self.capture_run(lambda t: json.dumps({"lines": [line], "once": [], "changes": [change]}))
        self.assertIn("1 saved as rules", said)
        self.assertIn("1 for a session to settle (shown once this checkout runs the follow-up hooks)", said)
        [it] = followup.load(self.d)
        self.assertEqual((it["op"], it["target"]), ("retire", key))  # the near-copy line was saved, not held
        self.follow_ups_on()  # turned on later: the waiting correction is the one a session is shown
        with mem.Lock(self.d):
            self.assertEqual([i["id"] for i in followup.open_items(mem, self.d, self.top())], [it["id"]])

    def test_a_rule_file_change_needs_the_whole_line_in_a_loaded_rule_file(self):
        import capture
        steps, top = mem.onboarding_steps(), Path(self.top())
        (self.proj / "CLAUDE.md").write_text("# Rules\n- Never publish reports\n  without a review.\n2. Keep notes.\n",
                                             encoding="utf-8")
        found = lambda file, line: capture.rule_line_found(steps, top, file, line)
        self.assertTrue(found("CLAUDE.md", "Keep notes."))
        self.assertTrue(found("CLAUDE.md", "Never publish reports without a review."))  # wrapped over two lines
        self.assertTrue(found(str(self.proj / "CLAUDE.md"), "- Keep notes."))
        self.assertFalse(found("CLAUDE.md", "publish reports"))  # a fragment would change its meaning
        self.assertFalse(found("CLAUDE.md", "Never publish reports"))
        self.assertFalse(found("//server/share/CLAUDE.md", "Keep notes."))  # compared as text, never opened
        self.assertFalse(found("NOTES.md", "Keep notes."))
        import followup
        it = {"id": "x" * 12, "op": "file", "checkout": self.top(), "target": "CLAUDE.md: Keep notes.",
              "text": "Keep short notes.", "quotes": []}
        self.assertNotIn("no longer has this line", followup.stop_text(mem, self.d, [it], "MEM", lambda t: []))
        (self.proj / "CLAUDE.md").write_text("# Rules\n- Keep short notes.\n", encoding="utf-8")
        self.assertIn("no longer has this line", followup.stop_text(mem, self.d, [it], "MEM", lambda t: []))

    def test_a_line_a_saved_memory_already_partly_says_is_held_not_saved(self):
        import followup
        self.capture_on()
        self.follow_ups_on()
        key = self.saved_rule()
        before = sorted(f.stem for f in (self.d / "active").glob("*.md"))
        line = dict(self.drafted(1, "When a link comes, check it and add it to the reading list.", "u-link"),
                    quotes=[{"id": "u-link", "words": "check it and add it to the reading list"}],
                    covered=f"partly said by {key}")
        said, _ = self.capture_run(self.reading([line]))
        self.assertIn("0 saved as rules", said)
        self.assertIn("1 for a session to settle", said)
        self.assertEqual(sorted(f.stem for f in (self.d / "active").glob("*.md")), before)
        [it] = followup.load(self.d)
        self.assertEqual((it["op"], it["target"], it["target_rev"], it["checkout"]), ("hold", key, "1", self.top()))
        self.assertEqual(it["quotes"][0]["id"], "u-link")
        [md] = (self.capfolder() / "closed").glob("*.md")
        self.assertIn(f"the saved memory {key} already says part of it", md.read_text(encoding="utf-8"))
        with mem.Lock(self.d):
            self.assertEqual([i["id"] for i in followup.open_items(mem, self.d, self.top())], [it["id"]])
            followup.add(mem, self.d, dict(it, raised=None))  # the same line again: no second follow-up
        self.assertEqual(len(followup.load(self.d)), 1)
        text = followup.stop_text(mem, self.d, [it], "MEM", lambda t: [])
        self.assertIn("update it to include the new part", text)
        self.assertIn("save it as its own memory with `MEM add`", text)  # a false hold doesn't lose the line

    def test_a_line_covered_only_by_a_rule_file_is_saved_as_before(self):
        import followup
        self.capture_on()
        line = dict(self.drafted(1, "When a link comes, log it in the reading list.", "u-link"),
                    quotes=[{"id": "u-link", "words": "check it and add it to the reading list"}],
                    covered="partly said by CLAUDE.md:3")
        said, _ = self.capture_run(self.reading([line]))
        self.assertIn("1 saved as rules", said)
        self.assertEqual(followup.load(self.d), [])

    def test_a_correction_to_what_is_saved_is_queued_with_its_quotes(self):
        import followup
        self.capture_on()
        self.follow_ups_on()
        (self.proj / "CLAUDE.md").write_text("# Rules\nOld line.\n", encoding="utf-8")
        key = self.saved_rule()
        changes = [
            {"record": key, "op": "update", "text": "When a link comes, stop at Alpha's message.", "why": "w",
             "quotes": [{"id": "u-stop", "words": "Stop at the message from Person Alpha."}]},
            {"record": "no-such-record", "op": "retire", "why": "w",
             "quotes": [{"id": "u-stop", "words": "Stop at the message from Person Alpha."}]},
            {"record": key, "op": "retire", "why": "w", "quotes": [{"id": "u-stop", "words": "Invented words."}]},
            {"file": "CLAUDE.md", "line": "Old line.", "op": "update", "text": "New line.", "why": "w",
             "quotes": [{"id": "u-link", "words": "check it and add it to the reading list"}]},
            {"file": "CLAUDE.md", "line": "A line it never had.", "op": "update", "text": "X.", "why": "w",
             "quotes": [{"id": "u-link", "words": "check it and add it to the reading list"}]},
            {"file": "../elsewhere/NOTES.md", "line": "Old line.", "op": "update", "text": "X.", "why": "w",
             "quotes": [{"id": "u-link", "words": "check it and add it to the reading list"}]}]
        said, _ = self.capture_run(lambda t: json.dumps({"lines": [], "once": [], "changes": changes}))
        self.assertIn("2 for a session to settle", said)
        items = sorted(followup.load(self.d), key=lambda i: i["op"])
        self.assertEqual([(i["op"], i["target"]) for i in items], [("file", "CLAUDE.md: Old line."), ("update", key)])
        self.assertEqual(items[1]["text"], "When a link comes, stop at Alpha's message.")
        [md] = (self.capfolder() / "closed").glob("*.md")
        md = md.read_text(encoding="utf-8")
        self.assertIn("[not queued: no saved memory is called no-such-record]", md)
        self.assertIn("[not queued: no quote was found in the owner's messages]", md)
        self.assertIn("has no line \"A line it never had.\"", md)
        self.assertIn("NOTES.md isn't a rule file sessions here load", md)
        self.capture_run(RuntimeError("must not be called"))
        self.assertEqual(len(followup.load(self.d)), 2)  # the closed draft isn't queued again

    def fact_on(self, **kw):
        """A project fact the owner stated, written before the messages the capture tests read."""
        self.capture_on()
        self.follow_ups_on()
        f = dict(dict(kind="design", statement="Links go to the reading list by 2pm, never on Fridays.",
                      source="owner 2026-12-01", valid="until the owner changes it",
                      check="the owner -> whether 2pm still holds"), **kw)
        code, _, err = self.add("links-cutoff", **f)
        self.assertEqual(code, 0, err)
        p = self.d / "active" / "links-cutoff.md"
        os.utime(p, (1764633600, 1764633600))  # 2025-12-02
        return p

    NEW = "Links go to the reading list by 4pm, never on Fridays."

    def change(self, text=NEW, ids=("u-stop",), op="update", key="links-cutoff", **kw):
        words = {"u-stop": "Stop at the message from Person Alpha.", "u-link": "check it and add it to the reading list"}
        return dict({"record": key, "op": op, "text": text, "why": "w",
                     "quotes": [{"id": i, "words": words[i]} for i in ids]}, **kw)

    def corrected(self, a, b=None, merged=None, before=lambda: None):
        """A capture run where the readings give the changes a and b and the merge gives `merged` (default a, sure)."""
        both = [a, a if b is None else b]

        def read(t):
            before()
            return json.dumps({"lines": [], "once": [], "changes": both.pop(0)})
        m = [dict(c, sure=True) for c in a] if merged is None else merged
        return self.capture_run(read, lambda t: json.dumps({"lines": [], "once": [], "changes": m, "dropped": []}))

    def test_a_fact_the_owner_corrected_is_updated_and_told_once_with_its_undo(self):
        import followup, settle
        p = self.fact_on()
        said, sent = self.corrected([self.change()])
        self.assertIn("0 for a session to settle, 1 updated", said)
        self.assertIn("# Messages the changes quote", sent[2])
        self.assertIn("Stop at the message from Person Alpha.", sent[2].split("# Messages the changes quote")[1])
        rec = mem.parse(p.read_text(encoding="utf-8"))
        self.assertEqual((rec["statement"], rec["source"], rec["by"], rec["rev"], rec["check"], rec["valid"]),
                         (self.NEW, "owner 2026-12-02", "capture", "2", f"the owner -> {self.NEW}",
                          "until the owner changes it"))
        self.assertNotIn("2pm", p.read_text(encoding="utf-8"))  # nothing of the old text is left in it
        self.assertIn("2pm", (self.d / "archive" / "links-cutoff.rev1.md").read_text(encoding="utf-8"))
        self.assertEqual(followup.open_items(mem, self.d, self.top()), [])
        with mem.Lock(self.d):  # a compaction that marked the same message doesn't ask about it again
            followup.add(mem, self.d, {"source": "compaction", "checkout": self.top(), "op": "check", "text": "x",
                                       "quotes": [{"id": "u-stop", "words": "Stop at"}]})
        self.assertEqual(followup.open_items(mem, self.d, self.top()), [])
        self.assertEqual(settle.quotes(self.d)["links-cutoff"], [("2026-12-02", "Stop at the message from Person Alpha.")])
        # its words stay the evidence when a settled conflict adds to it, not when someone else rewrites it
        now, more = p.read_text(encoding="utf-8"), self.NEW[:-1] + " or holidays."
        p.write_text(now.replace(self.NEW, more), encoding="utf-8")
        self.assertEqual(settle.quotes(self.d)["links-cutoff"], [])
        settle.save(self.d, {"settled": [{"key": "links-cutoff", "op": "update", "before": self.NEW, "text": more}]})
        self.assertEqual(settle.quotes(self.d)["links-cutoff"], [("2026-12-02", "Stop at the message from Person Alpha.")])
        settle.save(self.d, {})
        two = settle.corrections(self.d) + [dict(settle.corrections(self.d)[0], id="2", before=self.NEW, text="By 5pm.",
                                                 words=[["2026-12-03", "5pm now"]])]
        with unittest.mock.patch.object(settle, "corrections", lambda d: two):
            for text, says in (("By 5pm.", [("2026-12-03", "5pm now")]), (two[0]["before"], []),
                               (self.NEW, [("2026-12-02", "Stop at the message from Person Alpha.")])):
                p.write_text(now.replace(self.NEW, text), encoding="utf-8")
                self.assertEqual(settle.quotes(self.d)["links-cutoff"], says)
            # the message capture first saved it from backs those words only, not what a session wrote before the correction
            f = self.capfolder() / "closed" / "0.json"
            f.write_text(json.dumps({"lines": [{"saved": "links-cutoff", "instruction": "By 1pm.", "quotes": [
                {"id": "u", "time": "2026-11-30T09:00", "words": "1pm"}]}]}), encoding="utf-8")
            for text, says in (("By 1pm.", [("2026-11-30", "1pm")]), (two[0]["before"], []), ("By 5pm.", [("2026-12-03", "5pm now")])):
                p.write_text(now.replace(self.NEW, text), encoding="utf-8")
                self.assertEqual(settle.quotes(self.d)["links-cutoff"], says)
            f.unlink()
        p.write_text(now, encoding="utf-8")
        [md] = (self.capfolder() / "closed").glob("*.md")
        self.assertIn("[updated]", md.read_text(encoding="utf-8"))
        self.assertEqual(settle.at_start(self.d, None, []), "")  # a scripted session leaves it for the owner's
        out, tell = self.told()
        self.assertEqual(len(tell), 1)
        self.assertIn(self.NEW, tell[0])
        self.assertIn("by 2pm", tell[0])
        self.assertIn("--source", out)
        self.assertIn("owner 2026-12-01", out)
        self.assertEqual(self.told(), ("", []))

    def test_a_correction_the_readings_or_the_merge_do_not_agree_on_waits_for_a_session(self):
        import followup
        ok = [self.change()]
        cases = {
            "the merge isn't sure": (ok, None, [self.change(sure=False)]),
            "the merge says nothing of it": (ok, None, ok),
            "sure isn't true itself": (ok, None, [self.change(sure="true")]),
            "one reading missed it": (ok, [], None),
            "one reading retires it": (ok, [self.change("", op="retire")], None),
            "the merge wrote its own text": (ok, None, [self.change("Links go by 5pm.", sure=True)]),
            "no message in common": (ok, [self.change(ids=("u-link",))], None),
            "the merge quotes another message": (ok, None, [self.change(ids=("u-link",), sure=True)]),
            "a reading asks for two changes": (ok, ok + [self.change("Links go by 3pm.")], None),
            "a quote nobody typed": (ok, None, [dict(self.change(sure=True), quotes=[{"id": "u-stop", "words": "Invented."},
                                                                                    {"id": "u-link", "words": "check it"}])]),
            "other capitals": (ok, None, [self.change(self.NEW.replace("Fridays", "fridays"), sure=True)]),
            "a removal": ([self.change("", op="retire")], None, None)}
        for name, (a, b, m) in cases.items():
            with self.subTest(name):
                self.tearDown()
                self.setUp()
                p = self.fact_on()
                was = p.read_bytes()
                said, _ = self.corrected(a, b, m)
                self.assertIn("1 for a session to settle", said)
                self.assertEqual(p.read_bytes(), was)
                self.assertEqual(len(followup.open_items(mem, self.d, self.top())), 1)

    def test_only_a_plain_project_fact_the_owner_stated_is_updated_without_a_session(self):
        for name, kw in {"a rule": {"kind": "rule", "valid": "standing"},
                         "not the owner's": {"source": "https://example.com/hours"},
                         "for one part of the project": {"scope": "drafts/"},
                         "under conditions": {"conditions": "while the owner travels"},
                         "with an end": {"valid": "until the move is done"},
                         "with a check that isn't asking the owner": {"check": "grep 2pm notes.md -> found"},
                         "with a check that also takes a file": {"check": "the owner or a sample file -> 2pm"},
                         "with the owner's word in a file": {"check": "the owner's latest word on links in notes.md -> 2pm"},
                         "with the owner's word or a log": {"check": "the owner's latest word on links or the post log -> 2pm"},
                         "with the owner's word checked elsewhere":
                             {"check": "the owner's latest word on links, checked against the post log -> 2pm"},
                         "with a log to consult": {"check": "the owner's latest word on links, consult the post log -> 2pm"},
                         "with a log alongside": {"check": "the owner's latest word on links alongside the post log -> 2pm"},
                         "with a topic the fact doesn't name": {"check": "the owner's latest word on the post log -> 2pm"},
                         "with a log otherwise": {"check": "the owner's latest word on links, otherwise the post log -> 2pm"},
                         }.items():
            with self.subTest(name):
                self.tearDown()
                self.setUp()
                p = self.fact_on(**kw)
                was = p.read_bytes()
                said, _ = self.corrected([self.change()])
                self.assertIn("1 for a session to settle", said)
                self.assertEqual(p.read_bytes(), was)

    def test_a_check_that_only_asks_the_owner_is_known_however_it_is_worded(self):
        for check in ("owner confirms -> by 2pm", "ask the owner -> whether 2pm still holds",
                      "the owner's latest word on links -> whether it is 2pm",
                      "the owner's latest word on the reading list -> whether it is 2pm",
                      "The owner\u2019s last word -> 2pm"):
            with self.subTest(check):
                self.tearDown()
                self.setUp()
                p = self.fact_on(check=check)
                self.assertIn("1 updated", self.corrected([self.change()])[0])
                self.assertEqual(mem.parse(p.read_text(encoding="utf-8"))["check"],
                                 f"{check.split(' -> ')[0]} -> {self.NEW}")

    def test_a_correction_never_goes_over_a_newer_or_changed_memory(self):
        import time
        p = self.fact_on()
        os.utime(p, (time.time(), time.time()))  # written after the owner's message
        self.assertIn("1 for a session to settle", self.corrected([self.change()])[0])
        self.assertIn("2pm", p.read_text(encoding="utf-8"))
        self.tearDown()
        self.setUp()
        p = self.fact_on()

        def meanwhile():
            p.write_text(p.read_text(encoding="utf-8").replace("2pm, never", "3pm, never"), encoding="utf-8")
            os.utime(p, (1764633600, 1764633600))
        self.assertIn("1 for a session to settle", self.corrected([self.change()], before=meanwhile)[0])
        self.assertIn("3pm, never", p.read_text(encoding="utf-8"))

    def test_a_correction_stopped_halfway_is_finished_by_the_next_run_once(self):
        import capture, followup, settle
        for name, where in {"before the write": (settle, "make"), "after the write": (settle, "corrected"),
                            "after the list": (followup, "add"), "before it is settled": (followup, "settle")}.items():
            with self.subTest(name):
                self.tearDown()
                self.setUp()
                p = self.fact_on()
                with unittest.mock.patch.object(*where, side_effect=OSError("stopped")):
                    self.corrected([self.change()])
                self.capture_run(RuntimeError("must not be called"))
                rec = mem.parse(p.read_text(encoding="utf-8"))
                self.assertEqual((rec["statement"], rec["rev"]), (self.NEW, "2"))
                self.assertEqual(len(settle.corrections(self.d)), 1)
                self.assertEqual(followup.open_items(mem, self.d, self.top()), [])
                self.assertEqual(list((self.capfolder() / "open").glob("*.json")), [])

    def test_a_correction_stopped_before_its_write_leaves_a_memory_changed_since_to_a_session(self):
        import settle
        p = self.fact_on()
        with unittest.mock.patch.object(settle, "make", side_effect=OSError("stopped")):
            self.corrected([self.change()])
        p.write_text(p.read_text(encoding="utf-8").replace("2pm, never", "3pm, never"), encoding="utf-8")
        self.assertIn("1 for a session to settle", self.capture_run(RuntimeError("must not be called"))[0])
        self.assertIn("3pm, never", p.read_text(encoding="utf-8"))
        self.assertEqual(settle.corrections(self.d), [])

    def test_a_correction_written_before_the_stop_is_told_even_if_the_memory_changed_or_went_since(self):
        import settle
        for name in ("changed", "retired"):
            with self.subTest(name):
                self.tearDown()
                self.setUp()
                p = self.fact_on()
                with unittest.mock.patch.object(settle, "corrected", side_effect=OSError("stopped")):
                    self.corrected([self.change()])
                self.assertIn("4pm", p.read_text(encoding="utf-8"))
                old = mem.parse(p.read_text(encoding="utf-8"))
                with mem.Lock(self.d):
                    if name == "retired":
                        mem.retire_locked(self.d, unittest.mock.Mock(key="links-cutoff", reason="over", by="optimize"),
                                          mem.dt.date.today(), owner_ok=True)
                    else:
                        mem.write_update(self.d, "links-cutoff", p, old, dict(old, statement="Links go by 5pm.", rev="3",
                                                                              by="human"), mem.dt.date.today())
                self.assertIn("0 for a session to settle, 1 updated", self.capture_run(RuntimeError("not called"))[0])
                self.assertEqual(len(settle.corrections(self.d)), 1)
                out, [tell] = self.told()
                self.assertIn("It has changed again since.", tell)
                self.assertNotIn("now says", tell)

    def test_two_corrections_of_one_memory_go_to_a_session_even_after_a_stop_between_them(self):
        import capture, followup
        p = self.fact_on()
        two = [self.change(), self.change("Links go by 3pm.", ids=("u-link",))]
        real, n = followup.add, []

        def add(*a):
            n.append(1)
            if len(n) == 2:
                raise OSError("stopped")
            return real(*a)
        # each could be made alone, as when they come from two batches
        with unittest.mock.patch.object(followup, "add", add), \
                unittest.mock.patch.object(capture, "agreed", lambda ch, *_: {q["id"] for q in ch["quotes"]}):
            self.corrected(two, two)
        self.assertEqual(len(n), 2)
        self.capture_run(RuntimeError("not called"))
        self.assertIn("2pm", p.read_text(encoding="utf-8"))
        self.assertEqual(len(followup.open_items(mem, self.d, self.top())), 2)

    def test_a_message_a_session_settled_before_never_updates_a_memory_by_itself(self):
        import followup
        p = self.fact_on()
        with mem.Lock(self.d):
            i = followup.add(mem, self.d, {"source": "compaction", "checkout": self.top(), "op": "check", "text": "x",
                                           "quotes": [{"id": "u-stop", "words": "Stop at"}]})
            followup.settle(mem, self.d, i, "declined", "s-1")
        self.assertIn("1 for a session to settle", self.corrected([self.change()])[0])
        self.assertIn("2pm", p.read_text(encoding="utf-8"))

    def test_a_correction_in_a_message_that_was_cut_goes_to_a_session(self):
        import capture
        p = self.fact_on()
        real = capture.fit
        with unittest.mock.patch.object(capture, "fit", lambda m: dict(real(m), cut=True)):
            self.assertIn("1 for a session to settle", self.corrected([self.change()])[0])
        self.assertIn("2pm", p.read_text(encoding="utf-8"))

    def test_a_reading_with_a_malformed_change_is_refused(self):
        import capture
        ids = {"m1"}
        q = [{"id": "m1", "words": "x"}]
        for bad in ({"record": "k", "op": "add", "text": "t", "quotes": q},
                    {"record": "k", "op": "update", "quotes": q},
                    {"op": "retire", "quotes": q},
                    {"record": "k", "op": "retire", "quotes": [{"id": "other", "words": "x"}]},
                    {"record": "k", "op": "retire", "quotes": []}):
            with self.assertRaises(capture.Bad, msg=bad):
                capture.parse(json.dumps({"lines": [], "once": [], "changes": [bad]}), ids, False)
        ok = capture.parse(json.dumps({"lines": [], "once": [], "changes": [
            {"record": "k", "op": "retire", "quotes": q}]}), ids, False)
        self.assertEqual(len(ok["changes"]), 1)

    def test_a_message_both_routes_found_is_asked_about_once_without_losing_a_named_change(self):
        import followup
        key = self.saved_rule()
        q = [{"id": "u-1", "words": "stop doing that", "time": "2026-12-07T10:00:00Z"}]
        check = {"source": "compaction", "checkout": self.top(), "op": "check", "text": "stop doing that", "quotes": q}
        with mem.Lock(self.d):
            a = followup.add(mem, self.d, dict(check))
            b = followup.add(mem, self.d, {"source": "capture", "checkout": self.top(), "op": "update",
                                           "target": key, "text": "New.", "quotes": q})
            c = followup.add(mem, self.d, {"source": "capture", "checkout": self.top(), "op": "file",
                                           "target": "CLAUDE.md: x", "text": "y", "quotes": q})
            again = followup.add(mem, self.d, dict(check, session="s-2"))
            e = followup.add(mem, self.d, {"source": "capture", "checkout": "elsewhere", "op": "update",
                                           "target": key, "text": "New.", "quotes": q})
            items = {i["id"]: i for i in followup.load(self.d)}
            self.assertEqual(items[a]["settled"]["outcome"], "replaced")  # capture names the change: it goes
            self.assertEqual(len({a, b, c, e}), 4)  # one message, two changes: both kept
            self.assertIn(again, (a, b, c))  # a later compaction mark of it isn't asked again
            self.assertEqual(sorted(i["id"] for i in followup.open_items(mem, self.d, self.top())), sorted([b, c]))
            # a settled check is never replaced: capture's follow-up is shown on its own
            followup.settle(mem, self.d, b, "changed", "s-1")
            f2 = followup.add(mem, self.d, {"source": "compaction", "checkout": self.top(), "op": "check",
                                            "text": "and this", "quotes": [{"id": "u-9", "words": "and this"}]})
            followup.settle(mem, self.d, f2, "unchanged", "s-1")
            g = followup.add(mem, self.d, {"source": "capture", "checkout": self.top(), "op": "retire",
                                           "target": key, "text": "", "quotes": [{"id": "u-9", "words": "and this"}]})
            self.assertNotEqual(g, f2)
            self.assertEqual({i["id"]: i for i in followup.load(self.d)}[f2]["settled"]["outcome"], "unchanged")
            # a write that failed between the two steps: the replacement exists, its check is still open; the retry
            # settles it
            h = followup.add(mem, self.d, dict(check, text="later", quotes=[{"id": "u-7", "words": "later"}]))
            k = {"source": "capture", "checkout": self.top(), "op": "update", "target": key, "text": "Z.",
                 "quotes": [{"id": "u-7", "words": "later"}]}
            kid = followup.ident(self.top(), "capture", "u-7", "update", key)
            followup.write(mem, self.d, dict(k, id=kid, made="", raised=[], settled=None))
            self.assertEqual(followup.add(mem, self.d, dict(k)), kid)
            self.assertEqual({i["id"]: i for i in followup.load(self.d)}[h]["settled"]["outcome"], "replaced")

    def test_settle_keeps_the_first_result_and_a_follow_up_stays_open_when_its_memory_changes(self):
        import followup
        key = self.saved_rule()
        with mem.Lock(self.d):
            a = followup.add(mem, self.d, {"source": "capture", "checkout": self.top(), "op": "update", "target": key,
                                           "text": "New.", "why": "", "quotes": [{"id": "m1", "words": "w"}]})
            b = followup.add(mem, self.d, {"source": "capture", "checkout": self.top(), "op": "retire", "target": key,
                                           "text": "", "why": "", "quotes": [{"id": "m2", "words": "w"}]})
            h = followup.add(mem, self.d, {"source": "capture", "checkout": self.top(), "op": "hold", "target": key,
                                           "text": "Drafted.", "why": "", "quotes": [{"id": "m3", "words": "w"}]})
            o = followup.add(mem, self.d, {"source": "capture", "checkout": "C:/another/checkout", "op": "update",
                                           "target": key, "text": "N.", "why": "", "quotes": [{"id": "m4", "words": "w"}]})
        self.assertEqual(self.run_mem("settle", "--id", "0" * 12, "--outcome", "changed")[0], 1)
        code, out, err = self.run_mem("settle", "--id", a, "--outcome", "proposed", "--note", "sent to the box")
        self.assertEqual(code, 0, err)
        self.assertIn("settled: proposed", out)
        self.assertEqual(self.run_mem("settle", "--id", a, "--outcome", "proposed")[0], 0)  # a retry is harmless
        code, out, err = self.run_mem("settle", "--id", a, "--outcome", "unchanged")
        self.assertEqual(code, 1)
        self.assertIn("already settled: proposed", out + err)
        code, out, err = self.run_mem("settle", "--id", o, "--outcome", "changed")
        self.assertEqual(code, 1)
        self.assertIn("belongs to C:/another/checkout", out + err)
        rec = (self.d / "active" / f"{key}.md").read_text(encoding="utf-8")
        (self.d / "active" / f"{key}.md").write_text(rec.replace("rev: 1", "rev: 2"), encoding="utf-8")
        with mem.Lock(self.d):
            still = followup.open_items(mem, self.d, self.top())
        self.assertEqual(sorted(i["id"] for i in still), sorted([b, h]))  # an unrelated update loses nothing
        text = followup.stop_text(mem, self.d, still, "MEM", lambda t: [])
        self.assertIn("changed since this was found at rev 1", text)
        (self.d / "quarantine").mkdir(exist_ok=True)
        (self.d / "active" / f"{key}.md").rename(self.d / "quarantine" / f"{key}.md")
        with mem.Lock(self.d):  # held for the owner, who could release it: the retirement isn't done
            open_now = followup.open_items(mem, self.d, self.top())
            self.assertEqual(sorted(i["id"] for i in open_now), sorted([b, h]))
        shown = followup.stop_text(mem, self.d, open_now, "MEM", lambda t: [])
        self.assertIn(f"{key} (held for the owner, not loaded now", shown)
        self.assertNotIn("(no longer saved)", shown)
        (self.d / "quarantine" / f"{key}.md").unlink()
        with mem.Lock(self.d):
            still = followup.open_items(mem, self.d, self.top())
        self.assertEqual([i["id"] for i in still], [h])  # the retirement is done; the hold's line isn't lost
        self.assertIn("(no longer saved)", followup.stop_text(mem, self.d, still, "MEM", lambda t: []))
        line = [ln for ln in followup.stop_text(mem, self.d, still, "MEM", lambda t: []).splitlines() if h in ln][0]
        self.assertLess(line.index("Drafted."), line.index("Owner:"))  # a cut loses the quote's end, not the change
        self.assertIn(f"{h}.json", line)
        settled = {i["id"]: i["settled"] for i in followup.load(self.d)}
        self.assertEqual((settled[a]["outcome"], settled[b]["outcome"]), ("proposed", "target gone"))

    def test_a_save_stopped_after_its_add_is_not_added_twice(self):
        self.capture_on()
        real = mem.cmd_add

        def add_then_stop(*a):
            real(*a)
            raise KeyboardInterrupt  # the run is stopped before the draft records the save
        line = dict(self.drafted(1, "When a link comes, log it."),
                    quotes=[{"id": "u-link", "words": "check it and add it to the reading list"}])
        with unittest.mock.patch.object(mem, "cmd_add", add_then_stop), self.assertRaises(KeyboardInterrupt):
            self.capture_run(self.reading([line]))
        said, _ = self.capture_run(self.reading())
        self.assertEqual([f.stem for f in (self.d / "active").glob("link-comes-log*.md")], ["link-comes-log"])
        self.assertEqual(mem.parse((self.d / "active" / "link-comes-log.md").read_text(encoding="utf-8"))["by"], "capture")
        self.assertIn("1 saved", said)
        log = (self.capfolder() / "log.tsv").read_text(encoding="utf-8").splitlines()
        self.assertTrue(any("\tsaved\t1\tlink-comes-log;" in r for r in log), log)  # the start reads it: the owner is told

    def test_a_record_another_writer_made_under_the_planned_key_is_not_taken_for_the_save(self):
        self.capture_on()
        line = dict(self.drafted(1, "When a link comes, log it."),
                    quotes=[{"id": "u-link", "words": "check it and add it to the reading list"}])

        def stop_before_add(*a):
            raise KeyboardInterrupt  # stopped after the draft named its key, before the add
        with unittest.mock.patch.object(mem, "cmd_add", stop_before_add), self.assertRaises(KeyboardInterrupt):
            self.capture_run(self.reading([line]))
        self.assertEqual(self.add("link-comes-log", statement="Links go to the archive.")[0], 0)  # a session takes it
        self.capture_run(self.reading())
        texts = sorted(mem.parse(f.read_text(encoding="utf-8"))["statement"]
                       for f in (self.d / "active").glob("link-comes-log*.md"))
        self.assertEqual(texts, ["Links go to the archive.", "When a link comes, log it."])  # saved, under another key

    def test_a_save_stopped_after_its_add_and_corrected_before_the_next_run_is_not_added_again(self):
        self.capture_on()
        real = mem.cmd_add

        def add_then_stop(*a):
            real(*a)
            raise KeyboardInterrupt
        line = dict(self.drafted(1, "When a link comes, log it."),
                    quotes=[{"id": "u-link", "words": "check it and add it to the reading list"}])
        with unittest.mock.patch.object(mem, "cmd_add", add_then_stop), self.assertRaises(KeyboardInterrupt):
            self.capture_run(self.reading([line]))
        f = self.d / "active" / "link-comes-log.md"
        old = mem.parse(f.read_text(encoding="utf-8"))
        new = dict(old, statement="When a link comes, log it in the reading list.", by="", rev="2")
        with mem.Lock(self.d):  # the owner's approved correction, made before capture runs again
            mem.write_update(self.d, "link-comes-log", f, old, new, mem.dt.date.today())
        said, _ = self.capture_run(self.reading())
        self.assertEqual([g.stem for g in (self.d / "active").glob("link-comes-log*.md")], ["link-comes-log"])
        self.assertEqual(mem.parse(f.read_text(encoding="utf-8"))["statement"],
                         "When a link comes, log it in the reading list.")
        self.assertIn("1 saved", said)

    def test_a_run_that_cant_start_counts_once_before_the_count_file_exists(self):
        self.capture_on()
        self.backdate_capture()
        self.assertFalse((self.capfolder() / "streak.json").exists())
        self.notice(fail=OSError("no python"))
        self.assertEqual(self.failed_runs(), 1)

    def test_a_stop_logged_before_the_count_file_existed_still_holds(self):
        self.capture_on()
        self.backdate_capture()
        for _ in range(3):
            self.capture_run(RuntimeError("usage limit"))
        c = self.capfolder()
        (c / "streak.json").unlink()  # as 1.14.5 left it: the count only in the log
        self.assertIn("doesn't run again until the owner switches it on again", self.stopped([]))

    def test_the_start_names_every_saved_line_however_many(self):
        self.capture_on()
        words = ["alpha", "bravo", "charlie", "delta", "echo", "foxtrot", "golf", "hotel", "india", "juliet",
                 "kilo", "lima", "mike", "november"]
        link = {"id": "u-link", "words": "check it and add it to the reading list"}
        said, _ = self.capture_run(self.reading([dict(self.drafted(
            1, f"When the {w} report arrives, file the {w} summary under the {w} heading."), quotes=[link])
            for w in words]))
        self.assertIn(f"{len(words)} saved", said)
        told = self.notice(tell=[])
        self.assertIn(f"saved {len(words)} instruction(s)", told)
        keys = [f.stem for f in (self.d / "active").glob("*.md") if any(w in f.stem for w in words)]
        self.assertEqual(len(keys), len(words))
        for k in keys:
            self.assertIn(k + ",", told.replace(". This list", ", This list"))

    def test_the_owner_is_shown_what_was_saved_at_the_start_not_left_to_the_session(self):
        import capture, hook, io, contextlib
        self.capture_on()
        self.capture_run(self.reading([dict(self.drafted(1, "When a link comes, log it."), quotes=[
            {"id": "u-link", "words": "check it and add it to the reading list"}])]))
        out = io.StringIO()
        with unittest.mock.patch.object(capture, "spawn"), unittest.mock.patch.object(mem, "switched_on", lambda c, *a: True), \
                unittest.mock.patch.object(hook, "load_mem", lambda: mem), contextlib.redirect_stdout(out), \
                unittest.mock.patch.dict(os.environ, {"CLAUDE_CODE_ENTRYPOINT": "sdk-cli"}):
            hook.session_start({"cwd": str(self.proj), "session_id": "s-script", "source": "startup"})
        self.assertNotIn("systemMessage", out.getvalue())  # a claude -p session: shown to no one, so not used up
        self.assertIn("link-comes-log", out.getvalue())  # its session still knows
        out = io.StringIO()
        with unittest.mock.patch.object(capture, "spawn") as sp, unittest.mock.patch.object(mem, "switched_on", lambda c, *a: True),                 unittest.mock.patch.object(hook, "load_mem", lambda: mem), contextlib.redirect_stdout(out), \
                unittest.mock.patch.dict(os.environ, {"CLAUDE_CODE_ENTRYPOINT": "cli"}):
            hook.session_start({"cwd": str(self.proj), "session_id": "s-now", "source": "compact"})
        r = json.loads(out.getvalue())
        self.assertIn("memgate saved 1 instruction(s) you gave in earlier sessions: link-comes-log", r["systemMessage"])
        ctx = r["hookSpecificOutput"]
        self.assertEqual(ctx["hookEventName"], "SessionStart")
        self.assertIn("This list was also sent to the owner", ctx["additionalContext"])
        self.assertIn("link-comes-log", ctx["additionalContext"].split("## Memories")[1])  # the records still load
        self.assertEqual(sp.call_args[0][0][-2:], ["--skip-session", "s-now"])
        out = io.StringIO()
        with unittest.mock.patch.object(capture, "spawn") as sp, unittest.mock.patch.object(mem, "switched_on", lambda c, *a: True),                 unittest.mock.patch.object(hook, "load_mem", lambda: mem), contextlib.redirect_stdout(out), \
                unittest.mock.patch.dict(os.environ, {"CLAUDE_CODE_ENTRYPOINT": "cli"}):
            hook.session_start({"cwd": str(self.proj), "session_id": "s-now", "source": "resume"})
        r = json.loads(out.getvalue())  # a resume also starts the background cleanup, which says so (2026-12-09)
        self.assertNotIn("memgate saved", r["systemMessage"])  # told once
        self.assertIn("started the one-time cleanup", r["systemMessage"])
        self.assertNotIn("memgate capture", r["hookSpecificOutput"]["additionalContext"].split("## Memories")[0])
        self.assertIn("capture.py", sp.call_args_list[0][0][0][2])
        self.assertNotIn("--skip-session", sp.call_args_list[0][0][0])  # resumed later, its messages are read

    def test_a_run_leaves_the_starting_sessions_messages_for_a_later_start(self):
        """After a compaction the session itself is shown its owner's messages and may write one into a rule
        file; capture reads that session only at a later start, when the rule file says it."""
        self.capture_on()
        self.transcripts_more("2026-12-03T09:00:00Z", "u-new", "Another thing.", session="s9")
        said, sent = self.capture_run(self.reading(), skip="s1")
        self.assertIn("1 message(s) read", said)
        self.assertIn("Another thing.", sent[0])
        self.assertNotIn("Every link I send", sent[0])
        self.assertEqual(self.mine()["reviewed"], ["u-new"])
        said, sent = self.capture_run(self.reading())
        self.assertIn("2 message(s) read", said)
        self.assertIn("Every link I send", sent[0])

    def test_a_compacted_session_is_read_up_to_its_previous_compaction(self):
        """A session that runs all day and compacts often is still read: what came before its previous
        compaction was shown to it then (upkeep); only the stretch being shown now waits (one project,
        2026-12-06: 22 compactions in one session, about 120 messages left unread)."""
        import json, re
        self.capture_on()
        self.transcripts_more("2026-12-03T09:00:00Z", "u-a", "Before the earlier compaction.", session="s7")
        tdir = self.cfg / "projects" / re.sub(r"[^A-Za-z0-9]", "-", str(self.proj.resolve()))
        with open(tdir / "s7.jsonl", "a", encoding="utf-8") as fh:
            fh.write(json.dumps({"type": "system", "subtype": "compact_boundary", "uuid": "b1",
                                 "timestamp": "2026-12-03T09:30:00Z", "sessionId": "s7"}) + "\n")
        self.transcripts_more("2026-12-03T10:00:00Z", "u-b", "After it, still being judged.", session="s7")
        tr = tdir / "s7.jsonl"
        size = tr.stat().st_size  # when the hook ran; then Claude Code writes this compaction's boundary
        with open(tr, "a", encoding="utf-8") as fh:
            fh.write(json.dumps({"type": "system", "subtype": "compact_boundary", "uuid": "b2",
                                 "timestamp": "2026-12-03T10:30:00Z", "sessionId": "s7"}) + chr(10))
        import capture
        real, calls = capture.judged, []
        with unittest.mock.patch.object(capture, "judged", lambda *a: calls.append(a) or real(*a)):
            said, sent = self.capture_run(self.reading(), skip="s7", skip_file=str(tr), skip_upto=size)
        self.assertIn("Before the earlier compaction.", sent[0])
        self.assertNotIn("After it, still being judged.", sent[0])
        self.assertIn("u-a", self.mine()["reviewed"])
        self.assertNotIn("u-b", self.mine()["reviewed"])
        self.assertEqual(len(calls), 1)  # the file is scanned once, however many of its messages wait

    def test_the_start_hook_hands_capture_the_transcripts_size_at_a_compaction(self):
        import capture
        self.capture_on()
        tr = self.proj / "t.jsonl"
        tr.write_text("x" * 37, encoding="utf-8")
        with unittest.mock.patch.object(capture, "spawn") as sp:
            capture.at_start(self.d, str(self.proj), "s9", [], str(tr))
        args = sp.call_args[0][0]
        self.assertEqual(args[args.index("--skip-session") + 1:args.index("--skip-upto") + 2],
                         ["s9", "--skip-file", str(tr), "--skip-upto", "37"])

    def test_a_fact_the_owner_stated_is_saved_as_a_design_record_that_holds_until_they_change_it(self):
        import capture
        self.capture_on()
        fact = dict(self.drafted(1, "This project keeps a reading list of the links the owner sends."), kind="fact",
                    quotes=[{"id": "u-link", "words": "add it to the reading list"}])
        said, _ = self.capture_run(self.reading([fact]))
        self.assertIn("1 saved", said)
        [k] = [f.stem for f in (self.d / "active").glob("*.md") if "reading-list" in f.stem]
        r = mem.load_all(self.d)[self.d / "active" / f"{k}.md"]
        self.assertEqual((r["kind"], r["valid"], r["source"]), ("design", "until the owner changes it", "owner 2026-12-02"))
        self.assertIn("-> This project keeps a reading list", r["check"])
        [md] = (self.capfolder() / "closed").glob("*.md")
        self.assertIn("## 1. Fact: This project keeps", md.read_text(encoding="utf-8"))
        with self.assertRaises(capture.Bad):
            capture.parse(json.dumps({"lines": [dict(fact, kind="wish")]}), {"u-link"}, False)
        self.assertTrue(capture.passes(dict(fact, tier=3, quotes=[dict(q, time="2026-12-02T09:00:00Z") for q in fact["quotes"]])))  # unclear scope: not saved

    def test_a_saved_line_removes_only_the_occasion_it_quoted(self):
        self.capture_on()
        c = self.capfolder()
        (c / "once.json").write_text(json.dumps([
            {"id": "u-link", "expectation": "a", "words": "check it and add it to the reading list", "time": "2026-12-02T10:01:00Z"},
            {"id": "u-link", "expectation": "b", "words": "Every link I send", "time": "2026-12-02T10:01:00Z"}]), encoding="utf-8")
        said, _ = self.capture_run(self.reading([dict(self.drafted(1, "When a link comes, log it."), quotes=[
            {"id": "u-link", "words": "check it and add it to the reading list"}])]))
        self.assertIn("1 saved", said)
        once = json.loads((c / "once.json").read_text(encoding="utf-8"))
        self.assertEqual([o["expectation"] for o in once], ["b"])

    def test_a_captured_key_is_one_memgate_accepts_and_not_a_retired_ones(self):
        import capture
        self.assertEqual(capture.key_for(mem, self.d, "The a x."), "captured-x")
        (self.d / "archive" / "link-comes-check.rev1.md").write_text("x", encoding="utf-8")
        self.assertEqual(capture.key_for(mem, self.d, "When a link comes, check it."), "link-comes-check-2")

    def test_a_key_already_taken_gets_a_new_one_and_nothing_is_saved_once_capture_is_off(self):
        import capture
        self.capture_on()
        self.add("link-comes-check", kind="rule", statement="Something else.", source="owner 2026-12-01",
                 valid="standing")
        found = {"id": "u-link", "words": "Every link I send"}
        said, _ = self.capture_run(self.reading([dict(self.drafted(1, "When a link comes, check it."), quotes=[found])]))
        self.assertIn("1 saved", said)
        self.assertTrue((self.d / "active" / "link-comes-check-2.md").is_file())
        self.assertIn("Something else.", (self.d / "active" / "link-comes-check.md").read_text(encoding="utf-8"))
        self.transcripts_more("2026-12-03T09:00:00Z", "u-new", "Always check links.")
        steps, real = mem.onboarding_steps(), capture.read_new

        def then_off(*a):
            out = real(*a)
            s = steps.load(self.d)
            s["capture"][self.top()]["on"] = False
            steps.save(self.d, s)
            return out
        with unittest.mock.patch.object(capture, "read_new", then_off):
            said, _ = self.capture_run(self.reading([dict(self.drafted(1, "When links come, always check them."),
                                                          quotes=[{"id": "u-new", "words": "Always check links."}])]))
        self.assertIn("nothing was saved", said)
        self.assertFalse(any("always" in f.name for f in (self.d / "active").glob("*.md")))

    def test_a_damaged_pending_record_is_kept_aside_and_writes_nothing(self):
        self.capture_on()
        c = self.capfolder()
        (c / "once.json").write_text('[{"id": "old", "words": "kept"}]', encoding="utf-8")
        (c / "pending.json").write_text(json.dumps({"stamp": "../../x", "draft": {"lines": []}, "once": []}),
                                        encoding="utf-8")
        self.capture_run(self.reading())
        self.assertEqual(len(list(c.glob("pending.damaged-*.json"))), 1)
        self.assertIn('"old"', (c / "once.json").read_text(encoding="utf-8"))
        self.assertEqual(sorted(self.mine()["reviewed"]), ["u-link", "u-stop"])  # its messages were read again

    def test_a_quote_shortened_with_dots_counts_when_each_piece_is_the_owners_in_order(self):
        import capture
        said = {"m": "The old tool cannot be updated.  I think so.\nAnd we cannot update it until the tests are finalized."}
        for words, ok in (("The old tool cannot be updated... we cannot update it until the tests are finalized.", True),
                          ("the old tool cannot be updated … until the tests are finalized", True),
                          ("... we cannot update it until the tests", True),
                          ("until the tests are finalized... The old tool cannot be updated", False),  # wrong order
                          ("The old tool cannot be updated... delete it.", False),  # one piece invented
                          ("The old tool can be updated", False), ("...", False), ("", False)):
            ln = capture.clean({"tier": 1, "instruction": "x", "quotes": [{"id": "m", "words": words}]},
                               said, {"m": "2026-12-03T09:00:00Z"})
            self.assertEqual(capture.passes(ln) == "", ok, words)

    def test_a_shortened_quote_is_kept_with_the_words_it_left_out(self):
        # Codex 2026-12-29: "must ... include client names" was kept as the owner's words for "must not include"
        import capture
        src = "The report\nmust NOT include client names, ever."
        self.assertEqual(capture.own_words("the report must ... include client names", src),
                         "The report must NOT include client names")
        self.assertEqual(capture.own_words("Straße ... İ x", "Die Straße und İ x."), "")   # odd letters: refused, not shifted
        self.capture_on()
        c = self.capfolder()
        (c / "once.json").write_text(json.dumps([{"id": "u-link", "expectation": "a", "time": "2026-12-02T10:01:00Z",
                                                  "words": "check it and add it to the reading list"}]), encoding="utf-8")
        said, _ = self.capture_run(self.reading([dict(self.drafted(1, "When a link comes, log it."), quotes=[
            {"id": "u-link", "words": "check it ... to the reading list"}])]))
        self.assertIn("1 saved", said)
        self.assertEqual(json.loads((c / "once.json").read_text(encoding="utf-8")), [])  # the occasion it used is gone

    def test_a_single_occasions_words_are_checked_before_they_are_kept(self):
        self.capture_on()
        self.capture_run(json.dumps({"lines": [], "once": [
            {"id": "u-link", "expectation": "check links", "words": "Invented words."}]}))
        [o] = json.loads((self.capfolder() / "once.json").read_text(encoding="utf-8"))
        self.assertNotIn("Invented words.", o["words"])
        self.assertIn("[the reading's quote isn't in this message", o["words"])

    def test_a_capture_state_of_the_wrong_shape_is_refused_not_read_as_empty(self):
        import json
        self.capture_on()
        f = self.d / "onboarding.json"
        s = json.loads(f.read_text(encoding="utf-8"))
        s["capture"] = {"x": {"on": "yes"}}
        f.write_text(json.dumps(s), encoding="utf-8")
        with self.assertRaises(mem.Refused):
            mem.onboarding_steps().load(self.d)


class PluginManifest(unittest.TestCase):
    """memgate's folder is the plugin and its own local marketplace, loaded in place (no copy to update)."""
    HERE = Path(__file__).resolve().parent

    def test_the_plugin_version_is_memgate_version_and_the_source_is_this_folder(self):
        import version
        plugin = json.loads((self.HERE / ".claude-plugin" / "plugin.json").read_text(encoding="utf-8"))
        market = json.loads((self.HERE / ".claude-plugin" / "marketplace.json").read_text(encoding="utf-8"))
        self.assertEqual(plugin["version"], version.VERSION)
        self.assertEqual(f"{plugin['name']}@{market['name']}", mem.PLUGIN)
        [entry] = market["plugins"]
        self.assertEqual((entry["name"], entry["source"]), (plugin["name"], "./"))
        for skill in ("memory-sort", "memory-optimizer", "wider-rules", "try-memgate"):
            self.assertTrue((self.HERE / "skills" / skill / "SKILL.md").is_file(), skill)


if __name__ == "__main__":
    unittest.main(verbosity=1)

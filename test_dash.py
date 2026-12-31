import datetime as dt
from contextlib import contextmanager, nullcontext, redirect_stderr
from dataclasses import replace
import hashlib
import io
import json
import os
from pathlib import Path
import re
import shutil
import sys
import unittest
from unittest.mock import Mock, patch
import uuid

HERE = Path(__file__).resolve().parent
sys.dont_write_bytecode = True
sys.path.insert(0, str(HERE))
import dash

TODAY = dt.date(2026, 11, 30)


@contextmanager
def fixture_directory():
    # Inherit the workspace ACL. A 0700 Windows tempfile locks out a restricted token.
    root = HERE / (".dash-test-" + uuid.uuid4().hex)
    root.mkdir()
    try:
        yield root
    finally:
        if root.resolve().parent != HERE:
            raise RuntimeError("Fixture directory moved outside the workspace")
        shutil.rmtree(root)


def write(path, text):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")


def record(key, body="The owner's example.", **extra):
    fields = dict(key=key, kind="rule", source="owner 2026-01-01", verified="2026-01-01",
                  valid="standing", rev="1")
    fields.update(extra)
    return "---\n" + "".join(f"{k}: {v}\n" for k, v in fields.items()) + "---\n" + body + "\n"


def auto_folder(sessions, folder, project):
    directory = sessions / folder
    write(directory / "recent.jsonl", "{}\n" + json.dumps({"cwd": str(project)}) + "\n")
    write(directory / "memory" / "MEMORY.md", "# Memory index\n")
    write(directory / "memory" / "weekly.md",
          "---\nname: Weekly review\ndescription: Use the Friday checklist.\n---\nFull checklist.")
    return directory


class Fixture:
    def __init__(self, root):
        self.home = root / "stores"
        self.sessions = root / "sessions"
        self.on = root / "work" / "A Switched"
        self.off = root / "work" / "B Staged"
        self.auto = root / "work" / "C Automatic"
        self.store = self.home / dash.mem.project_id(self.on)
        staged = self.home / dash.mem.project_id(self.off)
        for path in (self.on, self.off, self.auto):
            path.mkdir(parents=True)
        for store in (self.store, staged):
            for folder in ("active", "quarantine", "archive"):
                (store / folder).mkdir(parents=True)
        mapping = [f"{store.name}\t{path}" for store, path in
                   [(self.store, self.on), (self.store, self.on), (staged, self.off)]]
        write(self.home / "projects.tsv", "\n".join(mapping) + "\n")
        hook = {"type": "command", "command": 'py -3.13 -I "some folder/memgate/hook.py" session-start'}
        settings = {"autoMemoryEnabled": False, "hooks": {"SessionStart": [{"hooks": [hook]}]}}
        write(self.on / ".claude" / "settings.local.json", json.dumps(settings))
        self.session = auto_folder(self.sessions, "mangled-C", self.auto)
        old = self.session / "old.jsonl"
        write(old, json.dumps({"cwd": str(root / "wrong project")}))
        os.utime(old, (100000, 100000))
        write(self.store / "active" / "daily.md",
              record("daily", body="\n".join(f"Checklist line {n}" for n in range(61))))
        write(self.store / "active" / "expires.md", record("expires", valid="until 2026-11-29"))
        write(self.store / "active" / "today.md", record("today", valid="until 2026-11-30"))
        write(self.store / "quarantine" / "maybe.md", record("maybe", held="owner decides: still needed?"))
        write(self.store / "quarantine" / "review.md", record("review", held="source needs a date"))
        write(self.store / "archive" / "prior.rev1.md",
              record("prior", superseded_by="rev 2 on 2026-09-05"))
        write(self.store / "archive" / "prior.rev2.md",
              record("prior", rev="2", retired="2026-10-15: project closed"))
        write(staged / "active" / "draft.md", record("draft"))

    def projects(self):
        return dash.gather(self.home, self.sessions, TODAY)


def digest_tree(root):
    digest = hashlib.sha256()
    for path in sorted(root.rglob("*")):
        digest.update(str(path.relative_to(root)).encode() + b"\0")
        digest.update(str(path.stat().st_mtime_ns).encode() + b"\0")
        if path.is_file():
            digest.update(hashlib.sha256(path.read_bytes()).digest())
    return digest.hexdigest()


def keys(state, *strokes):
    for key in strokes:
        state = dash.handle(state, key)
    return state


def unframe(line):
    """The text inside a panel's sides; other lines as they are."""
    if line[:2] in ("│ ", "┃ ") and line[-2:] in (" │", " ┃"):
        return line[2:-2].rstrip()
    return line


def numbers(row):
    """A Summary row's name and counts, without the group separators and the shares."""
    return [t for t in row.split() if t != "│" and not t.endswith("%")]


def count_rows(view):
    """The Summary body without the lines that hold only shares."""
    return [line for line in map(dash.plain, view["body"]) if numbers(line)]


def rendered(state, width, height):
    """The screen with panel sides removed, so a test can look at the table text."""
    return [unframe(line) for line in dash.render(state, width, height)]


class DashboardTests(unittest.TestCase):
    def setUp(self):
        self.root = self.enterContext(fixture_directory())
        self.f = Fixture(self.root)

    def start(self):
        return dash.State(tuple(self.f.projects()))

    def test_summary_navigation_and_version(self):
        start = self.start()
        summary = keys(start, "s")
        detail = keys(start, "enter")
        record_view = keys(detail, "enter")
        for state in (start, summary, record_view):
            self.assertIn("memgate " + dash.VERSION, dash.render(state, 100, 24)[0])
        self.assertEqual(summary.screen, "summary")
        for state in (detail, record_view, keys(start, "?")):
            self.assertEqual(keys(state, "s"), state)
        self.assertEqual(keys(summary, "?", "backspace"), replace(summary, help_from="summary"))
        self.assertEqual(keys(summary, "esc"), start)
        self.assertEqual(dash.refreshed(summary, ()).screen, "summary")
        small = replace(summary, height=5)
        self.assertGreater(keys(small, "pgdn").scroll, 0)
        self.assertEqual(keys(small, "down", "pgup").scroll, 0)

    def test_settings_screen_shows_the_project_settings_and_goes_back(self):
        (self.root / "user config").mkdir()  # keep this machine's own user settings out of the test
        self.enterContext(patch.dict(os.environ, {"CLAUDE_CONFIG_DIR": str(self.root / "user config")}))
        start = self.start()
        self.assertEqual(start.project.path, self.f.on)
        detail = keys(start, "enter")
        for origin in (start, detail):
            shown = keys(origin, "c")
            self.assertEqual((shown.screen, shown.settings_from), ("settings", origin.screen))
            text = "\n".join(rendered(shown, 250, 80))
            self.assertIn("Built-in auto memory (autoMemoryEnabled): off", text)
            self.assertIn(str(self.f.on / ".claude" / "settings.local.json"), text)
            self.assertIn("memgate hook: session-start: set", text)
            self.assertIn("memgate hook: post-tool-use: missing", text)
            self.assertEqual(keys(shown, "esc").screen, origin.screen)
            self.assertEqual(dash.refreshed(shown, self.f.projects()).screen, "settings")
            self.assertEqual(keys(shown, "?", "esc").screen, "settings")
        small = replace(keys(start, "c"), height=8)
        self.assertGreater(keys(small, "pgdn").scroll, 0)
        self.assertEqual(keys(keys(start, "?"), "c").screen, "help")

    def history_text(self, key):
        on, off, auto = self.f.projects()
        r = next(r for r in (*on.active, *on.waiting, *on.held) if r.key == key)
        return "\n".join(dash.plain(line) for line in dash.write_history(r))

    def test_record_history_without_log_says_so(self):
        text = self.history_text("expires")
        self.assertIn("Write history", text)
        self.assertIn("No logged writes of this record", text)

    def test_record_history_lists_each_write_its_call_and_prompt(self):
        store, f = self.f.store, self.f.store / "active" / "expires.md"
        with patch.dict(os.environ, {"CLAUDE_CODE_SESSION_ID": "abcdef12-3456"}):
            line = dash.mem.log_write(store, "add", [dash.mem.change(store, "expires", f)])
        wid = line.rsplit("/", 1)[-1]
        transcript = self.root / "t.jsonl"
        write(transcript, "{}")
        write(store / "provenance" / f"{wid}.call.toolu_1.json", json.dumps(
            {"tool_name": "Bash", "tool_use_id": "toolu_1", "transcript": str(transcript), "prompt_id": "p1",
             "how": dash.mem.RELEASE_BINDING}))
        write(store / "provenance" / "prompts" / "p1.json", json.dumps({"text": "keep the  expiry\nrule"}))
        text = self.history_text("expires")
        self.assertIn("add", text)
        self.assertIn("session abcdef12", text)
        self.assertIn("Bash call toolu_1 (approved release); transcript on disk", text)
        self.assertIn("asked: keep the expiry rule", text)
        self.assertNotIn("changed outside memgate", text)
        self.assertNotIn("No logged writes", text)
        transcript.unlink()
        self.assertIn("transcript gone", self.history_text("expires"))
        write(f, record("expires", valid="until 2026-11-29", body="Edited by hand."))
        self.assertIn("differs from its last logged write", self.history_text("expires"))
        self.assertIn("it was changed outside memgate", self.history_text("expires"))

    def test_record_history_shows_what_the_session_declared(self):
        store, f = self.f.store, self.f.store / "active" / "expires.md"
        dash.mem.log_write(store, "update", [dash.mem.change(store, "expires", f)], by="upkeep")
        self.assertIn("update rev 1 (declared: upkeep)", self.history_text("expires"))

    def test_record_history_does_not_flag_an_old_revision_written_before_logging(self):
        store = self.f.store
        prior = store / "archive" / "prior.rev1.md"
        write(store / "active" / "prior.md", record("prior", body="The newer text."))
        dash.mem.log_write(store, "update", [dash.mem.change(store, "prior", store / "active" / "prior.md", prior)])
        on = self.f.projects()[0]
        r = next(r for r in on.history if r.path == prior)
        text = "\n".join(dash.plain(line) for line in dash.write_history(r))
        self.assertIn("update", text)
        self.assertNotIn("changed outside memgate", text)

    def test_record_history_does_not_flag_a_write_that_started_but_never_landed(self):
        store, f = self.f.store, self.f.store / "active" / "expires.md"
        dash.mem.log_write(store, "add", [dash.mem.change(store, "expires", f)])
        dash.mem.log_write(store, "update", [dash.mem.planned(store, "expires", f, "text never written")],
                           started=True)
        text = self.history_text("expires")
        self.assertIn("started, not confirmed", text)
        self.assertNotIn("changed outside memgate", text)

    def test_record_history_marks_an_unbound_write_and_shows_on_the_record_screen(self):
        store, f = self.f.store, self.f.store / "active" / "expires.md"
        dash.mem.log_write(store, "update", [dash.mem.change(store, "expires", f)], session_id="")
        self.assertIn("session unknown; tool call not linked", self.history_text("expires"))
        detail = keys(dash.State((self.f.projects()[0],)), "enter")
        row = next(i for i, r in enumerate(detail.rows) if r.key == "expires")
        view = keys(replace(detail, row=row), "enter")
        self.assertEqual(view.screen, "record")
        self.assertIn("Write history", "\n".join(rendered(view, 100, 60)))

    def test_summary_counts(self):
        write(self.f.store / "active" / "link.md",
              record("link", kind="pointer", valid="until 2027-01-01", source="https://example.org"))
        write(self.f.store / "active" / "odd.md", record("odd", kind="unknown"))
        on, off, auto = self.f.projects()
        broken = replace(off, system="memgate", unreadable_sections=("Loaded",))
        empty = replace(on, path=self.root / "Empty", active=(), waiting=(), held=(), history=())
        state = dash.State((on, broken, auto, empty), screen="summary")
        view = dash.summary_table(state, 110)
        lines = [dash.plain(line) for line in view["body"]]
        rows = count_rows(view)
        expected = "5 3 0 0 1 0 0 1 1 3 3 1".split()
        self.assertIn("A Switched", rows[0])
        self.assertEqual(numbers(rows[0])[-12:], expected)
        self.assertEqual(numbers(rows[1])[-12:], ["?"] * 12)
        self.assertIn("Empty", rows[2])
        self.assertEqual(numbers(rows[2])[-12:], ["0"] * 12)
        self.assertEqual(numbers(rows[3]), ["Total", *expected])
        self.assertIn("Total excludes", rows[4])
        self.assertNotIn("C Automatic", " ".join(rows))
        self.assertLessEqual(max(map(dash.cell_width, lines)), dash.inner_width(110))
        # each count's share of its row's records, in three separate groups
        shares = [t for t in " ".join(lines[:lines.index(rows[1])]).split() if t.endswith("%")]
        self.assertEqual(shares, ["60%", "20%", "20%", "20%", "60%", "60%", "20%"])
        heads = [dash.plain(line) for line in view["columns"]]
        self.assertEqual([t for t in heads[0].split() if t != "│"], ["Kind", "Valid", "Source"])
        self.assertEqual(heads[0].count("│"), 3)

    def test_summary_share(self):
        self.assertEqual([dash.share(n, r) for n, r in ((35, 46), (0, 46), (1, 300), (299, 300), (5, 5), ("?", 5))],
                         ["76%", "", "<1%", ">99%", "100%", ""])

    def test_summary_shows_shares_beside_counts_when_wide(self):
        on, off, auto = self.f.projects()
        on = replace(on, path=Path("C:/p"))
        lines = [dash.plain(line) for line in dash.summary_table(dash.State((on,), screen="summary"), 200)["body"]]
        self.assertIn("3 │ 3 100%", " ".join(lines[0].split()))
        self.assertFalse(any(numbers(l) == [] for l in lines))

    def test_summary_greys_each_share_and_keeps_the_name_column_to_its_names(self):
        write(self.f.store / "active" / "link.md",
              record("link", kind="pointer", valid="until 2027-01-01", source="https://example.org"))
        on, off, auto = self.f.projects()
        on = replace(on, path=Path("C:/p"))
        view = dash.summary_table(dash.State((on,), screen="summary"), 200)
        for line in view["body"][:2]:  # the project row and Total
            parts = [(text.strip(), role) for text, role in line.parts if text.strip()]
            shares = [(text, role) for text, role in parts if text.endswith("%")]
            self.assertGreaterEqual(len(shares), 5)
            self.assertTrue(all(role == "dim" for _, role in shares), shares)
            self.assertFalse([t for t, role in parts if role == "dim" and not t.endswith("%")])
        row = dash.plain(view["body"][0])
        self.assertLess(row.index("4"), 20)  # the count sits beside the short name, not across the screen
        self.assertIn("From file/URL", dash.plain(view["columns"][1]))

    def test_summary_shortens_source_labels_before_the_others_and_never_flips_to_stacked(self):
        on, off, auto = self.f.projects()
        on = replace(on, path=Path("C:/p"))
        first, stacked = {}, []
        for width in range(70, 200):
            view = dash.summary_table(dash.State((on,), screen="summary"), width)
            labels = dash.plain(view["columns"][1])
            if "Project" not in labels:
                stacked.append(width)
                continue
            kind = "full" if "From owner" in labels else "source" if "Pointer" in labels and "File/URL" in labels                 else "short" if "Ptr" in labels else "other"
            first.setdefault(kind, width)
        self.assertLess(first["short"], first["source"])
        self.assertLess(first["source"], first["full"])
        self.assertNotIn("other", first)
        self.assertTrue(all(w < first["short"] for w in stacked), stacked)  # stacked only below the inline widths

    def test_summary_unreadable_file_shows_question_marks(self):
        on, off, auto = self.f.projects()
        bad = dash.Record(self.root / "x.md", dash.UNREADABLE, "x", reason=dash.UNREADABLE, check_error=True)
        broken = replace(on, active=(*on.active, bad))
        rows = count_rows(dash.summary_table(dash.State((broken,), screen="summary"), 100))
        self.assertTrue(all(cell == "?" for cell in numbers(rows[0])[-11:]))
        self.assertEqual(numbers(rows[1])[1], "0")
        self.assertNotIn("Other", " ".join(dash.plain(l) for l in
                                          dash.summary_table(dash.State((broken,)), 100)["columns"]))

    def test_summary_lists_a_store_whose_settings_are_unreadable(self):
        on, off, auto = self.f.projects()
        unknown = replace(on, system=dash.UNKNOWN)
        rows = count_rows(dash.summary_table(dash.State((unknown, auto)), 100))
        self.assertIn("A Switched", rows[0])
        self.assertEqual(numbers(rows[0])[-11:], numbers(rows[1])[-11:])

    def test_summary_leaves_malformed_valid_and_source_out_of_those_columns(self):
        on, off, auto = self.f.projects()
        for valid, source in (("", ""), ("until tbd", "owner 2026-12-1"), ("until ", "chat"),
                              ("forever", "owner undated")):
            with self.subTest(valid=valid, source=source):
                odd = dash.Record(self.root / "y.md", "", "y", kind="rule", valid=valid, source=source, reason="held")
                counts = dash.summary_counts([odd])
                self.assertEqual((counts["Records"], counts["Rule"]), (1, 1))
                self.assertEqual(sum(counts[c] for c in ("Standing", "Expiring", "From owner", "From file/URL")), 0)
        good = [dash.Record(self.root / "z.md", "", "z", kind="status", valid=v, source=s)
                for v, s in (("until 2027-01-01", "https://example.org"), ("until the course ends", "C:/x.md"),
                             ("until 2027-01-01", "~/notes.md"))]
        counts = dash.summary_counts(good)
        self.assertEqual((counts["Expiring"], counts["From file/URL"]), (3, 3))
        write(self.f.store / "active" / "nosrc.md", record("nosrc", source=""))
        on2 = next(p for p in self.f.projects() if p.path == self.f.on)
        self.assertTrue(next(r for r in on2.active if r.key == "nosrc").reason)

    def test_summary_narrow_puts_names_on_their_own_line(self):
        on, off, auto = self.f.projects()
        state = dash.State((on, off, auto), screen="summary")
        rows = [dash.plain(line) for line in dash.summary_table(state, 70)["body"]]
        self.assertIn("A Switched", rows[0])
        self.assertTrue(rows[1].split()[0].isdigit())
        self.assertLessEqual(max(map(dash.cell_width, rows)), 70)

    def test_forecast_and_archive(self):
        on, off, auto = self.f.projects()
        self.assertEqual([p.path for p in (on, off, auto)], [self.f.on, self.f.off, self.f.auto])
        self.assertEqual([p.system for p in (on, off, auto)], ["memgate", dash.OFF, dash.AUTO])
        self.assertEqual((on.loaded, len(on.active), len(on.waiting), len(on.held)), (2, 3, 1, 1))
        self.assertEqual(on.active[1].reason, "expired 2026-11-29")
        self.assertEqual(on.waiting[0].key, "maybe")
        self.assertEqual(on.held[0].reason, "source needs a date")
        self.assertEqual([(r.rev, r.date, r.reason) for r in on.history],
                         [("2", "2026-10-15", "project closed"), ("1", "2026-09-05", "Replaced by rev 2 on 2026-09-05")])
        self.assertEqual((off.loaded, len(off.active)), (0, 1))
        self.assertEqual([(r.key, r.description) for r in auto.auto], [("Weekly review", "Use the Friday checklist.")])

    def test_last_change_ignores_transcript_activity(self):
        stamp = dt.datetime(2026, 9, 10, 12).timestamp()
        memory = self.f.session / "memory"
        for path in [*memory.iterdir(), memory]:
            os.utime(path, (stamp, stamp))
        self.assertEqual(self.f.projects()[2].changed, "2026-09-10")

    def test_switched_requires_both_settings_and_a_command(self):
        path = self.f.on / ".claude" / "settings.local.json"
        for value, expected in (({"autoMemoryEnabled": False, "description": "memgate"}, dash.MISSING_HOOK),
                                ({"autoMemoryEnabled": True, "hooks": {"SessionStart": [{"hooks": [
                                    {"type": "command", "command": "py hook.py session-start"}]}]}}, dash.OFF),
                                ({"autoMemoryEnabled": False, "hooks": {"SessionStart": [{"hooks": [
                                    {"type": "command", "command": "python3 -I '/opt/my tools/hook.py' session-start"}]}]}},
                                 "memgate"),
                                ({"autoMemoryEnabled": False, "hooks": {"SessionStart": [{"hooks": [
                                    {"type": "command", "command": "~/memgate/other.py"}]}]}}, dash.MISSING_HOOK),
                                ({"autoMemoryEnabled": False, "hooks": {"SessionStart": [{"hooks": [
                                    {"type": "prompt", "prompt": "memgate"}]}]}}, dash.MISSING_HOOK)):
            write(path, json.dumps(value))
            self.assertEqual(self.f.projects()[0].system, expected)

    def test_only_a_session_start_command_switches_on_memgate(self):
        auto_folder(self.f.sessions, "mangled-A", self.f.on)
        path = self.f.on / ".claude" / "settings.local.json"
        config = json.loads(path.read_text(encoding="utf-8"))
        commands = config["hooks"].pop("SessionStart")
        config["hooks"]["Stop"] = commands
        write(path, json.dumps(config))
        project = self.f.projects()[0]
        self.assertEqual(project.system, "memgate store, start hook missing")
        self.assertEqual(project.loaded, 0)
        state = dash.State((project,))
        self.assertIn("memgate, start hook missing", "\n".join(rendered(state, 80, 24)))
        self.assertIn("A new session here gets 0 records.", "\n".join(rendered(keys(state, "enter"), 80, 24)))
        saved_auto = keys(state, "enter", "tab", "tab", "tab", "tab")
        self.assertEqual(saved_auto.rows[0].key, "Weekly review")
        config["hooks"]["SessionStart"] = commands
        write(path, json.dumps(config))
        self.assertEqual(self.f.projects()[0].loaded, 2)

    def test_unreadable_files_are_listed_and_loaded_count_is_unknown(self):
        active = self.f.store / "active"
        (active / "invalid.md").write_bytes(b"\xff")
        (self.f.store / "quarantine" / "bad.md").mkdir()
        (self.f.store / "archive" / "bad.rev1.md").write_bytes(b"\xff")
        (self.f.session / "memory" / "bad.md").mkdir()
        original = Path.read_bytes

        def read(path):
            if path == active / "daily.md":
                path.rename(self.root / "moved.md")
            if path == active / "today.md":
                raise PermissionError("locked")
            return original(path)

        with patch.object(Path, "read_bytes", read):
            on, off, auto = self.f.projects()
        self.assertIsNone(on.loaded)
        for rec in on.active:
            if rec.key == "expires":
                self.assertIn("expired", rec.reason)
            elif rec.key == "invalid":
                self.assertEqual((rec.check_error, rec.reason), (False, "not UTF-8"))
            else:
                self.assertEqual((rec.check_error, rec.reason), (True, "could not read"))
        self.assertEqual({r.key for r in on.active}, {"daily", "expires", "invalid", "today"})
        self.assertEqual((len(on.waiting), len(off.active), len(auto.auto)), (1, 1, 2))
        state = dash.State((on, off, auto))
        self.assertIn("? loaded", rendered(state, 80, 24)[1])
        for project, section, key in ((on, "Loaded", "daily"), (on, "Held", "bad"),
                                     (on, "History", "bad.rev1"), (auto, dash.AUTO_SECTION, "bad")):
            detail = dash.State((project,), screen="project", section_index=project.sections.index(section))
            row = next(i for i, r in enumerate(detail.rows) if r.key == key)
            detail = replace(detail, row=row)
            selected = next(line for line in rendered(detail, 80, 24) if line.startswith("> "))
            self.assertIn("could not read", selected)
            self.assertIn("could not read", rendered(keys(detail, "enter"), 80, 24))

    def test_invalid_utf8_active_record_is_held_and_the_rest_still_load(self):
        bad = self.f.store / "active" / "bad.md"
        bad.write_bytes(b"Some text \xff still visible")
        write(bad.with_name("wrong-name.md"), record("bad"))
        before = digest_tree(self.root)
        state = dash.refresh(dash.State(()), self.f.home, self.f.sessions, TODAY)
        self.assertEqual(digest_tree(self.root), before)
        self.assertEqual(state.notice, "")
        self.assertEqual(state.project.loaded, 2)
        self.assertIn("2 loaded", rendered(state, 80, 24)[1])
        detail = keys(state, "enter")
        self.assertEqual(detail.rows[0].path, bad)
        self.assertEqual(detail.rows[0].reason, "not UTF-8")
        self.assertEqual(detail.rows[-1].reason, "file name differs from the key")
        self.assertIn("Would be held: not UTF-8", "\n".join(rendered(detail, 80, 24)))
        self.assertIn("Some text � still visible", rendered(keys(detail, "enter"), 80, 24))

    def test_invalid_utf8_in_auto_memory_preserves_the_description_and_body(self):
        path = self.f.session / "memory" / "weekly.md"
        path.write_bytes(b"---\nname: Weekly review\ndescription: Friday \xff checklist\n---\nFirst\xfeLast")
        state = dash.refresh(dash.State(()), self.f.home, self.f.sessions, TODAY)
        self.assertEqual(state.notice, "")
        project = keys(state, "j", "enter")
        self.assertEqual(project.project.path, self.f.auto)
        self.assertIn("Friday � checklist", "\n".join(rendered(project, 80, 24)))
        self.assertIn("First�Last", rendered(keys(project, "enter"), 80, 24))

    def test_bad_mapping_line_preserves_good_lines_and_other_projects(self):
        mapping = self.f.home / "projects.tsv"
        first, *rest = mapping.read_bytes().splitlines(keepends=True)
        mapping.write_bytes(b"".join([first, b"bad\t\xff\n", *rest]))
        state = dash.refresh(dash.State(()), self.f.home, self.f.sessions, TODAY)
        self.assertEqual([p.path for p in state.projects], [self.f.on, self.f.off, self.f.auto])
        self.assertIn("Partial view", state.notice)

    def test_locked_mapping_keeps_auto_memory_visible_at_startup(self):
        mapping = self.f.home / "projects.tsv"
        original = Path.open

        def open_file(path, *args, **kwargs):
            if path == mapping:
                raise PermissionError("mapping locked")
            return original(path, *args, **kwargs)

        with patch.object(Path, "open", open_file):
            state = dash.refresh(dash.State(()), self.f.home, self.f.sessions, TODAY)
        self.assertEqual([p.path for p in state.visible_projects], [self.f.auto])
        self.assertIn("Partial view", state.notice)

    def test_partial_folder_read_updates_the_view_and_failed_gather_keeps_previous_data(self):
        before = keys(self.start(), "enter", "down", "enter")
        original = Path.iterdir

        def list_folder(path):
            if path == self.f.store / "active":
                raise PermissionError("locked")
            return original(path)

        with patch.object(Path, "iterdir", list_folder):
            partial = dash.refresh(dash.State(()), self.f.home, self.f.sessions, TODAY)
            after = dash.refresh(before, self.f.home, self.f.sessions, TODAY)
        self.assertEqual(len(partial.visible_projects), 3)
        self.assertIsNone(partial.project.loaded)
        self.assertIn("Could not read the folder", "\n".join(rendered(keys(partial, "enter"), 80, 24)))
        self.assertEqual(after.projects, partial.projects)
        self.assertEqual((after.screen, after.section, after.rows), ("project", "Loaded", ()))
        self.assertIn("Partial view: 1 item could not be read", rendered(after, 80, 24))
        with patch.object(dash, "gather", side_effect=OSError("drive unavailable")):
            failed = dash.refresh(before, self.f.home, self.f.sessions, TODAY)
        self.assertEqual(replace(failed, notice=""), before)
        self.assertIn("Keeping previous data", failed.notice)
        recovered = dash.refresh(failed, self.f.home, self.f.sessions, TODAY)
        self.assertEqual(recovered, before)

    def test_partial_data_at_startup_on_r_and_after_release(self):
        (self.f.session / "memory" / "locked.md").mkdir()
        (self.f.store / "archive" / "locked.md").mkdir()
        strokes = iter(("r", "enter", "tab", "a", "q"))

        def read_key():
            key = next(strokes)
            if key == "r":
                write(self.f.store / "active" / "another.md", record("another"))
            return key

        def simulate_drop(state, home):
            selected = state.rows[state.row]
            self.assertEqual(selected.key, "maybe")
            selected.path.rename(self.f.store / "archive" / "maybe.rev1.md")

        with patch.object(dash, "interactive_terminal", return_value=True), \
             patch.object(dash, "dashboard_screen", nullcontext), patch.object(dash, "draw") as draw, \
             patch.object(dash.Keyboard, "read", side_effect=read_key), \
             patch.object(dash.Keyboard, "discard_input"), patch.object(dash, "act_on_record", simulate_drop):
            self.assertEqual(dash.main(["--memgate-home", str(self.f.home), "--claude-projects", str(self.f.sessions),
                                        "--today", TODAY.isoformat()]), 0)
        start, manual, _, waiting, after = [call.args[0] for call in draw.call_args_list]
        for state in (start, manual, after):
            self.assertIn("Partial view: 2 items could not be read", rendered(state, 80, 24))
        self.assertEqual((start.project.loaded, manual.project.loaded), (2, 3))
        self.assertEqual([r.key for r in waiting.rows], ["maybe"])
        self.assertEqual((after.screen, after.section, after.rows), ("project", "Waiting for you", ()))
        self.assertIn("No entries in Waiting for you.", rendered(after, 80, 24))

    def test_older_transcript_supplies_cwd_when_newer_files_cannot(self):
        folder = self.f.session
        newest = folder / "newest.jsonl"
        locked = folder / "locked.jsonl"
        vanished = folder / "vanished.jsonl"
        for i, path in enumerate([folder / "recent.jsonl", newest, locked, vanished]):
            if path != folder / "recent.jsonl":
                write(path, "{}\n" * 10 + json.dumps({"cwd": str(self.root / "wrong")}))
            os.utime(path, (100100 + i, 100100 + i))
        original = Path.open
        attempted = []

        def open_file(path, *args, **kwargs):
            if path.suffix == ".jsonl":
                attempted.append(path)
            if path == locked:
                raise PermissionError("locked")
            if path == vanished:
                raise FileNotFoundError("gone")
            return original(path, *args, **kwargs)

        with patch.object(Path, "open", open_file):
            on, off, auto = self.f.projects()
        self.assertEqual(attempted, [vanished, locked, newest, folder / "recent.jsonl"])
        self.assertEqual((on.path, off.path, auto.path), (self.f.on, self.f.off, self.f.auto))
        self.assertEqual(len(auto.auto), 1)

    def test_unknown_path_folder_can_be_browsed_without_guessing_settings(self):
        for file in self.f.session.glob("*.jsonl"):
            file.write_bytes(b"not JSON\n\xff\n" + b'{"cwd":"relative"}\n')
        # A relative folder name must never be used for settings lookup.
        original = dash.memory_system
        with patch.object(dash, "memory_system", wraps=original) as system:
            projects = self.f.projects()
        self.assertTrue(all(call.args[0].is_absolute() for call in system.call_args_list))
        auto = next(p for p in projects if p.system == dash.AUTO)
        state = dash.State((auto,))
        for view in (state, keys(state, "enter")):
            self.assertIn("mangled-C (path unknown)", "\n".join(rendered(view, 100, 24)))
        self.assertIn("Full checklist.", rendered(keys(state, "enter", "enter"), 80, 24))

    def test_join_keeps_auto_memories_for_unswitched_store(self):
        auto_folder(self.f.sessions, "mangled-B", self.f.off)
        auto_folder(self.f.sessions, "mangled-A", self.f.on)
        on, off, auto = self.f.projects()
        self.assertFalse(on.auto)
        self.assertEqual((off.loaded, len(off.auto), len(auto.auto)), (0, 1, 1))
        state = keys(self.start(), "j", "enter", "tab", "tab", "tab", "tab")
        self.assertEqual(state.section, dash.AUTO_SECTION)
        display = " ".join(" ".join(rendered(state, 80, 24)).split())
        self.assertIn("Weekly review", display)
        self.assertIn("gets 0 checked records.", display)
        self.assertIn("auto memory (1 file)", display)

    def test_bad_settings_leave_other_projects_visible(self):
        write(self.f.on / ".claude" / "settings.local.json", "{")
        on, off, auto = self.f.projects()
        self.assertEqual(on.system, dash.UNKNOWN)
        self.assertIsNone(on.loaded)
        self.assertEqual((len(on.waiting), len(off.active), len(auto.auto)), (1, 1, 1))
        display = " ".join(rendered(keys(self.start(), "j", "enter"), 120, 40))
        self.assertIn("What a new session gets is unknown.", display)

    def test_switched_worktree_uses_its_shared_store(self):
        worktree = self.root / "work" / "D Worktree"
        auto_folder(self.f.sessions, "mangled-D", worktree)
        settings = Path(".claude/settings.local.json")
        write(worktree / settings, (self.f.on / settings).read_text(encoding="utf-8"))
        with patch.object(dash.mem, "project_root", return_value=self.f.on):
            on, _, _, shared = self.f.projects()
            self.assertEqual(shared.path, worktree)
            self.assertEqual(shared.loaded, on.loaded)
            self.assertEqual(shared.waiting, on.waiting)
            self.assertTrue(dash.release_target_matches(shared, shared.waiting[0], self.f.home))
            totals = rendered(self.start(), 80, 24)[1]
            self.assertIn("4 projects   2 loaded   1 waiting for you   1 other held", totals)

    def test_forecast_handles_duplicate_keys_bad_names_and_dates(self):
        write(self.f.store / "active" / "copy.md", record("daily"))
        on = self.f.projects()[0]
        self.assertEqual(on.loaded, 1)
        self.assertIn("duplicate key", on.active[0].reason)
        self.assertIn("file name", on.active[0].reason)
        write(self.f.store / "active" / "bad-date.md", record("bad-date", verified="2026-02-31"))
        on, off, auto = self.f.projects()
        # an impossible date holds that record only; the others are still counted (memgate 1.2)
        self.assertEqual(on.loaded, 1)
        bad = next(r for r in on.active if "calendar date" in r.reason)
        self.assertFalse(bad.check_error)
        self.assertEqual((off.system, auto.system), (dash.OFF, dash.AUTO))
        write(self.f.store / "active" / "bad-until.md", record("bad-until", kind="status", valid="until 2027-04-31"))
        on = self.f.projects()[0]
        self.assertEqual(on.loaded, 1)
        bad = next(r for r in on.active if "2027-04-31 is not a calendar date" in r.reason)
        self.assertFalse(bad.check_error)

    def test_gather_writes_nothing(self):
        before = digest_tree(self.root)
        self.f.projects()
        self.f.projects()
        self.assertEqual(digest_tree(self.root), before)

    def test_render(self):
        for width, height in ((80, 24), (120, 40)):
            state = replace(self.start(), width=width, height=height)
            def screen(strokes, *fragments):
                lines = rendered(keys(state, *strokes), width, height)
                self.assertLessEqual(len(lines), height)
                self.assertTrue(all(len(line) <= width and dash.cell_width(line) <= width for line in lines))
                words = " ".join(" ".join(lines).split())
                for fragment in fragments:
                    self.assertIn(fragment, words)
            screen([], "Memory by project", "3 projects 2 loaded 1 waiting for you 1 other held",
                   "memgate, not switched on", "C Automatic")
            screen(["enter"], "A new session here gets 2 records. 1 waits for your decision.",
                   "1 is held for other reasons.", "Verified")
            screen(["enter", "down"], "Would be held at next start: expired 2026-11-29")
            screen(["enter", "tab"], "owner decides: still needed?", "a decide")
            screen(["enter", "tab", "tab"], "source needs a date")
            screen(["enter", "tab", "tab", "tab"], "project closed")
            screen(["j", "enter"], "These auto memories are not checked.", "Use the Friday checklist.")
            screen(["j", "enter", "enter"], "weekly.md", "Full checklist.")
            screen(["?"], "Loaded", "Held", "Waiting for you", "Valid", "Verified", "Kind", "PgUp")

    def test_navigation_and_long_record(self):
        state = self.start()
        detail = keys(state, "enter")
        self.assertEqual(state.screen, "projects")
        self.assertEqual(keys(detail, "a"), detail)
        self.assertEqual(keys(detail, "tab", "a").screen, "release")
        self.assertEqual(keys(detail, "tab", "tab", "a").screen, "project")
        self.assertEqual(keys(detail, "tab", "tab", "tab", "tab"), detail)
        self.assertEqual(keys(state, "pgdn", "pgup", "down", "k"), state)
        viewed = keys(detail, "enter", "pgdn", "j")
        self.assertGreater(viewed.scroll, 1)
        self.assertIn("daily.md", " ".join(rendered(viewed, 80, 24)))
        end = keys(viewed, *(12 * ["pgdn"]))
        self.assertIn("Checklist line 60", "\n".join(rendered(end, 80, 24)))
        self.assertEqual(keys(viewed, "?", "esc").scroll, viewed.scroll)
        self.assertEqual(keys(viewed, "backspace", "esc", "q").screen, "quit")
        self.assertEqual(keys(viewed, "pgup", "k").scroll, 0)
        self.assertEqual(keys(state, "j", "enter", "enter", "a").screen, "record")

    def test_visible_project_order_totals_and_toggle(self):
        on, off, auto = self.f.projects()
        base = Path(on.path.anchor)
        on = replace(on, path=base / "Z-switched")
        rich = replace(auto, path=base / "Y-three", auto=tuple(
            replace(auto.auto[0], path=self.root / f"{i}.md") for i in range(3)))
        auto = replace(auto, path=base / "B-one")
        off = replace(off, path=base / "C-staged")
        empty = replace(on, path=base / "A-empty", active=(), waiting=(), held=(), history=())
        unknown = replace(empty, path=base / "D-unknown", system=dash.UNKNOWN)
        state = dash.State((unknown, auto, off, empty, rich, on))

        def shown_names(state):
            lines = rendered(state, 140, 24)
            return [Path(line[2:].split()[0]).name for line in lines
                    if line.startswith(("> ", "  ")) and line[2:].startswith(str(base))]

        self.assertEqual(shown_names(state), ["Z-switched", "Y-three", "B-one", "C-staged"])
        totals, hint = rendered(state, 140, 24)[1:3]
        self.assertIn("show", totals.lower())
        self.assertIn("4 projects   2 loaded", totals)
        self.assertIn("4 auto memories", totals)
        self.assertTrue(rendered(state, 80, 24)[1].endswith("4 auto memories"))
        self.assertEqual(hint, "2 projects with no memory hidden (h to show)")
        state = keys(state, "down", "h")
        self.assertEqual(shown_names(state),
                         ["A-empty", "Z-switched", "Y-three", "B-one", "C-staged", "D-unknown"])
        self.assertIn("6 projects   ? loaded", rendered(state, 140, 24)[1])
        detail = keys(state, "enter")
        self.assertEqual(detail.project.path, rich.path)
        fewer = replace(rich, auto=())
        detail = dash.refreshed(detail, (on, auto, unknown, empty, fewer, off))
        self.assertEqual((detail.screen, detail.project.path), ("project", rich.path))
        hidden = keys(detail, "esc", "h")
        self.assertIn(keys(hidden, "enter").project.path, (on.path, auto.path, off.path))
        self.assertIn("3 projects with no memory hidden", rendered(hidden, 140, 24)[2])

    def test_hidden_projects_and_projects_with_only_one_kind_of_record(self):
        on = self.f.projects()[0]
        empty = replace(on, active=(), waiting=(), held=(), history=())
        state = dash.State((empty,))
        self.assertEqual(keys(state, "pgdn", "enter").screen, "projects")
        lines = rendered(state, 100, 24)
        self.assertIn("0 projects", lines[1])
        self.assertEqual(lines[2], "1 project with no memory hidden (h to show)")
        self.assertEqual(keys(state, "h", "enter").project.path, empty.path)
        for section in ("active", "waiting", "held", "history"):
            with self.subTest(section=section):
                records = getattr(on, section)
                if section == "active":
                    records = tuple(r for r in records if r.reason)
                state = dash.State((replace(empty, **{section: records}),))
                self.assertEqual(keys(state, "enter").screen, "project")
                self.assertIn("1 project", rendered(state, 100, 24)[1])

    def test_project_screen_abbreviates_only_home_paths(self):
        on = self.f.projects()[0]
        home = Path(on.path.anchor) / "owner"
        paths = (home, home / "work", home.with_name("ownerly") / "outside")
        state = dash.State(tuple(replace(on, path=path) for path in paths))
        with patch.object(Path, "home", return_value=home):
            lines = rendered(state, 140, 24)
            self.assertEqual([line[2:].split()[0] for line in lines[1:] if "memgate" in line],
                             ["~", str(Path("~") / "work"), str(paths[2])])
            selected = keys(state, "down")
            self.assertEqual(rendered(selected, 140, 24)[-2], str(Path("~") / "work"))
            detail = keys(selected, "enter")
            self.assertEqual(rendered(detail, 140, 24)[1], str(paths[1]))
            self.assertEqual(dash.release_command(detail.project, on.waiting[0])[4], str(paths[1]))

    def test_80_column_projects_table_preserves_the_header_and_unknown_path_suffix(self):
        on, off, auto = self.f.projects()
        name = "mangled-project-folder-" * 6
        unknown = replace(auto, path=Path(name))
        missing = replace(on, system=dash.MISSING_HOOK)
        for projects in ((unknown,), (off, missing, unknown)):
            with self.subTest(systems=[p.system for p in projects]):
                lines = rendered(dash.State(projects), 80, 24)
                heading = next(line for line in lines if line.startswith("  Project path "))
                end = heading.index("Memory system") - 1
                row = next(line for line in lines if "auto memory" in line[2:] and "(path unknown)" in line)
                label = row[2:end].rstrip()
                prefix, suffix = label.split(" ", 1)
                self.assertEqual(suffix, "(path unknown)")
                self.assertTrue(prefix and name.startswith(prefix))
                self.assertEqual(len(label), end - 2)
                self.assertTrue(all(dash.cell_width(line) <= 80 for line in lines))
                if missing in projects:
                    self.assertTrue(any("memgate, start hook missing" in line for line in lines))
                    self.assertTrue(any("memgate, not switched on" in line for line in lines))

    def test_key_columns_fit_the_longest_key_up_to_half_the_screen(self):
        on = self.f.projects()[0]
        for section_index, (field, next_label) in enumerate(
                (("active", "Kind"), ("waiting", "Reason"), ("held", "Reason"), ("history", "Rev"))):
            for length, width in ((4, 80), (35, 80), (47, 80), (47, 120)):
                with self.subTest(section=field, length=length, width=width):
                    record = getattr(on, field)[0]
                    key = "k" * length
                    project = replace(on, **{field: (replace(record, key="a"), replace(record, key=key))})
                    state = dash.State((project,), screen="project", section_index=section_index)
                    lines = rendered(state, width, 24)
                    heading = next(line for line in lines if line.lstrip().startswith("Key "))
                    expected = min(length, width // 2)
                    self.assertEqual(heading.index(next_label), 2 + expected + 1)
                    cell = key if length <= expected else key[:expected - 1] + "…"
                    self.assertTrue(any(line.startswith("  " + cell + " ") for line in lines))
                    self.assertTrue(all(dash.cell_width(line) <= width for line in lines))

    def test_valid_uses_space_left_by_short_keys(self):
        on = self.f.projects()[0]
        valid = "until the replacement is approved"
        record = replace(on.active[0], key="a", valid=valid)
        project = replace(on, active=(record,))
        lines = rendered(dash.State((project,), screen="project"), 80, 24)
        self.assertIn(valid, next(line for line in lines if line.startswith("> ")))

    def test_valid_is_readable_at_80_columns_with_or_without_notes(self):
        on = self.f.projects()[0]
        dated = replace(on.active[0], key="k" * 30, valid="until 2026-12-31")
        for reason in ("", "expired 2026-10-31", "x" * 200):
            project = replace(on, active=(dated, replace(on.active[0], reason=reason)))
            state = dash.State((project,), screen="project")
            lines = rendered(state, 80, 24)
            heading = next(line for line in lines if line.lstrip().startswith("Key "))
            self.assertEqual("At next start" in heading, bool(reason))
            self.assertIn("until 2026-12-31", next(line for line in lines if line.startswith("> ")))
            self.assertIn("standing", next(line for line in lines if line.lstrip().startswith("daily ")))
            self.assertTrue(all(dash.cell_width(line) <= 80 for line in lines))
        view = dash.project_table_detail(state, 160)
        heading, row = dash.plain(view["columns"][-1]), dash.plain(view["body"][1])
        self.assertLessEqual(dash.cell_width(row) - heading.index("At next start"), 32)

    def test_note_keeps_14_columns_with_a_40_character_key_and_long_valid_event(self):
        on = self.f.projects()[0]
        key = "k" * 40
        valid = "until the owner approves the replacement"
        row = replace(on.active[0], key=key, valid=valid, reason="source needs a date")
        state = dash.State((replace(on, active=(row,)),), screen="project")
        lines = rendered(state, 80, 24)
        heading = next(line for line in lines if line.lstrip().startswith("Key "))
        selected = next(line for line in lines if line.startswith("> "))
        self.assertIn(key, selected)
        self.assertIn("until…", selected)
        note = selected[heading.index("At next start"):]
        self.assertEqual(note, "Would be held…")
        self.assertEqual(dash.cell_width(note), 14)
        self.assertTrue(all(dash.cell_width(line) <= 80 for line in lines))

    def test_non_console_gets_a_message_before_the_dashboard_reads_anything(self):
        with patch.object(dash.mem, "real_terminal", return_value=False) as console, \
             patch.object(sys.stdout, "isatty", return_value=True), \
             patch.object(dash, "gather") as gather, redirect_stderr(io.StringIO()) as error:
            self.assertEqual(dash.main(["--memgate-home", str(self.f.home),
                                        "--claude-projects", str(self.f.sessions)]), 1)
        console.assert_called_once_with()
        gather.assert_not_called()
        self.assertIn("interactive terminal", error.getvalue())
        if os.name == "nt":
            with open(os.devnull, "w") as output, patch.object(sys, "stdout", output), \
                 patch.object(dash.mem, "real_terminal", return_value=True):
                self.assertFalse(dash.interactive_terminal())

    def test_posix_horizontal_arrows_are_consumed_without_going_back(self):
        keyboard = dash.Keyboard()
        with patch.object(os, "name", "posix"), patch("select.select", return_value=([], [], [])):
            for sequence in (b"\x1b[C", b"\x1b[D", b"\x1bOC", b"\x1bOD"):
                keyboard.pending.extend(bytes([c]) for c in sequence + b"j")
                self.assertIsNone(keyboard.read())
                self.assertEqual(keyboard.read(), "j")
            keyboard.pending.append(b"\x1b")
            self.assertEqual(keyboard.read(), "esc")

    def test_discard_input_drains_keys_on_both_platforms(self):
        keyboard = dash.Keyboard()
        win = Mock()
        win.kbhit.side_effect = [True, True, False]
        posix = Mock()
        for platform, module, api in (("nt", "msvcrt", win), ("posix", "termios", posix)):
            keyboard.pending.append(b"q")
            with patch.object(os, "name", platform), patch.dict(sys.modules, {module: api}):
                keyboard.discard_input()
            self.assertFalse(keyboard.pending)
        self.assertEqual(win.getwch.call_count, 2)
        posix.tcflush.assert_called_once_with(sys.stdin.fileno(), posix.TCIFLUSH)

    def test_release_discards_keys_before_reading_the_next_dashboard_key(self):
        events = []
        strokes = iter(("enter", "tab", "a", "q"))

        def read():
            events.append(key := next(strokes))
            return key

        with patch.object(dash, "interactive_terminal", return_value=True), \
             patch.object(dash, "dashboard_screen", nullcontext), patch.object(dash, "draw"), \
             patch.object(dash.Keyboard, "read", side_effect=read), \
             patch.object(dash, "act_on_record", side_effect=lambda *_: events.append("decision")), \
             patch.object(dash.Keyboard, "discard_input", side_effect=lambda: events.append("flush")):
            self.assertEqual(dash.main(["--memgate-home", str(self.f.home), "--claude-projects", str(self.f.sessions),
                                        "--today", TODAY.isoformat()]), 0)
        self.assertEqual(events, ["enter", "tab", "a", "decision", "flush", "q"])

    def test_refresh_preserves_identity_and_handles_removal(self):
        state = keys(self.start(), "enter", "down", "enter", "?")
        write(self.f.store / "active" / "ahead.md", record("ahead"))
        new = dash.refreshed(state, self.f.projects())
        self.assertEqual((new.screen, new.help_from, new.rows[new.row].key), ("help", "record", "expires"))
        (self.f.store / "active" / "expires.md").unlink()
        new = dash.refreshed(new, self.f.projects())
        self.assertEqual(keys(new, "esc").screen, "project")

    def test_release_argv_environment_and_file_identity_without_running_it(self):
        state = keys(self.start(), "enter", "tab", "a")
        r = state.rows[state.row]
        argv = [sys.executable, "-I", str(HERE / "mem.py"), "--cwd", str(self.f.on), "release", "--key", "maybe"]
        self.assertEqual(dash.release_command(state.project, r), argv)
        with patch.object(dash.mem, "project_root", return_value=self.f.on), \
             patch.object(dash.subprocess, "run") as run, patch("builtins.input", return_value=""):
            dash.act_on_record(state, self.f.home)
            run.assert_called_once_with(argv, env={**os.environ, "MEMGATE_HOME": str(self.f.home)})
            self.assertFalse(dash.release_target_matches(state.project, r, self.root / "other"))
            self.assertFalse(dash.release_target_matches(state.project, replace(r, key="review"), self.f.home))
            write(r.path, record("maybe", held="needs verification"))
            self.assertFalse(dash.release_target_matches(state.project, r, self.f.home))

    def test_display_of_control_characters_and_wide_text(self):
        text = "  " + "界" * 90 + "\x1b[2J\n\nlast line"
        lines = dash.wrap(text, 17)
        self.assertTrue(all(dash.cell_width(line) <= 17 for line in lines))
        self.assertIn(r"\x1b[2J", "".join(lines))
        self.assertNotIn("\x1b", "".join(lines))
        self.assertEqual(lines[-2:], ["", "last line"])
        self.assertEqual("".join(lines), dash.printable(text.splitlines()[0]) + "last line")

    def test_empty_store_and_small_terminal(self):
        state = dash.State(tuple(dash.gather(self.root / "absent", self.root / "missing", TODAY)))
        self.assertEqual(keys(state, "enter", "pgdn").screen, "projects")
        self.assertIn("No projects found", "\n".join(rendered(state, 80, 24)))
        lines = rendered(keys(self.start(), "enter", "enter"), 20, 4)
        self.assertEqual(len(lines), 4)
        self.assertTrue(all(len(line) <= 20 for line in lines))


    # ---------- item 32: search, kind, marks, next-session preview, similar records ----------
    def test_search_and_kind_narrow_the_rows_and_survive_a_refresh(self):
        write(self.f.store / "active" / "status1.md", record("status1", kind="status"))
        state = keys(self.start(), "enter")
        loaded = len(state.rows)
        typed = keys(state, "/", "d", "a", "i", "q")
        self.assertTrue(typed.typing)
        self.assertEqual(typed.query, "daiq")  # q is typed, not quit
        typed = keys(typed, "backspace", "enter")
        self.assertFalse(typed.typing)
        self.assertEqual([r.key for r in typed.rows], ["daily"])
        self.assertIn("Loaded 1 of " + str(loaded), "\n".join(rendered(typed, 100, 30)))
        self.assertIn("Search: dai", "\n".join(rendered(typed, 100, 30)))
        self.assertEqual(dash.refreshed(typed, tuple(self.f.projects())).query, "dai")
        self.assertEqual(keys(typed, "esc").query, "")
        self.assertEqual(keys(typed, "esc").screen, "project")  # the first Esc clears, the next goes back
        self.assertEqual(keys(typed, "esc", "esc").screen, "projects")
        self.assertEqual(keys(state, "/", "x", "esc").query, "")
        kinds = keys(state, "f")
        self.assertEqual(kinds.kind_filter, "rule")
        self.assertEqual(keys(kinds, "f").kind_filter, "status")
        self.assertEqual([r.key for r in keys(kinds, "f").rows], ["status1"])
        self.assertEqual(keys(kinds, "f", "f").kind_filter, "")
        self.assertIn("match the search", "\n".join(rendered(keys(state, "/", "z", "z", "enter"), 100, 30)))
        self.assertEqual(keys(keys(typed, "esc", "esc"), "enter").query, "")  # another project starts clean

    def test_marks_new_and_expires_soon(self):
        old = self.f.store / "active" / "daily.md"
        stamp = dt.datetime(2026, 11, 1, 12).timestamp()
        os.utime(old, (stamp, stamp))
        fresh = self.f.store / "active" / "today.md"
        stamp = dt.datetime(2026, 11, 29, 12).timestamp()
        os.utime(fresh, (stamp, stamp))
        ahead = self.f.store / "active" / "maybe-later.md"
        write(ahead, record("later"))
        stamp = dt.datetime(2026, 12, 25, 12).timestamp()
        os.utime(ahead, (stamp, stamp))
        self.assertEqual(dash.marks(ahead, "standing", TODAY), "")  # written after "today": not new
        ahead.unlink()
        self.assertEqual(dash.marks(old, "standing", TODAY), "")
        self.assertEqual(dash.marks(old, "until 2026-12-07", TODAY), "expires soon")
        self.assertEqual(dash.marks(old, "until 2026-12-08", TODAY), "")
        self.assertEqual(dash.marks(fresh, "until 2026-11-30", TODAY), "new, expires soon")
        on = self.f.projects()[0]
        by_key = {r.key: r for r in on.active}
        self.assertEqual(by_key["daily"].mark, "")
        self.assertEqual(by_key["today"].mark, "new, expires soon")
        state = keys(dash.State((on,)), "enter")
        wide = rendered(state, 120, 30)
        self.assertIn("Mark", next(line for line in wide if line.lstrip().startswith("Key ")))
        self.assertIn("new, expires soon", next(line for line in wide if line.lstrip().startswith("today ")))
        event = replace(on, active=(replace(by_key["today"], valid="until the owner says to turn it back on"),))
        row = next(line for line in rendered(keys(dash.State((event,)), "enter"), 100, 30) if line.startswith("> "))
        self.assertIn("new, expires soon", row)  # a long event in Valid gives up room for Mark
        self.assertIn("until the", row)
        narrow = rendered(state, 60, 30)
        self.assertTrue(all(dash.cell_width(line) <= 60 for line in narrow))
        today = keys(state, "/", "t", "o", "d", "a", "y", "enter", "enter")
        self.assertIn("Marked: new, expires soon", "\n".join(rendered(today, 100, 30)))

    def hook_root(self):
        # The fixture sits inside memgate's own repository; the hook would find each project's own folder.
        return patch.object(dash.mem, "project_root", side_effect=lambda cwd: Path(cwd))

    def test_preview_shows_the_next_session_text_and_leaves_the_store_alone(self):
        before = digest_tree(self.f.store)
        text, parts, note = dash.next_session_text(self.f.store, TODAY)
        self.assertEqual(digest_tree(self.f.store), before)
        self.assertEqual(note, "")
        self.assertEqual(sum(n for _, n in parts), len(text))
        self.assertEqual([name for name, _ in parts], ["Instructions", "Loaded records", "Held records"])
        self.assertIn("daily", text)
        held = text[text.index("## Needs re-check"):]
        self.assertIn("expires", held)  # its date has passed: the check holds it, on the copy only
        self.assertEqual(parts[2][1], len(held) + 1)
        with self.hook_root():
            state = dash.make_preview(keys(self.start(), "enter"), self.f.home, TODAY)
        self.assertEqual(state.screen, "preview")
        self.assertEqual(state.preview[0], text)
        screen = "\n".join(rendered(state, 100, 30))
        self.assertIn(f"{len(text):,} characters", screen)
        self.assertIn("Loaded records", screen)
        self.assertTrue(all(dash.cell_width(line) <= 80 for line in rendered(state, 80, 24)))
        self.assertIn("Held records", "\n".join(rendered(state, 50, 24)))  # the legend wraps, not cut
        self.assertEqual(keys(state, "esc").screen, "project")
        self.assertGreater(keys(replace(state, height=8), "pgdn").scroll, 0)
        self.assertEqual(digest_tree(self.f.store), before)
        # Refreshing Help opened over the preview goes back to the project, not to a preview it no longer has.
        again = dash.refreshed(keys(state, "?"), self.f.projects())
        self.assertEqual(keys(again, "esc").screen, "project")
        rendered(keys(again, "esc"), 100, 30)
        # The store the hook would pick, not the dashboard's registration.
        elsewhere = keys(self.start(), "enter")
        with patch.object(dash.mem, "project_root", return_value=self.root / "somewhere else"):
            empty = dash.make_preview(elsewhere, self.f.home, TODAY)
        self.assertIn("adds nothing", "\n".join(rendered(empty, 100, 24)))
        for system, why in (("auto memory", "gets nothing from memgate"), (dash.UNKNOWN, "can't be told")):
            other = replace(elsewhere, projects=(replace(elsewhere.project, system=system),))
            shown = "\n".join(rendered(dash.make_preview(other, self.f.home, TODAY), 100, 24))
            self.assertIn(why, shown)
            self.assertNotIn("adds nothing", shown)
            self.assertEqual(dash.closest_pairs(other.project, self.f.home)[0], ())

    def test_preview_shows_each_part_of_the_start_list_against_its_own_cap(self):
        text, parts, note = dash.next_session_text(self.f.store, TODAY, 3)
        self.assertEqual(sum(n for _, n in parts), len(text))
        self.assertEqual([name for name, _ in parts][3:], ["Part 2"])  # all fit there; part 3 sends nothing
        self.assertIn("## Memories, part 2 (memgate)", text)
        self.assertIn("in part 2", text[:text.index("## Memories, part 2")])
        with self.hook_root():
            state = dash.make_preview(keys(self.start(), "enter"), self.f.home, TODAY)
        shown = "\n".join(rendered(replace(state, preview=(text, parts, note)), 100, 40))
        self.assertIn("Part 1: ", shown)
        self.assertIn(f"Part 2: {parts[3][1] - 2:,} characters of its own 10,000", shown)
        self.assertTrue(all(dash.cell_width(line) <= 50 for line in rendered(replace(state, preview=(text, parts, note)), 50, 24)))
        def header(ps):  # lines above the scrolling text at 50x24 (Codex: seven parts filled the screen)
            lines = rendered(replace(state, preview=(text, ps, note)), 50, 24)
            return next(i for i, line in enumerate(lines) if "What memgate" in line)
        seven = tuple(parts[:3]) + tuple((f"Part {k}", 9000) for k in range(2, 8))
        self.assertEqual(header(seven), header(parts))
        with self.hook_root(), patch.object(dash.mem, "start_parts", return_value=3):
            self.assertEqual(dash.make_preview(keys(self.start(), "enter"), self.f.home, TODAY).preview[0], text)

    def test_preview_says_when_it_cannot_match_the_session(self):
        write(self.f.store / "pending" / "maybe.json", json.dumps({"key": "maybe", "state": "applying"}))
        write(self.f.store / "pending" / "waiting.json", json.dumps({"key": "review", "state": "asked"}))
        outside = self.root / "outside"
        write(outside / "secret.md", record("secret"))
        try:
            import _winapi
            _winapi.CreateJunction(str(outside), str(self.f.store / "active" / "far.md"))
            _winapi.CreateJunction(str(outside), str(self.f.store / "pending" / "far.json"))
        except (ImportError, OSError):
            (self.f.store / "active" / "far.md").mkdir()
            (self.f.store / "pending" / "far.json").mkdir()
        before = digest_tree(self.f.store)
        text, parts, note = dash.next_session_text(self.f.store, TODAY)
        self.assertEqual(digest_tree(self.f.store), before)
        self.assertIn("approved release was interrupted (maybe)", note)
        self.assertNotIn("maybe, review", note)  # only a release that was approved and interrupted
        self.assertIn("2 entry(ies)", note)  # the linked record and the linked request
        self.assertNotIn("secret", text)
        with self.hook_root():
            state = dash.make_preview(keys(self.start(), "enter"), self.f.home, TODAY)
        self.assertIn("interrupted", "\n".join(rendered(state, 100, 30)))
        (self.f.store / "active" / "far.md").rmdir()  # removes the junction, not its target
        (self.f.store / "pending" / "far.json").rmdir()
        self.assertTrue((outside / "secret.md").exists())
        for name in ("maybe.md", "review.md"):  # nothing left to show, but a release is still unfinished
            (self.f.store / "quarantine" / name).unlink()
        for name in ("daily.md", "expires.md", "today.md"):
            (self.f.store / "active" / name).unlink()
        with self.hook_root():
            unsure = "\n".join(rendered(dash.make_preview(keys(self.start(), "enter"), self.f.home, TODAY), 100, 24))
        self.assertIn("can't be shown", unsure)
        self.assertNotIn("adds nothing", unsure)
        try:
            import _winapi
            (self.f.store / "active").rmdir()
            _winapi.CreateJunction(str(outside), str(self.f.store / "active"))
        except (ImportError, OSError):
            self.skipTest("can't make a junction here")
        try:
            text, parts, note = dash.next_session_text(self.f.store, TODAY)
            self.assertEqual(text, "")
            self.assertIn("is a link or on another machine", note)
        finally:
            (self.f.store / "active").rmdir()

    def write_meaning(self, vectors):
        recs, _ = dash.universe.records([self.f.projects()[0]])
        entries = {r["id"]: {"sha": dash.mem.sha256(r["text"]), "vec": vectors[r["key"]]}
                   for r in recs if r["key"] in vectors}
        write(self.f.home / dash.universe.MEANING_FILE,
              json.dumps({"model": dash.universe.MODEL, "made": "2026-12-01T10:00:00", "records": entries}))

    def test_similar_pairs_side_by_side_with_reversible_choices_only(self):
        for key in ("plan", "notes", "odd", "short"):
            write(self.f.store / "active" / f"{key}.md",
                  record(key, body=f"About {key}.", **({"source": "https://example.org", "valid": "until 2099-01-01"}
                                                         if key == "plan" else {})))
        state = keys(self.start(), "enter")
        none = dash.make_pairs(state, self.f.home)
        self.assertEqual(none.pairs, ())
        self.assertIn("embed.py", none.pairs_note)
        self.write_meaning({"daily": [1, 0, 0], "expires": [1, 0, 0], "plan": [0.9, 0.1, 0],
                            "today": [0, 0, 1], "notes": [0, 0.2, 1], "odd": [1, float("nan"), 0],
                            "short": [1, 0]})
        state = keys(dash.State(tuple(self.f.projects())), "enter")
        with self.hook_root():
            found = dash.make_pairs(state, self.f.home)
        self.assertEqual(found.screen, "pairs")
        got = [(round(s, 2), a.key, b.key) for s, a, b in found.pairs]
        self.assertEqual([g[1:] for g in got], [("daily", "plan"), ("notes", "today")])
        self.assertGreater(got[0][0], got[1][0])
        # expires is held at the next start; odd has a non-number and short another length: all left out.
        self.assertIn("2 loaded record(s) have no usable fingerprint", found.pairs_note)
        self.assertIn("ranks", "\n".join(rendered(found, 100, 30)))
        pair = keys(found, "enter")
        self.assertEqual(pair.screen, "pair")
        default = patch.object(dash.mem, "home", return_value=self.f.home)
        with self.hook_root(), default, patch.dict(os.environ, {"MEMGATE_HOME": ""}):
            screen = "\n".join(rendered(replace(pair, height=200), 100, 200))
            stacked = rendered(replace(pair, height=200), 50, 200)
            self.assertTrue(all(dash.cell_width(line) <= 50 for line in rendered(pair, 50, 24)))
        with self.hook_root():  # another home than the default: a pasted command would miss it
            other = "\n".join(rendered(replace(pair, height=200), 100, 200))
        self.assertIn("No commands are shown", other)
        self.assertNotIn("Retire daily:", other)
        self.assertIn("Meaning similarity", screen)
        self.assertIn("It ranks how close the two are", screen)
        self.assertIn("Checklist line 0", screen)
        self.assertIn("Reversible:", screen)
        self.assertNotIn("Retire daily:", screen)  # the owner's: only through their approval box
        self.assertIn("Retire or reword daily: it is yours", screen)
        self.assertIn("propose retire|update", screen)
        self.assertIn("Retire plan:", screen)
        self.assertIn("Permanent: none", screen)
        self.assertLess(screen.index("Reversible:"), screen.index("Permanent: none"))
        self.assertIn("source: owner 2026-01-01", stacked)  # one after the other: the full width each
        with patch.object(dash.mem, "project_root", return_value=self.root / "somewhere else"), default, \
                patch.dict(os.environ, {"MEMGATE_HOME": ""}):
            wrong = "\n".join(rendered(replace(pair, height=200), 100, 200))
            elsewhere = dash.closest_pairs(state.project, self.f.home)
        self.assertEqual(elsewhere[0], ())  # the hook reads another store: none of these load
        self.assertIn("No record from the store", elsewhere[1])
        unread = self.f.home / dash.mem.project_id(self.root / "somewhere else")
        write(unread / "active" / "fresh.md", record("fresh"))
        with patch.object(dash.mem, "project_root", return_value=self.root / "somewhere else"):
            unlisted = dash.closest_pairs(state.project, self.f.home)
        self.assertEqual(unlisted[0], ())  # records the dashboard didn't read: say so, not "none load"
        self.assertIn("hasn't read the store", unlisted[1])
        self.assertNotIn("Retire plan:", wrong)  # mem.py would act on another store's file
        self.assertIn("No command for plan", wrong)
        self.assertEqual(keys(pair, "esc").screen, "pairs")
        self.assertEqual(keys(found, "down").pair_index, 1)
        self.assertEqual(keys(dash.refreshed(keys(pair, "?"), self.f.projects()), "esc").screen, "project")
        write(self.f.store / "active" / "today.md", record("today", body="Changed.", valid="until 2026-11-30"))
        with self.hook_root():
            stale = dash.make_pairs(keys(dash.State(tuple(self.f.projects())), "enter"), self.f.home)
        self.assertIn("3 loaded record(s)", stale.pairs_note)


class StyleTests(unittest.TestCase):
    def test_every_screen_line_fits_and_wide_panels_have_sides(self):
        with fixture_directory() as root:
            f = Fixture(root)
            state = dash.State(tuple(f.projects()), fancy=True)
            for width in (24, 80, 99, 100, 140):
                for strokes in ((), ("enter",), ("enter", "enter"), ("?",)):
                    with self.subTest(width=width, strokes=strokes):
                        lines = dash.render(keys(state, *strokes), width, 24)
                        self.assertEqual(len(lines), 24)
                        self.assertTrue(all(dash.cell_width(line) <= width for line in lines))
                        top = next(i for i, line in enumerate(lines) if line.startswith("╭─"))
                        bottom = next(i for i, line in enumerate(lines) if line.startswith("╰"))
                        inside = lines[top + 1:bottom]
                        sided = all(line.startswith("│ ") and line.endswith(" │") for line in inside)
                        self.assertEqual(sided, width >= 100)

    def test_colour_is_added_after_record_text_is_made_printable(self):
        esc = chr(27)
        parts = dash.flatten(dash.Line(((f"evil{esc}[2Jtext", "waiting"),), base="sel"), 40)
        painted = dash.paint(parts, True)
        self.assertNotIn(f"{esc}[2J", painted)
        self.assertIn(r"\x1b[2J", painted)
        self.assertTrue(painted.startswith(f"{esc}[7m"))
        self.assertEqual(dash.paint(parts, False), r"evil\x1b[2Jtext" + " " * 25)

    def test_bar_keeps_its_colour_in_a_highlighted_row(self):
        esc = chr(27)
        self.assertEqual(dash.paint((("▆▆", "sel+loaded"), ("x", "sel+loaded")), True),
                         f"{esc}[32m▆▆{esc}[0m{esc}[7mx{esc}[0m")

    def test_clipping_keeps_roles_and_marks_the_cut(self):
        parts = dash.flatten(dash.Line((("abc", "loaded"), ("defgh", "held"))), 6)
        self.assertEqual(parts, (("abc", "loaded"), ("de", "held"), ("…", "held")))

    def test_stacked_bar_shares_a_scale_and_shows_every_nonzero_value(self):
        def runs(values, scale, color=False):
            return [(t, r) for t, r in dash.stacked(values, ("loaded", "waiting", "held"), scale, 10, color) if t.strip()]
        self.assertEqual(runs((10, 0, 0), 10), [("█" * 10, "loaded")])
        self.assertEqual(runs((5, 0, 0), 10), [("█" * 5, "loaded")])
        self.assertEqual(runs((100, 1, 0), 101), [("█" * 9, "loaded"), ("▓", "waiting")])
        self.assertEqual(runs((1, 1, 1), 3, color=True), [("▆▆▆", "loaded"), ("▆▆▆", "waiting"), ("▆▆▆", "held")])
        self.assertEqual(dash.stacked((0, "?", 0), ("a", "b", "c"), 5, 4, False)[0], ("·   ", "dim"))
        self.assertEqual(sum(dash.cell_width(t) for t, _ in dash.stacked((7, 2, 1), ("a", "b", "c"), 10, 12, True)), 12)

    def test_key_bar_bolds_each_key_and_fills_the_width(self):
        parts = dash.flatten(dash.key_bar("Enter open   q quit"), 30)
        self.assertEqual("".join(t for t, _ in parts), " Enter open   q quit" + " " * 10)
        self.assertIn(("Enter", "bar+key"), parts)
        self.assertTrue(all(r.startswith("bar") for _, r in parts))

    def test_window_command_runs_this_dashboard_with_its_defaults(self):
        command = dash.window_command("C:/wt.exe")
        self.assertEqual(command[0], "C:/wt.exe")
        self.assertEqual(command[-3:], [sys.executable, "-I", str(Path(dash.__file__).resolve())])
        self.assertIsNone(dash.window_command(""))

    def test_terminal_detection(self):
        self.assertFalse(dash.colour_terminal({"NO_COLOR": "1"}))
        self.assertFalse(dash.colour_terminal({"TERM": "dumb"}))
        self.assertTrue(dash.colour_terminal({}))
        self.assertTrue(dash.fancy_terminal({"WT_SESSION": "x"}))
        self.assertEqual(dash.fancy_terminal({}), os.name != "nt")


ALIVE = "11111111-2222-4333-8444-555555555555"
GONE = "99999999-8888-4777-8666-555555555555"


class MapTests(unittest.TestCase):
    def setUp(self):
        self.root_cm = fixture_directory()
        root = self.root_cm.__enter__()
        self.addCleanup(self.root_cm.__exit__, None, None, None)
        self.home, self.sessions = root / "stores", root / "sessions"
        self.project = root / "work" / "Mapped"
        cited = root / "work" / "Mapped" / "README.md"
        write(cited, "readme")
        store = self.home / dash.mem.project_id(self.project)
        write(self.home / "projects.tsv", f"{store.name}\t{self.project}\n")
        hook = {"type": "command", "command": 'py -3.13 -I "x/memgate/hook.py" session-start'}
        write(self.project / ".claude" / "settings.local.json",
              json.dumps({"autoMemoryEnabled": False, "hooks": {"SessionStart": [{"hooks": [hook]}]}}))
        write(store / "active" / "from-gone.md", record("from-gone", origin="old-chat"))
        write(store / "active" / "from-alive.md", record("from-alive", origin="new-chat", source=str(cited)))
        write(store / "active" / "no-origin.md",
              record("no-origin", body="Breaks out? </script><script>alert(1)</script> & more",
                     source="https://example.com/x"))
        write(store / "active" / "quoted.md", record("quoted"))
        write(store / "active" / "failed.md", record("failed"))
        write(store / "active" / "other-store.md", record("other-store"))
        write(store / "active" / "mentioned.md", record("mentioned"))
        # A held copy with an active record's key is its own node.
        write(store / "quarantine" / "from-alive.md",
              record("from-alive", body="The held copy.", held="expired 2026-01-02: needs re-check"))
        (store / "archive").mkdir(parents=True)
        folder = self.sessions / dash.graph.folder_name(self.project)
        write(folder / "memory" / "old-chat.md",
              f"---\nname: old\nmetadata:\n  originSessionId: {GONE}\n---\nbody\n")
        write(folder / "memory" / "new-chat.md",
              f"---\nname: new\nmetadata:\n  originSessionId: {ALIVE}\n---\nbody\n")
        # A transcript that runs mem.py: the map no longer reads transcripts, so it links nothing.
        write(folder / f"{ALIVE}.jsonl", json.dumps({"message": {"content": [
            {"type": "tool_use", "id": "t1", "name": "Bash",
             "input": {"command": "py -3.13 -I C:/x/memgate/mem.py update --key no-origin --rev 1"}}]}}) + "\n"
            + json.dumps({"message": {"content": [{"type": "tool_result", "tool_use_id": "t1",
                                                   "content": "updated no-origin to rev 2"}]}}) + "\n")
        # Two held files with one key are two nodes.
        write(store / "quarantine" / "from-alive-2.md", record("from-alive", body="A second held copy."))

    def built(self):
        projects = dash.gather(self.home, self.sessions, TODAY)
        data = dash.graph.build(projects, self.sessions)
        self.assertEqual(len(data), 1)
        return data[0]

    def test_links_each_record_to_what_it_came_from(self):
        data = self.built()
        nodes = {n["id"]: n for n in data["nodes"]}
        edges = {(e["from"], e["to"], e["label"]) for e in data["edges"]}
        self.assertEqual(nodes["c:" + GONE]["status"], "gone")
        self.assertEqual(nodes["c:" + ALIVE]["status"], "on disk")
        self.assertIn(("c:" + GONE, "a:old-chat", "wrote"), edges)
        self.assertIn(("a:old-chat", "r:from-gone", "imported as"), edges)
        self.assertIn(("a:new-chat", "r:from-alive", "imported as"), edges)
        self.assertEqual(nodes["f:https://example.com/x"]["status"], "web page")
        cited = [n for n in data["nodes"] if n["type"] == "file" and n["label"] == "README.md"]
        self.assertEqual(cited[0]["status"], "exists")
        self.assertEqual(nodes["r:quarantine/from-alive"]["statement"], "The held copy.")
        self.assertEqual(nodes["r:quarantine/from-alive"]["held"], "held")
        self.assertEqual(nodes["r:quarantine/from-alive-2"]["statement"], "A second held copy.")
        # Conversations link only through an imported file; every other record points to unknown.
        self.assertFalse([e for e in edges if e[0].startswith("c:") and e[1].startswith("r:")])
        for key in ("no-origin", "failed", "quarantine/from-alive", "quarantine/from-alive-2"):
            self.assertIn(("u:", "r:" + key, "origin"), edges)

    def test_a_logged_write_links_its_record_to_the_conversation_that_made_it(self):
        store = self.home / dash.mem.project_id(self.project)
        pdir = store / "provenance"

        def logged(wid, file, session, op="add", sha=None, call_session=None):
            sha = sha or dash.mem.sha256_file(store / file)
            write(pdir / f"{wid}.json", json.dumps({
                "write_id": wid, "time": "2026-11-29T10:00:00+00:00", "epoch": 1.8e9, "op": op,
                "changes": [{"key": Path(file).stem, "file": file, "sha256": sha}], "session_id": session, "cwd": "x"}))
            if call_session:
                write(pdir / f"{wid}.call.toolu_1.json", json.dumps({
                    "write_id": wid, "tool_use_id": "toolu_1", "session_id": call_session, "how": "unverified"}))
        logged("aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa", "active/quoted.md", ALIVE, call_session=ALIVE)
        logged("bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb", "active/mentioned.md", GONE, op="update")
        logged("cccccccccccccccccccccccccccccccc", "active/failed.md", ALIVE, sha="0" * 64)
        data = self.built()
        nodes = {n["id"]: n for n in data["nodes"]}
        edges = {(e["from"], e["to"], e["label"]) for e in data["edges"]}
        self.assertIn(("c:" + ALIVE, "r:quoted", "add"), edges)
        self.assertIn(("c:" + GONE, "r:mentioned", "update (not bound to a call)"), edges)
        self.assertNotIn(("u:", "r:quoted", "origin"), edges)
        # changed since its last logged write: no conversation is claimed for it
        self.assertIn(("u:", "r:failed", "origin"), edges)
        self.assertFalse([e for e in edges if e[1] == "r:failed" and e[0].startswith("c:")])
        self.assertTrue(nodes["r:quoted"]["trail"].startswith(dict(dash.mem.AUDIT_STATES)["traced-unverified"]))
        self.assertTrue(nodes["r:failed"]["trail"].startswith(dict(dash.mem.AUDIT_STATES)["changed-outside"]))

    def test_a_missing_origin_file_keeps_its_name_and_an_unread_scan_is_not_gone(self):
        store = self.home / dash.mem.project_id(self.project)
        write(store / "active" / "lost.md", record("lost", origin="deleted-file"))
        write(store / "active" / "odd.md", record("odd", origin="../../elsewhere/secret"))
        data = self.built()
        nodes = {n["id"]: n for n in data["nodes"]}
        edges = {(e["from"], e["to"], e["label"]) for e in data["edges"]}
        self.assertEqual(nodes["a:deleted-file"]["status"], "missing")
        self.assertIn(("a:deleted-file", "r:lost", "imported as"), edges)
        self.assertEqual(nodes["a:../../elsewhere/secret"]["status"], "not checked")
        projects = dash.gather(self.home, self.sessions, TODAY)
        with patch.object(dash.graph.Path, "read_text", side_effect=PermissionError("denied")):
            errors = set()
            data = dash.graph.build(projects, self.sessions, errors)
        nodes = {n["id"]: n for n in data[0]["nodes"]}
        self.assertEqual(nodes["a:old-chat"]["status"], "unreadable")
        self.assertIn(("a:old-chat", "r:from-gone", "imported as"),
                      {(e["from"], e["to"], e["label"]) for e in data[0]["edges"]})
        self.assertTrue(errors)
        projects, errors = dash.gather(self.home, self.sessions, TODAY), set()
        with patch.object(dash.graph.os, "scandir", side_effect=PermissionError("denied")):
            data = dash.graph.build(projects, self.sessions, errors)
        self.assertTrue(errors)
        statuses = {n["status"] for n in data[0]["nodes"] if n["id"].startswith("c:")}
        self.assertNotIn("gone", statuses)

    def test_an_origin_that_links_out_of_the_memory_folder_is_not_opened(self):
        outside = self.sessions.parent / "outside.md"
        write(outside, f"---\nname: x\nmetadata:\n  originSessionId: {GONE}\n---\nbody\n")
        link = self.sessions / dash.graph.folder_name(self.project) / "memory" / "linked.md"
        try:
            link.symlink_to(outside)
        except OSError:
            self.skipTest("cannot create a symbolic link here")
        store = self.home / dash.mem.project_id(self.project)
        write(store / "active" / "via-link.md", record("via-link", origin="linked"))
        nodes = {n["id"]: n for n in self.built()["nodes"]}
        self.assertEqual(nodes["a:linked"]["status"], "not checked")

    def test_files_on_another_machine_are_neither_opened_nor_probed(self):
        projects = dash.gather(self.home, self.sessions, TODAY)
        with patch.object(dash.graph, "remote", return_value=True), \
                patch.object(dash.graph.Path, "read_text", side_effect=AssertionError("opened")), \
                patch.object(dash.graph.os.path, "exists", side_effect=AssertionError("probed")):
            data = dash.graph.build(projects, self.sessions)
        nodes = {n["id"]: n for n in data[0]["nodes"]}
        self.assertEqual(nodes["a:old-chat"]["status"], "not checked")
        cited = [n for n in data[0]["nodes"] if n["type"] == "file" and n["label"] == "README.md"]
        self.assertEqual(cited[0]["status"], "not checked")

    def test_the_dashboard_map_counts_what_the_fresh_read_missed(self):
        real = dash.gather

        def partial(*args, errors=None, **kw):
            errors.add(Path("unreadable-file"))
            return real(*args, errors=errors, **kw)
        with patch.object(dash, "gather", partial), patch.object(dash, "open_file", return_value=False):
            state = dash.make_map(dash.State(()), self.home, self.sessions, TODAY)
        self.assertIn("1 item could not be read", state.notice)
        page = (self.home / "map.html").read_text(encoding="utf-8")
        self.assertIn('"unreadable": 1', page)

    def test_an_empty_map_still_renders(self):
        text = dash.graph.page([], unreadable=2)
        blob = re.search(r'<script type="application/json" id="data">(.*?)</script>', text, re.S)[1]
        self.assertEqual(json.loads(blob), {"projects": [], "unreadable": 2})

    def test_page_cannot_be_broken_by_record_text_and_loads_nothing(self):
        text = dash.graph.page([self.built()])
        self.assertEqual(text.count("</script>"), 2)
        self.assertNotIn("<script>alert", text)
        self.assertNotRegex(text, r"(?i)\s(src|href|action)\s*=")
        policy = re.search(r'Content-Security-Policy" content="([^"]+)"', text)[1]
        self.assertIn("default-src 'none'", policy)
        for block in (dash.graph.SCRIPT, dash.graph.STYLE):
            self.assertIn(dash.graph.csp_hash(block), policy)
            self.assertIn(block, text)
        blob = re.search(r'<script type="application/json" id="data">(.*?)</script>', text, re.S)[1]
        statements = [n.get("statement", "") for n in json.loads(blob)["projects"][0]["nodes"]]
        self.assertTrue(any("</script><script>alert(1)" in s for s in statements))

    def test_the_universe_flag_writes_the_page_and_changes_no_store_file(self):
        store = self.home / dash.mem.project_id(self.project)
        before = digest_tree(store), digest_tree(self.sessions)
        out = io.StringIO()
        with patch("sys.stdout", out):
            code = dash.main(["--universe", "--memgate-home", str(self.home), "--claude-projects",
                              str(self.sessions), "--today", TODAY.isoformat()])
        self.assertEqual(code, 0)
        self.assertEqual(Path(out.getvalue().strip()), (self.home / "universe.html").absolute())
        self.assertTrue((self.home / "universe.html").is_file())
        self.assertEqual(before, (digest_tree(store), digest_tree(self.sessions)))

    def test_writing_the_map_changes_no_store_file(self):
        store = self.home / dash.mem.project_id(self.project)
        before = digest_tree(store), digest_tree(self.sessions)
        target = dash.graph.write_map(dash.gather(self.home, self.sessions, TODAY), self.sessions, self.home)
        self.assertEqual(target, self.home / "map.html")
        self.assertEqual(before, (digest_tree(store), digest_tree(self.sessions)))


if __name__ == "__main__":
    unittest.main()

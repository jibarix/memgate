import json
from pathlib import Path
import re
import sys
import types
import unittest
from unittest.mock import patch

HERE = Path(__file__).resolve().parent
sys.dont_write_bytecode = True
sys.path.insert(0, str(HERE))
import dash
import embed
import universe
from test_dash import TODAY, digest_tree, fixture_directory, record, write


class UniverseTests(unittest.TestCase):
    def setUp(self):
        cm = fixture_directory()
        root = cm.__enter__()
        self.addCleanup(cm.__exit__, None, None, None)
        self.home, self.sessions = root / "stores", root / "sessions"
        self.sessions.mkdir()
        self.alpha, self.beta = root / "work" / "Alpha", root / "work" / "Beta"
        lines = []
        for project, recs in ((self.alpha, {"db-hand": "Apply postgres migrations by hand with psql.",
                                            "colours": "Charts use the validated palette."}),
                              (self.beta, {"db-drift": "Postgres migrations drift unless applied with psql.",
                                           "invoices": "Invoices are issued only when asked.",
                                           "odd": "Nothing alike here whatsoever."})):
            store = self.home / dash.mem.project_id(project)
            lines.append(f"{store.name}\t{project}\n")
            for key, body in recs.items():
                write(store / "active" / f"{key}.md", record(key, body=body))
        write(self.home / "projects.tsv", "".join(lines))

    def projects(self):
        return dash.gather(self.home, self.sessions, TODAY)

    def built(self, errors=None):
        return universe.build(self.projects(), self.home, errors)

    def ids(self, data, view):
        keys = [n["key"] for n in data["nodes"]]
        return {frozenset((keys[e["a"]], keys[e["b"]])): e["label"] for e in data["views"][view]}

    def save_meaning(self, vectors, model=universe.MODEL):
        recs, _ = universe.records(self.projects())
        entries = {r["id"]: {"sha": dash.mem.sha256(r["text"]), "vec": vectors[r["key"]]} for r in recs if r["key"] in vectors}
        write(self.home / universe.MEANING_FILE, json.dumps({"model": model, "made": "2026-12-01T10:00:00", "records": entries}))

    def test_records_from_every_project_share_one_graph_linked_by_uncommon_words(self):
        data = self.built()
        self.assertEqual({n["key"] for n in data["nodes"]}, {"db-hand", "colours", "db-drift", "invoices", "odd"})
        self.assertEqual([p["name"] for p in data["projects"]], ["Beta", "Alpha"])
        links = self.ids(data, "words")
        label = links[frozenset(("db-hand", "db-drift"))]
        self.assertTrue(label.startswith("shared words: "))
        self.assertEqual(set(label.removeprefix("shared words: ").split(", ")), {"postgres", "migrations", "psql"})
        self.assertNotIn("odd", {k for pair in links for k in pair})

    def test_meaning_links_come_from_saved_fingerprints_and_skip_changed_text(self):
        self.assertFalse(self.built()["meaning"]["saved"])
        self.save_meaning({"db-hand": [1, 0, 0], "db-drift": [0.9, 0.1, 0], "invoices": [0, 1, 0], "odd": [0, 0, 1],
                           "colours": [0, 0.2, 1]})
        data = self.built()
        self.assertEqual(data["meaning"]["fresh"], 5)
        links = self.ids(data, "meaning")
        self.assertIn(frozenset(("db-hand", "db-drift")), links)
        self.assertIn(frozenset(("odd", "colours")), links)
        self.assertRegex(links[frozenset(("db-hand", "db-drift"))], r"^meaning similarity 0\.99$")
        store = self.home / dash.mem.project_id(self.alpha)
        write(store / "active" / "colours.md", record("colours", body="Charts now use another palette."))
        data = self.built()
        self.assertEqual(data["meaning"]["fresh"], 4)
        self.assertFalse(next(n for n in data["nodes"] if n["key"] == "colours")["meaning"])
        self.assertNotIn("colours", {k for pair in self.ids(data, "meaning") for k in pair})

    def test_fingerprints_from_another_model_are_not_used(self):
        self.save_meaning({"db-hand": [1, 0], "db-drift": [1, 0]}, model="some/other-model")
        data = self.built()
        self.assertEqual((data["meaning"]["fresh"], data["views"]["meaning"]), (0, []))

    def test_an_unreadable_meaning_file_is_counted_not_fatal(self):
        write(self.home / universe.MEANING_FILE, "{not json")
        errors = set()
        data = self.built(errors)
        self.assertFalse(data["meaning"]["saved"])
        self.assertEqual(errors, {self.home / universe.MEANING_FILE})

    def test_embed_reuses_unchanged_fingerprints_and_drops_gone_records(self):
        calls = []

        class Model:
            def __init__(self, name, **kw):
                self.name = name

            def embed(self, texts, batch_size=1):
                calls.extend(texts)
                return iter([[float(len(t)), 1.0] for t in texts])
        fake = types.ModuleType("fastembed")
        fake.TextEmbedding = Model
        with patch.dict(sys.modules, {"fastembed": fake}):
            embed.run(self.home, self.sessions, TODAY, out=lambda s: None)
            self.assertEqual(len(calls), 5)
            store = self.home / dash.mem.project_id(self.beta)
            (store / "active" / "odd.md").unlink()
            write(store / "active" / "invoices.md", record("invoices", body="Invoices go out on the first."))
            calls.clear()
            embed.run(self.home, self.sessions, TODAY, out=lambda s: None)
        self.assertEqual(calls, ["invoices: Invoices go out on the first."])
        saved = json.loads((self.home / universe.MEANING_FILE).read_text(encoding="utf-8"))
        self.assertEqual(saved["model"], universe.MODEL)
        self.assertEqual(len(saved["records"]), 4)
        self.assertEqual(self.built()["meaning"]["fresh"], 4)

    def test_page_cannot_be_broken_by_record_text_and_loads_nothing(self):
        store = self.home / dash.mem.project_id(self.alpha)
        write(store / "active" / "evil.md", record("evil", body="Breaks out? </script><script>alert(1)</script> & more"))
        text = universe.page(self.built())
        self.assertEqual(text.count("</script>"), 2)
        self.assertNotIn("<script>alert", text)
        self.assertNotRegex(text, r"(?i)\s(src|href|action)\s*=")
        policy = re.search(r'Content-Security-Policy" content="([^"]+)"', text)[1]
        self.assertIn("default-src 'none'", policy)
        for block in (universe.SCRIPT, universe.STYLE):
            self.assertIn(dash.graph.csp_hash(block), policy)
        blob = re.search(r'<script type="application/json" id="data">(.*?)</script>', text, re.S)[1]
        self.assertTrue(any("</script><script>alert(1)" in n["statement"] for n in json.loads(blob)["nodes"]))

    def test_the_dashboard_writes_the_universe_and_changes_no_store_file(self):
        stores = [self.home / dash.mem.project_id(p) for p in (self.alpha, self.beta)]
        before = [digest_tree(s) for s in stores]
        with patch.object(dash, "open_file", return_value=False):
            state = dash.make_universe(dash.State(()), self.home, self.sessions, TODAY)
        self.assertIn("Universe written to", state.notice)
        self.assertTrue((self.home / "universe.html").is_file())
        self.assertEqual(before, [digest_tree(s) for s in stores])


if __name__ == "__main__":
    unittest.main()

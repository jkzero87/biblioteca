#!/usr/bin/env python3
"""Tests for the topic tree: migrations 0001/0002, tree integrity (with merges), the embedding-model check,
full index rebuilds keeping the tree, duplicate merging and slug validation.

Run with the tree venv: .venv/bin/python src/test_arbol.py
Every test uses a temporary database built inside the test (tmp dir); the live library.db is never read.
"""
import json
import os
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
import arbol_store  # noqa: E402

ROOT = os.path.dirname(HERE)
REAL_DB = os.path.join(os.path.expanduser("~"), "biblioteca", "data", "library.db")
TREE = os.path.join(ROOT, "data", "arbol", "tree_v6.json")


def fresh_db(path, cards=("c1", "c2", "c3")):
    con = sqlite3.connect(path, isolation_level=None)
    con.execute("CREATE TABLE cards (id TEXT PRIMARY KEY, first_message TEXT)")
    for c in cards:
        con.execute("INSERT INTO cards VALUES (?, '')", (c,))
    return con


def schema(con):
    return sorted(r[0] for r in con.execute(
        "SELECT name FROM sqlite_master WHERE name NOT LIKE 'sqlite_%' AND name <> 'schema_migrations'"))


def add_node(con, nid, parent, depth, slug=None, source="model", model="m", revision="r"):
    con.execute("INSERT INTO nodes (id, parent_id, slug, title, description, depth, created_at, updated_at,"
                " embedding_model, embedding_model_revision, name_source) VALUES (?,?,?,?,?,?,?,?,?,?,?)",
                (nid, parent, slug or "n%d" % nid, "t", "d", depth, "x", "x", model, revision, source))


class MigrationTest(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.mkdtemp()
        self.con = fresh_db(os.path.join(self.dir, "library.db"))

    def tearDown(self):
        self.con.close()
        shutil.rmtree(self.dir)

    def test_up_applies_both_and_two_downs_restore_the_schema(self):
        before = schema(self.con)
        self.assertEqual(arbol_store.up(self.con), ["0001_arbol", "0002_arbol_v2", "0003_arbol_v5"])
        self.assertTrue({"nodes", "card_node", "card_embedding", "card_merge", "card_group"} <= set(schema(self.con)))
        self.assertEqual(arbol_store.down(self.con), "0003_arbol_v5")
        self.assertNotIn("session_summary", schema(self.con))
        self.assertEqual(arbol_store.down(self.con), "0002_arbol_v2")
        self.assertNotIn("card_merge", schema(self.con))
        self.assertEqual(arbol_store.down(self.con), "0001_arbol")
        self.assertEqual(schema(self.con), before)
        self.assertIsNone(arbol_store.down(self.con))
        self.assertEqual(self.con.execute("SELECT COUNT(*) FROM cards").fetchone()[0], 3)

    def test_up_with_nothing_pending_is_refused(self):
        arbol_store.up(self.con)
        with self.assertRaises(SystemExit):
            arbol_store.up(self.con)

    def test_0002_up_keeps_rows_and_down_maps_new_name_sources(self):
        arbol_store.up(self.con, until="0001_arbol")
        add_node(self.con, 0, None, 0, source="rule")
        arbol_store.up(self.con, until="0002_arbol_v2")
        add_node(self.con, 1, 0, 1, source="human")
        add_node(self.con, 2, 0, 1, source="pending")
        self.assertEqual(self.con.execute("SELECT COUNT(*) FROM nodes").fetchone()[0], 3)
        arbol_store.down(self.con)
        self.assertEqual(dict(self.con.execute("SELECT id, name_source FROM nodes")), {0: "rule", 1: "rule", 2: "model"})

    def test_name_source_and_merge_constraints(self):
        arbol_store.up(self.con)
        with self.assertRaises(sqlite3.IntegrityError):
            add_node(self.con, 0, None, 0, source="guess")
        add_node(self.con, 0, None, 0, source="rule")
        add_node(self.con, 1, 0, 1, slug="a")
        with self.assertRaises(sqlite3.IntegrityError):
            add_node(self.con, 2, 0, 1, slug="a")
        with self.assertRaises(sqlite3.IntegrityError):
            self.con.execute("INSERT INTO card_merge (card_id, canonical_id, node_id, cosine) VALUES ('c1', 'c1', 1, 0.99)")

    def test_card_group_counts_repeats_and_lists_sessions(self):
        arbol_store.up(self.con)
        add_node(self.con, 0, None, 0, source="rule")
        add_node(self.con, 1, 0, 1)
        self.con.execute("INSERT INTO card_node (card_id, node_id) VALUES ('c1', 1)")
        self.con.execute("INSERT INTO card_merge (card_id, canonical_id, node_id, cosine) VALUES ('c2', 'c1', 1, 0.95)")
        self.con.execute("INSERT INTO card_merge (card_id, canonical_id, node_id, cosine) VALUES ('c3', 'c1', 1, 0.94)")
        repeats, sessions = self.con.execute("SELECT repeats, merged_sessions FROM card_group").fetchone()
        self.assertEqual(repeats, 3)
        self.assertEqual(sorted(json.loads(sessions)), ["c2", "c3"])


class IntegrityTest(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.mkdtemp()
        self.con = fresh_db(os.path.join(self.dir, "library.db"))
        arbol_store.up(self.con)
        add_node(self.con, 0, None, 0, source="rule")
        add_node(self.con, 1, 0, 1)
        add_node(self.con, 2, 0, 1)
        self.con.execute("INSERT INTO card_node (card_id, node_id) VALUES ('c1', 1)")
        self.con.execute("INSERT INTO card_merge (card_id, canonical_id, node_id, cosine) VALUES ('c2', 'c1', 1, 0.95)")
        self.con.execute("INSERT INTO card_node (card_id, node_id) VALUES ('c3', 2)")

    def tearDown(self):
        self.con.close()
        shutil.rmtree(self.dir)

    def test_sound_tree_with_a_merge_has_no_problems(self):
        self.assertEqual(arbol_store.integrity(self.con), [])

    def test_cycle_is_reported(self):
        add_node(self.con, 3, 2, 2)
        self.con.execute("UPDATE nodes SET parent_id = 3, depth = 3 WHERE id = 2")
        self.assertTrue(any("cycle" in p for p in arbol_store.integrity(self.con)))

    def test_card_without_node_is_reported(self):
        self.con.execute("INSERT INTO cards VALUES ('c9', '')")
        self.assertIn("card c9 is in 0 nodes", arbol_store.integrity(self.con))

    def test_card_both_linked_and_merged_is_reported(self):
        self.con.execute("INSERT INTO card_node (card_id, node_id) VALUES ('c2', 1)")
        problems = arbol_store.integrity(self.con)
        self.assertIn("card c2 is both linked and merged", problems)
        self.assertIn("card c2 is in 2 nodes", problems)

    def test_merge_into_a_card_of_another_node_is_reported(self):
        self.con.execute("UPDATE card_merge SET node_id = 2 WHERE card_id = 'c2'")
        self.assertIn("card c2 is merged into c1, which is not in node 2", arbol_store.integrity(self.con))

    def test_card_on_internal_node_and_empty_node_are_reported(self):
        add_node(self.con, 3, 1, 2)
        add_node(self.con, 4, 2, 2)
        problems = arbol_store.integrity(self.con)
        self.assertIn("node 1 holds cards and has children", problems)
        self.assertIn("node 3 is empty", problems)

    def test_slug_repeating_an_ancestor_is_reported(self):
        add_node(self.con, 3, 2, 2, slug="n0")
        self.con.execute("INSERT INTO cards VALUES ('c6', '')")
        self.con.execute("UPDATE card_node SET node_id = 3 WHERE card_id = 'c3'")
        self.assertIn("node 3 slug 'n0' repeats ancestor 0", arbol_store.integrity(self.con))

    def test_second_root_is_reported(self):
        add_node(self.con, 9, None, 0, slug="otra", source="rule")
        self.con.execute("INSERT INTO cards VALUES ('c5', '')")
        self.con.execute("INSERT INTO card_node (card_id, node_id) VALUES ('c5', 9)")
        self.assertIn("expected one root, found 2", arbol_store.integrity(self.con))


class EmbeddingModelCheckTest(unittest.TestCase):
    def test_a_changed_model_or_revision_is_detected(self):
        d = tempfile.mkdtemp()
        try:
            con = fresh_db(os.path.join(d, "library.db"))
            arbol_store.up(con)
            add_node(con, 0, None, 0, source="rule", model="intfloat/multilingual-e5-small", revision="abc")
            con.execute("INSERT INTO card_embedding VALUES ('c1', 'intfloat/multilingual-e5-small', 'abc', x'00')")
            self.assertEqual(arbol_store.embedding_model_problems(con, "intfloat/multilingual-e5-small", "abc"), [])
            self.assertEqual(len(arbol_store.embedding_model_problems(con, "intfloat/multilingual-e5-small", "def")), 2)
            self.assertEqual(len(arbol_store.embedding_model_problems(con, "intfloat/multilingual-e5-base", "abc")), 2)
            con.close()
        finally:
            shutil.rmtree(d)


class RebuildKeepsTreeTest(unittest.TestCase):
    """A full build_index.py rebuild must leave nodes, card_node, card_embedding and card_merge identical."""

    def test_full_rebuild_keeps_the_tree(self):
        d = tempfile.mkdtemp()
        try:
            cards = os.path.join(d, "cards.jsonl")
            db = os.path.join(d, "library.db")
            with open(cards, "w") as fh:
                for i in range(3):
                    fh.write(json.dumps({"id": "session-%d" % i, "source": "/x", "start": "2026-11-0%dT00:00:00" % (i + 1),
                                         "end": None, "cwd": "/tmp", "first_message": "tarea %d" % i,
                                         "files_touched": [], "bash_commands": [], "familiar_terms": ["t%d" % i],
                                         "familiar_classes": ["read"], "tool_call_count": 0, "error_count": 0,
                                         "commit_hashes": [], "n_writes": 0, "n_commits": 0, "n_new_files": 0,
                                         "n_retrieval": 0, "command_classes": [], "file_classes": []}) + "\n")
            build = [sys.executable, os.path.join(HERE, "build_index.py"), "--cards", cards, "--db", db]
            subprocess.run(build, check=True, capture_output=True)
            con = sqlite3.connect(db, isolation_level=None)
            arbol_store.up(con)
            add_node(con, 0, None, 0, source="rule")
            add_node(con, 1, 0, 1, source="human")
            con.execute("INSERT INTO card_node (card_id, node_id) VALUES ('session-0', 1)")
            con.execute("INSERT INTO card_merge (card_id, canonical_id, node_id, cosine) VALUES ('session-1', 'session-0', 1, 0.97)")
            con.execute("INSERT INTO card_node (card_id, node_id) VALUES ('session-2', 1)")
            for c in ("session-0", "session-1", "session-2"):
                con.execute("INSERT INTO card_embedding VALUES (?, 'm', 'r', x'0102')", (c,))
            dump = lambda c: {t: c.execute("SELECT * FROM %s ORDER BY 1" % t).fetchall()  # noqa: E731
                              for t in ("nodes", "card_node", "card_embedding", "card_merge", "schema_migrations")}
            before = dump(con)
            con.close()
            out = subprocess.run(build, check=True, capture_output=True, text=True).stdout
            self.assertIn("tree tables carried over", out)
            con = sqlite3.connect(db, isolation_level=None)
            self.assertEqual(dump(con), before)
            self.assertEqual(arbol_store.integrity(con), [])
            self.assertIn("card_group", schema(con))
            con.close()
        finally:
            shutil.rmtree(d)


class PlacementHelpersTest(unittest.TestCase):
    def test_complete_linkage_does_not_chain_duplicates(self):  # cosine-only diagnostic variant ('a')
        try:
            import numpy as np
            import arbol_place
        except ImportError as exc:
            self.skipTest("tree venv needed: %s" % exc)
        # a~b and b~c above 0.92, a~c below: single linkage would chain all three
        a = np.array([1.0, 0.0])
        b = np.array([np.cos(0.3), np.sin(0.3)])
        c = np.array([np.cos(0.6), np.sin(0.6)])
        vec = {"a": a, "b": b, "c": c}
        start = {"a": "1", "b": "2", "c": "3"}
        self.assertLess(float(a @ c), 0.92)
        text = {"a": "x", "b": "x", "c": "x"}
        canon, merges = arbol_place.merge_duplicates(["a", "b", "c"], vec, start, text, 0.92, 0.60, conditions="a")
        self.assertEqual(len(merges), 1)
        self.assertEqual(len(canon), 2)
        for m in merges:
            self.assertGreater(float(vec[m["card"]] @ vec[m["canonical"]]), 0.92)

    def test_slug_must_share_a_term(self):
        import arbol_name
        terms = arbol_name.terms("Benchmarks del modelo 9B en español | proyecto: es-reasoning-finetune")
        self.assertTrue(arbol_name.shares_term("benchmark-9b", terms))
        self.assertTrue(arbol_name.shares_term("espanol", terms))
        self.assertTrue(arbol_name.shares_term("deepseek-harness", arbol_name.terms("proyecto: deepseek-harness")))
        self.assertFalse(arbol_name.shares_term("temas-varios", terms))
        self.assertEqual(arbol_name.slugify("Odín 3 / ADB"), "odin-3-adb")


class EntityRuleTest(unittest.TestCase):
    """The three-condition duplicate rule of src/arbol_rules.py."""

    def setUp(self):
        import arbol_rules
        self.r = arbol_rules

    def verdict(self, a, b, cos=0.97):
        return self.r.duplicate_verdict(cos, a, b, 0.92, 0.60)

    def test_venezuela_and_colombia_never_merge(self):
        self.assertIn("b", self.verdict("¿Quién es el presidente de Venezuela?", "¿Quién es el presidente de Colombia?"))
        # lowercase country names are not proper names, so the content-word Jaccard separates them
        self.assertIn("c", self.verdict("quien es el presidente de venezuela?", "quien es el presidente de colombia?"))

    def test_phase_1_and_phase_2_never_merge(self):
        self.assertEqual(self.verdict("Work in ~/biblioteca. Execute fase 1 only.", "Work in ~/biblioteca. Execute fase 2 only."), ["b"])
        self.assertEqual(self.r.entities("Phase 4 close-out, run 3"), {"4", "close-out", "3"})

    def test_different_line_ranges_never_merge(self):
        a = "Lee src/api.py líneas 1-40 y resume"
        b = "Lee src/api.py líneas 41-80 y resume"
        self.assertEqual(self.verdict(a, b), ["b"])
        self.assertEqual(self.r.entities("sed -n 1,40p src/api.py") & {"1", "40"}, {"1", "40"})

    def test_true_duplicates_merge(self):
        self.assertIsNone(self.verdict("quien es el presidente de colombia?", "QUIEN ES EL PRESIDENTE DE COLOMBIA?"))
        self.assertIsNone(self.verdict("Describe brevemente esta foto.", "Describe brevemente esta foto"))

    def test_cosine_below_threshold_fails_a(self):
        self.assertEqual(self.verdict("hola", "hola", cos=0.90), ["a"])

    def test_entity_normalization(self):
        self.assertEqual(self.r.entities("Usa la API de GitHub en Bogotá"), {"api", "github", "bogota"})
        self.assertEqual(self.r.entities("¿Quién ganó? Lee extractCard() en README-LINUX.md"), {"extractcard", "readme-linux.md"})
        self.assertEqual(self.r.entities("QUIEN ES EL PRESIDENTE DE COLOMBIA?"), set())

    def test_jaccard_and_content_words(self):
        self.assertEqual(self.r.content_words("¿Cuál es la banda de rock más grande?"), {"banda", "rock", "grande"})
        self.assertEqual(self.r.jaccard(set(), set()), 1.0)
        self.assertAlmostEqual(self.r.jaccard({"a", "b"}, {"b", "c"}), 1 / 3)

    def test_typo_tolerant_jaccard_in_c(self):
        a, b = "quien es el presidente de colombia?", "quien es el rpesidente de colombia?"
        self.assertIsNone(self.verdict(a, b))
        self.assertEqual(self.r.fuzzy_jaccard({"rpesidente", "colombia"}, {"presidente", "colombia"}), 1.0)
        self.assertLess(self.r.jaccard({"rpesidente", "colombia"}, {"presidente", "colombia"}), 0.6)
        # short words (< 5 letters) never match fuzzily
        self.assertEqual(self.r.fuzzy_jaccard({"rock"}, {"rocs"}), 0.0)

    def test_entities_stay_exact_in_b(self):
        self.assertIn("b", self.verdict("¿Quién preside Colombia hoy?", "¿Quién preside Columbia hoy?"))
        self.assertNotEqual(self.r.entities("Vive en Colombia"), self.r.entities("Vive en Columbia"))

    def test_real_work_veto(self):
        v = self.r.real_work_evidence
        self.assertEqual(v([("edit", {"file_path": "x"})]), ("edit", "tool"))
        self.assertEqual(v([("bash", {"command": "cd repo && git commit -m x"})]), ("bash", "git"))
        self.assertEqual(v([("bash", {"command": "echo hi >> notes.md"})]), ("bash", ">"))
        self.assertEqual(v([("bash", {"command": "sed -i 's/a/b/' f.txt"})]), ("bash", "sed -i"))
        self.assertEqual(v([("bash", {"command": "rm -f out.log"})]), ("bash", "mv/cp/rm"))
        self.assertIsNone(v([("bash", {"command": "ls -la 2>&1 | grep x > /dev/null"})]))
        self.assertIsNone(v([("read", {"path": "x"}), ("web_search", {"query": "git"})]))

    def test_probe_prompts(self):
        m = self.r.probe_matchers(["Describe brevemente esta foto.",
                                   "How many times is result_score defined in {sandbox}/research.py?"])
        self.assertTrue(self.r.is_probe("describe   brevemente esta foto", m))
        self.assertTrue(self.r.is_probe("How many times is result_score defined in /tmp/agente_eval_1/research.py?", m))
        self.assertFalse(self.r.is_probe("Describe esta foto con detalle", m))
        self.assertFalse(self.r.is_probe("", m))


class PrecomputedGroupingTest(unittest.TestCase):
    def test_complete_groups_keep_every_pair_allowed(self):
        try:
            import arbol_place
        except ImportError as exc:
            self.skipTest("tree venv needed: %s" % exc)
        ok_pairs = {("a", "b"), ("b", "c"), ("d", "e")}
        groups = arbol_place.complete_groups(["a", "b", "c", "d", "e"], lambda x, y: (x, y) in ok_pairs or (y, x) in ok_pairs)
        for g in groups:
            for x in g:
                for y in g:
                    if x != y:
                        self.assertTrue((x, y) in ok_pairs or (y, x) in ok_pairs)
        self.assertIn(sorted(["d", "e"]), [sorted(g) for g in groups])


class FichaSchemaTest(unittest.TestCase):
    """The v5 per-session summary (src/tnt_lib.py)."""

    def setUp(self):
        import tnt_lib
        self.t = tnt_lib
        self.projects = ["biblioteca", "jira-rag"]
        self.good = {"tema": "Fase 4 de la biblioteca", "proyecto": "biblioteca", "que_se_hizo": "Se midió el uso.",
                     "entidades": ["~/biblioteca"], "tipo": "trabajo", "confianza": 0.8}

    def test_valid_ficha_passes(self):
        self.assertEqual(self.t.validate_ficha(self.good, self.projects), [])
        schema = self.t.ficha_schema(self.projects)
        self.assertEqual(schema["properties"]["proyecto"]["enum"], ["biblioteca", "jira-rag", "ninguno"])
        self.assertFalse(schema["additionalProperties"])

    def test_word_limits_enums_and_range_are_enforced(self):
        bad = dict(self.good, tema=" ".join(["palabra"] * 13))
        self.assertTrue(any("tema tiene 13 palabras" in p for p in self.t.validate_ficha(bad, self.projects)))
        bad = dict(self.good, que_se_hizo=" ".join(["x"] * 41))
        self.assertTrue(any("que_se_hizo" in p for p in self.t.validate_ficha(bad, self.projects)))
        self.assertTrue(self.t.validate_ficha(dict(self.good, proyecto="otro"), self.projects))
        self.assertTrue(self.t.validate_ficha(dict(self.good, tipo="charla"), self.projects))
        self.assertTrue(self.t.validate_ficha(dict(self.good, confianza=1.5), self.projects))
        self.assertTrue(self.t.validate_ficha(dict(self.good, confianza=True), self.projects))
        self.assertTrue(self.t.validate_ficha({k: v for k, v in self.good.items() if k != "tipo"}, self.projects))
        self.assertTrue(self.t.validate_ficha(dict(self.good, extra=1), self.projects))


class TaxonomyConstraintTest(unittest.TestCase):
    """Slug and fan-out constraints on a model-proposed taxonomy (tnt_lib.taxonomy_problems)."""

    def setUp(self):
        import tnt_lib
        self.t = tnt_lib
        self.fixed = {"ia-local", "portafolio", "ia-local/biblioteca"}

    def node(self, path):
        return {"path": path, "titulo": "t", "descripcion": "una línea"}

    def test_valid_taxonomy(self):
        nodes = [self.node(p) for p in ("ia-local/biblioteca", "ia-local/biblioteca/fases", "ia-local/biblioteca/medicion",
                                        "portafolio/rag", "portafolio/rag/api", "portafolio/rag/datos")]
        self.assertEqual(self.t.taxonomy_problems(nodes, self.fixed), [])

    def test_slug_repeating_an_ancestor_is_rejected(self):
        nodes = [self.node(p) for p in ("ia-local/biblioteca", "ia-local/biblioteca/biblioteca", "ia-local/biblioteca/x")]
        self.assertTrue(any("repite el de un ancestro" in p for p in self.t.taxonomy_problems(nodes, self.fixed)))

    def test_bad_slug_depth_parent_and_fanout_are_rejected(self):
        probs = self.t.taxonomy_problems([self.node("ia-local/biblioteca"), self.node("ia-local/Búsqueda")], self.fixed)
        self.assertTrue(any("slug en minúsculas" in p for p in probs))
        probs = self.t.taxonomy_problems([self.node("ia-local/biblioteca"), self.node("ia-local/a/b/c/d")], self.fixed)
        self.assertTrue(any("entre 2 y 4 niveles" in p for p in probs))
        probs = self.t.taxonomy_problems([self.node("ia-local/biblioteca"), self.node("ia-local/nada/hijo")], self.fixed)
        self.assertTrue(any("su padre ia-local/nada no existe" in p for p in probs))
        probs = self.t.taxonomy_problems([self.node("ia-local/biblioteca"), self.node("portafolio/rag"),
                                          self.node("portafolio/rag/solo")], self.fixed)
        self.assertTrue(any("portafolio/rag: tiene 1 hijos" in p for p in probs))

    def test_fixed_project_cannot_be_removed_but_may_have_one_child(self):
        self.assertTrue(any("nodo fijo" in p for p in self.t.taxonomy_problems([self.node("portafolio/rag"),
                                                                                self.node("portafolio/rag/a"),
                                                                                self.node("portafolio/rag/b")], self.fixed)))
        self.assertEqual(self.t.taxonomy_problems([self.node("ia-local/biblioteca"), self.node("ia-local/biblioteca/fases")],
                                                  self.fixed), [])


@unittest.skipUnless(os.path.exists(TREE) and os.path.exists(REAL_DB), "needs data/arbol/tree_v6.json and library.db")
class PathSignalTest(unittest.TestCase):
    """v6: writes inside a project folder fix the project; reads hint; listing commands do not count."""

    HOME = "/home/u/"
    FOLDERS = {"models": "modelo-local", "jira-rag": "jira-rag", "deepseek-harness": "deepseek-harness"}

    def signals(self, calls, cwd="/home/u"):
        import tnt_lib
        return tnt_lib.path_signals([(c["name"], c["input"]) for c in calls], cwd, self.HOME, self.FOLDERS)

    def test_disk_usage_over_models_fixes_nothing(self):
        s = self.signals([{"name": "bash", "input": {"command": "du -sh ~/models/* | sort -h; df -h ~/models"}},
                          {"name": "bash", "input": {"command": "ls ~/models && find ~/models -size +1G && tree ~/models"}}])
        self.assertEqual(s["fixed"], [])
        self.assertEqual(s["hints"], [])

    def test_redirect_inside_project_fixes_it_and_git_is_seen(self):
        s = self.signals([{"name": "bash", "input": {"command": "cd ~/jira-rag && python3 x.py > out.json && git status"}}])
        self.assertEqual(s["fixed"], ["jira-rag"])
        self.assertTrue(s["used_git"])

    def test_reads_are_hints_only(self):
        s = self.signals([{"name": "read", "input": {"file_path": "/home/u/deepseek-harness/README.md"}},
                          {"name": "bash", "input": {"command": "cat ~/models/notes.txt"}}])
        self.assertEqual(s["fixed"], [])
        self.assertEqual(s["hints"], ["deepseek-harness", "modelo-local"])

    def test_edit_tool_and_cp_destination_fix(self):
        s = self.signals([{"name": "edit", "input": {"file_path": "/home/u/deepseek-harness/a.ts"}},
                          {"name": "bash", "input": {"command": "cp a.txt ~/models/b.txt"}}])
        self.assertEqual(s["fixed"], ["deepseek-harness", "modelo-local"])

    def test_dev_null_is_not_a_write(self):
        s = self.signals([{"name": "bash", "input": {"command": "cd ~/models && ls > /dev/null"}}])
        self.assertEqual(s["fixed"], [])


class TestRuleOrderTest(unittest.TestCase):
    """v6: veto, then duplicate group or probe, then empty or short, then the summary's tipo."""

    def rule(self, **kw):
        import tnt_v6
        args = {"veto": False, "group_size": 1, "is_probe": False, "words": 20, "tipo": "consulta", "min_words": 5}
        args.update(kw)
        return tnt_v6.test_rule(**args)

    def test_veto_beats_every_test_rule(self):
        self.assertEqual(self.rule(veto=True, group_size=5, is_probe=True, words=None, tipo="prueba"), (False, "rule:veto"))

    def test_duplicate_group_beats_consulta(self):
        self.assertEqual(self.rule(group_size=3), (True, "rule:duplicate-group"))
        self.assertEqual(self.rule(group_size=2), (False, None))

    def test_probe_empty_and_short(self):
        self.assertEqual(self.rule(is_probe=True), (True, "rule:probe"))
        self.assertEqual(self.rule(words=None), (True, "rule:empty"))
        self.assertEqual(self.rule(words=4), (True, "rule:short"))

    def test_tipo_decides_only_when_no_rule_applies(self):
        self.assertEqual(self.rule(tipo="prueba"), (True, "ficha:prueba"))
        self.assertEqual(self.rule(tipo="trabajo"), (False, None))

    def test_probe_prompt_variants_match(self):
        import arbol_rules
        m = arbol_rules.probe_matchers(["Describe brevemente esta foto."])
        self.assertTrue(arbol_rules.is_probe("describe   brevemente ESTA foto", m))
        self.assertFalse(arbol_rules.is_probe("describe esta foto de mi gato con detalle", m))


class SplitConstraintTest(unittest.TestCase):
    def test_split_proposals(self):
        import tnt_v6
        sub = lambda *slugs: {"subtemas": [{"slug": s, "titulo": s, "descripcion": "una línea"} for s in slugs]}
        self.assertEqual(tnt_v6.split_problems(sub("a", "b"), {"x"}), [])
        self.assertTrue(tnt_v6.split_problems(sub("a"), set()))
        self.assertTrue(tnt_v6.split_problems(sub("a", "b", "c", "d", "e"), set()))
        self.assertTrue(tnt_v6.split_problems(sub("a", "consultas-generales"), {"consultas-generales"}))
        self.assertTrue(tnt_v6.split_problems(sub("a", "a"), set()))
        self.assertTrue(tnt_v6.split_problems(sub("a", "Bad_Slug"), set()))


class CheapCalibrationTest(unittest.TestCase):
    def test_threshold_is_the_lowest_reaching_target(self):
        import numpy as np
        import tnt_cheap
        labels = ["a", "a", "b", "b", "a"]
        truth = ["a", "a", "a", "b", "b"]
        conf = np.array([0.9, 0.8, 0.3, 0.7, 0.2])
        t, acc, frac = tnt_cheap.calibrate(labels, conf, truth, target=0.9)
        self.assertEqual((t, acc, frac), (0.7, 1.0, 0.6))
        self.assertEqual(tnt_cheap.calibrate(["b"], np.array([0.5]), ["a"]), (None, None, 0.0))

    def test_level2_cut(self):
        import tnt_cheap
        self.assertEqual(tnt_cheap.level2("ia-local/biblioteca/fase-4/cierre"), "ia-local/biblioteca")
        self.assertEqual(tnt_cheap.level2("universidad"), "universidad")


def _stub_vector(cid):
    """A deterministic unit vector for stubbed embeddings (384 dims, like the tree's centroids)."""
    import numpy as np
    import zlib
    rng = np.random.default_rng(zlib.crc32(cid.encode()))
    v = rng.standard_normal(384).astype("float32")
    return v / float(np.linalg.norm(v))


def _stub_signals(row, home, folders):
    """No fixed projects, no veto, a real-length message: the card follows the normal classify path."""
    v6 = {"fixed": [], "hints": [], "used_git": False, "writes": [], "reads": [], "empty": False,
          "content_words": 100}
    ficha = {"texts": ["hola"], "projects_touched": {}, "wrote_in_project": [], "used_git": False}
    return v6, ficha, ["hola"]


def _stub_ficha(ficha_signals, group_size, projects, log):
    return {"signals": {"rutas_de_proyecto_tocadas": {}, "escribio_en_carpeta_de_proyecto": [],
                        "uso_git": False, "tamano_grupo_de_duplicados": group_size},
            "model": "stub", "created_at": "2026-01-01T00:00:00+00:00",
            "ficha": {"tema": "tarjeta de prueba", "proyecto": "ninguno", "que_se_hizo": "nada",
                      "entidades": [], "tipo": "trabajo", "confianza": 1.0},
            "source": "llm", "attempts": 1}


def _stub_embed(rows):
    return {r["id"]: _stub_vector(r["id"]) for r in rows}


def _stub_classify_ok(ficha, hints, allowed, desc, log):
    return allowed[0], "llm"


def _stub_classify_fail(ficha, hints, allowed, desc, log):
    return None, "stub: el modelo no eligió hoja"


class ArbolUpdateTest(unittest.TestCase):
    """arbol_update on a fixture db built inside the test, with the model stages stubbed: no server, no embedding
    model, no live data. The fixture is a small sound tree (root 'raiz', leaves 'alfa' and 'beta' with four cards
    each) tagged with the tree's embedding model; every card has a deterministic stub vector and a summary.

    Unlinked cards get linked to existing leaves (never a new node) and a second run is a no-op.
    """

    def setUp(self):
        from unittest import mock
        import arbol_update  # noqa: F401  (import here: pulls tnt modules, keeps collection cheap)
        self.arbol_update = arbol_update
        d = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, d)
        # The run's log lines go to a temp file, never to data/arbol_update.log.
        self.log_path = os.path.join(d, "arbol_update.log")
        patcher = mock.patch.object(arbol_update, "ARBOL_LOG", self.log_path)
        patcher.start()
        self.addCleanup(patcher.stop)
        self.db = os.path.join(d, "library.db")
        self.con = self._fixture_db(os.path.join(d, "library.db"))
        self.addCleanup(self.con.close)
        self.args = ["--db", self.db, "--dir", d, "--config", os.path.join(ROOT, "config")]

    def _fixture_db(self, path):
        """A small stored tree: root + two leaves, eight cards linked four per leaf, each card with a vector
        (the deterministic stub) and a summary; a leaf centroid is the unit mean of its cards' vectors."""
        import numpy as np
        rev = self.arbol_update.model_revision(self.arbol_update.MODEL)
        con = sqlite3.connect(path, isolation_level=None)
        con.execute("CREATE TABLE cards (id TEXT PRIMARY KEY, start TEXT, first_message TEXT)")
        for i in range(8):
            con.execute("INSERT INTO cards VALUES (?, ?, '')", ("c%02d" % i, "2026-12-%02d" % (i + 1)))
        arbol_store.up(con)
        for nid, parent, depth, slug in ((0, None, 0, "raiz"), (1, 0, 1, "alfa"), (2, 0, 1, "beta")):
            con.execute("INSERT INTO nodes (id, parent_id, slug, title, description, depth, created_at, updated_at,"
                        " embedding_model, embedding_model_revision, name_source) VALUES (?,?,?,?,?,?,?,?,?,?,?)",
                        (nid, parent, slug, "t", "d", depth, "x", "x", self.arbol_update.MODEL, rev, "rule"))
        for i in range(8):
            cid = "c%02d" % i
            leaf = 1 if i < 4 else 2
            con.execute("INSERT INTO card_node (card_id, node_id, assign_source) VALUES (?, ?, 'llm')", (cid, leaf))
            con.execute("INSERT INTO card_embedding (card_id, model, revision, vector) VALUES (?,?,?,?)",
                        (cid, self.arbol_update.MODEL, rev, _stub_vector(cid).astype("<f4").tobytes()))
            con.execute("INSERT INTO session_summary (card_id, tema, proyecto, que_se_hizo, entidades, tipo,"
                        " confianza, signals, source, model, created_at) VALUES (?,?,?,?,?,?,?,?,?,?,?)",
                        (cid, "t", "ninguno", "nada", "[]", "trabajo", 1.0, "{}", "llm", "m",
                         "2026-01-01T00:00:00+00:00"))
        for leaf, ids in ((1, range(4)), (2, range(4, 8))):
            mean = np.mean([_stub_vector("c%02d" % i) for i in ids], axis=0)
            centroid = mean / float(np.linalg.norm(mean))
            con.execute("UPDATE nodes SET centroid = ? WHERE id = ?", (centroid.astype("<f4").tobytes(), leaf))
        return con

    def unlink_two_cards(self):
        """Simulate two freshly arrived cards: linked canonical cards removed from card_node/embedding/summary."""
        rows = self.con.execute(
            "SELECT cn.card_id FROM card_node cn"
            " JOIN (SELECT node_id FROM card_node GROUP BY node_id HAVING COUNT(*) >= 2) t"
            "   ON t.node_id = cn.node_id"
            " WHERE cn.card_id NOT IN (SELECT card_id FROM card_merge)"
            "   AND cn.card_id NOT IN (SELECT canonical_id FROM card_merge)"
            " ORDER BY cn.card_id LIMIT 2").fetchall()
        self.assertEqual(len(rows), 2, "the fixture needs two unlinkable canonical cards")
        ids = [r[0] for r in rows]
        for cid in ids:
            self.con.execute("DELETE FROM card_node WHERE card_id = ?", (cid,))
            self.con.execute("DELETE FROM card_embedding WHERE card_id = ?", (cid,))
            self.con.execute("DELETE FROM session_summary WHERE card_id = ?", (cid,))
        return ids

    def nodes_snapshot(self):
        return self.con.execute("SELECT id, parent_id, slug, depth FROM nodes ORDER BY id").fetchall()

    def counts(self):
        return {t: self.con.execute("SELECT COUNT(*) FROM %s" % t).fetchone()[0]
                for t in ("nodes", "card_node", "card_merge", "card_embedding", "session_summary")}

    def run_update(self, classify):
        from unittest import mock
        with mock.patch.multiple(self.arbol_update, card_signals=_stub_signals, embed_cards=_stub_embed,
                                 summarize_card=_stub_ficha, classify_card=classify):
            return self.arbol_update.main(self.args)

    def test_unlinked_cards_join_existing_leaves_and_second_run_is_a_no_op(self):
        before_nodes, before_counts = self.nodes_snapshot(), self.counts()
        ids = self.unlink_two_cards()
        self.assertEqual(self.run_update(_stub_classify_ok), 0)
        for cid in ids:
            node_id = self.con.execute("SELECT node_id FROM card_node WHERE card_id = ?", (cid,)).fetchone()
            self.assertIsNotNone(node_id, "%s was not linked" % cid)
            children = self.con.execute("SELECT COUNT(*) FROM nodes WHERE parent_id = ?", node_id).fetchone()[0]
            self.assertEqual(children, 0, "the card must sit on a leaf")
            self.assertEqual(self.con.execute("SELECT COUNT(*) FROM session_summary WHERE card_id = ?",
                                              (cid,)).fetchone()[0], 1)
            self.assertEqual(self.con.execute("SELECT COUNT(*) FROM card_embedding WHERE card_id = ?",
                                              (cid,)).fetchone()[0], 1)
        self.assertEqual(self.nodes_snapshot(), before_nodes, "no node may be created, renamed or moved")
        self.assertEqual(self.counts(), before_counts)
        self.assertEqual(arbol_store.integrity(self.con), [])
        after_counts = self.counts()
        self.assertEqual(self.run_update(_stub_classify_ok), 0, "the second run must be a no-op")
        self.assertEqual(self.counts(), after_counts)

    def test_classifier_failure_falls_back_to_the_nearest_leaf_with_review(self):
        ids = self.unlink_two_cards()
        before_nodes = self.nodes_snapshot()
        self.assertEqual(self.run_update(_stub_classify_fail), 0)
        for cid in ids:
            row = self.con.execute("SELECT cn.node_id, cn.assign_source FROM card_node cn"
                                   " WHERE cn.card_id = ?", (cid,)).fetchone()
            self.assertIsNotNone(row, "%s was not linked" % cid)
            self.assertTrue(row[1].endswith(":nearest"), row[1])
            review = self.con.execute("SELECT reason FROM card_update_review WHERE card_id = ?", (cid,)).fetchone()
            self.assertIsNotNone(review)
            self.assertIn("stub", review[0])
        self.assertEqual(self.nodes_snapshot(), before_nodes)
        self.assertEqual(arbol_store.integrity(self.con), [])


def _skip_tree_db(path, n_cards):
    """A minimal sound tree (root + one leaf tagged with the tree's model) and n_cards unlinked cards."""
    con = sqlite3.connect(path, isolation_level=None)
    con.execute("CREATE TABLE cards (id TEXT PRIMARY KEY, start TEXT, first_message TEXT)")
    for i in range(n_cards):
        con.execute("INSERT INTO cards VALUES (?, ?, '')", ("c%02d" % i, "2026-12-%02d" % (i + 1)))
    arbol_store.up(con)
    return con


class SkipUnembeddedTest(unittest.TestCase):
    """Cards without a vector are skipped (pending for the next run), never fail the whole run.

    docs/arbol-diag-20261210.md: the server embeds at most 20 pending cards per start, so once
    pending > 20 the old 'N cards sin vector' SystemExit fired at every start and the tree has
    not updated since 2026-12-05. Model stages are stubbed: no server, no embedding model.
    """

    def setUp(self):
        from unittest import mock
        import arbol_update  # noqa: F401  (import here: pulls tnt modules, keeps collection cheap)
        self.arbol_update = arbol_update
        d = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, d)
        # The run's log lines go to a temp file, never to data/arbol_update.log.
        self.log_path = os.path.join(d, "arbol_update.log")
        patcher = mock.patch.object(arbol_update, "ARBOL_LOG", self.log_path)
        patcher.start()
        self.addCleanup(patcher.stop)
        self.db = os.path.join(d, "library.db")
        self.con = _skip_tree_db(self.db, 25)
        self.addCleanup(self.con.close)
        rev = arbol_update.model_revision(arbol_update.MODEL)
        for nid, parent, depth, slug in ((0, None, 0, "raiz"), (1, 0, 1, "hoja")):
            self.con.execute(
                "INSERT INTO nodes (id, parent_id, slug, title, description, depth, created_at, updated_at,"
                " embedding_model, embedding_model_revision, name_source) VALUES (?,?,?,?,?,?,?,?,?,?,?)",
                (nid, parent, slug, "t", "d", depth, "x", "x", arbol_update.MODEL, rev, "rule"))
        self.args = ["--db", self.db, "--dir", d, "--config", os.path.join(ROOT, "config"), "--limit", "20"]

    def run_update(self):
        from unittest import mock
        with mock.patch.multiple(self.arbol_update, card_signals=_stub_signals, embed_cards=_stub_embed,
                                 summarize_card=_stub_ficha, classify_card=_stub_classify_ok):
            return self.arbol_update.main(self.args)

    def pending_count(self):
        return self.con.execute(
            "SELECT COUNT(*) FROM cards c LEFT JOIN card_node cn ON cn.card_id = c.id"
            " LEFT JOIN card_merge cm ON cm.card_id = c.id"
            " WHERE cn.card_id IS NULL AND cm.card_id IS NULL").fetchone()[0]

    def test_run_links_the_embedded_cards_and_skips_the_rest_with_rc_0(self):
        self.assertEqual(self.run_update(), 0, "skipped cards must not fail the run")
        linked = sorted(r[0] for r in self.con.execute("SELECT card_id FROM card_node"))
        self.assertEqual(linked, ["c%02d" % i for i in range(20)], "the first 20 by start,id are linked")
        self.assertEqual(self.pending_count(), 5, "the unembedded cards stay pending")
        self.assertEqual(self.con.execute("SELECT COUNT(*) FROM card_embedding").fetchone()[0], 20)
        with open(self.log_path) as fh:
            self.assertIn("skipped 5 cards without vector (pending for next run)", fh.read())

    def test_second_run_links_the_cards_that_got_vectors(self):
        self.assertEqual(self.run_update(), 0)  # links 20, skips 5
        self.assertEqual(self.run_update(), 0, "the second run links the remaining 5 without failing")
        self.assertEqual(self.con.execute("SELECT COUNT(*) FROM card_node").fetchone()[0], 25)
        self.assertEqual(self.pending_count(), 0)
        self.assertEqual(arbol_store.integrity(self.con), [])
        with open(self.log_path) as fh:
            skips = [l for l in fh if "skipped" in l]
        self.assertEqual(len(skips), 1, "only the first run skips; the second run finds vectors for all")


class StoredTreeTest(unittest.TestCase):
    """The built tree (data/arbol/tree_v6.json, a build artifact) stores cleanly into a fresh database.

    The fixture's cards are exactly the tree's cards (linked and merged), so integrity is deterministic and
    independent of the live library.db.
    """

    @unittest.skipUnless(os.path.exists(TREE), "needs data/arbol/tree_v6.json")
    def test_built_tree_stores_cleanly_on_a_copy(self):
        tree = json.load(open(TREE))
        cards = set()
        for n in tree["nodes"]:
            cards.update(n["cards"])
            cards.update(m["card"] for m in n.get("merges", []))
        d = tempfile.mkdtemp()
        try:
            con = sqlite3.connect(os.path.join(d, "library.db"), isolation_level=None)
            con.execute("CREATE TABLE cards (id TEXT PRIMARY KEY, first_message TEXT)")
            for card in sorted(cards):
                con.execute("INSERT INTO cards VALUES (?, '')", (card,))
            arbol_store.up(con)
            arbol_store.store(con, TREE, replace=False)
            self.assertEqual(arbol_store.integrity(con), [])
            con.close()
        finally:
            shutil.rmtree(d)


if __name__ == "__main__":
    unittest.main(verbosity=1)

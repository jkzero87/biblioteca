#!/usr/bin/env python3
"""Tests for migration 0001_arbol and the tree integrity checks (src/arbol_store.py).

Run: python3 src/test_arbol.py   (the last test needs numpy and data/arbol/ from the phase 1 run; it is skipped
without them). Every test works on a temporary database; data/library.db is only copied, never opened for writing.
"""
import os
import shutil
import sqlite3
import sys
import tempfile
import unittest

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import arbol_store  # noqa: E402

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
REAL_DB = os.path.join(os.path.expanduser("~"), "biblioteca", "data", "library.db")
ARBOL_DIR = os.path.join(ROOT, "data", "arbol")


def fresh_db(path, cards=("c1", "c2", "c3")):
    con = sqlite3.connect(path, isolation_level=None)
    con.execute("CREATE TABLE cards (id TEXT PRIMARY KEY, first_message TEXT)")
    for c in cards:
        con.execute("INSERT INTO cards VALUES (?, '')", (c,))
    return con


def tables(con):
    return sorted(r[0] for r in con.execute("SELECT name FROM sqlite_master WHERE type IN ('table','index')"
                                            " AND name NOT LIKE 'sqlite_%'"))


def add_node(con, nid, parent, depth, slug=None):
    con.execute("INSERT INTO nodes (id, parent_id, slug, title, description, depth, created_at, updated_at,"
                " embedding_model, embedding_model_revision, name_source) VALUES (?,?,?,?,?,?,?,?,?,?,?)",
                (nid, parent, slug or "n%d" % nid, "t", "d", depth, "x", "x", "m", "r", "model"))


class MigrationTest(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.mkdtemp()
        self.con = fresh_db(os.path.join(self.dir, "library.db"))

    def tearDown(self):
        self.con.close()
        shutil.rmtree(self.dir)

    def test_up_then_down_restores_the_schema(self):
        before = tables(self.con)
        arbol_store.up(self.con)
        self.assertTrue({"nodes", "card_node", "card_embedding", "schema_migrations"} <= set(tables(self.con)))
        self.assertTrue(arbol_store.applied(self.con))
        arbol_store.down(self.con)
        self.assertEqual(sorted(set(tables(self.con)) - {"schema_migrations"}), before)
        self.assertFalse(arbol_store.applied(self.con))
        self.assertEqual(self.con.execute("SELECT COUNT(*) FROM cards").fetchone()[0], 3)

    def test_up_twice_is_refused(self):
        arbol_store.up(self.con)
        with self.assertRaises(SystemExit):
            arbol_store.up(self.con)

    def test_up_down_up_round_trip(self):
        arbol_store.up(self.con)
        arbol_store.down(self.con)
        arbol_store.up(self.con)
        self.assertTrue(arbol_store.applied(self.con))

    def test_root_must_have_depth_zero_and_no_parent(self):
        arbol_store.up(self.con)
        with self.assertRaises(sqlite3.IntegrityError):
            add_node(self.con, 1, None, 1)

    def test_sibling_slugs_are_unique(self):
        arbol_store.up(self.con)
        add_node(self.con, 0, None, 0)
        add_node(self.con, 1, 0, 1, slug="a")
        with self.assertRaises(sqlite3.IntegrityError):
            add_node(self.con, 2, 0, 1, slug="a")

    def test_a_card_cannot_be_linked_twice(self):
        arbol_store.up(self.con)
        add_node(self.con, 0, None, 0)
        add_node(self.con, 1, 0, 1)
        self.con.execute("INSERT INTO card_node VALUES ('c1', 1)")
        with self.assertRaises(sqlite3.IntegrityError):
            self.con.execute("INSERT INTO card_node VALUES ('c1', 1)")


class IntegrityTest(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.mkdtemp()
        self.con = fresh_db(os.path.join(self.dir, "library.db"))
        arbol_store.up(self.con)
        add_node(self.con, 0, None, 0)
        add_node(self.con, 1, 0, 1)
        add_node(self.con, 2, 0, 1)
        for card, node in (("c1", 1), ("c2", 1), ("c3", 2)):
            self.con.execute("INSERT INTO card_node VALUES (?, ?)", (card, node))

    def tearDown(self):
        self.con.close()
        shutil.rmtree(self.dir)

    def test_sound_tree_has_no_problems(self):
        self.assertEqual(arbol_store.integrity(self.con), [])

    def test_cycle_is_reported(self):
        add_node(self.con, 3, 2, 2)
        self.con.execute("UPDATE nodes SET parent_id = 3, depth = 3 WHERE id = 2")
        problems = arbol_store.integrity(self.con)
        self.assertTrue(any("cycle" in p for p in problems), problems)

    def test_card_without_node_is_reported(self):
        self.con.execute("INSERT INTO cards VALUES ('c9', '')")
        self.assertIn("card c9 is in 0 nodes", arbol_store.integrity(self.con))

    def test_card_on_internal_node_is_reported(self):
        add_node(self.con, 3, 1, 2)
        self.con.execute("INSERT INTO cards VALUES ('c4', '')")
        self.con.execute("INSERT INTO card_node VALUES ('c4', 3)")
        self.assertIn("node 1 holds cards and has children", arbol_store.integrity(self.con))

    def test_empty_node_is_reported(self):
        add_node(self.con, 3, 2, 2)
        self.assertIn("node 3 is empty", arbol_store.integrity(self.con))

    def test_second_root_is_reported(self):
        add_node(self.con, 9, None, 0, slug="otra")
        self.con.execute("INSERT INTO cards VALUES ('c5', '')")
        self.con.execute("INSERT INTO card_node VALUES ('c5', 9)")
        self.assertIn("expected one root, found 2", arbol_store.integrity(self.con))


@unittest.skipUnless(os.path.exists(os.path.join(ARBOL_DIR, "names.json")) and os.path.exists(REAL_DB),
                     "needs the phase 1 run in data/arbol and ~/biblioteca/data/library.db")
class PhaseOneTreeTest(unittest.TestCase):
    def test_phase_one_tree_stores_cleanly_on_a_copy(self):
        try:
            import numpy  # noqa: F401
        except ImportError:
            self.skipTest("numpy is not installed")
        d = tempfile.mkdtemp()
        try:
            copy = os.path.join(d, "library.db")
            src = sqlite3.connect("file:%s?mode=ro" % REAL_DB, uri=True)
            dst = sqlite3.connect(copy)
            src.backup(dst)
            src.close()
            dst.close()
            con = sqlite3.connect(copy, isolation_level=None)
            if arbol_store.applied(con):
                arbol_store.down(con)
            arbol_store.up(con)
            arbol_store.store(con, ARBOL_DIR, replace=False)
            import numpy as np
            ids = [str(c) for c in np.load(os.path.join(ARBOL_DIR, "embeddings.npz"))["ids"]]
            self.assertEqual(arbol_store.integrity(con, expected_cards=ids), [])
            self.assertEqual(con.execute("SELECT COUNT(*) FROM card_node").fetchone()[0], len(ids))
            con.close()
        finally:
            shutil.rmtree(d)


if __name__ == "__main__":
    unittest.main(verbosity=1)

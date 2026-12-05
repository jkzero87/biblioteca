#!/usr/bin/env python3
"""Test for arbol_embed.read_cards --limit: the N most recent cards by session end time.

Run with the tree venv: .venv/bin/python src/test_arbol_embed_limit.py
Uses a temporary database only; the real library.db is never opened.
"""
import os
import sqlite3
import sys
import tempfile
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
import arbol_embed  # noqa: E402

ROWS = [  # (id, end); one NULL end
    ("c1", "2026-11-01T10:00:00"),
    ("c2", "2026-11-03T10:00:00"),
    ("c3", None),
    ("c4", "2026-11-02T10:00:00"),
    ("c5", "2026-11-03T10:00:00"),  # ties with c2 on end
]


def make_db(path):
    con = sqlite3.connect(path, isolation_level=None)
    con.execute("CREATE TABLE cards (id TEXT PRIMARY KEY, end TEXT, first_message TEXT,"
                " files TEXT, commit_hashes TEXT, project TEXT)")
    for cid, end in ROWS:
        con.execute("INSERT INTO cards VALUES (?, ?, '', '[]', '[]', 'p')", (cid, end))
    con.close()


class TestLimit(unittest.TestCase):
    def setUp(self):
        self.db = os.path.join(tempfile.mkdtemp(), "cards.db")
        make_db(self.db)

    def test_default_returns_all_ordered_by_id(self):
        self.assertEqual([r["id"] for r in arbol_embed.read_cards(self.db)], ["c1", "c2", "c3", "c4", "c5"])

    def test_limit_takes_most_recent_by_end(self):
        self.assertEqual([r["id"] for r in arbol_embed.read_cards(self.db, limit=2)], ["c5", "c2"])

    def test_limit_deterministic_and_null_end_last(self):
        first = [r["id"] for r in arbol_embed.read_cards(self.db, limit=4)]
        second = [r["id"] for r in arbol_embed.read_cards(self.db, limit=4)]
        self.assertEqual(first, second)
        self.assertEqual(first, ["c5", "c2", "c4", "c1"])  # c3 (NULL end) sorts last
        self.assertNotIn("c3", first)

    def test_limit_larger_than_table_returns_all(self):
        self.assertEqual(len(arbol_embed.read_cards(self.db, limit=99)), 5)


if __name__ == "__main__":
    unittest.main()
#!/usr/bin/env python3
"""Tests for the library_browse MCP tool (src/library_server.py).

Four cases + the read-only guarantee:
  1. no node      -> top-level nodes (name, cards below, children)
  2. node name    -> its children; also exercised as a full path
  3. leaf         -> its cards, one line each (id, date, summary <= 120),
                     capped at 40 lines with a hidden count
  4. unknown node -> says so and lists the closest node names
  5. read-only    -> access counters and db bytes unchanged

Run with the tree venv: .venv/bin/python src/test_library_browse.py
Every test uses a temporary backup of the real data/library.db; the real
db is only read (to make the copy), never opened for writing.
"""
import hashlib
import os
import shutil
import sqlite3
import sys
import tempfile
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
import library_server  # noqa: E402

ROOT = os.path.dirname(HERE)
REAL_DB = os.path.join(ROOT, "data", "library.db")

LEAF_SQL = (
    "SELECT n.id, n.slug, n.title FROM nodes n "
    "WHERE n.parent_id IS NOT NULL "
    "AND NOT EXISTS (SELECT 1 FROM nodes c WHERE c.parent_id = n.id) "
    "AND (SELECT COUNT(*) FROM card_node WHERE node_id = n.id) > 0 ")


def _sha256(path):
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(65536), b""):
            h.update(chunk)
    return h.hexdigest()


def _access_counts(path):
    con = sqlite3.connect("file:%s?mode=ro" % path, uri=True)
    counts = dict(con.execute(
        "SELECT id, access_count || '|' || coalesce(last_accessed, '') FROM cards"))
    con.close()
    return counts


class BrowseTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        tmp = tempfile.mkdtemp(prefix="browse-")
        cls.tmp = tmp
        cls.db_path = os.path.join(tmp, "library.db")
        src = sqlite3.connect("file:%s?mode=ro" % REAL_DB, uri=True)
        dst = sqlite3.connect(cls.db_path)
        src.backup(dst)
        src.close()
        dst.close()
        cls.db = library_server.Db(cls.db_path)
        cls.sha_before = _sha256(cls.db_path)
        cls.counts_before = _access_counts(cls.db_path)

    @classmethod
    def tearDownClass(cls):
        cls.db.close()
        shutil.rmtree(cls.tmp, ignore_errors=True)

    def browse(self, node=None):
        args = {} if node is None else {"node": node}
        res = library_server.dispatch(
            "tools/call", {"name": "library_browse", "arguments": args},
            self.db, {})
        self.assertFalse(res["isError"], res)
        return res["content"][0]["text"]

    def ro_con(self):
        return sqlite3.connect("file:%s?mode=ro" % self.db_path, uri=True)

    # --- tools/list carries the new tool -------------------------------
    def test_tools_list_includes_library_browse(self):
        res = library_server.dispatch("tools/list", {}, self.db, {})
        tools = res["tools"]
        self.assertEqual([t["name"] for t in tools],
                         ["library_search", "library_open", "library_browse"])
        desc = next(t for t in tools if t["name"] == "library_browse")["description"]
        self.assertLessEqual(len(desc), 200)

    # --- case 1: no node -> top-level nodes ----------------------------
    def test_no_node_lists_top_level_nodes(self):
        text = self.browse()
        lines = text.split("\n")
        self.assertLessEqual(len(lines), library_server.BROWSE_MAX_LINES)
        self.assertIn("Top-level nodes", lines[0])
        con = self.ro_con()
        tops = [r[0] for r in con.execute(
            "SELECT title FROM nodes WHERE depth=1 ORDER BY slug")]
        con.close()
        body = [l for l in lines if l.startswith("- ")]
        self.assertEqual(len(body), len(tops))
        for title in tops:
            self.assertTrue(any(title in l for l in body), title)
        for l in body:  # name, cards below, children on every line
            self.assertRegex(l, r"\d+ cards, \d+ children")

    # --- case 2: node name / path -> its children ----------------------
    def test_node_name_and_path_list_children(self):
        con = self.ro_con()
        parent_id, parent_slug, parent_title = con.execute(
            "SELECT id, slug, title FROM nodes WHERE depth=1 "
            "AND id IN (SELECT parent_id FROM nodes WHERE depth=2) "
            "ORDER BY id LIMIT 1").fetchone()
        child_id, child_slug, child_title = con.execute(
            "SELECT id, slug, title FROM nodes WHERE parent_id=? "
            "ORDER BY slug LIMIT 1", (parent_id,)).fetchone()
        row = con.execute(
            "SELECT title FROM nodes WHERE parent_id=? ORDER BY slug LIMIT 1",
            (child_id,)).fetchone()
        grandchild_title = row[0] if row else None
        con.close()
        # bare slug and bare title resolve to the same node
        for arg in (parent_slug, parent_title):
            text = self.browse(arg)
            lines = text.split("\n")
            self.assertLessEqual(len(lines), library_server.BROWSE_MAX_LINES)
            self.assertIn(parent_title, lines[0])
            self.assertRegex(lines[0], r"\d+ cards below, \d+ children")
            body = [l for l in lines if l.startswith("- ")]
            self.assertTrue(any(child_title in l for l in body),
                            "%r: %s" % (arg, text))
            for l in body:
                self.assertRegex(l, r"\d+ cards, \d+ children")
        # a full path resolves segment by segment to the child itself
        text = self.browse(parent_slug + "/" + child_slug)
        lines = text.split("\n")
        self.assertLessEqual(len(lines), library_server.BROWSE_MAX_LINES)
        self.assertIn(child_title, lines[0])
        self.assertRegex(lines[0],
                         r"(\d+ cards below, \d+ children|leaf, \d+ cards)")
        if grandchild_title:
            body = [l for l in lines if l.startswith("- ")]
            self.assertTrue(any(grandchild_title in l for l in body), text)

    # --- case 3: leaf -> its cards, one line each ----------------------
    def test_leaf_lists_its_cards(self):
        con = self.ro_con()
        leaf_id, leaf_slug, leaf_title = con.execute(
            LEAF_SQL + "ORDER BY n.id LIMIT 1").fetchone()
        n_cards = con.execute(
            "SELECT COUNT(*) FROM card_node WHERE node_id=?", (leaf_id,)).fetchone()[0]
        n_merged = con.execute(
            "SELECT COUNT(*) FROM card_merge WHERE node_id=?", (leaf_id,)).fetchone()[0]
        known = {r[0] for r in con.execute(
            "SELECT card_id FROM card_node WHERE node_id=?", (leaf_id,))}
        known |= {r[0] for r in con.execute(
            "SELECT card_id FROM card_merge WHERE node_id=?", (leaf_id,))}
        con.close()
        total = n_cards + n_merged
        self.assertGreater(total, 0)
        text = self.browse(leaf_slug)
        lines = text.split("\n")
        self.assertLessEqual(len(lines), library_server.BROWSE_MAX_LINES)
        self.assertIn(leaf_title, lines[0])
        self.assertIn("leaf, %d cards" % total, lines[0])
        room = library_server.BROWSE_MAX_LINES - 1  # header takes one line
        expected_shown = total if total <= room else room - 1
        card_lines = [l for l in lines if l.startswith(("session-", "claude-code-"))]
        self.assertEqual(len(card_lines), expected_shown)
        if total > room:  # cap hit: the trailer must count the hidden ones
            self.assertRegex(lines[-1],
                             r"\(%d hidden, %d-line cap\)"
                             % (total - expected_shown,
                                library_server.BROWSE_MAX_LINES))
        shown_ids = set()
        for l in card_lines:
            parts = l.split("  ", 2)
            self.assertEqual(len(parts), 3, l)
            cid, date, summary = parts
            self.assertTrue(cid.startswith(("session-", "claude-code-")))
            self.assertRegex(date, r"^(\d{4}-\d{2}-\d{2}|-)$")
            self.assertLessEqual(len(summary), library_server.BROWSE_SUMMARY_CHARS)
            shown_ids.add(cid)
        self.assertTrue(shown_ids <= known)
        # the leaf with the most cards exercises the cap on the real tree
        con = self.ro_con()
        big_id, big_slug, big_total = con.execute(
            "SELECT id, slug, cnt FROM (SELECT n.id, n.slug, "
            " (SELECT COUNT(*) FROM card_node WHERE node_id = n.id) "
            "+ (SELECT COUNT(*) FROM card_merge WHERE node_id = n.id) AS cnt "
            "FROM nodes n WHERE NOT EXISTS "
            " (SELECT 1 FROM nodes c WHERE c.parent_id = n.id)) "
            "ORDER BY cnt DESC LIMIT 1").fetchone()
        con.close()
        if big_total > room:
            text = self.browse(big_slug)
            lines = text.split("\n")
            self.assertEqual(len(lines), library_server.BROWSE_MAX_LINES)
            card_lines = [l for l in lines if l.startswith(("session-", "claude-code-"))]
            self.assertEqual(len(card_lines), room - 1)
            self.assertRegex(lines[-1],
                             r"\(%d hidden, %d-line cap\)"
                             % (big_total - (room - 1),
                                library_server.BROWSE_MAX_LINES))

    # --- case 4: unknown node -> closest names -------------------------
    def test_unknown_node_lists_closest_names(self):
        con = self.ro_con()
        slug, title = con.execute(
            "SELECT slug, title FROM nodes WHERE depth=1 ORDER BY id LIMIT 1").fetchone()
        titles = [r[0] for r in con.execute("SELECT title FROM nodes")]
        con.close()
        bad = slug[:-2] + "zz"  # near-miss of a real slug
        text = self.browse(bad)
        self.assertIn("unknown node", text)
        self.assertIn("closest:", text)
        closest_line = next(l for l in text.split("\n") if l.startswith("closest:"))
        listed = [t.strip() for t in closest_line[len("closest:"):].split(",")]
        self.assertTrue(listed and all(listed))
        self.assertLessEqual(len(listed), library_server.BROWSE_CLOSEST)
        self.assertTrue(any(t in titles for t in listed),
                        "closest list has no real node name: %r" % closest_line)
        self.assertIn("library_browse()", text)

    # --- read-only: no access-counter writes, db bytes untouched -------
    def test_browse_never_writes_counters_or_db(self):
        con = self.ro_con()
        leaf_slug = con.execute(LEAF_SQL + "ORDER BY n.id LIMIT 1").fetchone()[1]
        depth1_slug = con.execute(
            "SELECT slug FROM nodes WHERE depth=1 ORDER BY id LIMIT 1").fetchone()[0]
        con.close()
        self.browse()                      # case 1
        self.browse(depth1_slug)           # case 2
        self.browse(leaf_slug)             # case 3
        self.browse("zz-no-such-node")     # case 4
        self.assertEqual(_access_counts(self.db_path), self.counts_before,
                         "access counters changed")
        self.assertEqual(_sha256(self.db_path), self.sha_before,
                         "db bytes changed (browse must be read-only)")


if __name__ == "__main__":
    unittest.main(verbosity=2)
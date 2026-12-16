#!/usr/bin/env python3
"""Rebuild/refresh must never overwrite or erase last_accessed/access_count.

2026-12-04 incident: `python3 src/build_index.py` run against the live db
with a stale cards.jsonl deleted 241 cards (51 of them stamped by real
searches). Separately, carry_access swallowed every sqlite3.Error and
returned {}, so a locked or unreadable db would make a rebuild re-insert
every card with last_accessed=NULL, silently erasing all stamps.

These tests pin the fixes:
  1. refresh() re-indexes a stamped card and preserves its access data
     (read inside the write transaction, not from a pre-txn carry);
  2. build_index.main() carries stamps for jsonl cards AND preserves cards
     the jsonl does not contain (card + FTS rows), instead of deleting them;
  3. build_index.main() aborts before touching the db when the previous
     access data cannot be read (no silent {} carry);
  4. recency for untouched cards falls back to the session's own end time
     (search.factors), so it differs by card age instead of being ~1.0.

Hermetic: fixture DBs and a fake log in a temp directory; never touches
data/library.db.

Run: python3 src/test_rebuild_preserves_access.py
"""
import contextlib
import datetime
import io
import json
import os
import pytest
import sqlite3
import sys
import tempfile

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
SRC = os.path.join(ROOT, "src")
if SRC not in sys.path:
    sys.path.insert(0, SRC)

import build_index
import extract
import refresh
import search

NOW = datetime.datetime(2026, 12, 5, 12, 0, 0, tzinfo=datetime.timezone.utc)

A_ID = "session-aaaaaaaa-0000-0000-0000-000000000001"
B_ID = "session-bbbbbbbb-0000-0000-0000-000000000002"
A_LA = "2026-12-01T00:00:00"
B_LA = "2026-12-02T00:00:00"


def make_card(sid, first="hello jira", end="2026-12-01T11:00:00"):
    """A card dict shaped like extract.extract_card output."""
    return {
        "id": sid,
        "source": "/fake/session.v4.jsonl.zstd",
        "start": "2026-12-01T10:00:00",
        "end": end,
        "cwd": "/home/jkzero/jira-rag",
        "first_message": first,
        "files_touched": ["/home/jkzero/jira-rag/README.md"],
        "bash_commands": ["git status"],
        "familiar_terms": ["jira-rag", "/home/jkzero/jira-rag"],
        "familiar_classes": ["write", "read"],
        "tool_call_count": 3,
        "error_count": 0,
        "commit_hashes": [],
        "n_writes": 1,
        "n_commits": 0,
        "n_new_files": 1,
        "n_retrieval": 0,
        "command_classes": ["write"],
        "file_classes": ["read"],
        "source_map": {},
    }


def build_db(path):
    con = sqlite3.connect(path)
    refresh.create_schema_and_indexed(con)
    return con


def stamp(con, sid, la, ac):
    con.execute("UPDATE cards SET last_accessed = ?, access_count = ? WHERE id = ?",
                (la, ac, sid))


def test_refresh_preserves_stamps():
    """refresh() re-indexes A (changed log) without touching its stamp."""
    tmp = tempfile.mkdtemp(prefix="libtest-rebuild-")
    db = os.path.join(tmp, "library.db")
    log = os.path.join(tmp, "session.v4.jsonl.zstd")
    open(log, "wb").close()
    con = build_db(db)
    build_index.insert_card(con, make_card(A_ID), "orphan", A_LA, 5)
    build_index.insert_card(con, make_card(B_ID, first="other"), "orphan", B_LA, 3)
    con.commit()
    con.close()
    # fake one changed log whose card is A with updated content
    a2 = make_card(A_ID, first="hello jira updated", end="2026-12-01T12:00:00")
    a2["_paths"] = set()
    orig = (extract.find_logs, extract.extract_card,
            refresh._cutoff_lines, build_index.find_git_repos)
    extract.find_logs = lambda root, projects: [log]
    refresh._cutoff_lines = lambda path, timeout=10.0: (["line"], False, ["line"])
    extract.extract_card = lambda path, lines=None: dict(a2)
    build_index.find_git_repos = lambda: []
    try:
        n_checked, n_updated, _ms = refresh.refresh(db)
    finally:
        (extract.find_logs, extract.extract_card,
         refresh._cutoff_lines, build_index.find_git_repos) = orig
    assert (n_checked, n_updated) == (1, 1), (n_checked, n_updated)
    con = sqlite3.connect(db)
    got = {sid: (la, ac) for sid, la, ac in
           con.execute("SELECT id, last_accessed, access_count FROM cards")}
    con.close()
    assert got[A_ID] == (A_LA, 5), got[A_ID]   # preserved through DELETE+INSERT
    assert got[B_ID] == (B_LA, 3), got[B_ID]   # untouched card intact


def test_rebuild_preserves_missing_cards_and_stamps():
    """build_index.main(): jsonl card keeps its stamp via carry; a card the
    jsonl does not contain is preserved (row + FTS), not deleted."""
    tmp = tempfile.mkdtemp(prefix="libtest-rebuild-")
    db = os.path.join(tmp, "library.db")
    cards_jsonl = os.path.join(tmp, "cards.jsonl")
    con = build_db(db)
    build_index.insert_card(con, make_card(A_ID), "orphan", A_LA, 5)
    build_index.insert_card(con, make_card(B_ID, first="solo la de .env"),
                            "/repo/b", B_LA, 3)
    con.commit()
    con.close()
    with open(cards_jsonl, "w") as f:
        f.write(json.dumps(make_card(A_ID, first="NEW content for A")) + "\n")
    orig = build_index.find_git_repos
    build_index.find_git_repos = lambda: []
    argv = sys.argv
    sys.argv = ["build_index.py", "--cards", cards_jsonl, "--db", db]
    try:
        with contextlib.redirect_stdout(io.StringIO()):
            build_index.main()
    finally:
        sys.argv = argv
        build_index.find_git_repos = orig
    con = sqlite3.connect(db)
    ids = [r[0] for r in con.execute("SELECT id FROM cards ORDER BY id")]
    assert ids == [A_ID, B_ID], ids            # B preserved, not deleted
    la, ac, fm = con.execute(
        "SELECT last_accessed, access_count, first_message FROM cards "
        "WHERE id = ?", (A_ID,)).fetchone()
    assert (la, ac) == (A_LA, 5), (la, ac)     # carry kept A's stamp
    assert fm == "NEW content for A", fm       # jsonl content applied
    assert con.execute(
        "SELECT last_accessed, access_count FROM cards WHERE id = ?",
        (B_ID,)).fetchone() == (B_LA, 3)
    # B's FTS rows survived and no orphans exist
    assert con.execute("SELECT COUNT(*) FROM cards_fts WHERE id = ?",
                       (B_ID,)).fetchone()[0] == 1
    assert con.execute("SELECT COUNT(*) FROM familiar_fts WHERE id = ?",
                       (B_ID,)).fetchone()[0] == 1
    assert con.execute(
        "SELECT COUNT(*) FROM cards_fts WHERE id NOT IN (SELECT id FROM cards)"
    ).fetchone()[0] == 0
    con.close()


def test_rebuild_aborts_when_carry_fails():
    """Unreadable old db -> rebuild aborts before touching anything."""
    tmp = tempfile.mkdtemp(prefix="libtest-rebuild-")
    db = os.path.join(tmp, "library.db")
    cards_jsonl = os.path.join(tmp, "cards.jsonl")
    con = build_db(db)
    build_index.insert_card(con, make_card(A_ID), "orphan", A_LA, 5)
    con.commit()
    con.close()
    with open(cards_jsonl, "w") as f:
        f.write(json.dumps(make_card(A_ID)) + "\n")
    orig = build_index.find_git_repos
    build_index.find_git_repos = lambda: []
    argv = sys.argv
    sys.argv = ["build_index.py", "--cards", cards_jsonl, "--db", db]
    os.chmod(db, 0o000)
    try:
        with pytest.raises(SystemExit) as exc:
            with contextlib.redirect_stdout(io.StringIO()):
                build_index.main()
        assert "refusing to rebuild" in str(exc.value), str(exc.value)
    finally:
        os.chmod(db, 0o644)
        sys.argv = argv
        build_index.find_git_repos = orig
    assert not os.path.exists(db + ".tmp")
    con = sqlite3.connect(db)
    assert con.execute(
        "SELECT last_accessed, access_count FROM cards WHERE id = ?",
        (A_ID,)).fetchone() == (A_LA, 5)   # db untouched
    con.close()


def test_recency_uses_end_for_untouched():
    """(b): untouched card recency falls back to the session's own end
    time, so it differs by card age instead of being ~1.0 for everyone."""
    tmp = tempfile.mkdtemp(prefix="libtest-rebuild-")
    db = os.path.join(tmp, "library.db")
    con = build_db(db)
    old_end = "2020-01-01T00:00:00"   # ~2500 days before NOW
    build_index.insert_card(con, make_card(A_ID, end=old_end), "orphan", None, 0)
    build_index.insert_card(
        con, make_card(B_ID, end=old_end), "orphan",
        "2026-12-05T11:59:00", 1)     # touched one minute before NOW
    con.commit()
    _, rec_old, *_ = search.factors(con, A_ID, -4.0, NOW, ["jira"])
    _, rec_new, *_ = search.factors(con, B_ID, -4.0, NOW, ["jira"])
    con.close()
    assert rec_old < 0.5, rec_old
    assert rec_new > 0.99, rec_new


def main():
    tests = [test_refresh_preserves_stamps,
             test_rebuild_preserves_missing_cards_and_stamps,
             test_rebuild_aborts_when_carry_fails,
             test_recency_uses_end_for_untouched]
    for t in tests:
        t()
        print("PASS %s" % t.__name__)
    print("PASS: all rebuild-access tests (%d)" % len(tests))


if __name__ == "__main__":
    main()

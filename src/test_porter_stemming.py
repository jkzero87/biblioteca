#!/usr/bin/env python3
"""porter stemming in cards_fts: word forms match.

cards_fts uses tokenize='porter unicode61' (build_index.SCHEMA), so a query
word matches every word form of a card's text: "symlink" finds "symlinks",
"install" finds "installed". Pins the change that switched cards_fts from
the plain unicode61 tokenizer:

  1. index+search: a card whose last_answer says "the entries are symlinks"
     is found by the query "symlink"; "installed" is found by "install"
     (search.run_search, matched=last_answer:observed).
  2. migration: an existing db whose cards_fts was built with the old
     unicode61 tokenizer is upgraded by build_index.ensure_last_answer —
     detected from sqlite_master.sql — when a card is inserted into it
     (insert_card): the tokenizer becomes porter, the old card survives
     and stays searchable, and its word forms now match too.
  3. migration of a db that predates the last_answer column (5-col
     unicode61 cards_fts) also ends up porter (the rebuild that adds the
     column uses SCHEMA's tokenizer).

Hermetic: fixture dbs in a temp dir; never touches data/.

Run: python3 -m pytest src/test_porter_stemming.py -q
     python3 src/test_porter_stemming.py
"""
import datetime
import os
import sqlite3
import sys
import tempfile

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
SRC = os.path.join(ROOT, "src")
if SRC not in sys.path:
    sys.path.insert(0, SRC)

import build_index
import search

NOW = datetime.datetime(2026, 12, 14, 12, 0, 0, tzinfo=datetime.timezone.utc)

# The cards / cards_fts schema as it was BEFORE the porter switch: the
# current 24-col cards (with last_answer) but cards_fts with the old plain
# unicode61 tokenizer. Used to build an "existing" db that the migration
# must upgrade.
PRE_PORTER_SCHEMA = """
CREATE TABLE cards (
    id TEXT PRIMARY KEY,
    source TEXT,
    start TEXT,
    end TEXT,
    cwd TEXT,
    first_message TEXT,
    files TEXT,
    bash_commands TEXT,
    familiar_terms TEXT,
    familiar_classes TEXT,
    tool_call_count INTEGER,
    error_count INTEGER,
    commit_hashes TEXT,
    n_writes INTEGER,
    n_commits INTEGER,
    n_new_files INTEGER,
    n_retrieval INTEGER,
    command_classes TEXT,
    file_classes TEXT,
    project TEXT,
    last_accessed TEXT,
    access_count INTEGER,
    source_map TEXT,
    last_answer TEXT
);
CREATE VIRTUAL TABLE cards_fts USING fts5(
    id, first_message, files_text, commands_text, cwd_text, last_answer,
    tokenize='unicode61');
CREATE VIRTUAL TABLE familiar_fts USING fts5(
    id, terms_text, tokenize='unicode61');
"""

# The cards / cards_fts schema as it was BEFORE last_answer was added
# (23 cards columns, 5 cards_fts columns, unicode61): the migration that
# adds the column must also end up porter.
OLD_SCHEMA = """
CREATE TABLE cards (
    id TEXT PRIMARY KEY,
    source TEXT,
    start TEXT,
    end TEXT,
    cwd TEXT,
    first_message TEXT,
    files TEXT,
    bash_commands TEXT,
    familiar_terms TEXT,
    familiar_classes TEXT,
    tool_call_count INTEGER,
    error_count INTEGER,
    commit_hashes TEXT,
    n_writes INTEGER,
    n_commits INTEGER,
    n_new_files INTEGER,
    n_retrieval INTEGER,
    command_classes TEXT,
    file_classes TEXT,
    project TEXT,
    last_accessed TEXT,
    access_count INTEGER,
    source_map TEXT
);
CREATE VIRTUAL TABLE cards_fts USING fts5(
    id, first_message, files_text, commands_text, cwd_text,
    tokenize='unicode61');
CREATE VIRTUAL TABLE familiar_fts USING fts5(
    id, terms_text, tokenize='unicode61');
"""


def _make_card(sid, **over):
    """A complete card dict (every key insert_card reads) with overrides."""
    card = {
        "id": sid, "source": "dsh", "start": "2026-12-01T10:00:00",
        "end": "2026-12-01T11:00:00", "cwd": "/home/jkzero/work",
        "first_message": "hello world", "files_touched": [],
        "bash_commands": [], "familiar_terms": [], "familiar_classes": [],
        "tool_call_count": 0, "error_count": 0, "commit_hashes": [],
        "n_writes": 0, "n_commits": 0, "n_new_files": 0, "n_retrieval": 0,
        "command_classes": [], "file_classes": [], "source_map": {},
        "last_answer": None,
    }
    card.update(over)
    return card


def _search(con, word):
    """run_search for one word; returns (lines, hits)."""
    q = search.fts_query(word)
    lines, _seen, hits = search.run_search(con, [word], q, None, NOW,
                                           max_lines=None)
    return lines, hits


def _cards_fts_sql(con):
    row = con.execute("SELECT sql FROM sqlite_master WHERE type='table' "
                      "AND name='cards_fts'").fetchone()
    return row[0] if row else ""


# --- 1. word forms match ---------------------------------------------------

def test_word_forms_match_in_last_answer():
    """A card whose last_answer says 'the entries are symlinks' is found by
    the query 'symlink'; 'installed' is found by 'install' (porter stems
    both sides). The words appear ONLY in last_answer."""
    tmp = tempfile.mkdtemp(prefix="libtest-porter-")
    db = os.path.join(tmp, "library.db")
    con = sqlite3.connect(db)
    build_index.create_schema(con)
    assert "porter" in _cards_fts_sql(con), _cards_fts_sql(con)
    build_index.insert_card(
        con,
        _make_card("session-pp100001",
                   last_answer="the entries are symlinks; nothing installed",
                   source_map={"last_answer": "observed"}),
        "orphan", None, 0)
    con.commit()
    for word in ("symlink", "install"):
        lines, hits = _search(con, word)
        assert hits == ["session-pp100001"], (word, hits, lines)
        assert any("matched=last_answer:observed" in l for l in lines), lines
    con.close()


# --- 2. an old unicode61 db is upgraded, not left half-migrated ------------

def test_old_unicode61_db_migrated_to_porter():
    """An existing db whose cards_fts was built with the old unicode61
    tokenizer (current 24-col schema) is upgraded by the insert_card guard:
    ensure_last_answer detects the tokenizer from sqlite_master.sql and
    rebuilds cards_fts with porter. The old card survives, stays searchable
    through its exact words, and its word forms now match too."""
    tmp = tempfile.mkdtemp(prefix="libtest-porter-")
    db = os.path.join(tmp, "old.db")
    con = sqlite3.connect(db)
    con.executescript(PRE_PORTER_SCHEMA)
    # the old card, inserted directly (bypassing insert_card's guard)
    con.execute(
        "INSERT INTO cards (id, source, start, end, cwd, first_message,"
        " files, bash_commands, familiar_terms, familiar_classes,"
        " command_classes, file_classes, commit_hashes, source_map,"
        " project, last_answer)"
        " VALUES ('session-pp200001', 'dsh', '2026-12-01T09:00:00',"
        " '2026-12-01T09:30:00', '/home/jkzero/work',"
        " 'oldexacttoken here', '[]', '[]', '[]', '[]', '[]', '[]', '[]',"
        " '{}', 'orphan', 'the entries are symlinks')")
    con.execute("INSERT INTO cards_fts VALUES"
                " ('session-pp200001', 'oldexacttoken here', '', '', '',"
                " 'the entries are symlinks')")
    con.execute("INSERT INTO familiar_fts VALUES ('session-pp200001', '')")
    con.commit()
    # before the migration: unicode61 — the word form does NOT match
    assert "porter" not in _cards_fts_sql(con), _cards_fts_sql(con)
    _lines, hits = _search(con, "symlink")
    assert hits == [], hits
    # inserting a new card migrates the db first (insert_card guard)
    build_index.insert_card(con, _make_card("session-pp200002",
                                            first_message="secondcard"),
                            "orphan", None, 0)
    con.commit()
    # the tokenizer is now porter
    assert "porter" in _cards_fts_sql(con), _cards_fts_sql(con)
    # the old card survived the rebuild and is still searchable ...
    _lines, hits = _search(con, "oldexacttoken")
    assert hits == ["session-pp200001"], hits
    # ... and its word forms match now
    _lines, hits = _search(con, "symlink")
    assert hits == ["session-pp200001"], hits
    # the new card is searchable too
    _lines, hits = _search(con, "secondcard")
    assert hits == ["session-pp200002"], hits
    # both cards survived
    n = con.execute("SELECT COUNT(*) FROM cards").fetchone()[0]
    nfts = con.execute("SELECT COUNT(*) FROM cards_fts").fetchone()[0]
    assert (n, nfts) == (2, 2), (n, nfts)
    con.close()


def test_pre_last_answer_db_migrated_to_porter():
    """A db that predates the last_answer column (23-col cards, 5-col
    unicode61 cards_fts) is migrated by insert_card: the rebuild that adds
    the column uses SCHEMA's tokenizer, so the result is porter, and the
    old card survives and stays searchable."""
    tmp = tempfile.mkdtemp(prefix="libtest-porter-")
    db = os.path.join(tmp, "old.db")
    con = sqlite3.connect(db)
    con.executescript(OLD_SCHEMA)
    con.execute(
        "INSERT INTO cards (id, first_message, start, end, cwd, files,"
        " bash_commands, familiar_terms, familiar_classes, command_classes,"
        " file_classes, commit_hashes, source_map, project)"
        " VALUES ('session-pp300001', 'oldexacttoken here',"
        " '2026-12-01T09:00:00', '2026-12-01T09:30:00', '/home/jkzero/work',"
        " '[]', '[]', '[]', '[]', '[]', '[]', '[]', '{}', 'orphan')")
    con.execute("INSERT INTO cards_fts VALUES"
                " ('session-pp300001', 'oldexacttoken here', '', '', '')")
    con.execute("INSERT INTO familiar_fts VALUES ('session-pp300001', '')")
    con.commit()
    build_index.insert_card(con, _make_card("session-pp300002",
                                            last_answer="the entries are "
                                            "symlinks"),
                            "orphan", None, 0)
    con.commit()
    assert "porter" in _cards_fts_sql(con), _cards_fts_sql(con)
    # the old card survived and is searchable through its first_message
    _lines, hits = _search(con, "oldexacttoken")
    assert hits == ["session-pp300001"], hits
    # the new card's word form matches through last_answer
    _lines, hits = _search(con, "symlink")
    assert hits == ["session-pp300002"], hits
    con.close()


def main():
    tests = [test_word_forms_match_in_last_answer,
             test_old_unicode61_db_migrated_to_porter,
             test_pre_last_answer_db_migrated_to_porter]
    for t in tests:
        t()
        print("PASS %s" % t.__name__)
    print("PASS: all porter tests (%d)" % len(tests))


if __name__ == "__main__":
    main()
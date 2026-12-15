#!/usr/bin/env python3
"""Tests for library_search with path AND query (src/library_server.py).

The session ids path mode would return for the path are the ONLY
candidates of the normal query search (search.search_with_fallback
restricted via only_ids): its result lines come first, the remaining path
sessions follow under the separator "other sessions in <path>:", and the
trailer's header mode is path+query. When the restricted search returns
nothing, the answer is exactly the path-only answer plus one line
"query matched none of these sessions".

Path-only and query-only behaviour must stay identical: the identity
tests pin the path-only answer and the query-only answer shapes (the
suite's test_search_and_or.py / test_search_topup.py pin the query mode
ranking; test_library_path.py pins the path mode).

Hermetic: fixture DB in a temp dir; invented paths (/home/fake/...); the
real catalog and data/library.db are never touched.

Run: python3 -m pytest -q src/test_path_query.py
"""
import os
import re
import sqlite3
import sys

import pytest

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
import library_server as L  # noqa: E402

DEMO = "/home/fake/demo-proj"     # invented session path

A_ID = "session-a-symlink"    # matches "symlink restart" (both words)
B_ID = "session-b-restart"    # matches "restart" only (OR top-up)
C_ID = "session-c-unrelated"  # matches nothing (remains under separator)
O_ID = "session-outside-zebra"  # matches "zebra" but NOT under DEMO


def build_db(path):
    """Three sessions under DEMO (A newest, then B, then C) and one
    OUTSIDE the path (O, cwd elsewhere) so the restriction is observable:
    a query matching only O returns nothing for the path."""
    con = sqlite3.connect(path)
    con.executescript("""
    CREATE TABLE cards (
        id TEXT PRIMARY KEY, source TEXT, start TEXT, end TEXT, cwd TEXT,
        first_message TEXT, files TEXT, bash_commands TEXT, command_classes TEXT,
        file_classes TEXT, familiar_terms TEXT, familiar_classes TEXT,
        error_count INTEGER, n_commits INTEGER, n_writes INTEGER,
        access_count INTEGER, last_accessed TEXT, project TEXT, source_map TEXT);
    CREATE VIRTUAL TABLE cards_fts USING fts5(
        id, first_message, files_text, commands_text, cwd_text,
        tokenize='unicode61');
    CREATE VIRTUAL TABLE familiar_fts USING fts5(
        id, terms_text, tokenize='unicode61');
    CREATE TABLE session_summary (
        card_id TEXT PRIMARY KEY, tema TEXT NOT NULL);
    """)
    fixtures = [
        (A_ID, "2026-12-01T10:00:00", "2026-12-01T11:00:00", DEMO,
         "Symlink restart runbook for the plugin", "Symlink restart runbook"),
        (B_ID, "2026-11-20T10:00:00", "2026-11-20T11:00:00", DEMO,
         "Restart the desktop check", "Restart check"),
        (C_ID, "2026-11-10T10:00:00", "2026-11-10T11:00:00", DEMO,
         "Unrelated fixture", "Unrelated"),
        (O_ID, "2026-12-05T10:00:00", "2026-12-05T11:00:00",
         "/home/fake/elsewhere", "Zebra outside the demo project", "Outside"),
    ]
    for sid, start, end, cwd, first, tema in fixtures:
        con.execute(
            "INSERT INTO cards (id, source, start, end, cwd, first_message,"
            " files, bash_commands, command_classes, file_classes,"
            " familiar_terms, familiar_classes, error_count, n_commits,"
            " n_writes, access_count, last_accessed, project, source_map)"
            " VALUES (:id, 'test', :start, :end, :cwd, :first, '[]', '[]',"
            " '[]', NULL, '[]', '[]', 0, 0, 0, 0, NULL, NULL, '{}')",
            {"id": sid, "start": start, "end": end, "cwd": cwd,
             "first": first})
        con.execute("INSERT INTO session_summary VALUES (?, ?)", (sid, tema))
        con.execute("INSERT INTO cards_fts VALUES (?, ?, ?, ?, ?)",
                    (sid, first, "", "", cwd))
    con.commit()
    con.close()


@pytest.fixture()
def env(tmp_path, monkeypatch):
    """Read-only fixture server on an invented DB (no refresh, no counters)."""
    monkeypatch.setattr(L, "READONLY", True)
    monkeypatch.delenv(L.INDEX_CSV_ENV, raising=False)
    L._INDEX_CSV_CACHE.clear()
    db_path = str(tmp_path / "library.db")
    build_db(db_path)
    db = L.Db(db_path)
    yield db
    db.close()
    L._INDEX_CSV_CACHE.clear()


def call(db, args):
    return L.dispatch("tools/call", {"name": "library_search",
                                     "arguments": args}, db, {})


def text_of(res):
    assert res.get("isError") is False, res
    return res["content"][0]["text"]


def mask_ms(text):
    """Trailer comparison with the wall time masked (it varies per call)."""
    return re.sub(r"\d+\.\d+ ms", "T ms", text)


# --- a. path+query: the matching session is listed first ------------------
def test_path_query_ranks_the_match_first(env):
    text = text_of(call(env, {"path": DEMO, "query": "symlink restart"}))
    lines = text.splitlines()
    # The restricted search's lines come first: A (both words, AND) before
    # B (the OR top-up, "restart" only).
    assert lines[0].startswith("[card] %s " % A_ID), lines[0]
    assert lines[1].startswith("[card] %s " % B_ID), lines[1]
    # Then the separator and the remaining path session, in path-mode order.
    assert lines[2] == "other sessions in %s:" % DEMO, lines[2]
    assert lines[3] == ("- 2026-11-10  Unrelated  wrote/committed: no"
                        "  %s" % C_ID), lines[3]
    # Header mode: path+query; the restricted search's mode is reported.
    trailer = lines[-1]
    assert trailer.startswith("[path+query: %s, 2 results," % DEMO), trailer
    assert "mode: and+or" in trailer, trailer
    assert "times: America/Bogota" in trailer, trailer
    # C matched nothing: it appears only under the separator, never as a
    # card; the session outside the path is never returned.
    assert not any(l.startswith("[card] %s " % C_ID) for l in lines), lines
    assert O_ID not in text, text


# --- b. path-only and query-only: output identical to before --------------
def test_path_only_output_unchanged(env):
    text = text_of(call(env, {"path": DEMO}))
    lines = text.splitlines()
    assert lines[0] == "Sessions in %s (3):" % DEMO, lines[0]
    assert lines[1] == ("- 2026-12-01  Symlink restart runbook"
                        "  wrote/committed: no  %s" % A_ID), lines[1]
    assert lines[2] == ("- 2026-11-20  Restart check  wrote/committed: no"
                        "  %s" % B_ID), lines[2]
    assert lines[3] == ("- 2026-11-10  Unrelated  wrote/committed: no"
                        "  %s" % C_ID), lines[3]
    assert lines[4] == ("Disk index not available: %s is not set."
                        % L.INDEX_CSV_ENV), lines[4]
    assert re.match(
        r"^\[path: %s, 3 sessions, \d+\.\d+ ms, times: America/Bogota\]$"
        % re.escape(DEMO), lines[5]), lines[5]
    # The path-only answer never carries query-mode artefacts.
    assert "path+query" not in text and "[card]" not in text, text


def test_query_only_output_unchanged(env):
    text = text_of(call(env, {"query": "symlink restart"}))
    lines = text.splitlines()
    # Unrestricted query mode: AND finds A, the top-up appends B.
    assert lines[0].startswith("[card] %s " % A_ID), lines[0]
    assert lines[1].startswith("[card] %s " % B_ID), lines[1]
    trailer = lines[-1]
    assert trailer.startswith("[2 results,"), trailer
    assert "mode: and+or" in trailer, trailer
    # Query mode never shows the path header or the separator.
    assert len(lines) == 3, lines
    assert not any(l.startswith("other sessions") for l in lines), lines
    assert "path+query" not in text, text


def test_path_with_empty_query_is_path_only(env):
    """A whitespace query with a path is not 'given': the path-only answer
    comes back unchanged (validation keeps the old contract)."""
    text = text_of(call(env, {"path": DEMO, "query": "   "}))
    assert "path+query" not in text, text
    assert "Sessions in %s (3):" % DEMO in text, text
    assert "[card]" not in text, text


# --- c. path+query with no match: path-only answer + one line -------------
def test_path_query_no_match(env):
    # "zebra" matches only the session OUTSIDE the path: the restricted
    # search returns nothing even though the word exists in the index.
    path_only = text_of(call(env, {"path": DEMO}))
    combined = text_of(call(env, {"path": DEMO, "query": "zebra xkcd"}))
    p_lines = path_only.splitlines()
    c_lines = combined.splitlines()
    # Exactly the path-only answer plus one line before its trailer.
    assert c_lines[:-1] == p_lines[:-1] + [
        "query matched none of these sessions"], c_lines
    assert c_lines[-1].startswith("[path: %s," % DEMO), c_lines[-1]
    assert mask_ms(c_lines[-1]) == mask_ms(p_lines[-1]), (c_lines[-1],
                                                          p_lines[-1])
    assert O_ID not in combined, combined

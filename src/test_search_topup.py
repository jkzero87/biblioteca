#!/usr/bin/env python3
"""Top-up of weak AND results: one shared AND→OR decision.

search.search_with_fallback (used by BOTH search.main() and
library_server.library_search) runs AND first; when a multi-word AND
returns fewer than 3 [card] lines it tops the list up with the OR search:
OR [card] lines (coverage-ranked) are appended, skipping session ids
already present, until there are 3 cards or OR is exhausted.

  a. AND returns 1 card   -> OR cards appended after it, no duplicate ids,
     header mode: and+or (server trailer / CLI footer).
  b. AND returns >= 3     -> output identical to before: same lines, seen
     and card_hits as a bare AND run_search, mode "and", no cov= field
     (the OR search never runs).
  c. AND returns 0        -> same as the current OR fallback: the whole OR
     result replaces it, mode "or".
  a2. AND returns 1 card and OR adds nothing (exhausted) -> mode "and",
     the AND lines untouched.

Hermetic: throwaway fixture DBs in temp dirs; never touches data/library.db.
Reuses the fixtures of test_search_and_or: with REAL_QUERY ("jira-rag
de_postgres compose single database") AND matches nothing and OR returns
A, B, C; with "de_postgres compose" AND matches A only (1 card) and OR
would match A, B, C.

Run: python3 -m pytest src/test_search_topup.py -q
"""
import datetime
import json
import os
import sqlite3
import subprocess
import sys
import tempfile
import types

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
SRC = os.path.join(ROOT, "src")
sys.path.insert(0, SRC)
import search  # noqa: E402
from test_search_and_or import (  # noqa: E402
    A_ID, B_ID, C_ID, REAL_QUERY, build_db, run_cli)

NOW = datetime.datetime(2026, 11, 25, 12, 0, 0, tzinfo=datetime.timezone.utc)
COMPOSE_QUERY = "de_postgres compose"  # AND -> A only; OR -> A, B, C


def _server_module():
    """library_server with refresh stubbed (never touches the real index)."""
    import library_server
    library_server.refresh = types.SimpleNamespace(refresh=lambda p: None)
    return library_server


def _open(path):
    return sqlite3.connect("file:%s?mode=ro" % path, uri=True)


def test_a_one_and_card_topped_up_via_server():
    """AND 1 card (A) -> OR cards B, C appended after it, no duplicate
    ids, trailer mode: and+or."""
    L = _server_module()
    dbpath = os.path.join(tempfile.mkdtemp(prefix="libtest-topup-a-"),
                          "library.db")
    build_db(dbpath)  # default FIXTURES: A, B, C
    db = L.Db(dbpath)
    try:
        text = L.library_search(db, COMPOSE_QUERY, None)["content"][0]["text"]
        lines = text.rstrip("\n").split("\n")
        trailer, body = lines[-1], lines[:-1]
        ids = [l.split()[1] for l in body if l.startswith("[card] ")]
        # A (the AND hit) stays first; B and C are topped up after it ...
        assert ids == [A_ID, B_ID, C_ID], body
        # ... no duplicate ids ...
        assert len(set(ids)) == len(ids) == 3, body
        # ... and the header says both searches contributed.
        assert "mode: and+or" in trailer, trailer
        assert trailer.startswith("[3 results"), trailer
    finally:
        db.close()


def test_a_one_and_card_topped_up_via_cli():
    """Same rule through search.main(): footer mode=and+or, 3 results."""
    dbpath = os.path.join(tempfile.mkdtemp(prefix="libtest-topup-cli-"),
                          "library.db")
    build_db(dbpath)
    body, footer = run_cli(COMPOSE_QUERY.split(), dbpath)
    ids = [l.split()[1] for l in body if l.startswith("[card] ")]
    assert ids == [A_ID, B_ID, C_ID], body
    assert len(set(ids)) == len(ids) == 3, body
    assert footer.startswith("[3 results"), footer
    assert "mode=and+or" in footer, footer


def _build_and_rich(path, n=3):
    """n sessions that ALL contain both query words -> AND returns n cards
    (>= MIN_CARDS), so the OR search must never run."""
    fixtures = [
        ("session-quokka-%04d" % i,
         "2026-11-24T%02d:00:00" % (i % 24),
         "2026-11-24T%02d:30:00" % ((i % 24) + 1),
         "Tarea %d: revisar quokkaplug y wuggledraw en el repo." % i,
         [], [], [], 0)
        for i in range(n)
    ]
    build_db(path, fixtures)


def test_b_and_rich_is_untouched():
    """AND >= 3 cards: output identical to before — same lines, seen and
    card_hits as a bare AND run_search; mode "and"; no cov= (no OR run)."""
    dbpath = os.path.join(tempfile.mkdtemp(prefix="libtest-topup-b-"),
                          "library.db")
    _build_and_rich(dbpath)
    con = _open(dbpath)
    words = "quokkaplug wuggledraw".split()
    q_and = search.fts_query(" ".join(words))
    ref_lines, ref_seen, ref_hits = search.run_search(
        con, words, q_and, None, NOW)
    got_lines, got_seen, got_hits, mode = search.search_with_fallback(
        con, words, None, NOW)
    con.close()
    # Identical to the AND-only run: the top-up changed nothing.
    assert got_lines == ref_lines and len(got_lines) == 3, got_lines
    assert got_seen == ref_seen, got_seen
    assert got_hits == ref_hits, got_hits
    assert mode == "and", mode
    assert all("cov=" not in l for l in got_lines), got_lines


def test_b_and_rich_via_server():
    """Same through the server: mode: and, all 3 cards, no cov=."""
    L = _server_module()
    dbpath = os.path.join(tempfile.mkdtemp(prefix="libtest-topup-b-srv-"),
                          "library.db")
    _build_and_rich(dbpath)
    db = L.Db(dbpath)
    try:
        text = L.library_search(db, "quokkaplug wuggledraw", None)[
            "content"][0]["text"]
        lines = text.rstrip("\n").split("\n")
        trailer, body = lines[-1], lines[:-1]
        cards = [l for l in body if l.startswith("[card] ")]
        assert len(cards) == 3, body
        assert "mode: and" in trailer, trailer
        assert trailer.startswith("[3 results"), trailer
        assert all("cov=" not in l for l in cards), cards
    finally:
        db.close()


def test_c_and_zero_is_the_current_or_fallback():
    """AND 0 lines: the whole OR result replaces it — identical to a bare
    OR run_search under the same cap; mode "or"."""
    dbpath = os.path.join(tempfile.mkdtemp(prefix="libtest-topup-c-"),
                          "library.db")
    build_db(dbpath)  # default FIXTURES
    con = _open(dbpath)
    words = REAL_QUERY.split()
    q_or = search.fts_query(REAL_QUERY, or_mode=True)
    ref_lines, ref_seen, ref_hits = search.run_search(
        con, words, q_or, None, NOW, max_lines=None,
        snippet_chars=search.SNIPPET_CHARS)
    got_lines, got_seen, got_hits, mode = search.search_with_fallback(
        con, words, None, NOW, max_lines=None,
        snippet_chars=search.SNIPPET_CHARS)
    con.close()
    assert mode == "or", mode
    assert got_lines == ref_lines, got_lines
    assert got_seen == ref_seen, got_seen
    assert got_hits == ref_hits, got_hits
    ids = [l.split()[1] for l in got_lines if l.startswith("[card] ")]
    assert ids[0] == A_ID, ids  # coverage-ranked: A (5/7) above B, C (2/7)
    assert set(ids) == {A_ID, B_ID, C_ID}, ids


def test_c_and_zero_via_server():
    """Same through the server: REAL_QUERY (AND empty) -> 3 cards, mode: or,
    exactly the OR fallback the task keeps unchanged."""
    L = _server_module()
    dbpath = os.path.join(tempfile.mkdtemp(prefix="libtest-topup-c-srv-"),
                          "library.db")
    build_db(dbpath)
    db = L.Db(dbpath)
    try:
        text = L.library_search(db, REAL_QUERY, None)["content"][0]["text"]
        lines = text.rstrip("\n").split("\n")
        trailer, body = lines[-1], lines[:-1]
        ids = [l.split()[1] for l in body if l.startswith("[card] ")]
        assert ids[0] == A_ID and set(ids) == {A_ID, B_ID, C_ID}, body
        assert "mode: or" in trailer, trailer
        assert trailer.startswith("[3 results"), trailer
    finally:
        db.close()


def test_a2_or_exhausted_adds_nothing():
    """AND 1 card, OR has no other card to add: mode stays "and" and the
    AND lines are untouched (top-up stops when OR is exhausted)."""
    dbpath = os.path.join(tempfile.mkdtemp(prefix="libtest-topup-a2-"),
                          "library.db")
    build_db(dbpath, [
        ("session-alpha-0001", "2026-11-24T10:00:00", "2026-11-24T10:30:00",
         "alpha beta gamma", [], [], [], 0),
        ("session-lorem-0002", "2026-11-24T09:00:00", "2026-11-24T09:30:00",
         "lorem ipsum", [], [], [], 0),
    ])
    con = _open(dbpath)
    words = "alpha beta".split()
    q_and = search.fts_query(" ".join(words))
    ref_lines, ref_seen, ref_hits = search.run_search(
        con, words, q_and, None, NOW)
    got_lines, got_seen, got_hits, mode = search.search_with_fallback(
        con, words, None, NOW)
    con.close()
    assert mode == "and", mode
    assert got_lines == ref_lines and len(got_lines) == 1, got_lines
    assert got_hits == [got_lines[0].split()[1]], got_hits
    assert mode != "and+or", mode
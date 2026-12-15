#!/usr/bin/env python3
"""OR coverage ignores tokens present in most cards (common tokens).

A query token whose document frequency is more than 50% of the cards (a
date part like "2026" or "12" in a corpus dated that year) matches almost
every card: counting it in cov inflates every card and hides the
discriminating terms. Fix: such tokens stay in the MATCH query and bm25,
but coverage counts only the remaining ones; the excluded tokens are
named in the CLI trailer ("common (not counted in cov): ..."). If ALL
tokens are common, coverage counts all of them — the old behaviour.

Hermetic: throwaway fixture DBs in a temp dir; never touches data/library.db.

Run: python3 src/test_search_cov_common.py
"""
import datetime
import os
import re
import sqlite3
import subprocess
import sys
import tempfile

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
SRC = os.path.join(ROOT, "src")
sys.path.insert(0, SRC)
import search

NOW = datetime.datetime(2026, 12, 14, 12, 0, 0, tzinfo=datetime.timezone.utc)

COV_RE = re.compile(r"cov=(\d+)/(\d+)")

# Test a: "zebra" is in every doc (common), alpha/beta/gamma are rare.
A_QUERY = "zebra alpha beta gamma"
FILLER_IDS = ["session-30000000-0000-0000-0000-0000000000%02d" % i
              for i in range(4)]
ONLY_ID = "session-10000000-0000-0000-0000-000000000001"  # common term only
MID_ID = "session-20000000-0000-0000-0000-000000000002"   # alpha + common
RARE_ID = "session-40000000-0000-0000-0000-000000000003"  # all rare terms

# Test b: both query tokens are common (each in 2 of 3 cards).
B_QUERY = "alpha beta"


def _iso(dt):
    return dt.strftime("%Y-%m-%dT%H:%M:%S")


def _insert(con, sid, first, ts):
    con.execute(
        "INSERT INTO cards (id, source, start, end, cwd, first_message, files,"
        " bash_commands, command_classes, file_classes, familiar_terms,"
        " familiar_classes, error_count, n_commits, n_writes, access_count,"
        " last_accessed, project, source_map) VALUES"
        " (:id, :source, :start, :end, :cwd, :first_message, :files,"
        " :bash_commands, :command_classes, :file_classes, :familiar_terms,"
        " :familiar_classes, :error_count, :n_commits, :n_writes, :access_count,"
         " :last_accessed, :project, :source_map)",
        dict(id=sid, source="dsh", start=ts, end=ts, cwd="/w",
             first_message=first, files="[]", bash_commands="[]",
             command_classes="[]", file_classes="[]", familiar_terms="[]",
             familiar_classes="[]", error_count=0, n_commits=0, n_writes=0,
             access_count=0, last_accessed=ts, project="/w", source_map="{}"))
    con.execute("INSERT INTO cards_fts VALUES (?,?,?,?,?)",
                (sid, first, "", "", "/w"))
    con.execute("INSERT INTO familiar_fts VALUES (?,?)", (sid, ""))


def _schema(con):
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
    """)


def build_common_db(path, now):
    """7 cards. "zebra" is in ALL of them (df 7/7 -> common); alpha, beta
    and gamma appear only in the query cards (rare). ONLY matches just the
    common term and is the freshest/shortest (highest score); MID matches
    alpha + the common term; RARE matches every rare term in a long,
    dilute, old message (lowest score)."""
    con = sqlite3.connect(path)
    _schema(con)
    for sid in FILLER_IDS:
        _insert(con, sid, "lorem ipsum zebra dolor",
                _iso(now - datetime.timedelta(days=200)))
    _insert(con, ONLY_ID, "zebra " * 6, _iso(now - datetime.timedelta(hours=1)))
    _insert(con, MID_ID, "alpha zebra " + "filler word " * 30,
            _iso(now - datetime.timedelta(days=100)))
    _insert(con, RARE_ID, "alpha beta gamma zebra " + "filler word " * 30,
            _iso(now - datetime.timedelta(days=150)))
    con.commit()
    con.close()


def build_all_common_db(path, now):
    """3 cards; alpha and beta are each in 2 of 3 cards (df 2/3 -> both
    common): coverage must fall back to counting every token."""
    con = sqlite3.connect(path)
    _schema(con)
    _insert(con, "session-50000000-0000-0000-0000-000000000001",
            "alpha beta", _iso(now - datetime.timedelta(hours=1)))
    _insert(con, "session-50000000-0000-0000-0000-000000000002",
            "alpha", _iso(now - datetime.timedelta(hours=2)))
    _insert(con, "session-50000000-0000-0000-0000-000000000003",
            "beta", _iso(now - datetime.timedelta(hours=3)))
    con.commit()
    con.close()


def _card_lines(lines):
    return [l for l in lines if l.startswith("[card] ")]


def _ids(lines):
    return [l.split()[1] for l in lines]


def _cov(line):
    m = COV_RE.search(line)
    return (int(m.group(1)), int(m.group(2))) if m else None


def test_common_token_not_counted():
    """A token in every card is left out of cov; the rare-matching card
    ranks first and the common-only card shows cov=0."""
    tmp = tempfile.mkdtemp(prefix="libtest-covcommon-")
    db = os.path.join(tmp, "library.db")
    build_common_db(db, NOW)
    con = sqlite3.connect("file:%s?mode=ro" % db, uri=True)
    words = A_QUERY.split()
    common_out = []
    lines, seen, card_hits = search.run_search(
        con, words, search.fts_query(A_QUERY, or_mode=True), None, NOW,
        max_lines=None, common_out=common_out)
    con.close()
    cards = _card_lines(lines)
    by_id = {l.split()[1]: l for l in cards}
    # the rare-matching card ranks first, despite the lowest score
    assert _ids(cards)[0] == RARE_ID, cards
    # the common term is excluded: cov counts the 3 rare tokens only
    assert common_out == ["zebra"], common_out
    assert _cov(by_id[RARE_ID]) == (3, 3), cards
    assert _cov(by_id[MID_ID]) == (1, 3), cards
    # ONLY matches the common term alone: cov=0 (it would be 1/4 before)
    assert _cov(by_id[ONLY_ID]) == (0, 3), cards


def test_all_common_falls_back_to_counting_all():
    """When every token is common, cov counts all of them (old behaviour)
    and common_out stays empty (nothing was excluded)."""
    tmp = tempfile.mkdtemp(prefix="libtest-covallcommon-")
    db = os.path.join(tmp, "library.db")
    build_all_common_db(db, NOW)
    con = sqlite3.connect("file:%s?mode=ro" % db, uri=True)
    words = B_QUERY.split()
    common_out = []
    lines, seen, card_hits = search.run_search(
        con, words, search.fts_query(B_QUERY, or_mode=True), None, NOW,
        max_lines=None, common_out=common_out)
    con.close()
    cards = _card_lines(lines)
    by_id = {l.split()[1]: l for l in cards}
    assert common_out == [], common_out
    # both tokens counted: denominator is the full token count (2)
    assert _cov(by_id["session-50000000-0000-0000-0000-000000000001"]) == (2, 2), cards
    assert _cov(by_id["session-50000000-0000-0000-0000-000000000002"]) == (1, 2), cards
    assert _cov(by_id["session-50000000-0000-0000-0000-000000000003"]) == (1, 2), cards
    assert _ids(cards)[0] == "session-50000000-0000-0000-0000-000000000001", cards


def test_cli_trailer_names_common_tokens():
    """End-to-end: AND weak -> top-up; the trailer names the excluded
    common token and the cov denominators shrink to the rare ones."""
    tmp = tempfile.mkdtemp(prefix="libtest-covcommon-cli-")
    db = os.path.join(tmp, "library.db")
    build_common_db(db, NOW)
    env = dict(os.environ, LIBRARY_DB=db)
    p = subprocess.run(
        [sys.executable, os.path.join(SRC, "search.py"), *A_QUERY.split()],
        capture_output=True, text=True, env=env, cwd=ROOT)
    assert p.returncode == 0, p.stderr
    out = p.stdout.rstrip("\n").split("\n")
    body, footer = out[:-1], out[-1]
    assert "mode=and+or" in footer, footer
    assert "common (not counted in cov): zebra" in footer, footer
    cards = _card_lines(body)
    assert cards, body
    for l in cards:
        cov = _cov(l)
        if cov is not None:  # AND lines carry no cov; top-up lines do
            assert cov[1] == 3, l  # only the 3 rare tokens counted


def main():
    for t in (test_common_token_not_counted,
              test_all_common_falls_back_to_counting_all,
              test_cli_trailer_names_common_tokens):
        t()
        print("PASS %s" % t.__name__)
    print("PASS: all common-token coverage tests")


if __name__ == "__main__":
    main()
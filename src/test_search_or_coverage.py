#!/usr/bin/env python3
"""OR fallback ranks [card] hits by query-word coverage, then score.

When AND matches nothing, search re-runs the query as OR. OR [card] hits
are ranked by coverage first — the number of DISTINCT query terms
(unicode61 tokens) the card contains — and by score second. This fixture
makes a card matching 3 of 4 query words rank above a card matching 1
word, even though the 1-word card has the higher bm25/score (the old
score-only ranking would have shown it first). AND mode is untouched: its
lines carry no cov field.

Hermetic: throwaway fixture DB in a temp dir; never touches data/library.db.

Run: python3 src/test_search_or_coverage.py
"""
import datetime
import json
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

QUERY = "zebraquokka blorbnarf flumpgit wuggledraw"  # 4 distinct terms
Y_ID = "session-10000000-0000-0000-0000-000000000001"  # 1 term, high score
X_ID = "session-20000000-0000-0000-0000-000000000002"  # 3 terms, low score
X_DAYS_OLD = 100  # recency sinks X's score below Y's

SCORE_RE = re.compile(r"score=(-?\d+\.\d+)")
COV_RE = re.compile(r"cov=(\d+)/(\d+)")


def _iso(dt):
    return dt.strftime("%Y-%m-%dT%H:%M:%S")


def build_db(path, now):
    """Fixture DB shaped like the real schema.

    8 filler docs keep FTS5 BM25 idf non-degenerate (with only 2 docs idf
    collapses to 0 and every score ties). Y matches ONE query term in a
    short, high-tf message and is recent; X matches THREE query terms in a
    long, dilute message and is X_DAYS_OLD days old. Result: Y has the
    higher score, X the higher coverage.
    """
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
    """)
    # Fillers never match the query; they only raise N so idf is non-zero.
    for i in range(8):
        con.execute("INSERT INTO cards_fts VALUES (?,?,?,?,?)",
                    ("filler-%d" % i, "lorem ipsum dolor sit amet consectetur",
                     "", "", "/w"))
    y_ts = _iso(now - datetime.timedelta(hours=1))        # recent
    x_ts = _iso(now - datetime.timedelta(days=X_DAYS_OLD))  # old
    y_first = "zebraquokka " * 6                           # 1 term, short, high tf
    x_first = "blorbnarf flumpgit wuggledraw " + "filler word " * 30
    for sid, first, ts in ((Y_ID, y_first, y_ts), (X_ID, x_first, x_ts)):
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
    con.commit()
    con.close()


def _card_lines(lines):
    return [l for l in lines if l.startswith("[card] ")]


def _ids(lines):
    return [l.split()[1] for l in lines]


def _score(line):
    return float(SCORE_RE.search(line).group(1))


def _cov(line):
    m = COV_RE.search(line)
    return (int(m.group(1)), int(m.group(2))) if m else None


def test_or_ranks_coverage_before_score():
    """3-of-4 coverage outranks a higher-scoring 1-of-4 card; cov is shown."""
    tmp = tempfile.mkdtemp(prefix="libtest-orcov-")
    db = os.path.join(tmp, "library.db")
    build_db(db, NOW)
    con = sqlite3.connect("file:%s?mode=ro" % db, uri=True)
    words = QUERY.split()
    lines, seen, card_hits = search.run_search(
        con, words, search.fts_query(QUERY, or_mode=True), None, NOW)
    con.close()
    cards = _card_lines(lines)
    # coverage desc puts the 3-word card first ...
    assert _ids(cards) == [X_ID, Y_ID], cards
    by_id = {l.split()[1]: l for l in cards}
    # ... even though the 1-word card has the HIGHER score (the reversal).
    assert _score(by_id[Y_ID]) > _score(by_id[X_ID]), cards
    # cov is displayed and correct, just before score=.
    assert _cov(by_id[X_ID]) == (3, 4), cards
    assert _cov(by_id[Y_ID]) == (1, 4), cards
    # cov sits in the header (before score), so _split_card keeps it there.
    import library_server
    for l in cards:
        header, snip = library_server._split_card(l)
        assert "cov=" in header and "cov=" not in snip, l


def test_and_mode_has_no_cov():
    """AND mode is untouched: a fully-matching card gets no cov field."""
    tmp = tempfile.mkdtemp(prefix="libtest-orcov-and-")
    db = os.path.join(tmp, "library.db")
    build_db(db, NOW)
    con = sqlite3.connect("file:%s?mode=ro" % db, uri=True)
    words = "blorbnarf flumpgit wuggledraw".split()  # X matches all under AND
    lines, seen, card_hits = search.run_search(
        con, words, search.fts_query(" ".join(words)), None, NOW)
    con.close()
    cards = _card_lines(lines)
    assert _ids(cards) == [X_ID], cards
    assert all("cov=" not in l for l in cards), cards


def test_cli_or_fallback_shows_cov():
    """End-to-end: AND empty -> OR fallback; cov present, 3-word card first."""
    tmp = tempfile.mkdtemp(prefix="libtest-orcov-cli-")
    db = os.path.join(tmp, "library.db")
    build_db(db, datetime.datetime.now(datetime.timezone.utc))
    env = dict(os.environ, LIBRARY_DB=db)
    p = subprocess.run(
        [sys.executable, os.path.join(SRC, "search.py"), *QUERY.split()],
        capture_output=True, text=True, env=env, cwd=ROOT)
    assert p.returncode == 0, p.stderr
    out = p.stdout.rstrip("\n").split("\n")
    body, footer = out[:-1], out[-1]
    assert "mode=or" in footer, footer
    cards = _card_lines(body)
    assert _ids(cards) == [X_ID, Y_ID], cards
    by_id = {l.split()[1]: l for l in cards}
    assert _cov(by_id[X_ID]) == (3, 4), cards
    assert _cov(by_id[Y_ID]) == (1, 4), cards


def main():
    for t in (test_or_ranks_coverage_before_score,
              test_and_mode_has_no_cov,
              test_cli_or_fallback_shows_cov):
        t()
        print("PASS %s" % t.__name__)
    print("PASS: all OR-coverage tests")


if __name__ == "__main__":
    main()
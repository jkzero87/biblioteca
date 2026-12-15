#!/usr/bin/env python3
"""Tests for RELATIVE path arguments of library_search (task 10).

A relative path is never resolved against a workspace: the session
workspace does not reach the server (the launcher fixes the process cwd
to the repo). After the prefix checks, a card matches by SUFFIX: one of
its file paths (files_touched) or one of its command path tokens ends
with "/" + the relative path. The line is marked "via: suffix" and shows
the full matched path, since several repos can hold the same relative
path. A "none" answer for a relative path names the forms tried.

Every fixture path is INVENTED (this repo is public): sessions live
under /home/fake/.... The real catalog and the real data/library.db are
never touched.

Cases:
  1. relative path matching an absolute file in a card -> listed,
     "via: suffix", full path shown (also with a "./" prefix)
  2. the same relative path in two repos -> both sessions listed, each
     with its own full path
  3. suffix matching is component-wise ("/notes/audit.md" does not match
     ".../othernotes/audit.md"; "/audit.md" does not match ".../myaudit.md")
  4. a command path token ending with the relative path also matches
     (files empty)
  5. relative path with no match -> the message names the forms tried,
     not a bare "none"
  6. wrote/committed on a suffix hit is measured against the matched path
  7. absolute path behaviour unchanged (prefix match, no "via: suffix")
  8. path+query mode: suffix sessions are the query candidates; the
     unmatched one is listed under "other sessions in <path>:"

Run: .venv/bin/python3 -m pytest -q src/test_path_relative.py
"""
import json
import os
import sqlite3
import sys

import pytest

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
import library_server as L  # noqa: E402

REPO_A = "/home/fake/repo-a"
REPO_B = "/home/fake/repo-b"
REL = "notes/audit.md"
FILE_A = REPO_A + "/" + REL
FILE_B = REPO_B + "/" + REL


def build_db(path):
    """Fixture DB with only the columns path mode and query mode read."""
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
    con.close()


def add_card(con, sid, start, end, cwd, files=None, file_classes=None,
             n_writes=0, n_commits=0, tema=None, first="fixture session",
             bash_commands=None):
    con.execute(
        "INSERT INTO cards (id, source, start, end, cwd, first_message,"
        " files, file_classes, bash_commands, n_writes, n_commits,"
        " access_count, last_accessed, project)"
        " VALUES (:id, 'test', :start, :end, :cwd, :first, :files,"
        " :file_classes, :bash_commands, :n_writes, :n_commits, 0, NULL, NULL)",
        {"id": sid, "start": start, "end": end, "cwd": cwd, "first": first,
         "files": json.dumps(files or []),
         "file_classes": json.dumps(file_classes) if file_classes else None,
         "bash_commands": json.dumps(bash_commands or []),
         "n_writes": n_writes, "n_commits": n_commits})
    if tema is not None:
        con.execute("INSERT INTO session_summary VALUES (?, ?)", (sid, tema))
    con.execute(
        "INSERT INTO cards_fts VALUES (?, ?, ?, ?, ?)",
        (sid, first, " ".join(files or []), "", cwd or ""))


@pytest.fixture()
def env(tmp_path, monkeypatch):
    """Read-only fixture server on an invented DB; cache cleared per test."""
    monkeypatch.setattr(L, "READONLY", True)   # no refresh, no counters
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


# --- 1. relative path matching an absolute file -------------------------
def test_relative_suffix_file_match(env):
    con = sqlite3.connect(env.path)
    add_card(con, "session-audit", "2026-12-01T10:00:00",
             "2026-12-01T11:00:00", REPO_A, files=[FILE_A], tema="Audit")
    con.commit()
    con.close()
    for q in (REL, "./" + REL):
        text = text_of(call(env, {"path": q}))
        assert "session-audit" in text, text
        assert "via: suffix" in text, text
        assert FILE_A in text, text          # the full matched path is shown
        assert "Sessions in %s (1" % L._norm_path(q) in text


# --- 2. the same relative path in two repos -----------------------------
def test_relative_suffix_two_repos(env):
    con = sqlite3.connect(env.path)
    add_card(con, "session-repo-a", "2026-12-01T10:00:00",
             "2026-12-01T11:00:00", REPO_A, files=[FILE_A], tema="A")
    add_card(con, "session-repo-b", "2026-12-02T10:00:00",
             "2026-12-02T11:00:00", REPO_B, files=[FILE_B], tema="B")
    con.commit()
    con.close()
    text = text_of(call(env, {"path": REL}))
    assert "session-repo-a" in text and "session-repo-b" in text, text
    assert text.count("via: suffix") == 2, text
    assert FILE_A in text and FILE_B in text, text


# --- 3. suffix matching is component-wise -------------------------------
def test_relative_suffix_componentwise(env):
    con = sqlite3.connect(env.path)
    add_card(con, "session-hit", "2026-12-01T10:00:00",
             "2026-12-01T11:00:00", REPO_A,
             files=["/home/fake/repo-a/notes/audit.md"], tema="Hit")
    add_card(con, "session-near-miss", "2026-12-01T09:00:00",
             "2026-12-01T09:30:00", REPO_B,
             files=["/home/fake/repo-b/othernotes/audit.md",
                    "/home/fake/repo-b/notes/myaudit.md"], tema="Near miss")
    con.commit()
    con.close()
    text = text_of(call(env, {"path": "notes/audit.md"}))
    assert "session-hit" in text, text
    assert "session-near-miss" not in text, text


# --- 4. a command path token also matches (files empty) -----------------
def test_relative_suffix_command_token(env):
    con = sqlite3.connect(env.path)
    add_card(con, "session-cmd", "2026-12-01T10:00:00",
             "2026-12-01T11:00:00", REPO_A, files=[], tema="Cmd",
             bash_commands=["git -C %s add notes/audit.md" % REPO_A])
    con.commit()
    con.close()
    text = text_of(call(env, {"path": REL}))
    assert "session-cmd" in text, text
    assert "via: suffix" in text, text
    assert FILE_A in text, text


# --- 5. no match: the message names the forms tried ---------------------
def test_relative_no_match_names_forms(env):
    text = text_of(call(env, {"path": "notes/missing.md"}))
    assert "none" in text, text
    assert "RELATIVE" in text, text
    assert "prefix" in text and "suffix" in text, text
    assert "/notes/missing.md" in text, text   # the suffix form tried
    # Not a bare "none" line: the explanation follows on the same line.
    assert ": none\n" not in text, text


# --- 6. wrote/committed on a suffix hit ---------------------------------
def test_relative_suffix_wrote_flag(env):
    con = sqlite3.connect(env.path)
    add_card(con, "session-w", "2026-12-01T10:00:00", "2026-12-01T11:00:00",
             REPO_A, files=[FILE_A], file_classes=["write"], n_writes=1,
             tema="Write")
    add_card(con, "session-r", "2026-12-02T10:00:00", "2026-12-02T11:00:00",
             REPO_B, files=[FILE_B], file_classes=["read"], tema="Read")
    con.commit()
    con.close()
    lines = {}
    for line in text_of(call(env, {"path": REL})).splitlines():
        for sid in ("session-w", "session-r"):
            if sid in line:
                lines[sid] = line
    assert "wrote/committed: yes" in lines["session-w"], lines
    assert "wrote/committed: no" in lines["session-r"], lines


# --- 7. absolute path behaviour unchanged --------------------------------
def test_absolute_path_unchanged(env):
    assert L._relative_match_path("/home/fake/repo-a/notes/a.md") is None
    assert L._relative_match_path("~/repo-a/notes/a.md") is None
    assert L._relative_match_path("./notes//audit.md/") == "notes/audit.md"
    assert L._relative_match_path("notes/audit.md") == "notes/audit.md"
    con = sqlite3.connect(env.path)
    add_card(con, "session-abs", "2026-12-01T10:00:00", "2026-12-01T11:00:00",
             REPO_A, files=[FILE_A], tema="Abs")
    add_card(con, "session-other-repo", "2026-12-01T08:00:00",
             "2026-12-01T08:30:00", REPO_B, files=[FILE_B], tema="Other")
    con.commit()
    con.close()
    text = text_of(call(env, {"path": FILE_A}))
    assert "session-abs" in text, text
    assert "session-other-repo" not in text, text   # no suffix for absolute
    assert "via: suffix" not in text, text


# --- 8. path+query mode with suffix candidates --------------------------
def test_relative_suffix_with_query(env):
    con = sqlite3.connect(env.path)
    add_card(con, "session-q-hit", "2026-12-01T10:00:00",
             "2026-12-01T11:00:00", REPO_A, files=[FILE_A], tema="Hit",
             first="zebra audit session")
    add_card(con, "session-q-rest", "2026-12-02T10:00:00",
             "2026-12-02T11:00:00", REPO_B, files=[FILE_B], tema="Rest",
             first="unrelated horse")
    con.commit()
    con.close()
    text = text_of(call(env, {"query": "zebra", "path": REL}))
    assert "session-q-hit" in text, text
    assert "other sessions in %s:" % REL in text, text
    rest = text.split("other sessions in %s:" % REL, 1)[1]
    assert "session-q-rest" in rest, rest
    assert "via: suffix" in rest and FILE_B in rest, rest
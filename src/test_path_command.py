#!/usr/bin/env python3
"""Tests for path membership from bash commands (src/library_server.py).

_sessions_under_path counts a card when one of its bash commands carries a
path token inside the queried path: the command is split on whitespace and
shell separators (; | && > <), quotes and a leading NAME= assignment are
stripped, a leading ~ is expanded (os.path.expanduser), and relative
tokens resolve against the card's cwd. Such hits are marked "via: command"
in the session line; hits from cwd/files keep the previous line shape.

Hermetic: fixture DB in a temp dir; HOME is monkeypatched to the temp dir
so ~ tokens expand there; the real catalog and data/library.db are never
touched.

Run: python3 -m pytest -q src/test_path_command.py
"""
import json
import os
import re
import sqlite3
import sys

import pytest

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
import library_server as L  # noqa: E402


def build_db(path):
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
             bash_commands=None, familiar_terms=None):
    con.execute(
        "INSERT INTO cards (id, source, start, end, cwd, first_message,"
        " files, file_classes, n_writes, n_commits, access_count,"
        " last_accessed, project, bash_commands, familiar_terms)"
        " VALUES (:id, 'test', :start, :end, :cwd, :first, :files,"
        " :file_classes, :n_writes, :n_commits, 0, NULL, NULL, :bc, :ft)",
        {"id": sid, "start": start, "end": end, "cwd": cwd, "first": first,
         "files": json.dumps(files or []),
         "file_classes": json.dumps(file_classes) if file_classes else None,
         "n_writes": n_writes, "n_commits": n_commits,
         "bc": json.dumps(bash_commands or []),
         "ft": json.dumps(familiar_terms or [])})
    if tema is not None:
        con.execute("INSERT INTO session_summary VALUES (?, ?)", (sid, tema))


@pytest.fixture()
def env(tmp_path, monkeypatch):
    """Read-only fixture server on an invented DB; HOME points at the temp
    dir so ~ tokens expand inside the fixture; cache cleared per test."""
    monkeypatch.setattr(L, "READONLY", True)   # no refresh, no counters
    monkeypatch.delenv(L.INDEX_CSV_ENV, raising=False)
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("HOME", str(home))
    L._INDEX_CSV_CACHE.clear()
    db_path = str(tmp_path / "library.db")
    build_db(db_path)
    db = L.Db(db_path)
    yield db, str(home)
    db.close()
    L._INDEX_CSV_CACHE.clear()


def call(db, args):
    return L.dispatch("tools/call", {"name": "library_search",
                                     "arguments": args}, db, {})


def text_of(res):
    assert res.get("isError") is False, res
    return res["content"][0]["text"]


# --- (a) a command touching the path counts, marked "via: command" ------
def test_command_path_counts(env):
    db, home = env
    proj = os.path.join(home, "proj", "plugin")   # == ~/proj/plugin
    con = sqlite3.connect(db.path)
    # cwd and files elsewhere; the command carries the ~ path in
    # bash_commands (the display list).
    add_card(con, "session-sed", "2026-12-10T10:00:00", "2026-12-10T11:00:00",
             "/home/fake/elsewhere", files=["/home/fake/elsewhere/x.py"],
             tema="Sed inside the plugin",
             bash_commands=["sed -i 's/a/b/' ~/proj/plugin/x.json"],
             familiar_terms=["sed -i 's/a/b/' ~/proj/plugin/x.json"])
    # Same hit but only in familiar_terms: like the real card of
    # session-0270293c, a "sed -i ... && grep" command is retrieval and
    # the display list never keeps it.
    add_card(con, "session-sed-fam", "2026-12-11T10:00:00",
             "2026-12-11T11:00:00",
             "/home/fake/elsewhere", tema="Familiar keeps the sed",
             bash_commands=[],
             familiar_terms=["sed -i '3s/a/b/' ~/proj/plugin/x.json"
                             " && grep -n 'version' ~/proj/plugin/x.json"])
    # Unrelated commands, cwd and files elsewhere: never listed.
    add_card(con, "session-unrelated", "2026-12-12T10:00:00",
             "2026-12-12T11:00:00", "/home/fake/elsewhere",
             tema="Unrelated", bash_commands=["ls -l /home/fake/elsewhere"],
             familiar_terms=["ls -l /home/fake/elsewhere"])
    con.commit()
    con.close()
    text = text_of(call(db, {"path": proj}))
    lines = text.splitlines()
    assert lines[0] == "Sessions in %s (2):" % proj, lines[0]
    pat = re.compile(r"^- \d{4}-\d{2}-\d{2}  (.+)  wrote/committed: (yes|no)"
                     r"  (session-\S+)  via: command$")
    hits = {}
    for l in lines[1:]:
        m = pat.match(l)
        if m:
            hits[m.group(3)] = l
    assert set(hits) == {"session-sed", "session-sed-fam"}, lines[1:]
    assert hits["session-sed"].endswith("Sed inside the plugin"
                                        "  wrote/committed: no"
                                        "  session-sed  via: command")
    assert "session-unrelated" not in text
    assert text.splitlines()[-1].startswith("[path: %s, 2 sessions," % proj)


# --- (b) a longer unrelated word does not count --------------------------
def test_longer_word_does_not_count(env):
    db, home = env
    proj = os.path.join(home, "proj", "plugin")
    con = sqlite3.connect(db.path)
    # "~/proj/plugin-old/x" shares the prefix but is a different folder:
    # the LIKE prefilter still fetches the row, Python verification drops
    # it (component-wise, exactly like files).
    add_card(con, "session-old-word", "2026-12-10T10:00:00",
             "2026-12-10T11:00:00", "/home/fake/elsewhere",
             tema="Only the plugin-old folder",
             bash_commands=["cat ~/proj/plugin-old/x"],
             familiar_terms=["cat ~/proj/plugin-old/x"])
    # A command whose token only equals a SUFFIX of the last component is
    # not inside the path either.
    add_card(con, "session-suffix", "2026-12-11T10:00:00",
             "2026-12-11T11:00:00", "/home/fake/elsewhere",
             tema="Suffix word", bash_commands=["ls -l ~/proj/xplugin"],
             familiar_terms=["ls -l ~/proj/xplugin"])
    con.commit()
    con.close()
    text = text_of(call(db, {"path": proj}))
    assert "Sessions in %s: none" % proj in text.splitlines(), text
    assert "session-old-word" not in text
    assert "session-suffix" not in text


# --- (c) cwd/files hits keep the previous line shape ---------------------
def test_cwd_and_files_hits_have_no_via(env):
    db, home = env
    proj = os.path.join(home, "proj", "plugin")
    con = sqlite3.connect(db.path)
    # Matched by cwd: the line is byte-identical to the previous shape,
    # even when a command also mentions the path (cwd wins, no marker).
    add_card(con, "session-cwd", "2026-12-10T10:00:00", "2026-12-10T11:00:00",
             proj, tema="Cwd inside", n_writes=1,
             bash_commands=["git add ~/proj/plugin/x.json"],
             familiar_terms=["git add ~/proj/plugin/x.json"])
    # Matched by a touched file (no classes: n_writes > 0 grants the yes).
    add_card(con, "session-files", "2026-12-11T10:00:00",
             "2026-12-11T11:00:00", "/home/fake/elsewhere",
             files=[proj + "/src/app.py"], tema="Touched a file", n_writes=2)
    con.commit()
    con.close()
    text = text_of(call(db, {"path": proj}))
    lines = text.splitlines()
    assert lines[0] == "Sessions in %s (2):" % proj, lines[0]
    # most recent first: session-files (12-11), then session-cwd (12-10)
    assert re.match(r"^- \d{4}-\d{2}-\d{2}  Touched a file"
                    r"  wrote/committed: yes  session-files$", lines[1]),\
        lines[1]
    assert re.match(r"^- \d{4}-\d{2}-\d{2}  Cwd inside  wrote/committed: yes"
                    r"  session-cwd$", lines[2]), lines[2]
    assert "via:" not in text
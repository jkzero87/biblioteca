#!/usr/bin/env python3
"""Rule A + rule B (2026-12-16): sessions with a turn in progress, and
library_search results that must never enter the index.

Rule A — a session must never find itself in library_search. refresh()
records in_progress=1 in indexed_logs for every log whose last turn/start
is not followed by a turn/end; search leaves those sessions out before
ranking and clipping, in query mode, in the only_ids restriction and in
path mode. A session whose turn completes comes back on the next refresh.

  a) a log with turn/start + user/message and no turn/end (no completed
     turn at all) is not returned;
  b) a log with one completed turn and a second turn in progress is not
     returned (today's bug: turn 1's words found the running session);
  c) the same log after its final turn/end, once refresh re-indexes it,
     is returned;
  d) create_schema_and_indexed migrates an indexed_logs table created
     before the column existed (guarded ALTER TABLE; existing rows take
     DEFAULT 0; idempotent).

Rule B — a library_search tool/call and its tool/result are search acts,
like retrieval: neither the tool-call arguments nor the tool result are
indexed, so search results never echo back into the index.

  e) a log whose only mention of a rare word is inside a library_search
     tool/result does not surface that word (before the fix the word
     entered the index through the result's meta paths and result text).

Hermetic: fixture logs and a fake db in a temp directory; never touches
data/library.db.

Run: python3 -m pytest src/test_turn_in_progress.py -q
"""
import datetime
import json
import os
import sqlite3
import subprocess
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

A_ID = "session-aaaaaaaa-0000-0000-0000-000000000001"
T0 = 1764800000000  # ms epoch: fixture clock


def session_event(sid):
    return {"type": "session", "id": sid, "cwd": "/tmp/fixtures-proj",
            "time": T0}


def user_msg(text, t):
    return {"type": "user/message", "time": t,
            "data": {"source": {"kind": "user"},
                     "content": [{"type": "text", "text": text}]}}


def turn_start(t):
    return {"type": "turn/start", "time": t}


def turn_end(t):
    return {"type": "turn/end", "time": t}


def write_log(path, events):
    """Write events as a zstd-compressed JSONL log (the zstd CLI extract and
    refresh use; the file must decompress with `zstd -dc`)."""
    payload = "".join(json.dumps(e) + "\n" for e in events).encode()
    proc = subprocess.run(["zstd", "-q", "-f"], input=payload,
                          stdout=subprocess.PIPE, check=True)
    with open(path, "wb") as f:
        f.write(proc.stdout)


def append_to_log(path, events):
    """Append events to an existing zstd log (decompress + append +
    recompress): a log append changes the file's size and mtime, what
    refresh() compares."""
    raw = subprocess.run(["zstd", "-dc", path], stdout=subprocess.PIPE,
                         check=True).stdout
    more = "".join(json.dumps(e) + "\n" for e in events).encode()
    proc = subprocess.run(["zstd", "-q", "-f"], input=raw + more,
                          stdout=subprocess.PIPE, check=True)
    with open(path, "wb") as f:
        f.write(proc.stdout)


def search_hits(db, *words):
    """(lines, card_hits) of a search_with_fallback run — the call the
    server makes. project=None: no project restriction."""
    con = sqlite3.connect(db)
    now = datetime.datetime.now(datetime.timezone.utc)
    try:
        lines, _seen, hits, _mode = search.search_with_fallback(
            con, list(words), None, now)
    finally:
        con.close()
    return lines, hits


def fixture(tmp, events):
    """One fixture log under a temp dsh-style root; returns (root, path, db).
    The caller monkeypatches extract.DEFAULT_ROOT and build_index.find_git_repos."""
    root = os.path.join(tmp, "sessions")
    d = os.path.join(root, "--tmp-fixtures--", A_ID)
    os.makedirs(d)
    path = os.path.join(d, "session.v4.jsonl.zstd")
    write_log(path, events)
    return root, path, os.path.join(tmp, "library.db")


def test_a_no_completed_turn_not_returned(monkeypatch):
    """(a) turn/start + user/message, no turn/end: no completed turn, the
    log is skipped entirely and cannot be found."""
    tmp = tempfile.mkdtemp(prefix="libtest-tip-a-")
    root, _path, db = fixture(tmp, [
        session_event(A_ID), turn_start(T0),
        user_msg("zzfirstturn fixtures", T0 + 1)])
    monkeypatch.setattr(extract, "DEFAULT_ROOT", root)
    monkeypatch.setattr(build_index, "find_git_repos", lambda: [])
    refresh.refresh(db)
    con = sqlite3.connect(db)
    assert con.execute("SELECT count(*) FROM cards").fetchone()[0] == 0
    assert con.execute(
        "SELECT count(*) FROM indexed_logs").fetchone()[0] == 0
    con.close()
    lines, hits = search_hits(db, "zzfirstturn")
    assert lines == [] and hits == [], (lines, hits)


def test_b_completed_turn_plus_running_turn_not_returned(monkeypatch):
    """(b) today's bug: a session with turn 1 completed and turn 2 in
    progress was returned for turn 1's words. Rule A: it must not."""
    tmp = tempfile.mkdtemp(prefix="libtest-tip-b-")
    root, _path, db = fixture(tmp, [
        session_event(A_ID),
        turn_start(T0), user_msg("zzcompleted fixtures one", T0 + 1),
        turn_end(T0 + 2),
        turn_start(T0 + 3), user_msg("second turn working", T0 + 4)])
    monkeypatch.setattr(extract, "DEFAULT_ROOT", root)
    monkeypatch.setattr(build_index, "find_git_repos", lambda: [])
    refresh.refresh(db)
    con = sqlite3.connect(db)
    # the completed turn IS cut in and indexed ...
    assert con.execute("SELECT count(*) FROM cards").fetchone()[0] == 1
    # ... but the log ends with a turn in progress: the session is excluded
    assert con.execute(
        "SELECT in_progress FROM indexed_logs").fetchone()[0] == 1
    con.close()
    lines, hits = search_hits(db, "zzcompleted")
    assert lines == [] and hits == [], (lines, hits)


def test_c_after_final_turn_end_returned(monkeypatch):
    """(c) the same log after its final turn/end: the next refresh
    re-indexes it (size/mtime changed), in_progress goes to 0 and the
    session is returned."""
    tmp = tempfile.mkdtemp(prefix="libtest-tip-c-")
    root, path, db = fixture(tmp, [
        session_event(A_ID),
        turn_start(T0), user_msg("zzcompleted fixtures one", T0 + 1),
        turn_end(T0 + 2),
        turn_start(T0 + 3), user_msg("second turn working", T0 + 4)])
    monkeypatch.setattr(extract, "DEFAULT_ROOT", root)
    monkeypatch.setattr(build_index, "find_git_repos", lambda: [])
    refresh.refresh(db)
    lines, hits = search_hits(db, "zzcompleted")
    assert lines == [] and hits == [], (lines, hits)  # still in progress
    append_to_log(path, [turn_end(T0 + 5)])
    refresh.refresh(db)
    con = sqlite3.connect(db)
    assert con.execute(
        "SELECT in_progress FROM indexed_logs").fetchone()[0] == 0
    con.close()
    lines, hits = search_hits(db, "zzcompleted")
    assert hits == [A_ID], (lines, hits)


def test_d_migration_adds_in_progress_defaults_zero():
    """(d) an indexed_logs table created before the column existed is
    migrated at startup: guarded ALTER TABLE, existing rows take DEFAULT 0,
    calling it twice is a no-op."""
    tmp = tempfile.mkdtemp(prefix="libtest-tip-d-")
    db = os.path.join(tmp, "library.db")
    con = sqlite3.connect(db)
    # old shape: no in_progress column
    con.execute("CREATE TABLE indexed_logs (\n"
                "  path TEXT PRIMARY KEY,\n"
                "  session_id TEXT,\n"
                "  size INTEGER,\n"
                "  mtime REAL,\n"
                "  indexed_at TEXT\n"
                ")")
    con.execute("INSERT INTO indexed_logs VALUES"
                " ('/old/log.zstd', 'sid-old', 10, 1.0, '2026-12-01T00:00:00Z')")
    con.commit()
    refresh.create_schema_and_indexed(con)
    cols = {r[1] for r in con.execute("PRAGMA table_info(indexed_logs)")}
    assert "in_progress" in cols, cols
    assert con.execute(
        "SELECT in_progress FROM indexed_logs"
        " WHERE path = '/old/log.zstd'").fetchone() == (0,)
    # idempotent: a second call does not fail and changes nothing
    refresh.create_schema_and_indexed(con)
    cols = {r[1] for r in con.execute("PRAGMA table_info(indexed_logs)")}
    assert "in_progress" in cols, cols
    con.close()


def test_e_library_search_result_not_indexed(monkeypatch):
    """(e) rule B: the rare word exists ONLY inside a library_search
    tool/result (its meta paths and its text). Before the fix the word
    entered the index through meta.paths -> familiar/files; after it the
    result is dropped and the word is not findable. The card itself IS
    indexed (its own user words stay findable)."""
    RARE = "zzquuxvault"
    tmp = tempfile.mkdtemp(prefix="libtest-tip-e-")
    root, _path, db = fixture(tmp, [
        session_event(A_ID),
        turn_start(T0),
        user_msg("fixtures hello world", T0 + 1),
        {"type": "tool/call", "time": T0 + 2,
         "data": {"turn": 1, "step": 1,
                  "name": extract.LIBRARY_SEARCH_TOOL,
                  "arguments": json.dumps({"query": "fixtures"}),
                  "callId": "call_ls1"}},
        {"type": "tool/result", "time": T0 + 3,
         "data": {"turn": 1, "step": 1,
                  "message": {
                      "role": "tool",
                      "toolCallId": "call_ls1",
                      "source": {"kind": "tool", "callId": "call_ls1"},
                      "content": [{"type": "text",
                                   "text": "[card] session-other ... %s ..."
                                           % RARE}]},
                  "meta": {"paths": ["/srv/%s/data/" % RARE]}}},
        turn_end(T0 + 4)])
    monkeypatch.setattr(extract, "DEFAULT_ROOT", root)
    monkeypatch.setattr(build_index, "find_git_repos", lambda: [])
    refresh.refresh(db)
    con = sqlite3.connect(db)
    assert con.execute("SELECT count(*) FROM cards").fetchone()[0] == 1
    con.close()
    # the card is findable by its own words ...
    lines, hits = search_hits(db, "fixtures")
    assert hits == [A_ID], (lines, hits)
    # ... but the rare word that only existed inside the library_search
    # result is not indexed (rule B)
    lines, hits = search_hits(db, RARE)
    assert lines == [] and hits == [], (lines, hits)
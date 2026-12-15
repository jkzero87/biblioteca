#!/usr/bin/env python3
"""A rebuild must leave indexed_logs filled, so the next refresh has nothing to do.

2026-12-14: `python3 src/build_index.py` left data/library.db with an empty
indexed_logs table, so the server's pre-search refresh (src/refresh.py) found
no record for any log and re-indexed all ~701 logs inside one library_search
call, exceeding the 10 s MCP tool timeout. build_index now seeds one
indexed_logs row per card whose log is on disk (schema and path discovery
taken from refresh.py/extract.py, nothing duplicated).

These tests pin it end to end on fixture logs:
  1. extract -> build_index on two tiny zstd session logs fills indexed_logs:
     one row per log, path = the log path find_logs/refresh compare,
     size/mtime = os.stat of the log;
  2. refresh() right after the rebuild re-indexes 0 logs (nothing changed);
  3. appending a line to one log makes refresh() re-index exactly 1 and
     update that row;
  4. task 9.3: a temp CC root with two logs is seeded too — after extract +
     build_index, indexed_logs has 2 claude-code rows and an immediate
     refresh() re-indexes 0 logs (before the fix the first live search would
     re-index all 81 real CC logs at once).

Hermetic: fixture logs and a fake db in a temp directory; never touches
data/library.db.

Run: python3 -m pytest src/test_rebuild_seeds_indexed_logs.py -q
"""
import contextlib
import io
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

A_ID = "session-aaaaaaaa-0000-0000-0000-000000000001"
B_ID = "session-bbbbbbbb-0000-0000-0000-000000000002"
T0 = 1764800000000  # ms epoch: fixture clock


def turn_events(text, t):
    """One completed user turn: user/message + turn/end (refresh._cutoff_lines
    cuts a log at its last completed turn, so a log needs at least one)."""
    return [
        {"type": "user/message", "time": t,
         "data": {"source": {"kind": "user"},
                  "content": [{"type": "text", "text": text}]}},
        {"type": "turn/end", "time": t + 1},
    ]


def write_log(path, events):
    """Write events as a zstd-compressed JSONL log (the zstd CLI extract and
    refresh use; the file must decompress with `zstd -dc`)."""
    payload = "".join(json.dumps(e) + "\n" for e in events).encode()
    proc = subprocess.run(["zstd", "-q", "-f"], input=payload,
                          stdout=subprocess.PIPE, check=True)
    with open(path, "wb") as f:
        f.write(proc.stdout)


def append_to_log(path, events):
    """Append events to an existing zstd log (decompress + append + recompress):
    a log append changes the file's size and mtime, what refresh() compares."""
    raw = subprocess.run(["zstd", "-dc", path], stdout=subprocess.PIPE,
                         check=True).stdout
    more = "".join(json.dumps(e) + "\n" for e in events).encode()
    proc = subprocess.run(["zstd", "-q", "-f"], input=raw + more,
                          stdout=subprocess.PIPE, check=True)
    with open(path, "wb") as f:
        f.write(proc.stdout)


def test_rebuild_seeds_indexed_logs(monkeypatch):
    tmp = tempfile.mkdtemp(prefix="libtest-seed-")
    root = os.path.join(tmp, "sessions")
    a_dir = os.path.join(root, "--tmp-fixtures--", A_ID)
    b_dir = os.path.join(root, "--tmp-fixtures--", B_ID)
    os.makedirs(a_dir)
    os.makedirs(b_dir)
    path_a = os.path.join(a_dir, "session.v4.jsonl.zstd")
    path_b = os.path.join(b_dir, "session.v4.jsonl.zstd")
    write_log(path_a, [{"type": "session", "id": A_ID,
                        "cwd": "/tmp/fixtures-proj", "time": T0}]
              + turn_events("hello fixtures", T0 + 1))
    write_log(path_b, [{"type": "session", "id": B_ID,
                        "cwd": "/tmp/fixtures-proj", "time": T0}]
              + turn_events("other session", T0 + 1))

    # refresh() and seed_indexed_logs() discover logs through
    # extract.DEFAULT_ROOT; point it at the fixtures and keep the git-repos
    # scan out of the test (same patches as test_rebuild_preserves_access).
    monkeypatch.setattr(extract, "DEFAULT_ROOT", root)
    monkeypatch.setattr(build_index, "find_git_repos", lambda: [])

    # 1) the README rebuild, on the fixtures: extract then build_index
    cards_jsonl = os.path.join(tmp, "cards.jsonl")
    db = os.path.join(tmp, "library.db")
    argv = sys.argv
    sys.argv = ["extract.py", "--root", root, "--out", cards_jsonl]
    try:
        with contextlib.redirect_stdout(io.StringIO()):
            extract.main()
        sys.argv = ["build_index.py", "--cards", cards_jsonl, "--db", db]
        with contextlib.redirect_stdout(io.StringIO()):
            build_index.main()
    finally:
        sys.argv = argv

    con = sqlite3.connect(db)
    rows = dict(con.execute("SELECT path, session_id FROM indexed_logs"))
    assert rows == {path_a: A_ID, path_b: B_ID}, rows
    for p in (path_a, path_b):
        size, mtime = con.execute(
            "SELECT size, mtime FROM indexed_logs WHERE path = ?",
            (p,)).fetchone()
        st = os.stat(p)
        assert (size, mtime) == (st.st_size, st.st_mtime), p
    assert con.execute(
        "SELECT indexed_at FROM indexed_logs LIMIT 1").fetchone()[0]
    con.close()

    # 2) refresh right after the rebuild: nothing changed, nothing re-indexed
    n_checked, n_updated, _ms = refresh.refresh(db)
    assert (n_checked, n_updated) == (2, 0), (n_checked, n_updated)

    # 3) one log touched (a line appended): refresh re-indexes exactly 1
    append_to_log(path_a, turn_events("another turn", T0 + 1000))
    n_checked, n_updated, _ms = refresh.refresh(db)
    assert (n_checked, n_updated) == (2, 1), (n_checked, n_updated)
    con = sqlite3.connect(db)
    st = os.stat(path_a)
    row = con.execute(
        "SELECT size, mtime FROM indexed_logs WHERE path = ?",
        (path_a,)).fetchone()
    assert row == (st.st_size, st.st_mtime), row
    assert con.execute("SELECT COUNT(*) FROM indexed_logs").fetchone()[0] == 2
    con.close()


def cc_user_line(text, ts, session_id="fixture-session"):
    """One type=='user' line (Claude Code log shape, extract_cc)."""
    return json.dumps({"type": "user", "timestamp": ts,
                       "cwd": "/tmp/fixtures-proj", "sessionId": session_id,
                       "isSidechain": False,
                       "message": {"role": "user", "content": text}})


def test_rebuild_seeds_indexed_logs_for_claude_code(monkeypatch):
    """Task 9.3: the rebuild seeds indexed_logs for Claude Code logs too.

    Before the fix, seed_indexed_logs walked extract.find_logs (dsh) only,
    so the first live search after a rebuild + server restart re-indexed all
    81 CC logs in one call (the 10 s tool timeout of 2026-12-14 20:10).
    A temp CC root with two logs: after extract.main + build_index,
    indexed_logs has one row per CC log (path = the log path refresh
    compares, session_id = the card id "claude-code-" + the file stem,
    size/mtime = os.stat of the log) and an immediate refresh.refresh(db)
    re-indexes 0 logs.
    """
    tmp = tempfile.mkdtemp(prefix="libtest-seedcc-")
    cc_root = os.path.join(tmp, "cc-projects")
    proj = os.path.join(cc_root, "--tmp-fixtures--")
    os.makedirs(proj)
    stems = ["aaaa1111-0000-1111-2222-333344445555",
             "bbbb2222-0000-1111-2222-333344445555"]
    paths = []
    for i, stem in enumerate(stems):
        path = os.path.join(proj, stem + ".jsonl")
        lines = [cc_user_line("fixture prompt %d" % i,
                              "2026-12-14T10:00:00Z"),
                 json.dumps({"type": "assistant",
                             "timestamp": "2026-12-14T10:00:01Z",
                             "cwd": "/tmp/fixtures-proj",
                             "sessionId": "fixture-session",
                             "isSidechain": False,
                             "message": {"role": "assistant",
                                         "content": [{"type": "text",
                                                      "text": "ok"}]}})]
        with open(path, "w") as f:
            f.write("\n".join(lines) + "\n")
        paths.append(path)

    # an empty dsh root: the rebuild sees ONLY the CC logs
    dsh_root = os.path.join(tmp, "sessions")
    os.makedirs(dsh_root)
    # refresh() and seed_indexed_logs() discover dsh logs through
    # extract.DEFAULT_ROOT and CC logs through BIBLIOTECA_CC_ROOT (conftest
    # points it at an empty dir); this test needs its own root, and the
    # git-repos scan stays out of the test (same patches as the dsh test).
    monkeypatch.setattr(extract, "DEFAULT_ROOT", dsh_root)
    monkeypatch.setattr(build_index, "find_git_repos", lambda: [])
    monkeypatch.setenv("BIBLIOTECA_CC_ROOT", cc_root)

    # the README rebuild, on the fixtures: extract then build_index
    cards_jsonl = os.path.join(tmp, "cards.jsonl")
    db = os.path.join(tmp, "library.db")
    argv = sys.argv
    sys.argv = ["extract.py", "--root", dsh_root, "--out", cards_jsonl]
    try:
        with contextlib.redirect_stdout(io.StringIO()):
            extract.main()
        sys.argv = ["build_index.py", "--cards", cards_jsonl, "--db", db]
        with contextlib.redirect_stdout(io.StringIO()):
            build_index.main()
    finally:
        sys.argv = argv

    con = sqlite3.connect(db)
    rows = dict(con.execute("SELECT path, session_id FROM indexed_logs"))
    assert rows == {paths[0]: "claude-code-" + stems[0],
                    paths[1]: "claude-code-" + stems[1]}, rows
    for p in paths:
        size, mtime = con.execute(
            "SELECT size, mtime FROM indexed_logs WHERE path = ?",
            (p,)).fetchone()
        st = os.stat(p)
        assert (size, mtime) == (st.st_size, st.st_mtime), p
    con.close()

    # refresh right after the rebuild: nothing changed, nothing re-indexed
    n_checked, n_updated, _ms = refresh.refresh(db)
    assert (n_checked, n_updated) == (0, 0), (n_checked, n_updated)

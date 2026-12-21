#!/usr/bin/env python3
"""Tests for src/cli.py (piece B1): the read-only command line.

  python3 src/cli.py search [QUERY] [--path P] [--project NAME]
  python3 src/cli.py open ID [--query Q] [--from-seq N | --at end]

The CLI calls library_server.dispatch(), so the text is the same as the
MCP tool's, and it must work on a read-only checkout: the database is
opened mode=ro and no counters, refresh, tree update, lock or status
file is touched. Exit codes: 0 ok, 1 the tool returned an error,
2 wrong arguments.

Cases (task B1, step 1):
  1. search, path search and open: the CLI's stdout is the same text as
     in-process dispatch in read-only mode. The elapsed-ms field of the
     search/path trailer is the only difference between two runs; it is
     masked before comparing.
  2. wrong arguments (no command, unknown command, open without id,
     unknown option, extra id): exit 2, argparse's usage on stderr,
     nothing on stdout.
  3. tool-level errors (empty search, unknown session id, non-integer
     from_seq, from_seq with --at, --at middle, from_seq past the end):
     exit 1 with the tool's own text, byte-identical to dispatch.
  4. a run on a copy of the database inside a read-only directory:
     search and open both exit 0 and NO file is created, changed or
     removed (no lock, no status file, no journal, no counters, no
     __pycache__).

Hermetic: a fixture log and a fixture db in a temp dir, and a shadow
tree of the src modules (like test_server_stdio.py); never touches
data/library.db.

Run: .venv/bin/python3 -m pytest src/test_cli.py -q
"""

import collections
import hashlib
import json
import os
import re
import shutil
import sqlite3
import subprocess
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
sys.path.insert(0, HERE)

import build_index          # noqa: E402
import extract              # noqa: E402
import library_server as L  # noqa: E402

CLI_MODULES = ("cli.py", "library_server.py", "search.py", "extract.py",
               "extract_cc.py", "refresh.py", "build_index.py")

SID = "session-eeeeeeee-0000-0000-0000-000000000001"
DEMO = "/home/fake/demo-proj"
RARE = "zzquuxwidget"
T0 = 1765411200000  # a fixed time, like test_turn_in_progress

MS_RE = re.compile(r"\d+\.\d+ ms")


def _mask_ms(text):
    """The elapsed-ms field is the only time-dependent part of the
    search/path-mode text; two runs of the same query can differ there."""
    return MS_RE.sub("N ms", text)


def _fixture_events():
    """One completed dsh-style session: user message with RARE, one
    assistant answer, one bash tool call, one closed turn."""
    return [
        {"type": "session", "version": 4, "id": SID, "cwd": DEMO,
         "time": T0},
        {"type": "turn/start", "seq": 0, "time": T0,
         "data": {"turn": 1}},
        {"type": "user/message", "seq": 1, "time": T0 + 1,
         "data": {"source": {"kind": "user"},
                  "content": [{"type": "text",
                               "text": "fix the %s widget in demo-proj"
                                       % RARE}]}},
        {"type": "assistant/message", "seq": 2, "time": T0 + 2,
         "data": {"turn": 1,
                  "message": {"role": "assistant",
                              "content": [{"type": "text",
                                           "text": "The %s widget is "
                                                   "fixed." % RARE}]},
                  "usage": {"input_tokens": 100, "output_tokens": 20}}},
        {"type": "tool/call", "seq": 3, "time": T0 + 3,
         "data": {"turn": 1, "name": "bash", "callId": "c1",
                  "arguments": {"command": "git status"}}},
        {"type": "tool/result", "seq": 4, "time": T0 + 4,
         "data": {"turn": 1,
                  "message": {"toolCallId": "c1",
                              "content": [{"type": "text",
                                           "text": "nothing to commit"}]}}},
        {"type": "turn/end", "seq": 5, "time": T0 + 5,
         "data": {"turn": 1, "reason": {"kind": "completed"}}},
    ]


def _write_log(path, events):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    lines = "\n".join(json.dumps(e) for e in events) + "\n"
    proc = subprocess.run(["zstd", "-q", "-o", path, "--"],
                          input=lines.encode(), capture_output=True,
                          timeout=30)
    assert proc.returncode == 0, proc.stderr.decode()


def _build_tree(tmp):
    """The fixture tree: logs/ (fixture session), data/library.db (one
    card extracted from it, project "orphan") and src/ (shadow copy of
    the CLI and the modules it imports), like test_server_stdio.py."""
    log = os.path.join(tmp, "logs", "--fake-ws--", SID,
                       "session.v4.jsonl.zstd")
    _write_log(log, _fixture_events())

    os.makedirs(os.path.join(tmp, "data"))
    os.makedirs(os.path.join(tmp, "src"))
    for name in CLI_MODULES:
        shutil.copyfile(os.path.join(HERE, name),
                        os.path.join(tmp, "src", name))
    real_ratio = os.path.join(ROOT, "data", "char_ratio.json")
    if os.path.exists(real_ratio):
        shutil.copyfile(real_ratio,
                        os.path.join(tmp, "data", "char_ratio.json"))

    db_path = os.path.join(tmp, "data", "library.db")
    con = sqlite3.connect(db_path)
    con.executescript(build_index.SCHEMA)
    # library_search's path mode LEFT JOINs session_summary; an empty
    # table is enough (same as test_library_path's fixture db).
    con.executescript("CREATE TABLE session_summary "
                      "(card_id TEXT PRIMARY KEY, tema TEXT, updated TEXT)")
    card = extract.extract_card(log)
    card.pop("_paths", None)
    build_index.insert_card(con, card, "orphan", None, 0)
    con.commit()
    con.close()
    return db_path


def _dispatch(tmp, tool, arguments, monkeypatch):
    """The same call the MCP server makes: in-process dispatch on the
    fixture db, READONLY, connection mode=ro."""
    monkeypatch.setattr(L, "READONLY", True)
    L._BUDGET.clear()
    db = L.Db(os.path.join(tmp, "data", "library.db"))
    cache = collections.OrderedDict()
    res = L.dispatch("tools/call",
                     {"name": tool, "arguments": arguments}, db, cache)
    db.close()
    return res


def _run_cli(tmp, *argv):
    env = dict(os.environ)
    env["PYTHONDONTWRITEBYTECODE"] = "1"
    return subprocess.run(
        [sys.executable, os.path.join(tmp, "src", "cli.py"), *argv],
        capture_output=True, text=True, cwd=str(tmp), env=env, timeout=60)


def test_search_same_text_as_dispatch(tmp_path, monkeypatch):
    _build_tree(tmp_path)
    res = _dispatch(tmp_path, "library_search", {"query": RARE}, monkeypatch)
    assert not res["isError"], res
    assert SID in res["content"][0]["text"]
    proc = _run_cli(tmp_path, "search", RARE)
    assert proc.returncode == 0, proc.stderr
    assert _mask_ms(proc.stdout) == _mask_ms(res["content"][0]["text"])


def test_path_search_same_text_as_dispatch(tmp_path, monkeypatch):
    _build_tree(tmp_path)
    res = _dispatch(tmp_path, "library_search", {"path": DEMO}, monkeypatch)
    assert not res["isError"], res
    assert SID in res["content"][0]["text"]
    proc = _run_cli(tmp_path, "search", "--path", DEMO)
    assert proc.returncode == 0, proc.stderr
    assert _mask_ms(proc.stdout) == _mask_ms(res["content"][0]["text"])


def test_open_same_text_as_dispatch(tmp_path, monkeypatch):
    _build_tree(tmp_path)
    # Plain open (outline): the open text has no time field, so the
    # comparison is byte-exact.
    res = _dispatch(tmp_path, "library_open", {"id": SID}, monkeypatch)
    assert not res["isError"], res
    proc = _run_cli(tmp_path, "open", SID)
    assert proc.returncode == 0, proc.stderr
    assert proc.stdout == res["content"][0]["text"]
    # open with --query: same text as dispatch again.
    res2 = _dispatch(tmp_path, "library_open",
                     {"id": SID, "query": RARE}, monkeypatch)
    assert not res2["isError"], res2
    proc2 = _run_cli(tmp_path, "open", SID, "--query", RARE)
    assert proc2.returncode == 0, proc2.stderr
    assert proc2.stdout == res2["content"][0]["text"]


def test_wrong_arguments_exit_2(tmp_path):
    _build_tree(tmp_path)
    cases = [
        (),                           # no command at all
        ("nosuchcommand",),           # unknown command
        ("open",),                    # open without id
        ("search", "--bogus", "x"),   # unknown option for search
        ("open", SID, "extra"),       # extra positional argument
        ("open", SID, "--bogus"),     # unknown option for open
    ]
    for argv in cases:
        proc = _run_cli(tmp_path, *argv)
        assert proc.returncode == 2, (argv, proc.returncode, proc.stderr)
        assert proc.stdout == "", (argv, proc.stdout)
        assert proc.stderr.strip(), (argv, "argparse usage expected on stderr")


def test_tool_errors_exit_1_same_text(tmp_path, monkeypatch):
    _build_tree(tmp_path)
    # (tool, arguments for dispatch, argv for the CLI)
    cases = [
        ("library_search", {},
         ("search",)),
        ("library_search", {"path": ""},
         ("search", "--path", "")),
        ("library_open", {"id": "session-nosuch"},
         ("open", "session-nosuch")),
        ("library_open", {"id": SID, "from_seq": "abc"},
         ("open", SID, "--from-seq", "abc")),
        ("library_open", {"id": SID, "from_seq": 1, "at": "end"},
         ("open", SID, "--from-seq", "1", "--at", "end")),
        ("library_open", {"id": SID, "at": "middle"},
         ("open", SID, "--at", "middle")),
        ("library_open", {"id": SID, "from_seq": 99999},
         ("open", SID, "--from-seq", "99999")),
    ]
    for tool, arguments, argv in cases:
        res = _dispatch(tmp_path, tool, arguments, monkeypatch)
        assert res["isError"], (tool, arguments)
        proc = _run_cli(tmp_path, *argv)
        assert proc.returncode == 1, (argv, proc.returncode, proc.stderr)
        assert proc.stdout == res["content"][0]["text"], argv


def _snapshot(root):
    """{relpath: (size, mtime_ns, sha256)} for every file under root."""
    out = {}
    for dirpath, dirnames, filenames in os.walk(root):
        dirnames.sort()
        for name in sorted(filenames):
            p = os.path.join(dirpath, name)
            rel = os.path.relpath(p, root)
            st = os.stat(p)
            with open(p, "rb") as f:
                out[rel] = (st.st_size, st.st_mtime_ns,
                            hashlib.sha256(f.read()).hexdigest())
    return out


def _chmod_tree(root, readonly):
    for dirpath, dirnames, filenames in os.walk(root):
        for name in filenames:
            os.chmod(os.path.join(dirpath, name),
                     0o444 if readonly else 0o644)
        for name in dirnames:
            os.chmod(os.path.join(dirpath, name),
                     0o555 if readonly else 0o755)
    os.chmod(root, 0o555 if readonly else 0o755)


def test_readonly_tree_no_files_created_or_changed(tmp_path):
    _build_tree(tmp_path)
    cli = os.path.join(tmp_path, "src", "cli.py")
    before = _snapshot(tmp_path)
    _chmod_tree(tmp_path, readonly=True)
    try:
        env = dict(os.environ)
        env["PYTHONDONTWRITEBYTECODE"] = "1"
        p1 = subprocess.run([sys.executable, cli, "search", RARE],
                            capture_output=True, text=True,
                            cwd=str(tmp_path), env=env, timeout=60)
        assert p1.returncode == 0, p1.stderr
        assert SID in p1.stdout
        p2 = subprocess.run([sys.executable, cli, "open", SID],
                            capture_output=True, text=True,
                            cwd=str(tmp_path), env=env, timeout=60)
        assert p2.returncode == 0, p2.stderr
        assert SID in p2.stdout
    finally:
        _chmod_tree(tmp_path, readonly=False)  # so pytest can clean up
    after = _snapshot(tmp_path)
    assert after == before, {
        k: (before.get(k), after.get(k))
        for k in set(before) | set(after) if before.get(k) != after.get(k)
    }
#!/usr/bin/env python3
"""Piece B1 (2026-12-21): the dsh-rs sessions join the index.

dsh-rs keeps its sessions in ~/.local/share/dsh-rs/sessions, written to
follow dsh's log format: same event schema, same workspace/session-*/
layout, but the log file is a plain session.v4.jsonl (no zstd) and there
is no session.lock. refresh indexes both dsh-format roots everywhere
find_logs is used (extract.main default, refresh, build_index seeding);
a missing dsh-rs root is skipped in silence, like a missing CC root.

The reader must be able to see that a session comes from dsh-rs: the
card id carries the "dsh-rs-" prefix, the way Claude Code cards carry
"claude-code-" (extract_cc). The same session id in both roots therefore
yields two distinct cards, never a duplicate-id collision.

A dsh-rs session still running follows the existing in-progress rules:
rule A (turn in progress, nothing compacted -> in_progress=1, left out
of search) and rule C (compaction/summary with shadowedSeqs -> card from
the shadowed part only, in_progress=2). dsh-rs logs carry the same
compaction/summary events, so the rules read them unchanged.

Tests:
  1. two roots: a dsh root (zstd) and a dsh-rs root (plain) are both
     indexed in one refresh; the dsh-rs card id is prefixed;
  2. a missing dsh-rs root is skipped in silence (no exception, no cards
     from it, the dsh side is unaffected);
  3. discovery structure: only session-* dirs with a plain
     session.v4.jsonl are found (a .zstd log under the dsh-rs root is
     not a dsh-rs log, a non-session dir is not walked);
  4. no duplicated ids: the same session id in both roots gives two
     cards ("session-X" and "dsh-rs-session-X"), both findable;
  5. a dsh-rs log gives a correct card (prefixed id, source, times,
     first_message, last_answer, in_progress=0) and the prefixed id is
     visible in library_search lines;
  6. rule A on a dsh-rs log: running session excluded (in_progress=1),
     back after the turn ends and a refresh (in_progress=0);
  7. rule C on a dsh-rs log: shadowed part searchable, in_progress=2;
  8. the plain reader: is_zstd_log tells the two formats apart and
     iter_lines reads both.

Hermetic: fixture logs and a fake db in a temp directory; never touches
data/library.db or the real ~/.local/share/dsh-rs/sessions.

Run: python3 -m pytest src/test_dsh_rs.py -q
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
RS_ID = "session-cccccccc-0000-0000-0000-000000000003"
RS_CARD_ID = "dsh-rs-" + RS_ID
T0 = 1764800000000  # ms epoch: fixture clock


def session_event(sid, cwd="/tmp/fixtures-proj"):
    return {"type": "session", "id": sid, "cwd": cwd, "time": T0}


def user_msg(text, t):
    return {"type": "user/message", "time": t,
            "data": {"source": {"kind": "user"},
                     "content": [{"type": "text", "text": text}]}}


def assistant_msg(text, t):
    return {"type": "assistant/message", "time": t,
            "data": {"message": {"role": "assistant",
                                 "content": [{"type": "text",
                                              "text": text}]}}}


def turn_start(t):
    return {"type": "turn/start", "time": t}


def turn_end(t):
    return {"type": "turn/end", "time": t}


def write_log(path, events):
    """Write events as a zstd-compressed JSONL log (the dsh format)."""
    payload = "".join(json.dumps(e) + "\n" for e in events).encode()
    proc = subprocess.run(["zstd", "-q", "-f"], input=payload,
                          stdout=subprocess.PIPE, check=True)
    with open(path, "wb") as f:
        f.write(proc.stdout)


def write_plain_log(path, events):
    """Write events as a plain JSONL log (the dsh-rs format: same events
    as dsh, no zstd, file session.v4.jsonl)."""
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w", encoding="utf-8") as f:
        for e in events:
            f.write(json.dumps(e) + "\n")


def append_to_plain_log(path, events):
    """Append events to a plain log: a log append changes the file's size
    and mtime, what refresh() compares."""
    with open(path, "a", encoding="utf-8") as f:
        for e in events:
            f.write(json.dumps(e) + "\n")


def seq_ev(seq, et, t, **fields):
    """An event with a top-level seq (rule C matches shadowedSeqs
    against those seq values)."""
    ev = {"type": et, "seq": seq, "time": t}
    ev.update(fields)
    return ev


def seq_user_msg(seq, text, t):
    return seq_ev(seq, "user/message", t,
                  data={"source": {"kind": "user"},
                        "content": [{"type": "text", "text": text}]})


def seq_assistant_msg(seq, text, t):
    return seq_ev(seq, "assistant/message", t,
                  data={"message": {"role": "assistant",
                                    "content": [{"type": "text",
                                                 "text": text}]}})


def compaction_summary(seq, t, shadowed):
    """A compaction/summary event like the harness's: data.shadowedSeqs
    carries the seq numbers the compaction replaced (rule C)."""
    return seq_ev(seq, "compaction/summary", t,
                  data={"compactionId": "test-compaction",
                        "shadowedRange": {"start": min(shadowed),
                                          "end": max(shadowed)},
                        "shadowedSeqs": shadowed,
                        "summary": "not read by rule C"})


def checkpoint_msg(seq, t):
    """The compact-checkpoint user/message written right after a
    compaction/summary (data.source.kind == 'compact-checkpoint')."""
    return seq_ev(seq, "user/message", t,
                  data={"source": {"kind": "compact-checkpoint",
                                   "compactionId": "test-compaction"},
                        "content": [{"type": "text",
                                     "text": "This is an automatically "
                                             "generated summary"}]})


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


def completed_turn(text, t):
    """One completed turn of a session: turn/start, user/message,
    assistant/message, turn/end."""
    return [turn_start(t), user_msg(text, t + 1),
            assistant_msg("answer to: " + text, t + 2), turn_end(t + 3)]


def test_two_roots_both_indexed(monkeypatch):
    """(1) two roots: one refresh indexes the dsh root (zstd) and the
    dsh-rs root (plain); the dsh-rs card id carries the prefix."""
    tmp = tempfile.mkdtemp(prefix="libtest-dshrs-two-")
    dsh_root = os.path.join(tmp, "sessions")
    rs_root = os.path.join(tmp, "dsh-rs-sessions")
    a_dir = os.path.join(dsh_root, "--tmp-fixtures--", A_ID)
    os.makedirs(a_dir)
    path_a = os.path.join(a_dir, "session.v4.jsonl.zstd")
    write_log(path_a, [session_event(A_ID)]
              + completed_turn("zzdshroot fixtures", T0))
    rs_dir = os.path.join(rs_root, "--tmp-fixtures--", RS_ID)
    os.makedirs(rs_dir)
    path_rs = os.path.join(rs_dir, "session.v4.jsonl")
    write_plain_log(path_rs, [session_event(RS_ID)]
                    + completed_turn("zzdshrs fixtures", T0 + 100))
    monkeypatch.setattr(extract, "DEFAULT_ROOT", dsh_root)
    monkeypatch.setenv("BIBLIOTECA_DSH_RS_ROOT", rs_root)
    monkeypatch.setattr(build_index, "find_git_repos", lambda: [])
    db = os.path.join(tmp, "library.db")
    n_checked, n_updated, _ms = refresh.refresh(db)
    assert n_checked == 2, n_checked
    assert n_updated == 2, n_updated
    con = sqlite3.connect(db)
    ids = sorted(r[0] for r in con.execute("SELECT id FROM cards"))
    assert ids == sorted([A_ID, RS_CARD_ID]), ids
    rows = dict(con.execute(
        "SELECT path, in_progress FROM indexed_logs"))
    assert rows == {path_a: 0, path_rs: 0}, rows
    con.close()
    lines, hits = search_hits(db, "zzdshroot")
    assert hits == [A_ID], (lines, hits)
    lines, hits = search_hits(db, "zzdshrs")
    assert hits == [RS_CARD_ID], (lines, hits)


def test_missing_dsh_rs_root_skipped_in_silence(monkeypatch):
    """(2) a missing dsh-rs root is skipped in silence: find_dsh_rs_logs
    returns [], refresh indexes only the dsh root, nothing fails."""
    tmp = tempfile.mkdtemp(prefix="libtest-dshrs-missing-")
    dsh_root = os.path.join(tmp, "sessions")
    a_dir = os.path.join(dsh_root, "--tmp-fixtures--", A_ID)
    os.makedirs(a_dir)
    path_a = os.path.join(a_dir, "session.v4.jsonl.zstd")
    write_log(path_a, [session_event(A_ID)]
              + completed_turn("zzdshonly fixtures", T0))
    monkeypatch.setattr(extract, "DEFAULT_ROOT", dsh_root)
    monkeypatch.setenv("BIBLIOTECA_DSH_RS_ROOT",
                       os.path.join(tmp, "no-such-root"))
    monkeypatch.setattr(build_index, "find_git_repos", lambda: [])
    assert extract.find_dsh_rs_logs() == []
    db = os.path.join(tmp, "library.db")
    n_checked, n_updated, _ms = refresh.refresh(db)
    assert (n_checked, n_updated) == (1, 1), (n_checked, n_updated)
    con = sqlite3.connect(db)
    assert [r[0] for r in con.execute("SELECT id FROM cards")] == [A_ID]
    con.close()
    lines, hits = search_hits(db, "zzdshonly")
    assert hits == [A_ID], (lines, hits)


def test_find_dsh_rs_logs_structure(monkeypatch):
    """(3) discovery structure: only session-* dirs holding a plain
    session.v4.jsonl are dsh-rs logs. A .zstd log under the dsh-rs root
    is not one (that is the dsh format), and a non-session dir is not
    walked."""
    tmp = tempfile.mkdtemp(prefix="libtest-dshrs-struct-")
    rs_root = os.path.join(tmp, "dsh-rs-sessions")
    keep = os.path.join(rs_root, "--tmp-fixtures--", RS_ID)
    os.makedirs(keep)
    path_keep = os.path.join(keep, "session.v4.jsonl")
    write_plain_log(path_keep, [session_event(RS_ID)]
                    + completed_turn("zzstructure fixtures", T0))
    # a session-* dir with only a zstd log: not a dsh-rs log
    zdir = os.path.join(rs_root, "--tmp-fixtures--",
                        "session-dddddddd-0000-0000-0000-000000000004")
    os.makedirs(zdir)
    write_log(os.path.join(zdir, "session.v4.jsonl.zstd"),
              [session_event(RS_ID)] + completed_turn("wrong format", T0))
    # a non-session dir: never walked
    odd = os.path.join(rs_root, "--tmp-fixtures--", "not-a-session")
    os.makedirs(odd)
    write_plain_log(os.path.join(odd, "session.v4.jsonl"),
                    [session_event(RS_ID)]
                    + completed_turn("not walked", T0))
    monkeypatch.setenv("BIBLIOTECA_DSH_RS_ROOT", rs_root)
    assert extract.find_dsh_rs_logs() == [path_keep]


def test_same_session_id_in_both_roots_no_duplicate_ids(monkeypatch):
    """(4) no duplicated ids: the same session id found under both roots
    gives two distinct cards — the dsh-rs one carries the prefix — and
    both are findable. The db's UNIQUE(id) never sees a collision."""
    tmp = tempfile.mkdtemp(prefix="libtest-dshrs-dup-")
    dsh_root = os.path.join(tmp, "sessions")
    rs_root = os.path.join(tmp, "dsh-rs-sessions")
    a_dir = os.path.join(dsh_root, "--tmp-fixtures--", A_ID)
    os.makedirs(a_dir)
    path_a = os.path.join(a_dir, "session.v4.jsonl.zstd")
    write_log(path_a, [session_event(A_ID, cwd="/home/fake/dsh-copy")]
              + completed_turn("zzsameid dsh side", T0))
    rs_dir = os.path.join(rs_root, "--tmp-fixtures--", A_ID)
    os.makedirs(rs_dir)
    path_rs = os.path.join(rs_dir, "session.v4.jsonl")
    write_plain_log(path_rs, [session_event(A_ID, cwd="/home/fake/rs-copy")]
                    + completed_turn("zzsameid dsh-rs side", T0 + 100))
    monkeypatch.setattr(extract, "DEFAULT_ROOT", dsh_root)
    monkeypatch.setenv("BIBLIOTECA_DSH_RS_ROOT", rs_root)
    monkeypatch.setattr(build_index, "find_git_repos", lambda: [])
    db = os.path.join(tmp, "library.db")
    n_checked, n_updated, _ms = refresh.refresh(db)
    assert (n_checked, n_updated) == (2, 2), (n_checked, n_updated)
    con = sqlite3.connect(db)
    ids = sorted(r[0] for r in con.execute("SELECT id FROM cards"))
    assert ids == sorted([A_ID, "dsh-rs-" + A_ID]), ids
    con.close()
    lines, hits = search_hits(db, "zzsameid")
    assert hits == [A_ID, "dsh-rs-" + A_ID], (lines, hits)


def test_dsh_rs_log_gives_correct_card(monkeypatch):
    """(5) a dsh-rs log gives a correct card: prefixed id, the log path
    as source, real-activity times, first_message and last_answer from
    the events, in_progress=0 — and the prefixed id shows up in every
    library_search line, so the reader sees the session comes from
    dsh-rs."""
    tmp = tempfile.mkdtemp(prefix="libtest-dshrs-card-")
    rs_root = os.path.join(tmp, "dsh-rs-sessions")
    rs_dir = os.path.join(rs_root, "--tmp-fixtures--", RS_ID)
    os.makedirs(rs_dir)
    path_rs = os.path.join(rs_dir, "session.v4.jsonl")
    write_plain_log(path_rs, [
        session_event(RS_ID),
        turn_start(T0),
        user_msg("zzrustcard fixtures hello", T0 + 1),
        assistant_msg("zzrustcard fixtures answer", T0 + 2),
        turn_end(T0 + 3),
    ])
    monkeypatch.setattr(extract, "DEFAULT_ROOT",
                        os.path.join(tmp, "empty-dsh-root"))
    os.makedirs(os.path.join(tmp, "empty-dsh-root"))
    monkeypatch.setenv("BIBLIOTECA_DSH_RS_ROOT", rs_root)
    monkeypatch.setattr(build_index, "find_git_repos", lambda: [])
    db = os.path.join(tmp, "library.db")
    n_checked, n_updated, _ms = refresh.refresh(db)
    assert (n_checked, n_updated) == (1, 1), (n_checked, n_updated)
    con = sqlite3.connect(db)
    cur = con.execute("SELECT * FROM cards")
    card = dict(zip([c[0] for c in cur.description], cur.fetchone()))
    assert card["id"] == RS_CARD_ID, card["id"]
    assert card["source"] == path_rs, card["source"]
    assert card["cwd"] == "/tmp/fixtures-proj", card["cwd"]
    assert card["first_message"] == "zzrustcard fixtures hello", \
        card["first_message"]
    assert "zzrustcard fixtures answer" in (card["last_answer"] or ""), \
        card["last_answer"]
    assert card["start"] and card["end"], card
    assert card["start"] <= card["end"], card
    # files/bash_commands are stored as JSON columns ("files" holds the
    # card's files_touched): no file tools and no bash calls in this log
    assert json.loads(card["files"]) == [], card
    assert json.loads(card["bash_commands"]) == [], card
    assert con.execute(
        "SELECT in_progress FROM indexed_logs").fetchone() == (0,)
    con.close()
    # the prefixed id is what the reader sees in search results
    lines, hits = search_hits(db, "zzrustcard")
    assert hits == [RS_CARD_ID], (lines, hits)
    assert any(RS_CARD_ID in line for line in lines), lines


def test_running_dsh_rs_session_rule_a(monkeypatch):
    """(6) a dsh-rs session still running follows rule A: completed turn
    indexed but the session is out of search (in_progress=1); after the
    turn ends and a refresh, in_progress=0 and it is returned."""
    tmp = tempfile.mkdtemp(prefix="libtest-dshrs-rulea-")
    rs_root = os.path.join(tmp, "dsh-rs-sessions")
    rs_dir = os.path.join(rs_root, "--tmp-fixtures--", RS_ID)
    os.makedirs(rs_dir)
    path_rs = os.path.join(rs_dir, "session.v4.jsonl")
    write_plain_log(path_rs, [
        session_event(RS_ID),
        turn_start(T0), user_msg("zzrsrunning completed one", T0 + 1),
        turn_end(T0 + 2),
        turn_start(T0 + 3), user_msg("second turn working", T0 + 4),
        # no turn/end: the second turn is in progress
    ])
    monkeypatch.setattr(extract, "DEFAULT_ROOT",
                        os.path.join(tmp, "empty-dsh-root"))
    os.makedirs(os.path.join(tmp, "empty-dsh-root"))
    monkeypatch.setenv("BIBLIOTECA_DSH_RS_ROOT", rs_root)
    monkeypatch.setattr(build_index, "find_git_repos", lambda: [])
    db = os.path.join(tmp, "library.db")
    refresh.refresh(db)
    con = sqlite3.connect(db)
    assert con.execute("SELECT count(*) FROM cards").fetchone()[0] == 1
    assert con.execute(
        "SELECT in_progress FROM indexed_logs").fetchone() == (1,)
    con.close()
    lines, hits = search_hits(db, "zzrsrunning")
    assert lines == [] and hits == [], (lines, hits)
    # the turn ends: the next refresh rebuilds the full card
    append_to_plain_log(path_rs, [turn_end(T0 + 5)])
    refresh.refresh(db)
    con = sqlite3.connect(db)
    assert con.execute(
        "SELECT in_progress FROM indexed_logs").fetchone() == (0,)
    con.close()
    lines, hits = search_hits(db, "zzrsrunning")
    assert hits == [RS_CARD_ID], (lines, hits)


def test_running_dsh_rs_session_rule_c(monkeypatch):
    """(7) rule C on a dsh-rs log: a running session with a compaction —
    the card is built from ONLY the compacted-away events. The rare word
    A (shadowed early turn) IS findable; B (later turn still in context)
    is NOT; in_progress = 2."""
    A = "zzrsalphavault"
    B = "zzrsbetavault"
    tmp = tempfile.mkdtemp(prefix="libtest-dshrs-rulec-")
    rs_root = os.path.join(tmp, "dsh-rs-sessions")
    rs_dir = os.path.join(rs_root, "--tmp-fixtures--", RS_ID)
    os.makedirs(rs_dir)
    path_rs = os.path.join(rs_dir, "session.v4.jsonl")
    write_plain_log(path_rs, [
        session_event(RS_ID),                       # no seq, like the real logs
        seq_ev(1, "turn/start", T0),
        seq_user_msg(2, "%s fixtures early turn" % A, T0 + 1),
        seq_ev(3, "turn/end", T0 + 2),
        compaction_summary(4, T0 + 3, [1, 2, 3]),
        checkpoint_msg(5, T0 + 4),
        seq_ev(6, "turn/start", T0 + 5),
        seq_user_msg(7, "%s fixtures later turn" % B, T0 + 6),
        seq_assistant_msg(8, "still working on %s" % B, T0 + 7),
        # no turn/end: the second turn is in progress
    ])
    monkeypatch.setattr(extract, "DEFAULT_ROOT",
                        os.path.join(tmp, "empty-dsh-root"))
    os.makedirs(os.path.join(tmp, "empty-dsh-root"))
    monkeypatch.setenv("BIBLIOTECA_DSH_RS_ROOT", rs_root)
    monkeypatch.setattr(build_index, "find_git_repos", lambda: [])
    db = os.path.join(tmp, "library.db")
    refresh.refresh(db)
    con = sqlite3.connect(db)
    assert con.execute("SELECT count(*) FROM cards").fetchone()[0] == 1
    assert con.execute(
        "SELECT in_progress FROM indexed_logs").fetchone() == (2,)
    con.close()
    lines, hits = search_hits(db, A)
    assert hits == [RS_CARD_ID], (lines, hits)
    lines, hits = search_hits(db, B)
    assert lines == [] and hits == [], (lines, hits)


def test_plain_log_reader(monkeypatch):
    """(8) the plain reader: is_zstd_log tells the two formats apart by
    the magic bytes, and iter_lines reads both a plain dsh-rs log and a
    zstd dsh log to the same lines."""
    tmp = tempfile.mkdtemp(prefix="libtest-dshrs-reader-")
    events = [session_event(RS_ID),
              user_msg("zzreader fixtures line one", T0),
              turn_start(T0 + 1), turn_end(T0 + 2)]
    plain = os.path.join(tmp, "session.v4.jsonl")
    write_plain_log(plain, events)
    zstd_path = os.path.join(tmp, "session.v4.jsonl.zstd")
    write_log(zstd_path, events)
    assert extract.is_zstd_log(plain) is False
    assert extract.is_zstd_log(zstd_path) is True
    expected = [json.dumps(e) for e in events]
    assert list(extract.iter_lines(plain)) == expected
    assert list(extract.iter_lines(zstd_path)) == expected
    # extract_card on a plain log under the dsh-rs root prefixes the id
    monkeypatch.setenv("BIBLIOTECA_DSH_RS_ROOT", tmp)
    card = extract.extract_card(plain)
    assert card["id"] == RS_CARD_ID, card["id"]
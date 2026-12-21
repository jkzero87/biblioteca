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

Piece B2 (2026-12-21): library_open reads the dsh-rs sessions — the
plain session.v4.jsonl under the dsh-rs root decodes with the dsh path
(same events), chosen by where the log comes from, not by the extension;
an id without its "dsh-rs-" prefix opens the dsh-rs card when no other
session has that id:
  9. open by id: the dsh-rs session renders like a dsh session (before
     B2 the plain .jsonl was decoded as a Claude Code log: no events);
  10. open with a query: the anchor window in dsh event shapes;
  11. --from-seq paging: the cap cuts after the start event, the trailer
      names the next seq, chained calls progress, a past-the-end seq is
      the tool's error;
  12. --at end: the window ends at the last event, no trailer cuts it;
  13. a query inside a session with a compaction: the compaction/summary
      renders no block, the later events anchor;
  14. the bare session id opens the dsh-rs card when no other session
      has that id (15);
  15. the exact id always wins: the same session id in both roots gives
      two cards and the bare id opens the dsh one;
  16. regression pin: the dsh (zstd) session's library_open output was
      saved BEFORE the change and must be byte-identical after it;
  17. regression pin: the Claude Code session's output likewise.

Hermetic: fixture logs and a fake db in a temp directory; never touches
data/library.db or the real ~/.local/share/dsh-rs/sessions.

Run: python3 -m pytest src/test_dsh_rs.py -q
"""
import collections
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
import library_server as L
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


# ---------------------------------------------------------------- piece B2

# Piece B2 (2026-12-21): library_open reads the dsh-rs sessions. A
# dsh-rs log is a plain session.v4.jsonl under the dsh-rs root — same
# events as dsh, no zstd — so decode_session must pick the decoder by
# where the log comes from (extract.is_zstd_log, extract.dsh_rs_root),
# not by the ".jsonl" extension: an extension test sent every dsh-rs log
# to parse_cc_events, which found no "user"/"assistant" lines and left
# the session with no events. And an id without its "dsh-rs-" prefix
# opens the dsh-rs card when no other session has that id.

B2_RS_ID = "session-bbbbbbbb-0000-0000-0000-000000000002"
B2_RS_CARD = "dsh-rs-" + B2_RS_ID
B2_DSH_ID = A_ID
B2_CC_STEM = "cccc0000-0000-0000-0000-00000000000c"


def b2_roots(monkeypatch, tmp_path):
    """The three fixture roots (empty dsh root, dsh-rs root, CC root) and
    the patches every piece B2 open test needs: extract.DEFAULT_ROOT, the
    two env roots, build_index.find_git_repos, READONLY and the budget."""
    dsh_root = os.path.join(str(tmp_path), "dsh-root")
    rs_root = os.path.join(str(tmp_path), "dsh-rs-root")
    cc_root = os.path.join(str(tmp_path), "cc-root")
    for d in (dsh_root, rs_root, cc_root):
        os.makedirs(d)
    monkeypatch.setattr(extract, "DEFAULT_ROOT", dsh_root)
    monkeypatch.setenv("BIBLIOTECA_DSH_RS_ROOT", rs_root)
    monkeypatch.setenv("BIBLIOTECA_CC_ROOT", cc_root)
    monkeypatch.setattr(build_index, "find_git_repos", lambda: [])
    monkeypatch.setattr(L, "READONLY", True)
    L._BUDGET.clear()
    return dsh_root, rs_root, cc_root


def b2_refresh(tmp_path):
    """refresh() the fixture roots into a temp db; returns the db path."""
    db = os.path.join(str(tmp_path), "library.db")
    refresh.refresh(db)
    return db


def b2_open(db, sid, query=None, from_seq=None, at=None):
    """library_open through the server's code path, budget cleared."""
    L._BUDGET.clear()
    dbobj = L.Db(db)
    try:
        return L.library_open(dbobj, sid, query, collections.OrderedDict(),
                              from_seq=from_seq, at=at)
    finally:
        dbobj.close()


def text_of(res):
    assert res.get("isError") is False, res
    return res["content"][0]["text"]


def b2_rs_log_events():
    """The small dsh-rs log the open tests share: one completed turn with
    a user question, an assistant answer and a bash call + result; every
    event carries its seq (from_seq paging needs it)."""
    return [
        session_event(B2_RS_ID),
        seq_ev(1, "turn/start", T0),
        seq_user_msg(2, "zzb2rs auto-continue token limit", T0 + 1),
        seq_assistant_msg(
            3, "the auto-continue plugin stops at the token limit", T0 + 2),
        seq_ev(4, "tool/call", T0 + 3,
               data={"name": "bash",
                     "arguments": {"command": "echo b2rs-tool"},
                     "message": {"toolCallId": "c1"}}),
        seq_ev(5, "tool/result", T0 + 4,
               data={"message": {"toolCallId": "c1",
                                 "content": [{"type": "text",
                                              "text": "b2rs-tool-out"}],
                                 "isError": False}}),
        seq_ev(6, "turn/end", T0 + 5),
    ]


def test_open_dsh_rs_session_by_id(monkeypatch, tmp_path):
    """(9) open by id: the dsh-rs session opens and renders like a dsh
    session (an outline of its user messages). Before B2 the plain
    .jsonl was decoded as a Claude Code log: no events, no open."""
    _dsh_root, rs_root, _cc_root = b2_roots(monkeypatch, tmp_path)
    path_rs = os.path.join(rs_root, "--tmp-fixtures--", B2_RS_ID,
                           "session.v4.jsonl")
    write_plain_log(path_rs, b2_rs_log_events())
    db = b2_refresh(tmp_path)
    text = text_of(b2_open(db, B2_RS_CARD))
    assert text.startswith("[card] %s " % B2_RS_CARD), text
    assert "[2] [user] zzb2rs auto-continue token limit" in text, text


def test_open_dsh_rs_with_query(monkeypatch, tmp_path):
    """(10) open with a query: the anchor window renders the matching
    user event, the assistant answer and the tool call + result, in the
    same shapes a dsh session renders."""
    _dsh_root, rs_root, _cc_root = b2_roots(monkeypatch, tmp_path)
    path_rs = os.path.join(rs_root, "--tmp-fixtures--", B2_RS_ID,
                           "session.v4.jsonl")
    write_plain_log(path_rs, b2_rs_log_events())
    db = b2_refresh(tmp_path)
    text = text_of(b2_open(db, B2_RS_CARD, "auto-continue token limit"))
    assert "[2] [user] zzb2rs auto-continue token limit" in text, text
    assert ("[3] [model said \u2014 verify] the auto-continue plugin"
            " stops at the token limit") in text, text
    assert "[4] [observed] bash [other]: echo b2rs-tool" in text, text
    assert "[observed] result: b2rs-tool-out" in text, text
    assert "next: from_seq=" not in text, text  # nothing past the window


def test_open_dsh_rs_from_seq_paging(monkeypatch, tmp_path):
    """(11) --from-seq paging: a small cap cuts the window after the
    start event and the trailer names the next seq; chained calls walk
    the session event by event; a seq past the end is the tool's error."""
    _dsh_root, rs_root, _cc_root = b2_roots(monkeypatch, tmp_path)
    path_rs = os.path.join(rs_root, "--tmp-fixtures--", B2_RS_ID,
                           "session.v4.jsonl")
    write_plain_log(path_rs, b2_rs_log_events())
    db = b2_refresh(tmp_path)
    monkeypatch.setattr(L, "OPEN_CHAR_CAP", 200)
    text = text_of(b2_open(db, B2_RS_CARD, from_seq=2))
    assert "[2] [user] zzb2rs auto-continue token limit" in text, text
    assert "[3] [model said" not in text, text
    assert "next: from_seq=3 (2 events left" in text, text
    text = text_of(b2_open(db, B2_RS_CARD, from_seq=3))
    assert "[3] [model said \u2014 verify] the auto-continue plugin" \
        in text, text
    assert "[4] [observed]" not in text, text
    assert "next: from_seq=4 (1 events left" in text, text
    text = text_of(b2_open(db, B2_RS_CARD, from_seq=4))
    assert "[4] [observed] bash [other]: echo b2rs-tool" in text, text
    assert "[observed] result: b2rs-tool-out" in text, text
    assert "next: from_seq=" not in text, text
    res = b2_open(db, B2_RS_CARD, from_seq=99)
    assert res.get("isError") is True
    assert "no event with seq >= 99" in res["content"][0]["text"]


def test_open_dsh_rs_at_end(monkeypatch, tmp_path):
    """(12) --at end: the window ENDS at the last event — the whole tail
    fits under the cap, the last user message and assistant text are
    there and no trailer cuts anything."""
    _dsh_root, rs_root, _cc_root = b2_roots(monkeypatch, tmp_path)
    path_rs = os.path.join(rs_root, "--tmp-fixtures--", B2_RS_ID,
                           "session.v4.jsonl")
    write_plain_log(path_rs, [
        session_event(B2_RS_ID),
        seq_ev(1, "turn/start", T0),
        seq_user_msg(2, "zzb2rsend first turn question", T0 + 1),
        seq_assistant_msg(3, "zzb2rsend first answer", T0 + 2),
        seq_ev(4, "turn/end", T0 + 3),
        seq_ev(5, "turn/start", T0 + 4),
        seq_user_msg(6, "zzb2rsend second turn question", T0 + 5),
        seq_assistant_msg(7, "zzb2rsend last answer", T0 + 6),
        seq_ev(8, "tool/call", T0 + 7,
               data={"name": "bash",
                     "arguments": {"command": "echo b2send-tail"},
                     "message": {"toolCallId": "c9"}}),
        seq_ev(9, "tool/result", T0 + 8,
               data={"message": {"toolCallId": "c9",
                                 "content": [{"type": "text",
                                              "text": "b2send-tail-out"}],
                                 "isError": False}}),
        seq_ev(10, "turn/end", T0 + 9),
    ])
    db = b2_refresh(tmp_path)
    text = text_of(b2_open(db, B2_RS_CARD, at="end"))
    assert "[6] [user] zzb2rsend second turn question" in text, text
    assert "[7] [model said \u2014 verify] zzb2rsend last answer" in text
    assert "[8] [observed] bash [other]: echo b2send-tail" in text, text
    assert "[observed] result: b2send-tail-out" in text, text
    assert "next: from_seq=" not in text, text
    # the window ends at the last event: the tool result is the last line
    assert text.rstrip("\n").endswith("[observed] result: b2send-tail-out")


def test_open_dsh_rs_query_inside_compacted_session(monkeypatch, tmp_path):
    """(13) a query inside a session that contains a compaction: the
    compaction/summary event renders no block, the events after it are
    found and anchored like in any dsh session."""
    _dsh_root, rs_root, _cc_root = b2_roots(monkeypatch, tmp_path)
    path_rs = os.path.join(rs_root, "--tmp-fixtures--", B2_RS_ID,
                           "session.v4.jsonl")
    write_plain_log(path_rs, [
        session_event(B2_RS_ID),
        seq_ev(1, "turn/start", T0),
        seq_user_msg(2, "zzb2compact early turn question", T0 + 1),
        seq_ev(3, "turn/end", T0 + 2),
        compaction_summary(4, T0 + 3, [1, 2, 3]),
        checkpoint_msg(5, T0 + 4),
        seq_ev(6, "turn/start", T0 + 5),
        seq_user_msg(7, "zzb2compact later turn question", T0 + 6),
        seq_assistant_msg(
            8, "zzb2compact later answer after the compaction", T0 + 7),
        seq_ev(9, "turn/end", T0 + 8),
    ])
    db = b2_refresh(tmp_path)
    con = sqlite3.connect(db)
    assert con.execute(
        "SELECT in_progress FROM indexed_logs").fetchone() == (0,)
    con.close()
    text = text_of(b2_open(db, B2_RS_CARD, "zzb2compact later"))
    assert "[7] [user] zzb2compact later turn question" in text, text
    assert ("[8] [model said \u2014 verify] zzb2compact later answer"
            " after the compaction") in text, text
    # the compaction/summary event is bookkeeping: it renders no block
    assert "[4] " not in text, text
    # the window is the anchor and its neighbours: the early question
    # stays out of it (it is only the card's first: in the header)
    assert "[2] [user] zzb2compact early turn question" not in text, text


def test_open_dsh_rs_id_without_prefix(monkeypatch, tmp_path):
    """(14) the id without its "dsh-rs-" prefix opens the dsh-rs card
    when no other session has that id; an id no session has still
    errors."""
    _dsh_root, rs_root, _cc_root = b2_roots(monkeypatch, tmp_path)
    path_rs = os.path.join(rs_root, "--tmp-fixtures--", B2_RS_ID,
                           "session.v4.jsonl")
    write_plain_log(path_rs, b2_rs_log_events())
    db = b2_refresh(tmp_path)
    text = text_of(b2_open(db, B2_RS_ID))
    assert text.startswith("[card] %s " % B2_RS_CARD), text
    res = b2_open(db, "session-zzzzzzzz-0000-0000-0000-00000000000z")
    assert res.get("isError") is True
    assert "unknown session id" in res["content"][0]["text"]


def test_open_exact_id_wins_over_dsh_rs_prefix(monkeypatch, tmp_path):
    """(15) when another session HAS that id — the same session id under
    both roots, one card each — the bare id opens the exact-match dsh
    card, never the dsh-rs one."""
    dsh_root, rs_root, _cc_root = b2_roots(monkeypatch, tmp_path)
    d = os.path.join(dsh_root, "--tmp-fixtures--", A_ID)
    os.makedirs(d)
    write_log(os.path.join(d, "session.v4.jsonl.zstd"),
              [session_event(A_ID)] + completed_turn("zzb2exact dsh side", T0))
    r = os.path.join(rs_root, "--tmp-fixtures--", A_ID)
    write_plain_log(os.path.join(r, "session.v4.jsonl"),
                    [session_event(A_ID)] + completed_turn(
                        "zzb2exact rs side", T0 + 100))
    db = b2_refresh(tmp_path)
    text = text_of(b2_open(db, A_ID))
    assert text.startswith("[card] %s " % A_ID), text
    assert "zzb2exact dsh side" in text, text
    assert "zzb2exact rs side" not in text, text


# The pins below are the library_open texts of one dsh and one Claude
# Code session, saved BEFORE piece B2 (scratch/b2_before.txt, captured
# from the code at HEAD b158d6a). The change must not touch either path:
# the zstd logs keep decode_session's zstd branch, the CC logs keep the
# plain .jsonl branch that is not under the dsh-rs root.

B2_DSH_OUTLINE = '[card] session-aaaaaaaa-0000-0000-0000-000000000001  2025-12-03T17:13:20 -> 2025-12-03T17:13:20  project=orphan  first: zzb2pin dsh hello  (times: America/Bogota)\n[2] [user] zzb2pin dsh hello\n'

B2_DSH_QUERY = '[card] session-aaaaaaaa-0000-0000-0000-000000000001  2025-12-03T17:13:20 -> 2025-12-03T17:13:20  project=orphan  first: zzb2pin dsh hello  (times: America/Bogota)\n[2] [user] zzb2pin dsh hello\n[3] [model said — verify] zzb2pin dsh answer\n[4] [observed] bash [other]: echo b2pin-out\n[observed] result: b2pin-out\n'

B2_CC_OUTLINE = '[card] claude-code-cccc0000-0000-0000-0000-00000000000c  2025-12-03T17:13:20 -> 2025-12-03T17:13:21  project=orphan  first: zzb2cc pin the decoder  (times: America/Bogota)\n[1] [user] zzb2cc pin the decoder\n'

B2_CC_QUERY = '[card] claude-code-cccc0000-0000-0000-0000-00000000000c  2025-12-03T17:13:20 -> 2025-12-03T17:13:21  project=orphan  first: zzb2cc pin the decoder  (times: America/Bogota)\n[1] [user] zzb2cc pin the decoder\n[2] [model said — verify] the decoder branches on the source\n'


def _b2_dsh_pin_events():
    """The dsh (zstd) fixture log of the pin: one completed turn with a
    user question, an assistant answer and a bash call + result."""
    return [
        session_event(B2_DSH_ID),
        {"type": "turn/start", "seq": 1, "time": T0},
        {"type": "user/message", "seq": 2, "time": T0 + 1,
         "data": {"source": {"kind": "user"},
                  "content": [{"type": "text", "text": "zzb2pin dsh hello"}]}},
        {"type": "assistant/message", "seq": 3, "time": T0 + 2,
         "data": {"message": {"role": "assistant",
                              "content": [{"type": "text",
                                           "text": "zzb2pin dsh answer"}]}}},
        {"type": "tool/call", "seq": 4, "time": T0 + 3,
         "data": {"name": "bash", "arguments": {"command": "echo b2pin-out"},
                  "message": {"toolCallId": "c1"}}},
        {"type": "tool/result", "seq": 5, "time": T0 + 4,
         "data": {"message": {"toolCallId": "c1",
                              "content": [{"type": "text",
                                           "text": "b2pin-out"}],
                              "isError": False}}},
        {"type": "turn/end", "seq": 6, "time": T0 + 5},
    ]


def _b2_cc_pin_events():
    """The Claude Code fixture log of the pin: one user turn and one
    assistant turn, ISO timestamps (the CC parser reads them)."""
    return [
        {"type": "user", "timestamp": "2025-12-03T22:13:20Z",
         "message": {"role": "user",
                     "content": "zzb2cc pin the decoder"}},
        {"type": "assistant", "timestamp": "2025-12-03T22:13:21Z",
         "message": {"role": "assistant", "content": [
             {"type": "text",
              "text": "the decoder branches on the source"}]}},
    ]


def test_open_dsh_session_output_unchanged(monkeypatch, tmp_path):
    """(16) regression pin: the dsh (zstd) session's library_open output
    was saved BEFORE piece B2 — the zstd path is untouched, so the text
    must be byte-identical after the change."""
    dsh_root, _rs_root, _cc_root = b2_roots(monkeypatch, tmp_path)
    d = os.path.join(dsh_root, "--tmp-fixtures--", B2_DSH_ID)
    os.makedirs(d)
    write_log(os.path.join(d, "session.v4.jsonl.zstd"),
              _b2_dsh_pin_events())
    db = b2_refresh(tmp_path)
    assert text_of(b2_open(db, B2_DSH_ID)) == B2_DSH_OUTLINE
    assert text_of(b2_open(db, B2_DSH_ID, "zzb2pin")) == B2_DSH_QUERY


def test_open_cc_session_output_unchanged(monkeypatch, tmp_path):
    """(17) regression pin: the Claude Code session's library_open output
    was saved BEFORE piece B2 — the CC path is untouched, so the text
    must be byte-identical after the change."""
    _dsh_root, _rs_root, cc_root = b2_roots(monkeypatch, tmp_path)
    d = os.path.join(cc_root, "--tmp-fixtures--")
    os.makedirs(d)
    with open(os.path.join(d, B2_CC_STEM + ".jsonl"), "w",
              encoding="utf-8") as f:
        for ev in _b2_cc_pin_events():
            f.write(json.dumps(ev) + "\n")
    db = b2_refresh(tmp_path)
    sid = "claude-code-" + B2_CC_STEM
    assert text_of(b2_open(db, sid)) == B2_CC_OUTLINE
    assert text_of(b2_open(db, sid, "zzb2cc")) == B2_CC_QUERY

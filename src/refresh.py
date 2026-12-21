#!/usr/bin/env python3
"""Phase 5 step 2: incremental refresh of the library index.

Re-index only the session logs whose size or mtime changed since they were
last indexed (table indexed_logs in data/library.db), or that were never
indexed. Each such session is re-extracted by extract.extract_card, cut at
its last completed turn (a turn/end after the last user message). The
indexed_logs row records in_progress with three values:

  0  the log's last turn is complete: the full card is indexed and
     searchable, as always;
  1  the log ends with a turn/start not followed by a turn/end (rule A)
     and the session has compacted nothing away: the card is built from
     the completed turns but search leaves the session out of every
     result, so a session never finds itself — not even through an
     earlier completed turn;
  2  the log ends with a turn in progress BUT it has compaction/summary
     events (rule C): the card is built from ONLY the compacted-away
     events — the union of their data.shadowedSeqs, the seq numbers the
     compaction replaced and the model no longer sees, plus the session
     event extract_card needs. A running session can then recover what
     the compaction removed from its context, but never finds the part
     still in context. in_progress=2 cards are searchable like any
     other; only in_progress=1 is left out.

When the turn ends, the next refresh rebuilds the full card and writes 0.
The card row and its two FTS rows are replaced in one transaction;
last_accessed/access_count are carried over from the old card.
A session with no completed turn is skipped and NOT recorded in
indexed_logs, so the next refresh retries it — unless rule C applies (a
shadowed union is non-empty), which writes the shadowed-only card and
in_progress=2. A log still being written (zstd stream without EOF within
10 s) is treated the same way as no completed turn: skipped, retried
next refresh - so a refresh never blocks behind an active session.

Claude Code session logs (extract_cc.find_cc_logs, task 9.2) go through the
same indexed_logs size/mtime check, but are read plain (no zstd) and without
the turn cutoff: their .jsonl logs carry no turn/end events.

dsh-rs session logs (piece B1, extract.find_dsh_rs_logs) go through the
same dsh pipeline — same turn cutoff and rules A/C, and their cards carry
the "dsh-rs-" id prefix so the reader sees where the session came from —
but are read plain: their logs are session.v4.jsonl files, not zstd.

Stdlib only; log files are read-only (decompressed with the zstd CLI via
extract.iter_lines). n_new_files is exact when the batch is the whole
library (full rebuild) and approximate otherwise: the reference path set
for sessions not in the batch comes from the path-like entries of their
familiar_terms (the lossless term list), since their raw _paths are not
kept. n_new_files is a display bio field; search never uses it.

Usage:  python3 src/refresh.py            # one refresh, prints the result
"""
import datetime
import json
import os
import sqlite3
import subprocess
import sys
import threading
import time

import build_index
import extract
import extract_cc

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
DB_PATH = os.path.join(ROOT, "data", "library.db")

INDEXED_SCHEMA = (
    "CREATE TABLE IF NOT EXISTS indexed_logs (\n"
    "  path TEXT PRIMARY KEY,\n"
    "  session_id TEXT,\n"
    "  size INTEGER,\n"
    "  mtime REAL,\n"
    "  indexed_at TEXT,\n"
    "  in_progress INTEGER NOT NULL DEFAULT 0\n"
    ")"
)


def migrate_indexed_logs(con):
    """Add in_progress to an indexed_logs table created before it existed.

    Guarded migration: PRAGMA table_info first, ALTER TABLE ADD COLUMN
    only when the column is missing (existing rows take DEFAULT 0).
    Idempotent; called at startup by create_schema_and_indexed and by
    build_index.seed_indexed_logs.
    """
    cols = {r[1] for r in con.execute("PRAGMA table_info(indexed_logs)")}
    if "in_progress" not in cols:
        con.execute("ALTER TABLE indexed_logs"
                    " ADD COLUMN in_progress INTEGER NOT NULL DEFAULT 0")


# A live session log is appended while the session runs, so zstd -dc may
# stream for minutes: the read is bounded and a still-open stream means
# "turn in progress" (the next refresh retries once the session goes quiet).
ZSTD_TIMEOUT = 10.0


def _cutoff_lines(path, timeout=ZSTD_TIMEOUT):
    """The log's lines up to and including its last completed turn, plus
    whether the log ends with a turn in progress.

    A turn is completed by a turn/end event that followed a user message
    (user/message events with any source kind). `lines` is None when the log
    has no completed turn, or when the stream does not reach EOF within
    `timeout` seconds (the session is still being written): either way the
    session is left out and the next refresh retries it.

    Returns (lines, in_progress, full): `lines` as above (None when left
    out),
    `in_progress` True when the last turn/start comes after the last
    turn/end (or there is a turn/start and no turn/end) — a turn still in
    progress at the end of the log (rule A); False otherwise. `full` is
    the complete line list when the stream reached EOF, None when it timed
    out (no reliable event list): rule C reads it to find the
    compacted-away events of a running session.

    Piece B1: dsh-rs logs are plain JSONL (session.v4.jsonl, no zstd).
    They are read directly instead of through `zstd -dc` and follow the
    same rules; a plain read cannot block the way a live zstd stream can,
    but the timeout guard stays for a log being written mid-read.
    """
    plain = not extract.is_zstd_log(path)
    proc = None
    if plain:
        def stream():
            with open(path, "r", encoding="utf-8", errors="replace") as f:
                for raw in f:
                    yield raw
    else:
        proc = subprocess.Popen(
            ["zstd", "-dc", path], stdout=subprocess.PIPE,
            stderr=subprocess.PIPE
        )

        def stream():
            for raw in proc.stdout:
                yield raw.decode("utf-8", "replace")
    lines = []
    state = {"pending": False, "last": None,
             "last_start": None, "last_end": None}
    error = []

    def consume():
        try:
            for raw in stream():
                line = raw.strip()
                if not line:
                    continue
                lines.append(line)
                try:
                    ev = json.loads(line)
                except Exception:
                    continue
                if not isinstance(ev, dict):
                    continue
                et = ev.get("type")
                if et == "user/message":
                    state["pending"] = True
                elif et == "turn/start":
                    state["last_start"] = len(lines) - 1
                elif et == "turn/end":
                    state["last_end"] = len(lines) - 1
                    if state["pending"]:
                        state["last"] = len(lines) - 1
                    state["pending"] = False
        except Exception as exc:
            error.append(exc)

    worker = threading.Thread(target=consume, daemon=True)
    worker.start()
    worker.join(timeout)
    if worker.is_alive():
        if proc is not None:
            proc.kill()
            worker.join()
            proc.stdout.close()
            proc.stderr.close()
        # stream never reached EOF: no reliable full read for rule C
        # (the plain reader is a daemon thread: it finishes on its own)
        return None, _in_progress(state), None
    if proc is not None:
        rc = proc.wait()
        err = proc.stderr.read().decode("utf-8", "replace").strip()[:200]
        proc.stdout.close()
        proc.stderr.close()
        if rc != 0:
            raise RuntimeError("zstd exit %d: %s" % (rc, err))
    if error:
        raise error[0]
    last = state["last"]
    if last is None:
        return None, _in_progress(state), lines
    return lines[: last + 1], _in_progress(state), lines


def _in_progress(state):
    """Rule A: a turn is in progress when the last turn/start comes after
    the last turn/end (or there is a turn/start and no turn/end at all)."""
    return bool(state["last_start"] is not None
                and (state["last_end"] is None
                     or state["last_end"] < state["last_start"]))


def _shadowed_union(lines):
    """Rule C: the union of data.shadowedSeqs over every compaction/summary
    event in `lines` — the seq numbers the harness's compactions replaced:
    the model no longer sees them, which is exactly what the agent may need
    to recover. Empty set when the log has no compaction, or when `lines`
    is None (a stream that timed out has no reliable event list)."""
    union = set()
    for line in lines or []:
        try:
            ev = json.loads(line)
        except Exception:
            continue
        if not isinstance(ev, dict) or ev.get("type") != "compaction/summary":
            continue
        data = ev.get("data")
        if not isinstance(data, dict):
            continue
        ss = data.get("shadowedSeqs")
        if isinstance(ss, list):
            union.update(s for s in ss if isinstance(s, int))
    return union


def _shadowed_lines(lines, shadowed):
    """The log lines whose top-level seq is in `shadowed`, plus the log's
    `session` event(s): extract_card needs them — its `id` is the card id
    and it raises without a session event; `cwd` feeds project assignment.
    Nothing else is added: every other card field must come from the
    compacted-away events alone (rule C)."""
    out = []
    for line in lines:
        try:
            ev = json.loads(line)
        except Exception:
            continue
        if not isinstance(ev, dict):
            continue
        if ev.get("type") == "session" or ev.get("seq") in shadowed:
            out.append(line)
    return out


def _path_like(term):
    """Approximation of 'this familiar_terms entry is a file path'."""
    return term.startswith(("/", "~")) and "\n" not in term


def refresh(db=DB_PATH):
    """Re-index changed session logs. Returns (n_checked, n_updated, ms).

    n_checked = session logs found on disk; n_updated = cards (re)written
    in this run. Exceptions propagate; callers that must never fail (the
    server) catch them.
    """
    t0 = time.perf_counter()
    # Every dsh-format root (piece B1): the dsh root first, then the dsh-rs
    # root; a missing dsh-rs root is skipped in silence. find_logs_all calls
    # find_logs by global name, so tests that patch it still intercept.
    logs = extract.find_logs_all([])
    # Claude Code session logs (task 9.2): same indexed_logs size/mtime
    # check below; a missing BIBLIOTECA_CC_ROOT is skipped silently.
    cc_logs = extract_cc.find_cc_logs()
    cc_paths = set(cc_logs)
    con = sqlite3.connect(db)
    create_schema_and_indexed(con)
    known = dict(
        (path, (sid, size, mtime))
        for path, sid, size, mtime in con.execute(
            "SELECT path, session_id, size, mtime FROM indexed_logs"
        )
    )
    changed = []
    for path in logs + cc_logs:
        try:
            st = os.stat(path)
        except OSError:
            continue
        rec = known.get(path)
        if rec is None or rec[1] != st.st_size or rec[2] != st.st_mtime:
            changed.append((path, st))
    n_updated = 0
    if changed:
        # 1) re-extract the changed sessions, outside the write transaction
        batch = []
        for path, st in changed:
            if path in cc_paths:
                # Claude Code log: plain read, no zstd and no turn cutoff
                # (task 9.2) — the same card fields as dsh.
                try:
                    card = extract_cc.extract_cc_card(path)
                except Exception:
                    continue
                batch.append((path, st, card, 0))  # CC logs keep 0
                continue
            try:
                upto, in_progress, full = _cutoff_lines(path)
            except Exception:
                continue
            # in_progress values written below: 0 complete log, 1 rule A
            # (running, nothing compacted away — left out of search),
            # 2 rule C (running, card covers only the compacted-away part —
            # searchable).
            flag = 0
            card_lines = upto
            if in_progress:
                shadowed = _shadowed_union(full)
                if shadowed:
                    # rule C: index ONLY the compacted-away events
                    card_lines = _shadowed_lines(full, shadowed)
                    flag = 2
                elif upto is None:
                    # rule A with nothing compacted away and no completed
                    # turn: skip, retry next refresh (today's behavior)
                    continue
                else:
                    flag = 1  # rule A: card from completed turns, excluded
            elif upto is None:
                continue  # no completed turn: skip, retry next refresh
            try:
                card = extract.extract_card(path, lines=card_lines)
            except Exception:
                continue
            batch.append((path, st, card, flag))
        if batch:
            batch.sort(key=lambda t: (t[2].get("start") or "", t[2]["id"]))
            batch_ids = set(t[2]["id"] for t in batch)
            # 2) reference path set for n_new_files: path-like familiar_terms
            #    of all cards not in this batch (exact for a full rebuild)
            ref = set()
            for sid, terms in con.execute(
                    "SELECT id, familiar_terms FROM cards"):
                if sid in batch_ids:
                    continue
                try:
                    for t in json.loads(terms or "[]"):
                        if _path_like(t):
                            ref.add(t)
                except Exception:
                    pass
            repos = build_index.find_git_repos()
            seen = set(ref)
            now = datetime.datetime.now(datetime.timezone.utc).strftime(
                "%Y-%m-%dT%H:%M:%SZ")
            con.execute("BEGIN IMMEDIATE")
            for path, st, card, flag in batch:
                sid = card["id"]
                paths = card.pop("_paths", set())
                card["n_new_files"] = len(paths - seen)
                seen |= paths
                # Read the access data inside the write transaction, right
                # before the DELETE: never overwrite a --touch that landed
                # after this batch started, and never erase stamps because a
                # separate read of the db failed (2026-12-04: carry_access
                # returned {} on any sqlite3.Error and every re-indexed card
                # would come back with last_accessed=NULL).
                old = con.execute(
                    "SELECT last_accessed, access_count FROM cards WHERE id = ?",
                    (sid,)).fetchone()
                last_accessed, access_count = old if old else (None, 0)
                project = build_index.assign_project(
                    card.get("cwd"), card.get("files_touched") or [], repos)
                con.execute("DELETE FROM cards WHERE id = ?", (sid,))
                con.execute("DELETE FROM cards_fts WHERE id = ?", (sid,))
                con.execute("DELETE FROM familiar_fts WHERE id = ?", (sid,))
                build_index.insert_card(con, card, project,
                                       last_accessed, access_count)
                con.execute(
                    "INSERT OR REPLACE INTO indexed_logs"
                    " (path, session_id, size, mtime, indexed_at, in_progress)"
                    " VALUES (?,?,?,?,?,?)",
                    (path, sid, st.st_size, st.st_mtime, now,
                     flag))
                n_updated += 1
            con.commit()
    con.close()
    return len(logs), n_updated, (time.perf_counter() - t0) * 1000.0


def create_schema_and_indexed(con):
    """Make sure every table exists (idempotent; IF NOT EXISTS) and the
    indexed_logs table has the in_progress column (guarded migration)."""
    con.executescript(build_index.SCHEMA)
    con.execute(INDEXED_SCHEMA)
    migrate_indexed_logs(con)


def main():
    n_checked, n_updated, ms = refresh(DB_PATH)
    print("refresh: %d logs checked, %d cards updated, %.1f ms"
          % (n_checked, n_updated, ms))
    return 0


if __name__ == "__main__":
    sys.exit(main())

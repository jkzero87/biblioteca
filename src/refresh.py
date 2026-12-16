#!/usr/bin/env python3
"""Phase 5 step 2: incremental refresh of the library index.

Re-index only the session logs whose size or mtime changed since they were
last indexed (table indexed_logs in data/library.db), or that were never
indexed. Each such session is re-extracted by extract.extract_card, cut at
its last completed turn (a turn/end after the last user message): a turn
still in progress is left out, so the session currently running is never
indexed while it runs. The indexed_logs row also records in_progress: True
when the log ends with a turn/start not followed by a turn/end (rule A),
and search leaves those sessions out of every result, so a session never
finds itself — not even through an earlier completed turn. The card row
and its two FTS rows are replaced in one transaction;
last_accessed/access_count are carried over from the old card.
A session with no completed turn is skipped and NOT recorded in
indexed_logs, so the next refresh retries it. A log still being written
(zstd stream without EOF within 10 s) is treated the same way: skipped,
retried next refresh - so a refresh never blocks behind an active session.

Claude Code session logs (extract_cc.find_cc_logs, task 9.2) go through the
same indexed_logs size/mtime check, but are read plain (no zstd) and without
the turn cutoff: their .jsonl logs carry no turn/end events.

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
    has no completed turn, or when the zstd stream does not reach EOF within
    `timeout` seconds (the session is still being written): either way the
    session is left out and the next refresh retries it.

    Returns (lines, in_progress): `lines` as above (None when left out),
    `in_progress` True when the last turn/start comes after the last
    turn/end (or there is a turn/start and no turn/end) — a turn still in
    progress at the end of the log (rule A); False otherwise.
    """
    proc = subprocess.Popen(
        ["zstd", "-dc", path], stdout=subprocess.PIPE, stderr=subprocess.PIPE
    )
    lines = []
    state = {"pending": False, "last": None,
             "last_start": None, "last_end": None}

    def consume():
        for raw in proc.stdout:
            line = raw.decode("utf-8", "replace").strip()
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

    worker = threading.Thread(target=consume, daemon=True)
    worker.start()
    worker.join(timeout)
    if worker.is_alive():
        proc.kill()
        worker.join()
        proc.stdout.close()
        proc.stderr.close()
        return None, _in_progress(state)
    rc = proc.wait()
    err = proc.stderr.read().decode("utf-8", "replace").strip()[:200]
    proc.stdout.close()
    proc.stderr.close()
    if rc != 0:
        raise RuntimeError("zstd exit %d: %s" % (rc, err))
    last = state["last"]
    if last is None:
        return None, _in_progress(state)
    return lines[: last + 1], _in_progress(state)


def _in_progress(state):
    """Rule A: a turn is in progress when the last turn/start comes after
    the last turn/end (or there is a turn/start and no turn/end at all)."""
    return bool(state["last_start"] is not None
                and (state["last_end"] is None
                     or state["last_end"] < state["last_start"]))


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
    logs = extract.find_logs(extract.DEFAULT_ROOT, [])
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
                upto, in_progress = _cutoff_lines(path)
            except Exception:
                continue
            if upto is None:
                continue  # no completed turn: skip, retry next refresh
            try:
                card = extract.extract_card(path, lines=upto)
            except Exception:
                continue
            batch.append((path, st, card, in_progress))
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
            for path, st, card, in_progress in batch:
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
                     1 if in_progress else 0))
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

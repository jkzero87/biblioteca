#!/usr/bin/env python3
"""Phase 4: resident biblioteca MCP server (stdio transport, stdlib only).

Protocol (MCP spec, stdio transport):
- read stdin line by line; one JSON-RPC 2.0 message per line, UTF-8.
- stdout carries ONLY MCP messages, flushed after each.
- all logging goes to stderr.
- exit cleanly when stdin reaches EOF.

Wiring:
- initialize: protocolVersion = client's requested version if it is in
  ["2025-11-25","2025-06-18","2025-03-26","2024-11-05"], else "2025-11-25".
- notifications (no id) never get a reply.
- ping -> {}; any other unknown request -> error -32601 immediately.
- the dsh client strips DSH_* env vars, so NO env var is read; the db path
  is resolved from this script's own absolute path. The one exception is
  BIBLIOTECA_READONLY: when it is "1", the server never writes anything
  (no refresh, no access counters, no status file; the db is opened read-only).
- the db is opened once and reopened before each call when its mtime or
  inode changed (atomic replace by the sleep job is picked up).
- after the startup refresh, src/arbol_update.py runs in a background
  daemon thread (subprocess with .venv's python): at most 20 cards per
  start, one update at a time (lock file data/arbol_update.lock, a second
  start skips), any failure is one log line and never touches the server.
"""
import collections
import csv
import datetime
import difflib
import json
import math
import os
import re
import sqlite3
import subprocess
import sys
import threading
import time

import extract
import extract_cc
import refresh
import search

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
DB_PATH = os.path.join(ROOT, "data", "library.db")
# Per-session rendered chars/token (data/char_ratio.json, built by
# src/measure_char_ratio.py). Read on every library_open call so edits take
# effect without a restart; fallback when the file or the id is missing.
CHAR_RATIO_PATH = os.path.join(ROOT, "data", "char_ratio.json")
CHAR_RATIO_FALLBACK = 2.5
# Read-only mode (task 5): BIBLIOTECA_READONLY=1 -> no refresh, no access
# counters, no status file; the db is opened read-only. The startup arbol
# update is skipped entirely in read-only mode (it would write).
READONLY = os.environ.get("BIBLIOTECA_READONLY") == "1"

# Startup arbol_update: after the startup refresh, a daemon thread runs
# src/arbol_update.py as a subprocess (.venv's python) so the server never
# waits for it. At most ARBOL_UPDATE_MAX_CARDS cards per start; when more
# are pending, the run processes the cap and one log line recommends a
# full rebuild. Only one update runs at a time: the thread takes the lock
# file data/arbol_update.lock (pid inside); a second start while a live
# process holds it skips, it never queues. A lock left by a dead pid is
# reclaimed. Every outcome (skip, no-op, done, Basalt down, timeout) ends
# in log lines and never crashes or blocks the server; the cards stay
# pending for the next start.
ARBOL_UPDATE_MAX_CARDS = 20
ARBOL_UPDATE_TIMEOUT_S = 3600  # generous: ~7 s/card x cap + embeddings
ARBOL_UPDATE_LOCK = os.path.join(ROOT, "data", "arbol_update.lock")
# Same file src/arbol_update.py logs to: one result line per run (start time,
# rc, linked count or exception text), so failures survive beyond stderr.
ARBOL_UPDATE_LOG = os.path.join(ROOT, "data", "arbol_update.log")


def _append_arbol_log(line):
    """Append one line to data/arbol_update.log; a log-file error never
    touches the server (the stderr log line is the contract)."""
    try:
        with open(ARBOL_UPDATE_LOG, "a") as fh:
            fh.write(line + "\n")
    except OSError:
        pass

# Token budget, measured in Phase 4 step 3 against llama-server /tokenize
# (5 real Phase 3 queries): worst open 7788 chars / 2793 tokens.
# OPEN_CHAR_CAP sized so worst <= 1500 tokens.
# library_search has no total cap: at most SEARCH_MAX_CARDS cards are
# shown; each card keeps its full header line (label, session, date,
# matched, scores) plus a text fragment of at most SEARCH_SNIPPET_CHARS,
# and the trailer (count, bytes, ms, project, mode, cards left out) is
# always emitted whole, outside any clipping.
SEARCH_MAX_CARDS = 8        # max cards shown; trailer names the rest
SEARCH_SNIPPET_CHARS = 300  # per-card text fragment cap
OPEN_CHAR_CAP = 3350     # worst library_open output <= 1500 tokens
# Coarse-to-fine outline (phase 4 fix step 2; outline fix 2): library_open
# with only an id returns the card header, then the last 3 user messages,
# then the first user message, then tool landmark lines by class
# (error > commit > test > write, ties -> later in session, since later
# results are closer to the end state), each with its outcome, all
# rendered in session order until the cap is met. User lines are clipped
# to OUTLINE_USER_CHARS, tool lines to OUTLINE_LINE_CHARS. User messages
# starting with a harness prefix (extract.HARNESS_PREFIXES, the single
# list) are harness text and never appear.
# OUTLINE_CHAR_CAP is chosen by src/measure_outline.py so the worst
# outline over the 5 largest sessions stays <= 350 tokens.
OUTLINE_USER_CHARS = 60
OUTLINE_LINE_CHARS = 100
OUTLINE_CHAR_CAP = 723  # incl. next: trailer; outline fix 2: worst over 5 largest sessions = 322 tokens <= 350 (803 was 356)
# Landmark outcome (phase 4 fix 2 step 2): appended after " -> " to each
# tool-call landmark line - "error" if isError, else the first non-empty
# result line containing a digit or an outcome keyword, clipped to
# OUTCOME_CHARS; nothing if no line qualifies.
OUTCOME_CHARS = 60
OUTCOME_KEYWORDS = ("passed", "failed", "error", "ok", "finished",
                    "warning", "created", "committed")
# Test-run outcome (phase 4 close-out STEP 3): first match wins, in this
# order: 1) a line containing "test result:"; 2) a line matching "\d+
# passed"; 3) a line containing "FAILED"; 4) the old rule - a line
# containing "passed", "failed", "test result" or "ok" (case-insensitive).
# Clipped to OUTCOME_CHARS (<= 60 chars).
TEST_OUTCOME_KEYWORDS = ("passed", "failed", "test result", "ok")
_TEST_PASSED_RE = re.compile(r"\d+ passed")
# Per-session read budget (phase 4 fix 2 step 3): library_open serves at
# most BUDGET_TOKENS (estimated as chars/2.5) within a BUDGET_WINDOW_S
# window from the first serve for that session. from_seq calls without a
# query are refused once the budget is spent; outline, at="end" and query
# calls are always allowed but still count toward it.
BUDGET_TOKENS = 4000
BUDGET_WINDOW_S = 30 * 60
_BUDGET = {}  # sid -> [first_serve_epoch, tokens_served_estimate]

SERVER_VERSION = "0.1.0"
SUPPORTED_VERSIONS = ("2025-11-25", "2025-06-18", "2025-03-26", "2024-11-05")
DEFAULT_VERSION = "2025-11-25"

TOOL_CALL_CHARS = 300
RESULT_CHARS = 1200
MSG_CHARS = 300

TOOLS = [
    {
        "name": "library_search",
        "description": (
            "Search past work sessions. Returns ≤8 one-line cards. Then use "
            "library_open on an id. With path: sessions worked in that "
            "folder and its disk-catalog entry."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "query": {"type": "string", "description": "Words to search for."},
                "project": {
                    "type": "string",
                    "description": "Restrict to this project (path or repo basename).",
                },
                "path": {
                    "type": "string",
                    "description": "Folder: sessions worked there + disk catalog entry.",
                },
            },
            "required": [],
            "additionalProperties": False,
        },
    },
    {
        "name": "library_open",
        "description": (
            "Open a past session. No args = outline (~300 tok). "
            "from_seq=<seq> for detail; at='end' for how it ended. "
            "from_seq without query stops after ~4000 tokens served in 30 min."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "id": {"type": "string", "description": "Session id from library_search."},
                "query": {
                    "type": "string",
                    "description": "Optional term narrowing the anchor event.",
                },
                "from_seq": {
                    "type": "integer",
                    "description":
                        "Start the window at the first event with this seq and go "
                        "forward (no anchor search); continues a previous cut.",
                },
                "at": {
                    "type": "string",
                    "enum": ["end"],
                    "description":
                        "at=\"end\": window ends at the last event, extends backward "
                        "to the cap; always includes the last user message and the "
                        "last assistant text.",
                },
            },
            "required": ["id"],
            "additionalProperties": False,
        },
    },
    {
        "name": "library_browse",
        "description": (
            "Browse the session tree. No node: top-level nodes (name, cards, "
            "children). node=name or path: its children, or a leaf's cards "
            "(id, date, summary; ready for library_open). Unknown node: "
            "closest names."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "node": {
                    "type": "string",
                    "description": (
                        "Node name, alias or path (e.g. 'ia-local' or "
                        "'ia-local/biblioteca'). Omit for top-level."
                    ),
                },
            },
            "required": [],
            "additionalProperties": False,
        },
    },
]

CLASS_RANK = {"error": 4, "commit": 3, "test": 2, "write": 1, "read": 1, "other": 0}


def log(msg):
    print("[biblioteca] %s" % msg, file=sys.stderr, flush=True)


def send(obj):
    sys.stdout.write(json.dumps(obj, ensure_ascii=False) + "\n")
    sys.stdout.flush()


def clip(s, n):
    s = s.replace("\n", " ").strip()
    return s[:n] + ("\u2026" if len(s) > n else "")


class Db:
    """One connection, reopened when the db file's mtime or inode changes."""

    def __init__(self, path):
        self.path = path
        self._key = None
        self._con = None

    def con(self):
        st = os.stat(self.path)
        key = (st.st_dev, st.st_ino, st.st_mtime_ns)
        if self._con is None or key != self._key:
            if self._con is not None:
                self._con.close()
            self._con = sqlite3.connect(
                "file:%s?mode=%s" % (self.path, "ro" if READONLY else "rw"),
                uri=True, timeout=30)  # busy timeout: the background
            # arbol_update holds short write transactions per card; reads
            # and access-count writes must wait, not fail with "database
            # is locked"
            self._key = key
            log("db opened (inode %d, mtime %d)" % (st.st_ino, st.st_mtime_ns))
        return self._con

    def close(self):
        if self._con is not None:
            self._con.close()
            self._con = None


# ---------------------------------------------------------------- search

_CARD_SCORE_RE = re.compile(r"score=-?\d+\.\d+")


def _split_card(line):
    """(header, text) for one result line.

    The header (label, session id, start, matched, scores) is everything
    up to and including the score field; the text is the trailing snippet
    after it. A line without a score field is all header.
    """
    m = _CARD_SCORE_RE.search(line)
    if not m:
        return line, ""
    return line[:m.end()], line[m.end():].strip()


def _clip_card(line):
    """Header stays complete; the text fragment is capped at
    SEARCH_SNIPPET_CHARS (ellipsis appended when cut)."""
    header, snip = _split_card(line)
    if len(snip) > SEARCH_SNIPPET_CHARS:
        snip = snip[:SEARCH_SNIPPET_CHARS] + "\u2026"
    return header + "  " + snip if snip else header


def library_search(db, query, project, path=None):
    """Same two-level logic as src/search.py (delegated to
    search.search_with_fallback): AND first; a multi-word AND returning
    fewer than 3 [card] lines is topped up with the coverage-ranked OR
    search (an AND that finds nothing keeps the original whole-OR
    fallback), the mode (and / or / and+or) reported in the trailer;
    records access only for the returned [card] hits (the server is the
    --touch consumer).

    With a path argument AND a non-empty query, the sessions path mode
    would return for the path are the ONLY candidates of the same search
    (_library_search_path_query): its result lines come first, then the
    remaining path sessions under "other sessions in <path>:". A path
    alone (no query) keeps the path answer (_library_search_path):
    sessions worked inside the path plus the disk catalog entry for it."""
    if path is not None:
        if isinstance(query, str) and query.strip():
            return _library_search_path_query(db, query, project, path)
        return _library_search_path(db, path)
    # Phase 5: the index is fresh when the search runs; a refresh failure
    # must never fail the search (log it and search the stale index).
    # In read-only mode the refresh is skipped entirely (it would write).
    if not READONLY:
        try:
            refresh.refresh(DB_PATH)
        except Exception as exc:
            log("refresh failed, searching stale index: %s" % exc)
    words = query.split()
    if not words:
        return tool_error("empty query")
    t0 = time.monotonic()
    con = db.con()
    now = datetime.datetime.now(datetime.timezone.utc)
    # The ONE AND→OR decision (top-up rule), shared with the CLI:
    # search.search_with_fallback. max_lines=None: no cap here - the
    # per-card clipping below and SEARCH_MAX_CARDS decide what is shown;
    # the trailer counts the rest.
    lines, _seen, card_hits, mode = search.search_with_fallback(
        con, words, project, now,
        max_lines=None, snippet_chars=SEARCH_SNIPPET_CHARS)

    # access recorded only for returned [card] hits (same as --touch);
    # skipped in read-only mode (it would write)
    if card_hits and not READONLY:
        for sid in card_hits:
            con.execute(
                "UPDATE cards SET access_count = access_count + 1, "
                "last_accessed = ? WHERE id = ?",
                (now.strftime("%Y-%m-%dT%H:%M:%S"), sid),
            )
        con.commit()

    n_results = len(lines)
    ms = (time.monotonic() - t0) * 1000
    if not lines:
        shown = ["(no results)"]
        omitted = 0
    else:
        shown = [_clip_card(l) for l in lines[:SEARCH_MAX_CARDS]]
        omitted = n_results - len(shown)
    # Card lines carry local times (search.local_iso); the zone is named
    # once per answer here, in the trailer.
    zone = ", %s" % search.zone_note() if lines else ""
    trailer = "[%d results, %d bytes, %.1f ms, project: %s, mode: %s%s]" % (
        n_results, sum(len(l.encode("utf-8")) for l in shown) + len(shown) - 1,
        ms, project or "-", mode, zone,
    )
    if omitted:
        trailer += " (%d card%s not shown)" % (
            omitted, "" if omitted == 1 else "s")
    return tool_ok("\n".join(shown) + "\n" + trailer)


# ---------------------------------------------------------------- path mode

# library_search with a path argument answers "what is this path and what did
# we do with it": the sessions that worked inside the path (cards table +
# session_summary titles) and, when the hdd-indice catalog is configured,
# what the disk catalog knows about the path. The catalog CSV (columns
# ruta,tamano_bytes,fecha among others) is named by the BIBLIOTECA_INDEX_CSV
# env var and is NEVER read at server start: it is loaded lazily on the first
# path query and cached until its mtime/size change. Without the env var or
# with an unreadable CSV the sessions part is returned alone, plus one line
# saying the disk index is not available.
# A RELATIVE path argument (not starting with "/" or "~") is never resolved
# against a workspace: the session workspace does not reach the server (the
# launcher fixes the process cwd to this repo, no workspace env var is
# passed). After the prefix checks, a card matches by SUFFIX: one of its
# file paths or command path tokens ends with "/" + the relative path; the
# line is marked "via: suffix" and shows the full matched path(s). A "none"
# answer for a relative path names the forms tried (_relative_match_path).
INDEX_CSV_ENV = "BIBLIOTECA_INDEX_CSV"
PATH_MAX_SESSIONS = 8   # most recent sessions shown for a path
PATH_MAX_SAME_NAME = 3  # catalog entries shown when the path is not found
PATH_TITLE_CHARS = 60   # tema / first-message clip in a session line

# {csv_path: ((mtime_ns, size), rows_or_None)}; rows is a list of
# (ruta, tamano_bytes, fecha) or None when the file cannot be read.
_INDEX_CSV_CACHE = {}


def _norm_path(p):
    """Strip surrounding space and trailing slashes ("/" kept alone). Used
    for the displayed path and the catalog lookup: the answer shows the
    path as the user gave it, "~" is never expanded in the output."""
    p = p.strip()
    while len(p) > 1 and p.endswith("/"):
        p = p[:-1]
    return p


def _match_path(p):
    """Normalize a path for session matching: os.path.expanduser, then
    os.path.normpath, then strip trailing slashes. Cards store cwd and
    files as absolute paths, so "~/hdd-indice" must be expanded before
    matching. Relative paths are normalized but NOT expanded against the
    cwd ("./demo" -> "demo"), keeping the previous behavior."""
    p = os.path.expanduser(p.strip())
    p = os.path.normpath(p)
    while len(p) > 1 and p.endswith("/"):
        p = p[:-1]
    return p


def _relative_match_path(path):
    """For a path argument that does NOT start with "/" or "~": the
    normalized relative form ("./a//b" -> "a/b"), else None. The session
    workspace does not reach the server (the launcher fixes the process
    cwd to the repo and no workspace env var is passed), so a relative
    path is never resolved against a workspace; it matches sessions by
    SUFFIX instead (_sessions_under_path, rel)."""
    s = path.strip()
    if s.startswith("/") or s.startswith("~"):
        return None
    p = os.path.normpath(s)
    while len(p) > 1 and p.endswith("/"):
        p = p[:-1]
    return p


def _inside(p, root):
    """True when p is root itself or lives under it (component-wise)."""
    return p == root or p.startswith(root + "/")


def _human_bytes(n):
    n = float(n)
    for unit in ("B", "KB", "MB", "GB"):
        if abs(n) < 1024.0:
            return ("%d %s" % (n, unit)) if unit == "B" else ("%.1f %s" % (n, unit))
        n /= 1024.0
    return "%.1f TB" % n


def _index_csv_rows(csv_path):
    """Lazily load the hdd-indice catalog CSV; cached until its mtime (or
    size) changes. Returns [(ruta, tamano_bytes, fecha)], or None when the
    file is missing or unreadable (the caller reports it is unavailable)."""
    try:
        st = os.stat(csv_path)
    except OSError:
        return None
    key = (st.st_mtime_ns, st.st_size)
    hit = _INDEX_CSV_CACHE.get(csv_path)
    if hit is not None and hit[0] == key:
        return hit[1]
    rows = None
    try:
        with open(csv_path, newline="", encoding="utf-8-sig") as fh:
            rows = []
            for row in csv.DictReader(fh):
                ruta = (row.get("ruta") or "").strip()
                if not ruta:
                    continue
                try:
                    tam = int(row.get("tamano_bytes") or 0)
                except ValueError:
                    tam = 0
                rows.append((ruta, tam, (row.get("fecha") or "").strip()))
    except (OSError, UnicodeDecodeError, csv.Error):
        rows = None
    _INDEX_CSV_CACHE[csv_path] = (key, rows)
    return rows


def _wrote_or_committed(p, files_json, file_classes_json, n_writes,
                        n_commits, cwd):
    """Path-mode "wrote/committed" signal for one session inside p.

    cards.files mixes written and read-only paths (extract.py renders both
    into one list), so the flag is NOT derived from files alone. cards also
    stores file_classes, one operation per entry of files ("write" or
    "read"), plus n_writes (write/edit tool calls) and commit_hashes
    (n_commits). "yes" only when:
      a) a file the session wrote or edited (class "write") is inside p, or
      b) the card has commit hashes AND its cwd is inside p: commit_hashes
         is a regex over tool results and can quote hashes of OTHER
         sessions (a library_open outline showing "[branch <sha>]"), so a
         hash only counts when the session worked inside p, or
      c) the card carries no per-file classes (older cards: it cannot tell
         writes from reads). Best available signal: n_writes > 0.
    When file_classes accounts for every write (count == n_writes) and no
    write is inside p, the answer is "no" even if the cwd is inside p."""
    if (n_commits or 0) > 0 and _inside(cwd or "", p):
        return True                                    # (b)
    try:
        fc = json.loads(file_classes_json) if file_classes_json else []
    except (ValueError, TypeError):
        fc = []
    if isinstance(fc, list) and fc:
        try:
            fl = json.loads(files_json) if files_json else []
        except (ValueError, TypeError):
            fl = []
        if isinstance(fl, list):
            for i in range(min(len(fl), len(fc))):
                if (fc[i] == "write" and isinstance(fl[i], str)
                        and _inside(fl[i], p)):
                    return True                        # (a)
            if sum(1 for x in fc if x == "write") == (n_writes or 0):
                return False   # every write is accounted for, none inside p
            # classes present but truncated (files is capped at MAX_FILES):
            # fall through to the best available signal
    return (n_writes or 0) > 0                         # (c)


# Command tokenizing for path membership (see _command_tokens): split on
# whitespace and shell separators (; | && > <), then strip quotes and a
# leading NAME= assignment from each token.
_CMD_SPLIT_RE = re.compile(r"[\s;|&<>]+")
_CMD_ASSIGN_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*=(.*)$")


def _command_tokens(cmd, cwd):
    """Yield the path tokens of one bash command: split on whitespace and
    shell separators, strip quotes and a leading NAME= assignment, expand a
    leading ~ (os.path.expanduser), and resolve relative tokens against the
    card's cwd (a token that stays relative with no cwd is yielded as-is)."""
    for tok in _CMD_SPLIT_RE.split(cmd):
        if not tok:
            continue
        tok = tok.replace("'", "").replace('"', "")
        m = _CMD_ASSIGN_RE.match(tok)
        if m:
            tok = m.group(1)
        if not tok:
            continue
        if tok.startswith("~"):
            tok = os.path.expanduser(tok)
        if not tok.startswith("/") and cwd:
            tok = os.path.join(cwd, tok)
        yield tok


def _command_path_inside(p, cwd, columns):
    """True when one of a card's stored commands carries a path token
    inside p (component-wise, like files). `columns` are the card's JSON
    command lists as stored: bash_commands (the salience display list) and
    familiar_terms (the lossless store, which keeps commands the display
    list drops, e.g. retrieval segments); each entry is one command and is
    tokenized by _command_tokens."""
    for col in columns:
        if not col:
            continue
        try:
            items = json.loads(col)
        except (ValueError, TypeError):
            items = []
        if not isinstance(items, list):
            continue
        for item in items:
            if not isinstance(item, str):
                continue
            for tok in _command_tokens(item, cwd):
                if _inside(tok, p):
                    return True
    return False


def _command_suffix_tokens(rel, cwd, columns):
    """The path tokens of a card's commands (same columns and tokenizing as
    _command_path_inside) that end with "/"+rel. Used for a RELATIVE path
    argument: each returned token is a full path that can belong to any
    repo checkout holding that relative path."""
    suf = "/" + rel
    out = []
    for col in columns:
        if not col:
            continue
        try:
            items = json.loads(col)
        except (ValueError, TypeError):
            items = []
        if not isinstance(items, list):
            continue
        for item in items:
            if not isinstance(item, str):
                continue
            for tok in _command_tokens(item, cwd):
                if tok.endswith(suf) and tok not in out:
                    out.append(tok)
    return out


def _sessions_under_path(con, p, rel=None):
    """Cards whose cwd or any touched file is inside p, most recent first
    (end, falling back to start). A card also counts when one of its bash
    commands carries a path token inside p; such hits are marked via
    "command" in the session line. The SQL LIKE prefilter only narrows the
    scan (command columns also match the ~ form of p, as the home-relative
    substring of p); every row is verified in Python (cwd component-wise,
    files as a JSON list, command tokens via _command_path_inside), so LIKE
    wildcards in p never leak into the results. Each hit carries the
    wrote/committed flag from _wrote_or_committed.

    rel: the normalized form of p when the path argument was RELATIVE
    (else None). A relative path is never resolved against a workspace
    (none reaches the server), so after the checks above a card also
    matches by SUFFIX: one of its file paths, or one of its command path
    tokens, ends with "/" + rel. Such hits are marked via "suffix" and
    carry the full matched path(s) — several repos can hold the same
    relative path. The substring prefilter above already fetches those
    rows (a suffix is a substring), so no SQL change is needed."""
    like_esc = p.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
    sql = ("SELECT c.id, c.start, c.end, c.cwd, c.files, c.file_classes,"
           " c.n_writes, c.n_commits, c.bash_commands, c.familiar_terms,"
           " s.tema"
           " FROM cards c LEFT JOIN session_summary s ON s.card_id = c.id"
           " WHERE c.cwd = ? OR c.cwd LIKE ? ESCAPE '\\' OR c.files LIKE ?"
           " ESCAPE '\\' OR c.bash_commands LIKE ? ESCAPE '\\' OR"
           " c.familiar_terms LIKE ? ESCAPE '\\'")
    params = [p, like_esc + "/%", "%" + like_esc + "%",
              "%" + like_esc + "%", "%" + like_esc + "%"]
    # Commands often write p with a leading ~ ("~/X/..."); the prefilter
    # also matches p's home-relative substring so those rows are fetched
    # (Python verification still decides membership).
    home = os.path.expanduser("~")
    if p != home and p.startswith(home + "/"):
        rel = p[len(home) + 1:]
        rel_esc = rel.replace("\\", "\\\\").replace("%", "\\%")\
                     .replace("_", "\\_")
        sql += (" OR c.bash_commands LIKE ? ESCAPE '\\' OR"
                " c.familiar_terms LIKE ? ESCAPE '\\'")
        params += ["%" + rel_esc + "%", "%" + rel_esc + "%"]
    sql += " ORDER BY COALESCE(c.end, c.start) DESC, c.id"
    rows = con.execute(sql, params).fetchall()
    out = []
    for (sid, start, end, cwd, files, file_classes,
         n_writes, n_commits, bash_commands, familiar_terms, tema) in rows:
        hit = _inside(cwd or "", p)
        if not hit and files:
            try:
                fl = json.loads(files)
            except (ValueError, TypeError):
                fl = []
            hit = isinstance(fl, list) and any(
                isinstance(f, str) and _inside(f, p) for f in fl)
        via = None
        if not hit and _command_path_inside(
                p, cwd, (bash_commands, familiar_terms)):
            hit = True
            via = "command"
        matched = None
        if not hit and rel:
            # Relative path, no prefix hit: match by SUFFIX. A file path or
            # a command path token ending with "/" + rel makes the session
            # match; the full matched path(s) travel with the hit because
            # several repos can hold the same relative path. Files first,
            # then commands (same order as the checks above).
            suf = "/" + rel
            if files:
                try:
                    fl = json.loads(files)
                except (ValueError, TypeError):
                    fl = []
                if isinstance(fl, list):
                    matched = list(dict.fromkeys(
                        f for f in fl
                        if isinstance(f, str) and f.endswith(suf)))
            if not matched:
                matched = _command_suffix_tokens(
                    rel, cwd, (bash_commands, familiar_terms))
            if matched:
                hit = True
                via = "suffix"
        if hit:
            # The wrote/committed flag is measured against the matched
            # absolute path when the hit came from a suffix match.
            wrote_p = matched[0] if matched else p
            wrote = _wrote_or_committed(wrote_p, files, file_classes,
                                        n_writes, n_commits, cwd)
            out.append((sid, start, end, tema, wrote, via, matched))
    return out


def _catalog_lookup(rows, p):
    """Look p up in the catalog rows. The catalog stores paths relative to
    its root, so an absolute path is also tried as any component-suffix of
    itself ("/disk-root/X" matches the catalog's "X"); longest suffix wins.

    Returns one of:
      {"kind": "folder", "root": r, "n": n, "bytes": b, "newest": d}
      {"kind": "file", "ruta": r, "tam": b, "fecha": d}
      {"kind": "same_name", "entries": [...], "total": n}  (may have moved)
      {"kind": "not_found"}
    """
    parts = p.split("/")
    candidates = []
    for i in range(len(parts)):  # longest first: p itself, then suffixes
        cand = "/".join(parts[i:])
        if cand:
            candidates.append(cand)
    for r in candidates:
        pre = r + "/"
        n = 0
        total = 0
        newest = ""
        file_row = None
        is_folder = False
        for ruta, tam, fecha in rows:
            if ruta == r:
                if file_row is None:
                    file_row = (ruta, tam, fecha)
            elif ruta.startswith(pre):
                is_folder = True
                n += 1
                total += tam
                if fecha and fecha > newest:
                    newest = fecha
        if is_folder:
            return {"kind": "folder", "root": r, "n": n, "bytes": total,
                    "newest": newest}
        if file_row is not None:
            return {"kind": "file", "ruta": file_row[0], "tam": file_row[1],
                    "fecha": file_row[2]}
    # Not in the catalog: it may have moved. Up to PATH_MAX_SAME_NAME
    # entries sharing the file or folder name.
    base = p.rsplit("/", 1)[-1]
    matches = [(ruta, tam, fecha) for ruta, tam, fecha in rows
               if ruta.rsplit("/", 1)[-1] == base]
    if not matches:
        return {"kind": "not_found"}
    return {"kind": "same_name", "entries": matches[:PATH_MAX_SAME_NAME],
            "total": len(matches)}


def _session_line(sid, start, end, tema, wrote, via=None, matched=None):
    """One path-mode session line: local date, tema (clipped), the
    wrote/committed flag and the session id. via="command" marks a hit
    whose path token came from a bash command (not from cwd/files).
    via="suffix" marks a RELATIVE-path hit (no prefix match: a stored path
    ends with "/" + the relative path); the full matched path(s) follow
    the marker, since several repos can hold the same relative path."""
    date = search.local_date(start or end) or "?"
    title = clip(tema or "", PATH_TITLE_CHARS)
    if not title:
        title = "(no title)"
    line = "- %s  %s  wrote/committed: %s  %s" % (
        date, title, "yes" if wrote else "no", sid)
    if via:
        line += "  via: %s" % via
        if via == "suffix" and matched:
            line += "  " + "  ".join(matched)
    return line


def _path_report(p, sessions, rel=None):
    """Render the path answer: sessions first, then the disk index part.
    Session dates are the LOCAL date of the UTC card stamp (the zone is
    named once per answer, in the trailer of _library_search_path). rel:
    the normalized form of p when the path argument was RELATIVE (else
    None) — a "none" answer for a relative path names the forms tried."""
    lines = []
    if not sessions:
        if rel:
            lines.append(
                "Sessions in %s: none — the path is RELATIVE and the session "
                "workspace does not reach the server, so it was not resolved "
                "against one. Tried: prefix (cwd/files/command tokens inside "
                "%r) and suffix (stored paths ending in /%s)." % (p, p, rel))
        else:
            lines.append("Sessions in %s: none" % p)
    else:
        shown = sessions[:PATH_MAX_SESSIONS]
        head = "Sessions in %s (%d" % (p, len(sessions))
        if len(sessions) > PATH_MAX_SESSIONS:
            head += ", showing %d" % PATH_MAX_SESSIONS
        lines.append(head + "):")
        for sid, start, end, tema, wrote, via, matched in shown:
            lines.append(_session_line(sid, start, end, tema, wrote, via,
                                       matched))
    # Disk index part: sessions alone + one line when unavailable.
    csv_path = os.environ.get(INDEX_CSV_ENV)
    if not csv_path:
        lines.append("Disk index not available: %s is not set." % INDEX_CSV_ENV)
        return lines
    rows = _index_csv_rows(csv_path)
    if rows is None:
        lines.append("Disk index not available: %s cannot be read." % csv_path)
        return lines
    res = _catalog_lookup(rows, p)
    if res["kind"] == "folder":
        where = "" if res["root"] == p else " (as %r in the catalog)" % res["root"]
        lines.append("Disk index: %s is a folder%s: %d files, %s, newest %s."
                     % (p, where, res["n"], _human_bytes(res["bytes"]),
                        res["newest"] or "?"))
    elif res["kind"] == "file":
        lines.append("Disk index: %s is a file in the catalog: %s, %s."
                     % (p, _human_bytes(res["tam"]), res["fecha"] or "?"))
    elif res["kind"] == "same_name":
        lines.append("Disk index: %s is not in the catalog; %d same-name "
                     "entr%s (it may have moved):"
                     % (p, res["total"], "" if res["total"] == 1 else "ies"))
        for ruta, tam, fecha in res["entries"]:
            lines.append("- %s  %s  %s" % (ruta, _human_bytes(tam),
                                           fecha or "?"))
    else:
        lines.append("Disk index: %s is not in the catalog." % p)
    return lines


def _library_search_path(db, path):
    display = _norm_path(path)   # shown in the answer, as the user gave it
    p = _match_path(path)        # expanded/normalized for the sessions query
    rel = _relative_match_path(path)  # relative form: suffix matching
    # Same freshness contract as query mode: refresh first, never fail the
    # search over a refresh failure (skipped in read-only mode).
    if not READONLY:
        try:
            refresh.refresh(DB_PATH)
        except Exception as exc:
            log("refresh failed, searching stale index: %s" % exc)
    t0 = time.monotonic()
    con = db.con()
    sessions = _sessions_under_path(con, p, rel)
    # Rule A: in_progress=1 sessions are left out of path-mode answers
    # too, before the report and the only_ids (in_progress=2, rule C, is
    # searchable: its card covers only the compacted-away part).
    excluded = search.in_progress_sids(con)
    sessions = [s for s in sessions if s[0] not in excluded]
    # Access recorded for the returned sessions (same --touch contract as
    # query mode); skipped in read-only mode (it would write).
    if sessions and not READONLY:
        now = datetime.datetime.now(datetime.timezone.utc)
        for sid, _start, _end, _tema, _wrote, _via, _matched in sessions[:PATH_MAX_SESSIONS]:
            con.execute(
                "UPDATE cards SET access_count = access_count + 1, "
                "last_accessed = ? WHERE id = ?",
                (now.strftime("%Y-%m-%dT%H:%M:%S"), sid))
        con.commit()
    lines = _path_report(display, sessions, rel)
    ms = (time.monotonic() - t0) * 1000
    # The zone is named once per answer (trailer), never per session line.
    zone = ", %s" % search.zone_note() if sessions else ""
    return tool_ok("\n".join(lines) + "\n[path: %s, %d sessions, %.1f ms%s]"
                   % (display, len(sessions), ms, zone))


def _library_search_path_query(db, query, project, path):
    """Path + query: the path's sessions ranked by the query.

    The session ids path mode would return for the path
    (_sessions_under_path) are the ONLY candidates of the normal query
    search (search.search_with_fallback — same AND / and+or / OR rules,
    restricted via only_ids; ranking, coverage and weights unchanged):
    its result lines come first (search order, clipped and capped as in
    query mode; access recorded for the [card] hits, same --touch
    contract), then the remaining path sessions — the ones the search did
    not return — in the path-mode order, under the separator line
    "other sessions in <path>:". When the restricted search returns
    nothing, the answer is exactly the path-only answer plus one line
    "query matched none of these sessions" (delegated to
    _library_search_path so the path-only output cannot drift).
    """
    display = _norm_path(path)   # shown in the answer, as the user gave it
    p = _match_path(path)        # expanded/normalized for the sessions query
    rel = _relative_match_path(path)  # relative form: suffix matching
    # Same freshness contract as both modes: refresh first, never fail the
    # search over a refresh failure (skipped in read-only mode).
    if not READONLY:
        try:
            refresh.refresh(DB_PATH)
        except Exception as exc:
            log("refresh failed, searching stale index: %s" % exc)
    t0 = time.monotonic()
    con = db.con()
    sessions = _sessions_under_path(con, p, rel)
    # Rule A: in_progress=1 sessions are left out before the restricted
    # search and the "other sessions" list (in_progress=2, rule C, is
    # searchable).
    excluded = search.in_progress_sids(con)
    sessions = [s for s in sessions if s[0] not in excluded]
    words = query.split()
    now = datetime.datetime.now(datetime.timezone.utc)
    only_ids = set(sid for sid, _start, _end, _tema, _wrote, _via, _matched
                   in sessions)
    lines, seen, card_hits, mode = search.search_with_fallback(
        con, words, project, now, max_lines=None,
        snippet_chars=SEARCH_SNIPPET_CHARS, only_ids=only_ids)
    if not lines:
        # Nothing matched: exactly the path-only answer plus one line,
        # inserted before its trailer (the path-only answer, trailer
        # included, is built by the path-only code).
        res = _library_search_path(db, path)
        body, trailer = res["content"][0]["text"].rsplit("\n", 1)
        return tool_ok(body + "\nquery matched none of these sessions\n"
                       + trailer)
    # Matched: access recorded for the returned [card] hits (same
    # --touch contract as query mode); skipped in read-only mode.
    if card_hits and not READONLY:
        for sid in card_hits:
            con.execute(
                "UPDATE cards SET access_count = access_count + 1, "
                "last_accessed = ? WHERE id = ?",
                (now.strftime("%Y-%m-%dT%H:%M:%S"), sid),
            )
        con.commit()
    n_results = len(lines)
    shown = [_clip_card(l) for l in lines[:SEARCH_MAX_CARDS]]
    omitted = n_results - len(shown)
    body = list(shown)
    # The remaining path sessions (the search returned nothing for them),
    # in the path-mode order, as path-mode session lines.
    rest = [s for s in sessions if s[0] not in seen]
    if rest:
        body.append("other sessions in %s:" % display)
        for sid, start, end, tema, wrote, via, matched in rest:
            body.append(_session_line(sid, start, end, tema, wrote, via,
                                      matched))
    ms = (time.monotonic() - t0) * 1000
    # Header mode: path+query. The zone is named once per answer (trailer).
    trailer = ("[path+query: %s, %d results, %d bytes, %.1f ms, project: %s,"
               " mode: %s, %s]" % (
                   display, n_results,
                   sum(len(l.encode("utf-8")) for l in shown) + len(shown) - 1,
                   ms, project or "-", mode, search.zone_note()))
    if omitted:
        trailer += " (%d card%s not shown)" % (
            omitted, "" if omitted == 1 else "s")
    return tool_ok("\n".join(body) + "\n" + trailer)


# ---------------------------------------------------------------- open

def decode_session(path, cache):
    """Decode one session log; LRU cache of the last 8 decoded sessions.

    The decoder is picked by where the log comes from, not by the
    extension (piece B2): zstd session logs (extract.is_zstd_log) and the
    plain dsh-rs logs (a session.v4.jsonl under the dsh-rs root — same
    events as dsh) go through parse_events; the remaining plain ".jsonl"
    files are the Claude Code logs behind the claude-code-<stem> cards,
    read as UTF-8 text and parsed with parse_cc_events, which returns the
    same event shapes as parse_events."""
    st = os.stat(path)
    key = (st.st_dev, st.st_ino, st.st_mtime_ns)
    if key in cache:
        cache.move_to_end(key)
        return cache[key]
    if extract.is_zstd_log(path):
        proc = subprocess.run(
            ["zstd", "-dc", path], stdout=subprocess.PIPE, stderr=subprocess.PIPE
        )
        if proc.returncode != 0:
            raise RuntimeError(
                "zstd exit %d: %s"
                % (proc.returncode, proc.stderr.decode("utf-8", "replace")[:200])
            )
        events = parse_events(proc.stdout.decode("utf-8", "replace"))
    else:
        with open(path, "r", encoding="utf-8", errors="replace") as f:
            text = f.read()
        if extract._is_inside(path, extract.dsh_rs_root()):
            events = parse_events(text)
        else:
            events = parse_cc_events(text)
    cache[key] = events
    cache.move_to_end(key)
    while len(cache) > 8:
        cache.popitem(last=False)
    return events


def parse_events(text):
    events = []
    calls = {}
    for line in text.splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            ev = json.loads(line)
        except Exception:
            continue
        if not isinstance(ev, dict):
            continue
        t = ev.get("type")
        data = ev.get("data") if isinstance(ev.get("data"), dict) else {}
        seq = ev.get("seq")
        if t == "user/message":
            events.append({"kind": "user", "seq": seq,
                           "text": extract.text_of(data.get("content"))})
        elif t == "assistant/message":
            m = data.get("message") if isinstance(data.get("message"), dict) else {}
            text = extract.visible_text(m)
            # skip messages with no visible text: never render an empty
            # "[model said — verify]" block (reasoning-only / tool-call-only
            # messages carry no user-visible content)
            if text.strip():
                events.append({"kind": "assistant", "seq": seq, "text": text})
        elif t == "tool/call":
            name = data.get("name") or ""
            args = extract.args_of(ev)
            cmd = str(args.get("command", "")) if name == "bash" else json.dumps(
                args, ensure_ascii=False
            )
            m = data.get("message") if isinstance(data.get("message"), dict) else {}
            cid = m.get("toolCallId")
            if cid is None:
                cid = data.get("callId")
            e = {"kind": "tool", "seq": seq, "name": name, "cmd": cmd,
                 "result": "", "is_error": False}
            events.append(e)
            if cid is not None:
                calls[str(cid)] = e
        elif t == "tool/result":
            m = data.get("message") if isinstance(data.get("message"), dict) else {}
            cid = m.get("toolCallId")
            if cid is None:
                cid = data.get("callId")
            e = calls.get(str(cid)) if cid is not None else None
            if e is not None:
                e["result"] = extract.text_of(m.get("content"))
                e["is_error"] = m.get("isError") is True
    return events


def parse_cc_events(text):
    """Parse a plain Claude Code session log (.jsonl) into the SAME event
    shapes parse_events returns, with seq = the 1-based line number.

    Log format (extract_cc): every line is a JSON object with a top-level
    "type"; only "user" and "assistant" lines matter, every other type is
    bookkeeping and is skipped. A "user" line is a real prompt when
    extract_cc._user_line_kind says "human" (pasted-content wrapper tags
    stripped), or a tool result when it carries "tool_result" blocks (they
    fill the matching tool_use event); a "assistant" line carries "text",
    "thinking" and "tool_use" blocks: the joined text blocks become one
    assistant event (only when non-empty, the parse_events rule), each
    tool_use block a tool event (Bash -> name "bash" + input.command, other
    tools json.dumps of their input). "thinking" blocks are never rendered."""
    events = []
    calls = {}  # tool_use id -> tool event awaiting its result
    for n, line in enumerate(text.splitlines(), 1):
        line = line.strip()
        if not line:
            continue
        try:
            ev = json.loads(line)
        except Exception:
            continue
        if not isinstance(ev, dict):
            continue
        t = ev.get("type")
        m = ev.get("message") if isinstance(ev.get("message"), dict) else {}
        content = m.get("content")
        if t == "user":
            kind = extract_cc._user_line_kind(ev)
            if kind == "human":
                events.append({"kind": "user", "seq": n,
                               "text": extract_cc.strip_paste_wrappers(
                                   extract.text_of(content))})
            elif kind == "tool_result":
                if isinstance(content, list):
                    for b in content:
                        if not isinstance(b, dict) or b.get("type") != "tool_result":
                            continue
                        e = calls.get(str(b.get("tool_use_id")))
                        if e is not None:
                            e["result"] = extract.text_of(b.get("content"))
                            e["is_error"] = b.get("is_error") is True
        elif t == "assistant":
            # visible text first (the joined "text" blocks), then the
            # tool_use blocks: an assistant line with text + tool calls
            # renders text before the observed call, like the log reads
            text = extract.visible_text(m)
            if text.strip():
                events.append({"kind": "assistant", "seq": n, "text": text})
            if isinstance(content, list):
                for b in content:
                    if not isinstance(b, dict) or b.get("type") != "tool_use":
                        continue  # "thinking" blocks and anything else: never shown
                    name = b.get("name")
                    inp = b.get("input") if isinstance(b.get("input"), dict) else {}
                    if name == "Bash":
                        cmd = inp.get("command")
                        cmd = cmd if isinstance(cmd, str) else ""
                    else:
                        cmd = json.dumps(inp, ensure_ascii=False)
                    e = {"kind": "tool", "seq": n,
                         "name": "bash" if name == "Bash" else name,
                         "cmd": cmd, "result": "", "is_error": False}
                    events.append(e)
                    tid = b.get("id")
                    if tid is not None:
                        calls[str(tid)] = e
    return events


def event_class(e):
    if e["kind"] != "tool":
        return "other"
    if e["is_error"]:
        return "error"
    if e["name"] == "bash":
        if any(mk in e["cmd"] for mk in extract.COMMIT_MARKERS):
            return "commit"
        if any(mk in e["cmd"] for mk in extract.TEST_MARKERS):
            return "test"
        if any(mk in e["cmd"] for mk in extract.WRITE_MARKERS):
            return "write"
        return "other"
    if e["name"] in extract.WRITE_TOOLS:
        return "write"
    if e["name"] in extract.FILE_TOOLS:
        return "read"
    return "other"


def _is_harness_user(e):
    """Harness text, never shown as [user] (outline fix 2 step 2): user
    messages whose text starts with a harness prefix after stripping
    leading whitespace (extract.HARNESS_PREFIXES, the single list — the
    harness injects them, the user did not type them)."""
    return extract.starts_with_harness_prefix(e.get("text", ""))


def render_event(e):
    # Every block starts with its event seq number.
    tag = "[%s] " % e["seq"] if e.get("seq") is not None else ""
    cls = event_class(e)
    if e["kind"] == "user":
        return [tag + "[user] " + clip(e["text"], MSG_CHARS)]
    if e["kind"] == "assistant":
        return [tag + "[model said \u2014 verify] " + clip(e["text"], MSG_CHARS)]
    err = " (error)" if e["is_error"] else ""
    out = [tag + "[observed] %s [%s]: %s%s" % (e["name"], cls, clip(e["cmd"], TOOL_CALL_CHARS), err)]
    if e["result"]:
        out.append("[observed] result: " + clip(e["result"], RESULT_CHARS))
    return out


def _outcome(result):
    """Outcome text for a tool-call landmark line (phase 4 fix 2 step 2):
    the first non-empty result line containing a digit or one of
    OUTCOME_KEYWORDS (case-insensitive), clipped to OUTCOME_CHARS; None
    when no line qualifies. Callers use "error" directly for isError."""
    if not result:
        return None
    for line in result.split("\n"):
        line = line.strip()
        if not line:
            continue
        low = line.lower()
        if any(ch.isdigit() for ch in line) or any(k in low for k in OUTCOME_KEYWORDS):
            return line[:OUTCOME_CHARS]
    return None


def _test_outcome(result):
    """Outcome for a test-run landmark (phase 4 close-out STEP 3): first
    match wins - 1) a line containing "test result:"; 2) a line matching
    "\\d+ passed"; 3) a line containing "FAILED"; 4) the old rule, a line
    containing "passed", "failed", "test result" or "ok"
    (case-insensitive). Clipped to OUTCOME_CHARS (<= 60 chars); None when
    no line qualifies."""
    if not result:
        return None
    lines = [l.strip() for l in result.split("\n") if l.strip()]
    for l in lines:
        if "test result:" in l:
            return l[:OUTCOME_CHARS]
    for l in lines:
        if _TEST_PASSED_RE.search(l):
            return l[:OUTCOME_CHARS]
    for l in lines:
        if "FAILED" in l:
            return l[:OUTCOME_CHARS]
    for l in lines:
        if any(k in l.lower() for k in TEST_OUTCOME_KEYWORDS):
            return l[:OUTCOME_CHARS]
    return None


def _outline_landmarks(events):
    """Landmark events in session order: user messages and tool calls of
    class write/commit/test/error that carry an outcome. Returns (event,
    tag, text): user text clipped to OUTLINE_USER_CHARS; tool text is
    "name [cls]: cmd -> outcome" with the cmd clipped so the whole line
    stays within OUTLINE_LINE_CHARS (never the outcome). Tool events
    without an outcome are not landmarks. User messages that are harness
    text (harness prefix, outline fix 2) are not landmarks."""
    out = []
    for e in events:
        if e["kind"] == "user":
            if _is_harness_user(e):
                continue
            # clip appends an ellipsis, so clip to n-1 to stay <= n chars
            out.append((e, "user", clip(e["text"], OUTLINE_USER_CHARS - 1)))
        elif e["kind"] == "tool":
            cls = event_class(e)
            if cls in ("write", "commit", "error", "test"):
                if cls == "error":
                    out_txt = "error"
                elif cls == "test":
                    out_txt = _test_outcome(e.get("result") or "")
                else:
                    out_txt = _outcome(e.get("result") or "")
                if out_txt:
                    base = "%s [%s]: %s" % (e["name"], cls, e["cmd"])
                    room = max(10, OUTLINE_LINE_CHARS - 4 - len(out_txt))
                    out.append((e, "observed", clip(base, room) + " \u2192 " + out_txt))
    return out


def _outline_text(events, header, cap, sid):
    """Coarse-to-fine outline (outline fix 2): header, then the last 3
    user messages, then the first user message, then tool landmark lines
    by class (error > commit > test > write, ties -> later in session,
    since later results are closer to the end state), each with its
    outcome; all rendered in session order until the cap is met. The
    omitted lines are counted per kind (user / tool) in the note."""
    lands = _outline_landmarks(events)
    lines = ["[%s] [%s] %s" % (e.get("seq"), tag, text) for e, tag, text in lands]

    def total(idx, note_=None):
        t = len(header) + sum(len(lines[k]) + 1 for k in idx)
        if note_:
            t += len(note_) + 1
        return t

    user_idx = [i for i, (e, tag, _) in enumerate(lands) if tag == "user"]
    tool_idx = sorted((i for i, (e, tag, _) in enumerate(lands) if tag == "observed"),
                      key=lambda i: (-CLASS_RANK[event_class(lands[i][0])], -i))
    user_set = set(user_idx)
    tool_set = set(tool_idx)

    def note_for(idx):
        omitted_u = len(user_set - idx)
        omitted_t = len(tool_set - idx)
        if omitted_u or omitted_t:
            return "[omitted %d user, %d tool line(s)]" % (omitted_u, omitted_t)
        return None
    # priority: last 3 user messages, then the first one
    must = user_idx[-3:]
    if user_idx and user_idx[0] not in must:
        must.append(user_idx[0])
    kept = []
    for i in must:
        if total(sorted(kept + [i])) <= cap:
            kept.append(i)
    # then tool landmarks by class, until the cap is met (all tool lines are
    # <= OUTLINE_LINE_CHARS, so the first line that does not fit stops the
    # run: none after it can fit either)
    for i in tool_idx:
        if total(sorted(kept + [i])) <= cap:
            kept.append(i)
        else:
            break
    kept_set = set(kept)
    kept_idx = sorted(kept)
    note = note_for(kept_set)
    # when still over the cap, drop lines in reverse priority: tool lines
    # first (lowest priority), then user fillers, last-added first
    while note and total(kept_idx, note) > cap:
        if not kept:
            note = None
            break
        kept.pop()
        kept_set = set(kept)
        kept_idx = sorted(kept)
        note = note_for(kept_set)
    out = [header] + [lines[i] for i in kept_idx]
    if note:
        out.append(note)
    # trailer: jump to the first omitted landmark in session order
    kept_set = set(kept_idx)
    for i in range(len(lands)):
        if i not in kept_set:
            trailer = _trailer_line(events, i, sid)
            if trailer is not None:
                out.append(trailer)
            break
    return out


def _char_ratio(sid):
    """Rendered chars/token for sid from data/char_ratio.json; fallback 2.5."""
    try:
        with open(CHAR_RATIO_PATH) as f:
            r = json.load(f).get(sid)
    except (OSError, ValueError):
        r = None
    if isinstance(r, (int, float)) and not isinstance(r, bool) and r > 0:
        return float(r)
    return CHAR_RATIO_FALLBACK


def _trailer_line(events, first_unshown_idx, sid):
    """Exact last line when the window is cut:
    next: from_seq=<n> (<m> events left, ~<t> tokens).
    m = events from first_unshown_idx to the end; t = their full rendered
    chars / the session's measured chars-per-token (fallback 2.5)."""
    if first_unshown_idx is None or first_unshown_idx >= len(events):
        return None
    seq = events[first_unshown_idx].get("seq")
    if seq is None:
        return None
    m = len(events) - first_unshown_idx
    chars = len("\n".join(
        l for e in events[first_unshown_idx:] for l in render_event(e)))
    t = int(math.ceil(chars / _char_ratio(sid)))
    return "next: from_seq=%s (%d events left, ~%d tokens)" % (seq, m, t)


def _budget_check(sid):
    """(spent, tokens_served_int, minutes_elapsed) for the in-memory
    per-session budget; the budget resets once the 30-min window from the
    first serve has elapsed (phase 4 fix 2 step 3)."""
    rec = _BUDGET.get(sid)
    if rec is None:
        return False, 0, 0
    now = time.time()
    if now - rec[0] > BUDGET_WINDOW_S:
        del _BUDGET[sid]
        return False, 0, 0
    return rec[1] >= BUDGET_TOKENS, int(rec[1]), int((now - rec[0]) // 60)


def _budget_add(sid, text):
    """Count len(text)/2.5 tokens toward the session budget, opening a
    fresh 30-min window when the previous one has elapsed."""
    now = time.time()
    rec = _BUDGET.get(sid)
    if rec is None or now - rec[0] > BUDGET_WINDOW_S:
        _BUDGET[sid] = [now, len(text) / 2.5]
    else:
        rec[1] += len(text) / 2.5


def _serve(sid, text):
    """Record served text against the session budget and return it."""
    _budget_add(sid, text)
    return tool_ok(text)


def library_open(db, sid, query, cache, from_seq=None, at=None):
    con = db.con()
    row = con.execute(
        "SELECT source, start, end, project, first_message FROM cards WHERE id = ?",
        (sid,),
    ).fetchone()
    if not row:
        # A dsh-rs session's card id carries the "dsh-rs-" prefix (extract
        # .DSH_RS_ID_PREFIX): the id without its prefix opens the dsh-rs
        # card when no other session has that id. The exact match above
        # wins first; when nothing matches, the error keeps the original
        # sid.
        row = con.execute(
            "SELECT source, start, end, project, first_message FROM cards WHERE id = ?",
            (extract.DSH_RS_ID_PREFIX + sid,),
        ).fetchone()
        if row:
            sid = extract.DSH_RS_ID_PREFIX + sid
    if not row:
        return tool_error("unknown session id: %s" % sid)
    source, start, end, project, first_message = row
    try:
        events = decode_session(source, cache)
    except Exception as exc:
        return tool_error("cannot decode %s: %s" % (os.path.basename(source), exc))
    if not events:
        return tool_error("session %s has no events" % sid)

    header = (
        "[card] %s  %s -> %s  project=%s  first: %s  (%s)"
        % (sid, search.local_iso(start), search.local_iso(end), project,
           clip(first_message or "", 100), search.zone_note())
    )

    # --- at="end": window ENDS at the last event, extends backwards to the
    # cap; the last user message and the last non-empty assistant text are
    # always included, and the whole output (incl. trailer) respects
    # OPEN_CHAR_CAP: when the required content does not fit, the assistant
    # text is truncated first (keep its start, marked "[…cut]"), then the
    # user message (phase 4 fix 2 step 1).
    if at == "end":
        last_user = last_assist = None
        for i, e in enumerate(events):
            if e["kind"] == "user" and not _is_harness_user(e):
                last_user = i
            elif e["kind"] == "assistant":
                last_assist = i  # parse_events drops assistant events with no visible text
        # harness user events (extract.HARNESS_PREFIXES, outline fix 2)
        # are never rendered as [user]: they cost nothing in the window
        blocks = [render_event(e)
                  if not (e["kind"] == "user" and _is_harness_user(e)) else []
                  for e in events]
        # largest tail that fits the cap: extend backward from the last
        # event while it still fits
        s0 = len(events) - 1
        total = sum(len(l) for l in blocks[s0])
        while (s0 > 0 and blocks[s0 - 1]
               and total + 1 + sum(len(l) for l in blocks[s0 - 1])
               <= OPEN_CHAR_CAP):
            total += 1 + sum(len(l) for l in blocks[s0 - 1])
            s0 -= 1
        # the required events may sit before the cap window: include them
        # (session order) even though they fall outside it
        idxs = sorted(i for i in (last_user, last_assist) if i is not None and i < s0)
        idxs += list(range(s0, len(events)))
        lines = [l for i in idxs for l in blocks[i]]
        pos = {}
        p = 0
        for i in idxs:
            pos[i] = p
            p += len(blocks[i])
        total = sum(len(l) for l in lines) + max(0, len(lines) - 1)
        shown = set(idxs)
        # harness user events are never shown: the trailer passes them even
        # when they fall before the window
        for i, e in enumerate(events):
            if e["kind"] == "user" and _is_harness_user(e):
                shown.add(i)
        first_unshown = next((i for i in range(len(events)) if i not in shown), None)
        trailer = _trailer_line(events, first_unshown, sid) \
            if first_unshown is not None else None
        if trailer:
            total += len(trailer) + 1
        if total > OPEN_CHAR_CAP:
            # the required content does not fit: truncate the assistant text
            # first (keep its start, mark "[…cut]"), then the user message
            marker = " […cut]"
            for i in (last_assist, last_user):
                if i is None or i not in pos or total <= OPEN_CHAR_CAP:
                    continue
                body = clip(events[i]["text"], MSG_CHARS)
                line = lines[pos[i]]
                keep = max(0, len(body) - (total - OPEN_CHAR_CAP) - len(marker))
                new = line[:len(line) - len(body)] + body[:keep] + marker
                total += len(new) - len(line)
                lines[pos[i]] = new
        out = lines + ([trailer] if trailer else [])
        return _serve(sid, "\n".join(out) + "\n")

    # --- from_seq: start the window at the first event with seq >= from_seq
    # and go forward (no anchor search).
    if from_seq is not None:
        spent, served, mins = _budget_check(sid)
        if spent and not query:
            return tool_ok("Budget for this session reached (~%d tokens served in %d min). Answer with what you have, or call library_open with id and query=<what you need> for one targeted window." % (served, mins))
        start = None
        for i, e in enumerate(events):
            if e.get("seq") is not None and e["seq"] >= from_seq:
                start = i
                break
        if start is None:
            return tool_error("no event with seq >= %d in %s" % (from_seq, sid))
        out = [header]
        # always include the requested start event (like the anchor), so the
        # trailer always points past it and chained from_seq calls progress
        out += render_event(events[start])
        last_shown = start
        for i in range(start + 1, len(events)):
            block = render_event(events[i])
            if len("\n".join(out + block)) > OPEN_CHAR_CAP:
                break
            out += block
            last_shown = i
        trailer = _trailer_line(events, last_shown + 1, sid)
        if trailer is not None:
            out.append(trailer)
        return _serve(sid, "\n".join(out) + "\n")

    # --- default (no query, no from_seq, no at): coarse outline (phase 4
    # fix step 2) — card header plus one line per landmark event, so the
    # caller can jump to detail with from_seq=<seq>
    if query is None or query == "":
        return _serve(sid, "\n".join(_outline_text(events, header, OUTLINE_CHAR_CAP, sid)) + "\n")

    # --- anchor search: a query narrows the window to the event that covers
    # the most query terms (coverage first, event class only breaks ties).
    # A term present in more than 50% of the session's events is common and
    # does not count towards coverage — the same idea as the search coverage
    # of commit 09343ad; when every term is common, all of them count.
    # Events with no counted term are never anchors; a full tie keeps the
    # earliest event (the old behaviour).
    terms = [w.lower() for w in (query or "").split() if w]
    hays = [(e.get("text", "") + e.get("cmd", "") + e.get("result", "")).lower()
            for e in events]
    counted = terms
    if terms:
        total = len(events)
        freq = {t: sum(1 for h in hays if t in h) for t in terms}
        counted = [t for t in terms if freq[t] * 2 <= total]
        if not counted:
            counted = terms  # every term is common: count them all
    best = None  # (index, event, coverage, rank)
    for i, e in enumerate(events):
        rank = CLASS_RANK[event_class(e)]
        cov = 0
        if terms:
            cov = sum(1 for t in counted if t in hays[i])
            if cov == 0:
                continue  # only common (or no) terms: never an anchor
        if best is None or (cov, rank) > (best[2], best[3]):
            best = (i, e, cov, rank)
    if best is None:
        return tool_error(
            "no event in %s contains any of: %s" % (sid, ", ".join(terms))
        )
    idx, anchor = best[0], best[1]

    out = [header]
    if idx > 0:
        out += render_event(events[idx - 1])
    out += render_event(anchor)
    last_shown = idx
    for i in range(idx + 1, len(events)):
        block = render_event(events[i])
        if len("\n".join(out + block)) > OPEN_CHAR_CAP:
            break
        out += block
        last_shown = i
    trailer = _trailer_line(events, last_shown + 1, sid)
    if trailer is not None:
        out.append(trailer)
    return _serve(sid, "\n".join(out) + "\n")


# ---------------------------------------------------------------- browse

BROWSE_MAX_LINES = 40       # output cap per call, header and trailer included
BROWSE_SUMMARY_CHARS = 120  # title/summary cap per card line
BROWSE_CLOSEST = 5          # closest names offered for an unknown node


def _browse_tree(con):
    """Load the stored tree: (nodes, children, cards_by_node, below).

    nodes: id -> {parent, slug, title, aliases, depth, path}; children:
    id -> child ids sorted by slug; cards_by_node: id -> card ids placed
    on the node (card_node + card_merge); below: id -> cards in the node's
    subtree (own + all descendants). None when the tree tables are missing.
    """
    try:
        rows = con.execute(
            "SELECT id, parent_id, slug, title, aliases, depth FROM nodes").fetchall()
        linked = con.execute(
            "SELECT card_id, node_id FROM card_node").fetchall()
        merged = con.execute(
            "SELECT card_id, node_id FROM card_merge").fetchall()
    except sqlite3.OperationalError:
        return None
    nodes = {}
    for nid, pid, slug, title, aliases, depth in rows:
        try:
            als = json.loads(aliases) if aliases else []
        except ValueError:
            als = []
        nodes[nid] = {"parent": pid, "slug": slug, "title": title,
                      "aliases": als, "depth": depth, "path": slug}
    for nid in sorted(nodes, key=lambda i: (nodes[i]["depth"], i)):
        n = nodes[nid]
        if n["parent"] is not None:
            n["path"] = nodes[n["parent"]]["path"] + "/" + n["slug"]
    children = collections.defaultdict(list)
    for nid, n in nodes.items():
        if n["parent"] is not None:
            children[n["parent"]].append(nid)
    for lst in children.values():
        lst.sort(key=lambda i: nodes[i]["slug"])
    cards_by_node = collections.defaultdict(list)
    for cid, nid in linked + merged:
        cards_by_node[nid].append(cid)
    below = {nid: len(cards_by_node.get(nid, ())) for nid in nodes}
    for nid in sorted(nodes, key=lambda i: -nodes[i]["depth"]):
        p = nodes[nid]["parent"]
        if p is not None:
            below[p] += below[nid]
    return nodes, children, cards_by_node, below


def _node_matches(n, word):
    low = word.strip().lower()
    return (low == n["slug"] or low == n["title"].lower()
            or any(low == a.lower() for a in n["aliases"]))


def _resolve_node(nodes, children, arg):
    """(node_id, message). message is set when arg is ambiguous or a path
    segment does not resolve; (None, None) means the name is unknown."""
    segs = [s for s in arg.split("/") if s]
    if not segs:
        return None, "empty node"
    root = next((i for i, n in nodes.items() if n["parent"] is None), None)
    if root is None:
        return None, "no root node in the stored tree"
    if len(segs) > 1 or "/" in arg:
        cur = root
        for seg in segs:
            match = [c for c in children.get(cur, ())
                     if _node_matches(nodes[c], seg)]
            if not match:
                return None, "no node '%s' under %s" % (seg, nodes[cur]["path"])
            if len(match) > 1:
                return None, "ambiguous '%s': %s (give the full path)" % (
                    seg, ", ".join(nodes[c]["path"] for c in match))
            cur = match[0]
        return cur, None
    match = [i for i, n in nodes.items() if _node_matches(n, arg)]
    if not match:
        return None, None
    if len(match) > 1:
        return None, "ambiguous '%s': %s (give the full path)" % (
            arg, ", ".join(nodes[i]["path"]
                           for i in sorted(match, key=lambda i: nodes[i]["path"])))
    return match[0], None


def _closest_nodes(nodes, arg):
    """k node titles by simple string similarity (SequenceMatcher ratio)
    against slug, title and aliases; best ratio per node."""
    low = arg.strip().lower()
    scored = []
    for nid, n in nodes.items():
        cands = [n["slug"], n["title"]] + list(n["aliases"])
        best = max(difflib.SequenceMatcher(None, low, c.lower()).ratio()
                   for c in cands)
        scored.append((-best, n["path"], nid))
    scored.sort()
    return [nodes[nid]["title"] for _b, _p, nid in scored[:BROWSE_CLOSEST]]


def _browse_card_info(con, card_ids):
    """card_id -> [start, title/summary] for the listed cards; summary is
    session_summary tema + que_se_hizo, falling back to first_message."""
    info = {}
    if not card_ids:
        return info
    q = ",".join("?" * len(card_ids))
    for cid, start, fm in con.execute(
            "SELECT id, start, first_message FROM cards WHERE id IN (%s)" % q,
            card_ids):
        info[cid] = [start or "", fm or ""]
    for cid, tema, hizo in con.execute(
            "SELECT card_id, tema, que_se_hizo FROM session_summary "
            "WHERE card_id IN (%s)" % q, card_ids):
        if cid in info:
            info[cid][1] = tema if not hizo else "%s — %s" % (tema, hizo)
    return info


def _browse_child_line(nodes, children, below, nid):
    n = nodes[nid]
    return "- %s [%s] — %d cards, %d children" % (
        n["title"], n["slug"], below[nid], len(children.get(nid, ())))


def library_browse(db, node):
    """Browse the stored session tree. Read-only: pure SELECTs, never
    writes access counters, never triggers a refresh."""
    con = db.con()
    tree = _browse_tree(con)
    if tree is None:
        return tool_error("no stored tree (nodes table missing)")
    nodes, children, cards_by_node, below = tree
    if node is None:
        root = next((i for i, n in nodes.items() if n["parent"] is None), None)
        if root is None:
            return tool_error("no root node in the stored tree")
        kids = children.get(root, ())
        header = "Top-level nodes under %s (%d):" % (nodes[root]["title"], len(kids))
        listing = [_browse_child_line(nodes, children, below, c) for c in kids]
    else:
        if not node.strip():
            return tool_error("empty node")
        nid, msg = _resolve_node(nodes, children, node)
        if nid is None:
            if msg is not None:
                return tool_ok(msg)
            return tool_ok(
                "unknown node: %r\nclosest: %s\n"
                "call library_browse() with no node to list top-level nodes"
                % (node, ", ".join(_closest_nodes(nodes, node))))
        n = nodes[nid]
        kids = children.get(nid, ())
        if kids:
            header = "%s (%s) — %d cards below, %d children:" % (
                n["title"], n["path"], below[nid], len(kids))
            listing = [_browse_child_line(nodes, children, below, c) for c in kids]
        else:
            cards = cards_by_node.get(nid, ())
            info = _browse_card_info(con, cards)
            cards = sorted(cards, key=lambda c: (info[c][0] == "", info[c][0], c))
            # Card dates are the LOCAL date of the UTC stamp; the zone is
            # named once per answer here, in the header.
            note = " — %s" % search.zone_note() if cards else ""
            header = "%s (%s) — leaf, %d cards%s:" % (
                n["title"], n["path"], len(cards), note)
            listing = ["%s  %s  %s" % (
                c, search.local_date(info[c][0]) or "-",
                # clip(x, n-1): the ellipsis keeps the total at <= n chars
                clip(info[c][1] or "(sin resumen)", BROWSE_SUMMARY_CHARS - 1))
                for c in cards]
    room = BROWSE_MAX_LINES - 1  # the header takes one line
    shown = listing[:room]
    hidden = len(listing) - len(shown)
    if hidden:  # keep room for the trailer within the cap
        shown = listing[:room - 1]
        hidden = len(listing) - len(shown)
    out = [header] + shown
    if hidden:
        out.append("(%d hidden, %d-line cap)" % (hidden, BROWSE_MAX_LINES))
    return tool_ok("\n".join(out))


# ---------------------------------------------------------------- dispatch

def tool_ok(text):
    return {"content": [{"type": "text", "text": text}], "isError": False}


def tool_error(text):
    return {"content": [{"type": "text", "text": text}], "isError": True}


# ------------------------------------------------------- startup arbol update

def _arbol_update_python():
    """The tree venv's python (arbol_update needs numpy/yaml/
    sentence-transformers); this interpreter when there is no venv (the
    shadow trees of the tests have none)."""
    venv_py = os.path.join(ROOT, ".venv", "bin", "python")
    return venv_py if os.path.exists(venv_py) else sys.executable


def _pid_alive(pid):
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True  # exists, owned by someone else
    except OSError:
        return False
    return True


def acquire_update_lock(lock_path):
    """O_EXCL lock file holding this pid. True when acquired; None when a
    live process holds it (callers must skip, never queue). A lock whose
    pid is dead is reclaimed (crashed server)."""
    for _ in range(2):
        try:
            fd = os.open(lock_path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o644)
        except FileExistsError:
            try:
                with open(lock_path) as f:
                    pid = int(f.read().strip())
            except (OSError, ValueError):
                pid = 0
            if pid and _pid_alive(pid):
                return None
            try:
                os.unlink(lock_path)
            except OSError:
                return None
            continue
        with os.fdopen(fd, "w") as f:
            f.write(str(os.getpid()))
        return True
    return None


def release_update_lock(lock_path):
    try:
        os.unlink(lock_path)
    except OSError:
        pass


def _last_json_line(text):
    """The stats dict arbol_update prints as its last stdout line, or None."""
    for line in reversed(text.splitlines()):
        line = line.strip()
        if line.startswith("{"):
            try:
                return json.loads(line)
            except ValueError:
                continue
    return None


def _run_arbol_update(log_fn=None):
    """One background arbol_update run. Never raises: every outcome ends in
    log lines (one line per outcome, plus the start line) and the lock is
    always released. Basalt down -> the subprocess exits non-zero -> one
    'failed' line; the cards stay pending for the next start."""
    log_fn = log_fn or log
    script = os.path.join(ROOT, "src", "arbol_update.py")
    if not os.path.exists(script):
        log_fn("arbol_update: %s not found, skipping" % script)
        return
    if acquire_update_lock(ARBOL_UPDATE_LOCK) is None:
        log_fn("arbol_update: skipped, another update is already running")
        return
    t0 = time.monotonic()
    started = datetime.datetime.now().astimezone().isoformat(timespec="seconds")
    try:
        log_fn("arbol_update: start %s (limit %d cards)"
               % (started, ARBOL_UPDATE_MAX_CARDS))
        cmd = [_arbol_update_python(), script,
               "--limit", str(ARBOL_UPDATE_MAX_CARDS), "--db", DB_PATH]
        try:
            proc = subprocess.run(
                cmd, cwd=ROOT, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                text=True, timeout=ARBOL_UPDATE_TIMEOUT_S)
        except subprocess.TimeoutExpired:
            log_fn("arbol_update: failed: timed out after %ds, killed"
                   % ARBOL_UPDATE_TIMEOUT_S)
            _append_arbol_log("%s arbol_update: rc=timeout: timed out after %ds, killed"
                              % (started, ARBOL_UPDATE_TIMEOUT_S))
            return
        except OSError as exc:
            log_fn("arbol_update: failed: %s" % exc)
            _append_arbol_log("%s arbol_update: rc=error: %s" % (started, exc))
            return
        secs = time.monotonic() - t0
        if proc.returncode != 0:
            tail = [l for l in proc.stderr.splitlines() if l.strip()]
            log_fn("arbol_update: failed (rc=%d): %s"
                   % (proc.returncode, clip(tail[-1], 200) if tail else "no stderr"))
            _append_arbol_log("%s arbol_update: rc=%d: %s"
                              % (started, proc.returncode, clip(tail[-1], 200) if tail else "no stderr"))
            return
        stats = _last_json_line(proc.stdout) or {}
        processed = stats.get("linked", stats.get("new_cards", 0))
        problems = len(stats.get("integrity_problems") or [])
        review = len(stats.get("needs_review") or [])
        log_fn("arbol_update: done: %d cards in %.1fs, %d failures, %d to review"
               % (processed, secs, problems, review))
        _append_arbol_log("%s arbol_update: rc=0: linked=%d, skipped=%d"
                          % (started, processed, stats.get("skipped", 0)))
        pending = stats.get("pending")
        if isinstance(pending, int) and pending > ARBOL_UPDATE_MAX_CARDS:
            log_fn("arbol_update: WARNING: %d cards pending, full rebuild "
                   "recommended (%d processed this run)"
                   % (pending, processed))
    finally:
        release_update_lock(ARBOL_UPDATE_LOCK)


def _safe_arbol_update():
    """Thread entry point: the update must never touch the server."""
    try:
        _run_arbol_update()
    except Exception as exc:
        log("arbol_update: unexpected error: %s" % exc)
        _append_arbol_log("%s arbol_update: exception: %s"
                          % (datetime.datetime.now().astimezone().isoformat(timespec="seconds"), exc))


def start_arbol_update():
    """Daemon thread, so main() keeps answering immediately. Returns the
    thread (tests join it; the server never does)."""
    t = threading.Thread(target=_safe_arbol_update, name="arbol-update",
                         daemon=True)
    t.start()
    return t


def dispatch(method, params, db, cache):
    if method == "initialize":
        requested = params.get("protocolVersion")
        version = requested if requested in SUPPORTED_VERSIONS else DEFAULT_VERSION
        instructions = (
            "Persistent memory of past sessions. Call library_search(path) "
            "when the request is about a folder or file, and library_search(query) "
            "for topics, tools or problems; call library_open(id) to read a card. "
            "Use the library tools, not MCP resources: this server exposes no resources."
        )
        if READONLY:
            instructions += " (read-only mode: access counters are not updated)"
        return {
            "protocolVersion": version,
            "capabilities": {"tools": {}},
            "serverInfo": {"name": "biblioteca", "version": SERVER_VERSION},
            "instructions": instructions,
        }
    if method == "ping":
        return {}
    if method == "tools/list":
        return {"tools": TOOLS}
    if method == "tools/call":
        name = params.get("name")
        args = params.get("arguments") or {}
        if name == "library_search":
            query = args.get("query")
            project = args.get("project")
            path = args.get("path")
            if path is not None and (not isinstance(path, str)
                                     or not path.strip()):
                return tool_error("library_search 'path' must be a non-empty string")
            if (not isinstance(query, str) or not query.strip()) and path is None:
                return tool_error("library_search needs a non-empty string 'query'")
            if project is not None and not isinstance(project, str):
                return tool_error("library_search 'project' must be a string")
            try:
                return library_search(db, query, project, path)
            except Exception as exc:
                return tool_error("library_search failed: %s" % exc)
        if name == "library_open":
            sid = args.get("id")
            query = args.get("query")
            if not isinstance(sid, str) or not sid:
                return tool_error("library_open needs a non-empty string 'id'")
            if query is not None and not isinstance(query, str):
                return tool_error("library_open 'query' must be a string")
            from_seq = args.get("from_seq")
            at = args.get("at")
            if from_seq is not None and (
                isinstance(from_seq, bool) or not isinstance(from_seq, int)
            ):
                return tool_error("library_open 'from_seq' must be an integer")
            if at is not None and at != "end":
                return tool_error("library_open 'at' must be \"end\"")
            if from_seq is not None and at is not None:
                return tool_error("library_open: 'from_seq' and 'at' are mutually exclusive")
            try:
                return library_open(db, sid, query, cache, from_seq=from_seq, at=at)
            except Exception as exc:
                return tool_error("library_open failed: %s" % exc)
        if name == "library_browse":
            node = args.get("node")
            if node is not None and not isinstance(node, str):
                return tool_error("library_browse 'node' must be a string")
            try:
                return library_browse(db, node)
            except Exception as exc:
                return tool_error("library_browse failed: %s" % exc)
        return tool_error("unknown tool: %s" % name)
    return None  # unknown request


def _write_server_status():
    """Freshness check (phase 4 close-out STEP 4): write
    data/server_status.json at startup - pid, start time (ISO local),
    mtime of library_server.py, git HEAD short hash (null if git fails).
    Readers compare start against the mtime to detect a server that is
    older than the current code. Never raises."""
    status = {
        "pid": os.getpid(),
        "start": datetime.datetime.now().astimezone().isoformat(timespec="seconds"),
        "library_server_mtime": None,
        "git_head": None,
    }
    try:
        status["library_server_mtime"] = os.path.getmtime(
            os.path.join(ROOT, "src", "library_server.py"))
    except OSError:
        pass
    try:
        proc = subprocess.run(
            ["git", "-C", ROOT, "rev-parse", "--short", "HEAD"],
            stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=10)
        if proc.returncode == 0:
            status["git_head"] = proc.stdout.decode("ascii", "replace").strip()
    except (OSError, subprocess.SubprocessError):
        pass
    try:
        with open(os.path.join(ROOT, "data", "server_status.json"), "w") as f:
            json.dump(status, f)
    except OSError as exc:
        log("cannot write server_status.json: %s" % exc)


def main():
    # Phase 5: refresh once at startup (a search right after boot sees a
    # fresh index even if no search-triggered refresh has run yet).
    # Skipped in read-only mode (it would write); the status file is never
    # written in read-only mode either.
    if not READONLY:
        try:
            refresh.refresh(DB_PATH)
        except Exception as exc:
            log("refresh failed at startup: %s" % exc)
        _write_server_status()
        # Automatic tree update: OFF by default (2026-12-10, fast by default).
        # Opt in with BIBLIOTECA_ARBOL_AUTOUPDATE=1. The manual command still
        # works: .venv/bin/python src/arbol_update.py (skipped in read-only mode).
        if os.environ.get("BIBLIOTECA_ARBOL_AUTOUPDATE") == "1":
            start_arbol_update()
    db = Db(DB_PATH)
    cache = collections.OrderedDict()
    log("starting (db %s)" % DB_PATH)
    try:
        for line in sys.stdin:
            line = line.strip()
            if not line:
                continue
            t0 = time.monotonic()
            try:
                msg = json.loads(line)
            except Exception:
                send({"jsonrpc": "2.0", "id": None,
                      "error": {"code": -32700, "message": "Parse error"}})
                log("parse error in: %s" % clip(line, 120))
                continue
            if not isinstance(msg, dict):
                send({"jsonrpc": "2.0", "id": None,
                      "error": {"code": -32600, "message": "Invalid request"}})
                continue
            method = msg.get("method")
            mid = msg.get("id")
            ms = (time.monotonic() - t0) * 1000
            if "id" not in msg:
                # notification (e.g. notifications/initialized): never reply
                log("notification %s (%.1f ms)" % (method, ms))
                continue
            result = dispatch(method, msg.get("params") or {}, db, cache)
            if result is None:
                send({"jsonrpc": "2.0", "id": mid,
                      "error": {"code": -32601, "message": "Method not found"}})
                log("unknown request %s -> -32601 (%.1f ms)" % (method, ms))
            else:
                send({"jsonrpc": "2.0", "id": mid, "result": result})
                log("%s id=%s -> ok (%.1f ms)" % (method, mid, ms))
    finally:
        db.close()
        log("stdin EOF, exiting")
    sys.exit(0)


if __name__ == "__main__":
    main()

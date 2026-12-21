#!/usr/bin/env python3
"""Phase 2b: build the two-level SQLite FTS5 index with bio fields.

Reads data/cards.jsonl, rebuilds data/library.db atomically (temp file +
os.replace). `last_accessed` and `access_count` are carried over from the
previous db, so a rebuild does not reset them; cards the jsonl does not
contain are preserved with their access data instead of deleted, and the
rebuild aborts before touching the db if the previous access data cannot
be read (only --touch may write last_accessed). The topic-tree tables
(TREE_TABLES) are carried over too: a rebuild never drops nodes,
card_node, card_embedding or card_merge. Card ids are session ids
(extract.py), so the tree's card references stay valid across rebuilds.

Two FTS5 tables (unchanged from Phase 2 option B):
  cards_fts    - recollection: first_message, files_touched, bash_commands,
                 cwd, last_answer (bash_commands never contains retrieval
                 commands — see extract.is_retrieval; searching is not
                 evidence; last_answer is the session's last visible
                 assistant text, extract.py)
  familiar_fts - familiarity: familiar_terms (lossless, no cap, retrieval
                 included)

New bio fields from the fix pass: n_retrieval, command_classes, file_classes
(per-item classes for local salience in search.py).

Fix pass 2 adds familiar_classes: one class per familiar_terms entry
('retrieval' / 'write' / 'read' / 'error' / 'commit'), feeding the
[searched] label in search.py.

Project assignment (schema, design.md 3.6): each card is assigned to the
git repo whose path best matches its cwd and files:
  1. if a git repo equals the cwd or is an ancestor of the cwd, the
     deepest such repo wins;
  2. otherwise, the repo under which the most files_touched paths fall
     (the count must be > 0; ties broken by the lexicographically
     smallest repo path);
  3. otherwise the card is `orphan`.
Repos are discovered by scanning the home directory for `.git`
(dirs and files), depth <= 4, skipping hidden dirs and
node_modules/.venv/venv/__pycache__.

Usage: python3 src/build_index.py [--cards FILE] [--db FILE]
"""
import datetime
import json
import os
import sqlite3
import sys

import extract
import extract_cc

HOME = os.path.expanduser("~")
SKIP_DIRS = {"node_modules", ".venv", "venv", "__pycache__"}
REPO_MAX_DEPTH = 4


def find_git_repos(root=HOME, max_depth=REPO_MAX_DEPTH):
    """All dirs (level <= max_depth below root) containing a .git entry."""
    repos = set()

    def check(d):
        for kind in (os.path.isdir, os.path.isfile):
            if kind(os.path.join(d, ".git")):
                repos.add(d)
                return

    def walk(d, level):
        check(d)
        if level >= max_depth:
            return
        try:
            entries = list(os.scandir(d))
        except OSError:
            return
        for e in entries:
            try:
                if not e.is_dir(follow_symlinks=False):
                    continue
            except OSError:
                continue
            if e.name == ".git" or e.name.startswith(".") or e.name in SKIP_DIRS:
                continue
            walk(e.path, level + 1)

    walk(root, 0)
    return sorted(repos)


def _under(repo, p):
    return p == repo or p.startswith(repo.rstrip("/") + "/")


def assign_project(cwd, files, repos):
    """Deterministic rule stated in the module docstring; returns repo path
    or 'orphan'."""
    if cwd:
        cands = [r for r in repos if _under(r, cwd)]
        if cands:
            return max(cands, key=len)
    if files:
        best = max(sum(1 for f in files if _under(r, f)) for r in repos) if repos else 0
        if best > 0:
            return min(r for r in repos if sum(1 for f in files if _under(r, f)) == best)
    return "orphan"


def carry_access(db_path):
    """id -> (last_accessed, access_count) from the old db, if present.

    Raises sqlite3.Error if the old db exists but cannot be read. Callers
    must not proceed on failure: an empty carry would reset every card's
    access data (2026-12-04: the silent `except sqlite3.Error: pass` here
    made a locked or unreadable db erase all stamps).
    """
    out = {}
    if not os.path.exists(db_path):
        return out
    con = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True)
    try:
        cols = {r[1] for r in con.execute("PRAGMA table_info(cards)")}
        if "last_accessed" in cols and "access_count" in cols:
            for sid, la, ac in con.execute(
                "SELECT id, last_accessed, access_count FROM cards"
            ):
                out[sid] = (la, ac)
    finally:
        con.close()
    return out


def preserved_rows(db_path, keep_ids):
    """(cards, cards_fts, familiar_fts) rows of existing cards whose id is
    NOT in keep_ids, so a rebuild from cards.jsonl does not destroy cards
    the jsonl does not contain (2026-12-04: a stale jsonl rebuilt the live
    db and deleted 241 cards, 51 of them stamped).

    Raises sqlite3.Error if the old db cannot be read (callers must abort)
    and ValueError if its cards columns do not match SCHEMA, since rows are
    copied positionally. A db that predates the appended last_answer column
    is not an error: its rows are kept and padded with NULL (cards) / ""
    (cards_fts) for the missing column. FTS rows are kept only for ids whose
    card row is kept, so no orphan FTS entries survive a rebuild.
    """
    if not os.path.exists(db_path):
        return [], [], []
    ref = sqlite3.connect(":memory:")
    try:
        ref.executescript(SCHEMA)
        expected = [r[1] for r in ref.execute("PRAGMA table_info(cards)")]
    finally:
        ref.close()
    con = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True)
    try:
        cols = [r[1] for r in con.execute("PRAGMA table_info(cards)")]
        if cols == expected:
            rows = [r for r in con.execute("SELECT * FROM cards")
                    if r[0] not in keep_ids]
        elif cols == expected[:-1]:
            # db predates the appended last_answer column: same columns in
            # the same order, so rows copy positionally, padded with NULL
            rows = [tuple(r) + (None,)
                    for r in con.execute("SELECT * FROM cards")
                    if r[0] not in keep_ids]
        else:
            raise ValueError(
                "cards columns %s != current schema %s" % (cols, expected))
        ids = {r[0] for r in rows}
        # cards_fts: keep the columns the db has, in CARDS_FTS_COLUMNS order;
        # a missing column can only be the appended last_answer (trailing),
        # so the kept rows pad with "" positionally
        fts_have = [r[1] for r in con.execute("PRAGMA table_info(cards_fts)")]
        sel = [c for c in CARDS_FTS_COLUMNS if c in fts_have]
        pad = ("",) * (len(CARDS_FTS_COLUMNS) - len(sel))
        fts = [tuple(r) + pad for r in con.execute(
            "SELECT %s FROM cards_fts" % ", ".join(sel)) if r[0] in ids]
        fam = [r for r in con.execute(
            "SELECT id, terms_text FROM familiar_fts") if r[0] in ids]
    finally:
        con.close()
    return rows, fts, fam


SCHEMA = """
CREATE TABLE IF NOT EXISTS cards (
    id TEXT PRIMARY KEY,
    source TEXT,
    start TEXT,
    end TEXT,
    cwd TEXT,
    first_message TEXT,
    files TEXT,
    bash_commands TEXT,
    familiar_terms TEXT,
    familiar_classes TEXT,
    tool_call_count INTEGER,
    error_count INTEGER,
    commit_hashes TEXT,
    n_writes INTEGER,
    n_commits INTEGER,
    n_new_files INTEGER,
    n_retrieval INTEGER,
    command_classes TEXT,
    file_classes TEXT,
    project TEXT,
    last_accessed TEXT,
    access_count INTEGER,
    source_map TEXT,
    last_answer TEXT
);
-- recollection: curated, capped display fields (+ cwd path components,
-- so a project name like "jira-rag" matches /home/jkzero/jira-rag;
-- + last_answer: the session's last visible assistant text, extract.py;
-- porter unicode61: word forms match — a query "symlink" finds a card
-- whose text says "symlinks", "install" finds "installed")
CREATE VIRTUAL TABLE IF NOT EXISTS cards_fts USING fts5(
    id, first_message, files_text, commands_text, cwd_text, last_answer,
    tokenize='porter unicode61'
);
-- familiarity: lossless per-session term list
CREATE VIRTUAL TABLE IF NOT EXISTS familiar_fts USING fts5(
    id, terms_text, tokenize='unicode61'
);
"""


def create_schema(con):
    """Create the library tables if missing (phase 5: the db now survives
    refreshes, so the schema must be idempotent)."""
    con.executescript(SCHEMA)


# cards_fts column order (SCHEMA); kept as a list so ensure_last_answer and
# preserved_rows can compare an existing db against it positionally.
CARDS_FTS_COLUMNS = ("id", "first_message", "files_text", "commands_text",
                     "cwd_text", "last_answer")


def _json_list(text):
    """A JSON array column -> list ([] when empty or unparseable)."""
    try:
        v = json.loads(text) if text else []
    except (ValueError, TypeError):
        return []
    return v if isinstance(v, list) else []


def ensure_last_answer(con):
    """Schema guard for dbs that predate the last_answer column, or whose
    cards_fts uses a different tokenizer than SCHEMA (idempotent).

    A rebuild writes a fresh temp db with the current SCHEMA, so this only
    fires for an existing db that is inserted into directly (refresh).
    cards gains the column with ALTER TABLE (appended at the end, its
    SCHEMA position); cards_fts cannot take a column (fts5 has no ADD
    COLUMN), so it is rebuilt from cards when the column is missing.
    The same rebuild also upgrades the tokenizer: SCHEMA's cards_fts uses
    'porter unicode61', and a db built with a different one (the old plain
    unicode61) is detected from its sqlite_master.sql and rebuilt, so an
    old db is upgraded, not left half-migrated.
    No-op on a current db or when there is no cards table yet
    (create_schema makes the current one).
    """
    cards_cols = [r[1] for r in con.execute("PRAGMA table_info(cards)")]
    if not cards_cols:
        return
    fts_cols = [r[1] for r in con.execute("PRAGMA table_info(cards_fts)")]
    # Tokenizer guard: read the existing table's CREATE statement from
    # sqlite_master.sql; SCHEMA's cards_fts is declared with porter.
    fts_sql_row = con.execute(
        "SELECT sql FROM sqlite_master WHERE type='table' "
        "AND name='cards_fts'").fetchone()
    fts_sql = fts_sql_row[0] if fts_sql_row else ""
    if (cards_cols[-1] == "last_answer" and fts_cols[-1:] == ["last_answer"]
            and "porter" in fts_sql):
        return
    if "last_answer" not in cards_cols:
        con.execute("ALTER TABLE cards ADD COLUMN last_answer TEXT")
    # fts5 has no ADD COLUMN: rebuild cards_fts from cards
    con.execute("DROP TABLE IF EXISTS cards_fts_rebuild")
    con.execute("CREATE VIRTUAL TABLE cards_fts_rebuild USING fts5("
                "id, first_message, files_text, commands_text, cwd_text, "
                "last_answer, tokenize='porter unicode61')")
    rows = []
    for cid, fm, files, bcmds, cwd, la in con.execute(
            "SELECT id, first_message, files, bash_commands, cwd, "
            "last_answer FROM cards"):
        rows.append((
            cid,
            # same harness filter insert_card applies to new cards
            "" if extract.starts_with_harness_prefix(fm) else (fm or ""),
            " ".join(_json_list(files)),
            "\n".join(_json_list(bcmds)),
            cwd or "",
            la or "",
        ))
    con.executemany("INSERT INTO cards_fts_rebuild VALUES (?,?,?,?,?,?)", rows)
    if fts_cols:
        con.execute("DROP TABLE cards_fts")
    con.execute("ALTER TABLE cards_fts_rebuild RENAME TO cards_fts")


def insert_card(con, c, project, la, ac):
    """Insert one card row plus its two FTS rows.

    Harness text is never indexed as user text (extract.HARNESS_PREFIXES):
    such first_message values are stored in cards but empty in cards_fts.
    An existing db that predates last_answer is migrated first
    (ensure_last_answer), so refresh can insert into it directly.
    """
    ensure_last_answer(con)
    con.execute(
        "INSERT INTO cards VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
        (
            c["id"],
            c["source"],
            c.get("start"),
            c.get("end"),
            c.get("cwd"),
            c.get("first_message"),
            json.dumps(c.get("files_touched", [])),
            json.dumps(c.get("bash_commands", [])),
            json.dumps(c.get("familiar_terms", [])),
            json.dumps(c.get("familiar_classes", [])),
            c.get("tool_call_count", 0),
            c.get("error_count", 0),
            json.dumps(c.get("commit_hashes", [])),
            c.get("n_writes", 0),
            c.get("n_commits", 0),
            c.get("n_new_files", 0),
            c.get("n_retrieval", 0),
            json.dumps(c.get("command_classes", [])),
            json.dumps(c.get("file_classes", [])),
            project,
            la,
            ac,
            json.dumps(c.get("source_map", {})),
            c.get("last_answer"),
        ),
    )
    fm = c.get("first_message")
    fm_fts = "" if extract.starts_with_harness_prefix(fm) else (fm or "")
    con.execute(
        "INSERT INTO cards_fts VALUES (?,?,?,?,?,?)",
        (
            c["id"],
            fm_fts,
            " ".join(c.get("files_touched", [])),
            "\n".join(c.get("bash_commands", [])),
            c.get("cwd") or "",
            c.get("last_answer") or "",
        ),
    )
    con.execute(
        "INSERT INTO familiar_fts VALUES (?,?)",
        (c["id"], " ".join(c.get("familiar_terms", []))),
    )


# Tables owned by the topic tree (docs/design-arbol.md). A full rebuild must never drop them: they are copied,
# schema and rows, from the previous db into the new one before it replaces the old file.
TREE_TABLES = ("schema_migrations", "nodes", "card_node", "card_embedding", "card_merge", "session_summary")
# Views over the tree tables, recreated after the tables are copied.
TREE_VIEWS = ("card_group",)


def carry_tree(con, old_path):
    """Copy the tree tables (with their indexes and views) from old_path into con; return [(table, rows)] copied."""
    if not os.path.exists(old_path):
        return []
    con.execute("ATTACH DATABASE ? AS old", (old_path,))
    try:
        present = {name: sql for name, sql in con.execute(
            "SELECT name, sql FROM old.sqlite_master WHERE type='table'")}
        kept = []
        for table in TREE_TABLES:
            if table not in present:
                continue
            con.execute(present[table])
            con.execute("INSERT INTO main.%s SELECT * FROM old.%s" % (table, table))
            kept.append((table, con.execute("SELECT COUNT(*) FROM main.%s" % table).fetchone()[0]))
        for (sql,) in con.execute("SELECT sql FROM old.sqlite_master WHERE type='index' AND sql IS NOT NULL"
                                  " AND tbl_name IN (%s)" % ",".join("?" * len(TREE_TABLES)), TREE_TABLES).fetchall():
            con.execute(sql)
        for (sql,) in con.execute("SELECT sql FROM old.sqlite_master WHERE type='view' AND name IN (%s)"
                                  % ",".join("?" * len(TREE_VIEWS)), TREE_VIEWS).fetchall():
            con.execute(sql)
        con.commit()
        return kept
    finally:
        con.execute("DETACH DATABASE old")


def seed_indexed_logs(con):
    """Fill indexed_logs from the cards in this db; return
    (seeded, cc_seeded, no_live_log).

    A rebuild used to leave indexed_logs empty, so the server's pre-search
    refresh found no record for any log and re-indexed all ~701 of them in
    one library_search call (2026-12-14: over the 10 s tool timeout).
    refresh() re-indexes a log when its path is missing from indexed_logs or
    its size/mtime differ (src/refresh.py:136-143), against the paths of
    extract.find_logs_all([]) — the dsh root and the dsh-rs root, piece B1 —
    and extract_cc.find_cc_logs():
    the same discovery is used here, so the seeded paths are exactly the ones
    refresh() compares. One row per card whose log is on disk: path = card
    source, session_id = card id, size/mtime = os.stat now, indexed_at = now
    (same UTC format as refresh); in_progress = 0 (seeding does not read the
    log — refresh writes the real value whenever it re-reads a changed log).
    Claude Code logs are seeded too (task 9.3):
    one row per live log from extract_cc.find_cc_logs() whose card
    ("claude-code-" + the file stem) is in this db — without it the first
    live search after a rebuild would re-index all 81 CC logs at once. The
    schema is refresh.INDEXED_SCHEMA, never duplicated; refresh is imported
    lazily because refresh imports build_index at module level (a top-level
    import here would be circular).
    """
    import refresh  # lazy: refresh imports build_index (circular at top level)

    logs = set(extract.find_logs_all([]))
    cc_logs = extract_cc.find_cc_logs()
    cc_paths = set(cc_logs)
    con.execute(refresh.INDEXED_SCHEMA)
    refresh.migrate_indexed_logs(con)
    now = datetime.datetime.now(datetime.timezone.utc).strftime(
        "%Y-%m-%dT%H:%M:%SZ")
    seeded = cc_seeded = no_live_log = 0
    for sid, source in con.execute("SELECT id, source FROM cards"):
        if source in cc_paths:
            continue  # CC cards: seeded in the file-driven pass below
        if not source or source not in logs:
            no_live_log += 1
            continue
        try:
            st = os.stat(source)
        except OSError:
            no_live_log += 1
            continue
        con.execute("INSERT OR REPLACE INTO indexed_logs"
                    " (path, session_id, size, mtime, indexed_at, in_progress)"
                    " VALUES (?,?,?,?,?,?)",
                    (source, sid, st.st_size, st.st_mtime, now, 0))
        seeded += 1
    card_ids = set(sid for (sid,) in con.execute("SELECT id FROM cards"))
    for path in cc_logs:
        cid = "claude-code-" + os.path.splitext(os.path.basename(path))[0]
        if cid not in card_ids:
            continue  # a live log without a card: refresh indexes it live
        try:
            st = os.stat(path)
        except OSError:
            continue
        con.execute("INSERT OR REPLACE INTO indexed_logs"
                    " (path, session_id, size, mtime, indexed_at, in_progress)"
                    " VALUES (?,?,?,?,?,?)",
                    (path, cid, st.st_size, st.st_mtime, now, 0))
        cc_seeded += 1
    # Commit here, not in main(): the inserts run in an implicit transaction
    # that a bare con.close() would roll back (carry_tree only commits when
    # an old db exists, so main() has no commit between seeding and close).
    con.commit()
    return seeded, cc_seeded, no_live_log


def main():
    base = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "data")
    cards_path = os.path.join(base, "cards.jsonl")
    db_path = os.path.join(base, "library.db")
    args = sys.argv[1:]
    for i, a in enumerate(args):
        if a == "--cards":
            cards_path = args[i + 1]
        elif a == "--db":
            db_path = args[i + 1]

    cards = []
    with open(cards_path) as f:
        for line in f:
            if line.strip():
                cards.append(json.loads(line))
    cards.sort(key=lambda c: c["id"])

    try:
        carry = carry_access(db_path)
    except sqlite3.Error as e:
        sys.exit("build_index: refusing to rebuild: cannot read access data "
                 "from %s: %s" % (db_path, e))
    repos = find_git_repos()

    tmp = db_path + ".tmp"
    if os.path.exists(tmp):
        os.remove(tmp)
    # No os.remove(db_path) here: os.replace below swaps atomically, and
    # deleting the old db first would leave no library at all if the build
    # failed between the two.
    con = sqlite3.connect(tmp)
    create_schema(con)
    project_counts = {}
    for c in cards:
        project = assign_project(c.get("cwd"), c.get("files_touched", []), repos)
        project_counts[project] = project_counts.get(project, 0) + 1
        la, ac = carry.get(c["id"], (None, 0))
        insert_card(con, c, project, la, ac)
    con.commit()
    # Keep the cards the jsonl does not contain, with their access data: a
    # rebuild must never destroy existing cards (2026-12-04).
    try:
        kept_cards, kept_fts, kept_fam = preserved_rows(
            db_path, set(c["id"] for c in cards))
    except sqlite3.Error as e:
        con.close()
        sys.exit("build_index: refusing to finish the rebuild: cannot read "
                 "existing cards from %s: %s (old db left untouched)"
                 % (db_path, e))
    except ValueError as e:
        kept_cards = kept_fts = kept_fam = []
        print("build_index: WARNING: not preserving existing cards: %s" % e,
              file=sys.stderr)
    if kept_cards:
        con.executemany("INSERT INTO cards VALUES ("
                        + ",".join(["?"] * 24) + ")", kept_cards)
        con.executemany("INSERT INTO cards_fts VALUES (?,?,?,?,?,?)", kept_fts)
        con.executemany("INSERT INTO familiar_fts VALUES (?,?)", kept_fam)
    con.commit()
    # Carry the topic-tree tables (renamed from `kept` so it cannot clash
    # with the preserved-cards variables above).
    tree_kept = carry_tree(con, db_path)
    seeded, cc_seeded, no_live_log = seed_indexed_logs(con)
    con.close()
    os.replace(tmp, db_path)
    if tree_kept:
        print("tree tables carried over: " + ", ".join("%s=%d" % kv for kv in tree_kept))
    size = os.path.getsize(db_path)
    orphans = project_counts.get("orphan", 0)
    top = sorted(project_counts.items(), key=lambda kv: (-kv[1], kv[0]))
    print(f"db: {db_path}  cards: {len(cards)}  size: {size} bytes")
    print(f"indexed_logs: {seeded} dsh + {cc_seeded} claude-code rows seeded "
          f"({no_live_log} cards without a live log)")
    print(f"repos scanned: {len(repos)}  orphan cards: {orphans}")
    for p, n in top:
        print(f"  project {p}: {n}")


if __name__ == "__main__":
    main()

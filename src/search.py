#!/usr/bin/env python3
"""Phase 2b fix pass: two-level scored search (recollection + familiarity).

Usage: python3 src/search.py <query words...> [--project NAME] [--touch]

Every query word is quoted as an FTS5 phrase, so dots and hyphens work
(`compatibility.json`, `dsh-recall`, `load.py` -> phrases of adjacent
tokens).

The search runs as AND first (every word must match). A multi-word AND
that returns fewer than MIN_CARDS (3) [card] lines is topped up with the
OR search (any word matches): the OR [card] lines — coverage-ranked — are
appended, skipping session ids already present, until there are 3 cards
or the OR search is exhausted; [familiar] lines stay as the AND run
returned them. An AND that matched nothing keeps the original fallback:
the OR result replaces it whole. In OR mode [card] hits rank by
query-word coverage (the distinct query terms the card contains, minus
the common ones — a term present in more than 50% of the cards, e.g. a
date part, is named in the footer and not counted) first and score
second; AND keeps the score-only ranking. The footer says which
search returned the results (mode=and / mode=or / mode=and+or). The
top-up is the only case that can push the CLI beyond MAX_LINES: reaching
3 cards comes first. search_with_fallback() holds this rule for BOTH the
CLI and the Phase 4 server (library_server.library_search).

Three labels in fixed order — [card] > [familiar] > [searched] — max 5 lines:
  level 1 (recollection): cards_fts over first_message, files_touched,
                           bash_commands, cwd (retrieval commands never
                           appear here — extract.is_retrieval)
  level 2 (familiarity):  familiar_fts over the lossless familiar_terms,
                           skipping sessions already returned. A hit whose
                           matched familiar terms are ALL retrieval acts is
                           labelled [searched] (it only searched for the term,
                           never used it) and ranks after every [familiar]
                           hit. Nothing is dropped; the 5-line cap still
                           applies.

Ranking INSIDE each level, after FTS returns candidates (top 50 per level):
  score          = bm25 * recency * local_salience
  bm25           = -FTS5 rank (BM25 as computed by FTS5; higher is better)
  recency        = 0.98 ** days since last_accessed, or since session end if
                   the card was never accessed
  local_salience = 1 + 0.2 * min(N, 10), where N is the number of MATCHED
                   items — a command or file in the card that contains a
                   query term (case-insensitive) — whose class is error,
                   commit or write. first_message matches count as class
                   'user' and add no boost.
  session_sal    = the old session-wide salience
                   1 + 0.2 * min(n_errors + n_commits + n_writes, 10);
                   PRINTED FOR COMPARISON ONLY, never used in the score.
Every factor plus the source tag of every matched field are printed with
each result.

--touch (used by the Phase 4 server) is the ONLY mode that records access:
returned sessions get access_count += 1 and last_accessed = now. Default
(no --touch): the db is opened read-only and is never written. Session
logs are never touched.

--project NAME restricts both levels to sessions whose project is NAME
(the repo path, or the repo basename).
"""
import datetime
import json
import os
import re
import sqlite3
import sys
import time

MAX_LINES = 5
MAX_CANDIDATES = 50
SNIPPET_CHARS = 80
SNIPPET_TOKENS = 24
# A multi-word AND search returning fewer than MIN_CARDS [card] lines is
# topped up with the OR search (search_with_fallback below).
MIN_CARDS = 3

# --- date/time rendering ---------------------------------------------------
# cards.start/end store UTC ISO stamps ("YYYY-MM-DDTHH:MM:SS", built by
# extract.py with timezone.utc). Answers render them in the local zone -
# America/Bogota via zoneinfo, the system local zone as fallback - and the
# zone is named ONCE per answer (the caller's trailer or header carries the
# note via zone_note()); lines never repeat it. Ranking (factors) keeps
# parsing the raw UTC stamps, only rendering is localized.
LOCAL_ZONE_NAME = "America/Bogota"


def _local_tz():
    try:
        from zoneinfo import ZoneInfo
        return ZoneInfo(LOCAL_ZONE_NAME)
    except Exception:
        return None


_LOCAL_TZ = _local_tz()
ZONE_NAME = (LOCAL_ZONE_NAME if _LOCAL_TZ is not None
             else (time.tzname[0] if time.tzname else "local"))


def to_local(iso_str):
    """UTC ISO stamp -> aware datetime in the local zone; None when the
    stamp is empty or unparseable."""
    if not iso_str:
        return None
    try:
        dt = datetime.datetime.strptime(iso_str, "%Y-%m-%dT%H:%M:%S")
    except (TypeError, ValueError):
        return None
    dt = dt.replace(tzinfo=datetime.timezone.utc)
    return dt.astimezone(_LOCAL_TZ) if _LOCAL_TZ is not None else dt.astimezone()


def local_date(iso_str):
    """Local YYYY-MM-DD of a UTC stamp; the raw prefix when unparseable."""
    dt = to_local(iso_str)
    return dt.strftime("%Y-%m-%d") if dt else (iso_str or "")[:10]


def local_iso(iso_str):
    """Local rendering of a UTC stamp, same shape YYYY-MM-DDTHH:MM:SS."""
    dt = to_local(iso_str)
    return dt.strftime("%Y-%m-%dT%H:%M:%S") if dt else (iso_str or "")


def zone_note():
    """The once-per-answer note naming the zone times are shown in."""
    return "times: %s" % ZONE_NAME

BOOST_CLASSES = ("error", "commit", "write")

# cards_fts column -> (fts column index for snippet(), source_map key)
CARD_FIELDS = (
    ("first_message", 1, "first_message"),
    ("files_text", 2, "files_touched"),
    ("commands_text", 3, "bash_commands"),
    ("cwd_text", 4, "cwd"),
    ("last_answer", 5, "last_answer"),
)


def fts_query(text, or_mode=False):
    """Quote every word as an FTS5 phrase (doubles inner quotes).

    By default the phrases are AND-combined (every word must match);
    with or_mode=True they are joined with OR (any word matches), so the
    query can be used as a fallback when the AND form matches nothing.
    """
    joiner = " OR " if or_mode else " "
    return joiner.join('"%s"' % w.replace('"', '""') for w in text.split() if w)


# unicode61 splits a word into tokens on every non-alphanumeric character
# ("_" "/" "." "-" ... are separators), so "is_dropped_path" matches as
# is+dropped+path and "/tmp" as tmp. Coverage counts query terms this way.
_FTS_TOKEN_RE = re.compile(r"[^\W_]+")


def _query_tokens(words):
    """Distinct query terms, tokenized the way unicode61 splits them."""
    out = []
    seen = set()
    for w in words:
        for t in _FTS_TOKEN_RE.findall(w.lower()):
            if t not in seen:
                seen.add(t)
                out.append(t)
    return out


def doc_freq(con, tokens):
    """Document frequency per token: how many cards_fts rows match it.

    One count query per token — the same MATCH coverage_of uses per card,
    without the rowid restriction. Tokens come from _query_tokens, so each
    is a single unicode61 token and the quoted phrase matches it exactly.
    """
    return {t: con.execute(
        "SELECT count(*) FROM cards_fts WHERE cards_fts MATCH ?",
        ('"%s"' % t,)).fetchone()[0] for t in tokens}


def in_progress_sids(con):
    """Card ids that search must leave out: the in_progress=1 logs (rule A).

    refresh() records in_progress=1 in indexed_logs for every log whose
    last turn/start is not followed by a turn/end AND that has compacted
    nothing away; the sessions of such logs are left out of every search
    result BEFORE ranking and clipping (a session must never find itself
    while it runs, and a half-written session must not outrank completed
    ones). in_progress=2 (rule C: a running session whose card covers only
    the compacted-away part) is NOT excluded — those cards are searchable
    like any other. Only in_progress = 1 is ever excluded here. Empty set
    when indexed_logs (or the column) is missing — older or fixture dbs
    exclude nothing.
    """
    try:
        cols = {r[1] for r in con.execute("PRAGMA table_info(indexed_logs)")}
    except sqlite3.Error:
        return set()
    if "in_progress" not in cols:
        return set()
    paths = [r[0] for r in con.execute(
        "SELECT path FROM indexed_logs WHERE in_progress = 1")]
    if not paths:
        return set()
    marks = ",".join("?" * len(paths))
    return {r[0] for r in con.execute(
        "SELECT id FROM cards WHERE source IN (%s)" % marks, paths)}


def parse_iso(s):
    return datetime.datetime.strptime(s, "%Y-%m-%dT%H:%M:%S").replace(
        tzinfo=datetime.timezone.utc
    )


def snippet_of(con, table, colidx, rowid, q, chars=SNIPPET_CHARS):
    # snippet() is an FTS auxiliary: it needs a MATCH in the same statement.
    row = con.execute(
        f"SELECT snippet({table}, {colidx}, '', '', '', {SNIPPET_TOKENS}) "
        f"FROM {table} WHERE {table} MATCH ? AND rowid = ?",
        (q, rowid),
    ).fetchone()
    if not row or row[0] is None:
        return ""
    s = row[0].replace("\n", " ")
    return s[:chars]


def factors(con, sid, rank, now, terms):
    """(bm25, recency, session_sal, local_sal, score, source_map) for one hit.

    local_salience counts only MATCHED items (a command or file in the card
    containing a query term, case-insensitive) whose class is error, commit
    or write; first_message matches are class 'user' and add no boost.
    session_sal is the old session-wide value, printed for comparison only.
    """
    row = con.execute(
        "SELECT end, last_accessed, error_count, n_commits, n_writes, "
        "bash_commands, command_classes, files, file_classes, source_map "
        "FROM cards WHERE id = ?",
        (sid,),
    ).fetchone()
    end, last_accessed, err, ncomm, nwrite, bcmds, bcls, files, fcls, smap_json = row
    bm25 = -rank
    base = last_accessed or end
    if base:
        try:
            days = max(0.0, (now - parse_iso(base)).total_seconds() / 86400.0)
        except ValueError:
            days = 0.0
    else:
        days = 0.0
    recency = 0.98 ** days
    session_sal = 1 + 0.2 * min((err or 0) + (ncomm or 0) + (nwrite or 0), 10)
    n_matched_boost = 0
    for item, cls in zip(json.loads(bcmds or "[]"), json.loads(bcls or "[]")):
        if cls in BOOST_CLASSES and any(t in item.lower() for t in terms):
            n_matched_boost += 1
    for item, cls in zip(json.loads(files or "[]"), json.loads(fcls or "[]")):
        if cls in BOOST_CLASSES and any(t in item.lower() for t in terms):
            n_matched_boost += 1
    local_sal = 1 + 0.2 * min(n_matched_boost, 10)
    score = bm25 * recency * local_sal
    smap = json.loads(smap_json) if smap_json else {}
    return bm25, recency, session_sal, local_sal, score, smap


def project_match(projs, project):
    """Stored project paths equal to `project` or whose basename equals it.

    Returns (clause, params) appending to a WHERE, or (None, []) if the
    filter was not given.
    """
    if not project:
        return None, []
    matches = [p for p in projs if p == project or os.path.basename(p) == project]
    if not matches:
        matches = ["__none__"]
    marks = "?" * len(matches)
    return f"project IN ({marks})", matches


def match_where(table, q, projs, project):
    w = f"SELECT rowid, id, rank FROM {table} WHERE {table} MATCH ?"
    params = [q]
    extra, p2 = project_match(projs, project)
    if extra:
        w += f" AND id IN (SELECT id FROM cards WHERE {extra})"
        params += p2
    return w, params


def run_search(con, words, q, project, now, max_lines=MAX_LINES,
               snippet_chars=SNIPPET_CHARS, only_ids=None, common_out=None):
    """Run the two-level ranked search with the FTS5 query `q`.

    Level 1 searches cards_fts (recollection), level 2 searches familiar_fts
    (familiarity) for sessions level 1 did not return. `max_lines` caps the
    total lines returned (MAX_LINES by default, None = no cap). Snippets are
    clipped to `snippet_chars`. `only_ids` (a set of session ids, or None)
    restricts BOTH levels to those sessions: the FTS query, the ranking,
    the coverage and the weights are unchanged, only the candidate set
    shrinks (rows outside the set are skipped before scoring).
    `common_out` (a list, or None) receives, on an OR-mode run, the query
    tokens excluded from coverage because they are common (see below); it
    stays empty when nothing was excluded. Returns
    (lines, seen, card_hits): the result lines (up to max_lines, possibly
    empty), every session id returned, and the ids returned at level 1.
    """
    lines = []
    seen = set()
    card_hits = []
    starts = {}
    terms = [w.lower() for w in words if w]
    projs = [r[0] for r in con.execute("SELECT DISTINCT project FROM cards")]
    # Rule A: in_progress=1 sessions are left out before ranking and
    # clipping (both levels, every mode); in_progress=2 (rule C: a running
    # session whose card covers only the compacted-away part) is not.
    excluded = in_progress_sids(con)
    # OR fallback detection: fts_query OR-joins phrases with " OR " (its
    # or_mode=True). The AND form quotes every word and joins with a plain
    # space, so a bare " OR " (letters outside quotes) can only come from
    # the OR joiner — never from a quoted AND query.
    or_mode = " OR " in q
    cov_terms = _query_tokens(words)
    # Coverage counts only tokens that are NOT common: a token present in
    # more than 50% of the cards (date parts like "2026", "12") matches
    # almost every card, so counting it would give every card a high cov
    # and hide the discriminating terms. Common tokens still take part in
    # the MATCH query and in bm25; they are only left out of the cov count
    # (and named in the CLI trailer via common_out). If ALL tokens are
    # common, coverage counts all of them — today's behaviour.
    counted_terms = cov_terms
    if or_mode and cov_terms:
        total = con.execute("SELECT count(*) FROM cards").fetchone()[0]
        freq = doc_freq(con, cov_terms)
        common = [t for t in cov_terms if freq[t] * 2 > total]
        counted = [t for t in cov_terms if freq[t] * 2 <= total]
        if counted:
            counted_terms = counted
            if common_out is not None:
                common_out.clear()
                common_out.extend(common)

    def coverage_of(rowid):
        """# distinct counted query terms in this card's cards_fts columns."""
        k = 0
        for t in counted_terms:
            if con.execute(
                "SELECT 1 FROM cards_fts WHERE cards_fts MATCH ? AND rowid = ?",
                ('"%s"' % t, rowid)).fetchone():
                k += 1
        return k

    def start_of(sid):
        if sid not in starts:
            row = con.execute("SELECT start FROM cards WHERE id = ?", (sid,)).fetchone()
            starts[sid] = local_iso(row[0] if row else "")
        return starts[sid]

    def ranked_rows(table, q, project, annotate=None, sort_key=None):
        w, params = match_where(table, q, projs, project)
        rows = con.execute(w, params).fetchall()
        scored = []
        for rowid, sid, rank in rows:
            if sid in seen:
                continue
            if sid in excluded:
                continue  # rule A: source log has a turn in progress
            if only_ids is not None and sid not in only_ids:
                continue  # restricted search: not one of the given session ids
            f = factors(con, sid, rank, now, terms)
            row = (rowid, sid, *f)
            if annotate is not None:
                row = row + (annotate(rowid),)
            scored.append(row)
        if sort_key is None:
            sort_key = lambda r: (-r[6], r[0])
        scored.sort(key=sort_key)
        return scored[:MAX_CANDIDATES]

    # Level 1: cards_fts (recollection)
    # Only label columns cards_fts actually has: a db that predates
    # last_answer (not yet migrated by build_index.ensure_last_answer) lacks
    # the column, and a search must not fail because of it.
    fts_cols = {r[1] for r in con.execute("PRAGMA table_info(cards_fts)")}
    card_fields = [f for f in CARD_FIELDS if f[0] in fts_cols]
    if or_mode:
        # OR fallback: rank by query-word coverage first, then score.
        # coverage desc (r[8]), then score desc (r[6]), then rowid as the
        # deterministic tie-break. Coverage is computed for every match
        # before truncating, so a high-coverage card is never dropped by a
        # low score.
        card_rows = ranked_rows(
            "cards_fts", q, project, annotate=coverage_of,
            sort_key=lambda r: (-r[8], -r[6], r[0]))
    else:
        card_rows = ranked_rows("cards_fts", q, project)
    for row in card_rows:
        if max_lines is not None and len(lines) >= max_lines:
            break
        rowid, sid = row[0], row[1]
        bm25, recency, session_sal, local_sal, score, smap = row[2:8]
        cov = row[8] if or_mode else None
        seen.add(sid)
        card_hits.append(sid)
        tags = []
        snip = ""
        for name, colidx, smap_key in card_fields:
            hit = con.execute(
                f"SELECT 1 FROM cards_fts WHERE {name} MATCH ? AND rowid = ?", (q, rowid)
            ).fetchone()
            if hit:
                tags.append(f"{name}:{smap.get(smap_key, 'observed')}")
                if not snip:
                    snip = snippet_of(con, "cards_fts", colidx, rowid, q,
                                     snippet_chars)
        cov_field = "" if cov is None else "cov=%d/%d " % (cov, len(counted_terms))
        lines.append(
            f"[card] {sid}  {start_of(sid)}  matched={','.join(tags)}  "
            f"bm25={bm25:.2f} recency={recency:.3f} salience={local_sal:.1f} "
            f"session_sal={session_sal:.1f} {cov_field}score={score:.3f}  {snip}"
        )

    # Level 2: familiar_fts (familiarity), skipping already-returned sessions.
    # Which familiar terms of a hit matched is attributed with an in-memory
    # FTS5 table holding the session's terms as separate documents — same
    # tokenizer as familiar_fts, so attribution matches the hit exactly.
    tmp_con = sqlite3.connect(":memory:")
    tmp_con.execute("CREATE VIRTUAL TABLE tmp_terms USING fts5(term)")

    def match_classes(sid):
        """Classes of the familiar terms of `sid` that match a query word."""
        row = con.execute(
            "SELECT familiar_terms, familiar_classes FROM cards WHERE id = ?",
            (sid,),
        ).fetchone()
        if not row:
            return []
        fts_terms = json.loads(row[0] or "[]")
        cls_of = dict(zip(fts_terms, json.loads(row[1] or "[]")))
        tmp_con.execute("DELETE FROM tmp_terms")
        for t in fts_terms:
            tmp_con.execute("INSERT INTO tmp_terms VALUES (?)", (t,))
        out = []
        for w in words:
            # bound parameter: the FTS5 query is the quoted phrase itself
            phrase = '"%s"' % w.replace('"', '""')
            for (t,) in tmp_con.execute(
                "SELECT term FROM tmp_terms WHERE tmp_terms MATCH ?", (phrase,)
            ):
                out.append(cls_of[t])
        return out

    fam = []
    searched = []
    for rowid, sid, bm25, recency, session_sal, local_sal, score, smap in ranked_rows("familiar_fts", q, project):
        cls = match_classes(sid)
        is_searched = bool(cls) and all(c == "retrieval" for c in cls)
        label = "searched" if is_searched else "familiar"
        tag = f"familiar_terms:{smap.get('familiar_terms', 'observed')}"
        snip = snippet_of(con, "familiar_fts", 1, rowid, q, snippet_chars)
        line = (
            f"[{label}] {sid}  {start_of(sid)}  matched={tag}  "
            f"bm25={bm25:.2f} recency={recency:.3f} salience={local_sal:.1f} "
            f"session_sal={session_sal:.1f} score={score:.3f}  {snip}"
        )
        if is_searched:
            searched.append((sid, line))
        else:
            fam.append((sid, line))
    # [familiar] first, then [searched]: order [card] > [familiar] >
    # [searched]; nothing is dropped beyond max_lines.
    rest = fam + searched
    if max_lines is not None:
        rest = rest[:max_lines - len(lines)]
    for sid, line in rest:
        lines.append(line)
        seen.add(sid)
    tmp_con.close()
    return lines, seen, card_hits


def search_with_fallback(con, words, project, now, max_lines=MAX_LINES,
                         snippet_chars=SNIPPET_CHARS, only_ids=None,
                         common_out=None):
    """One AND→OR decision, shared by the CLI (main) and the server
    (library_server.library_search): AND first, top up when AND is weak.

    `only_ids` (a set of session ids, or None) restricts the whole
    decision — the AND run, the top-up and the whole-OR fallback — to
    those sessions (run_search only); the rules, ranking and weights are
    unchanged.

    Run the AND query (every word must match). When it returns at least
    MIN_CARDS [card] lines — or the query is a single word — those are the
    results and the OR search never runs: mode "and".

    A weak AND (1 or 2 [card] lines) is topped up: the OR query (any word
    matches) runs and its [card] lines — ranked by query-word coverage,
    then score, as in OR mode — are appended, skipping session ids already
    present, until there are MIN_CARDS [card] lines or the OR search is
    exhausted: mode "and+or". [familiar] lines stay exactly as the AND run
    returned them; the top-up adds [card] lines only.

    An AND that matched NOTHING (no lines at all) keeps the original
    fallback unchanged: the OR result replaces it whole, under the same
    max_lines cap, mode "or" (mode "and" when the OR search also returns
    nothing).

    Returns (lines, seen, card_hits, mode). card_hits carries every
    [card] session id returned, in line order — topped-up hits included —
    so callers that record access (the server) see them all. `common_out`
    (a list, or None) receives the OR-mode run's common query tokens (see
    run_search); main() names them in the trailer.
    """
    q_and = fts_query(" ".join(words))
    lines, seen, card_hits = run_search(con, words, q_and, project, now,
                                        max_lines=max_lines,
                                        snippet_chars=snippet_chars,
                                        only_ids=only_ids,
                                        common_out=common_out)
    n_cards = sum(1 for l in lines if l.startswith("[card] "))
    if n_cards >= MIN_CARDS or len(words) <= 1:
        return lines, seen, card_hits, "and"
    q_or = fts_query(" ".join(words), or_mode=True)
    if n_cards == 0 and not lines:
        # Original fallback, unchanged: AND matched nothing -> the whole
        # OR result (same cap as the AND run) replaces it.
        or_lines, or_seen, or_hits = run_search(
            con, words, q_or, project, now,
            max_lines=max_lines, snippet_chars=snippet_chars,
            only_ids=only_ids, common_out=common_out)
        if or_lines:
            return or_lines, or_seen, or_hits, "or"
        return lines, seen, card_hits, "and"
    # Weak AND (fewer than MIN_CARDS cards): top up with the OR search's
    # [card] lines — coverage-ranked, no duplicate session ids — until
    # MIN_CARDS cards or the OR search is exhausted. max_lines=None: the
    # whole candidate list is ranked first, so a high-coverage card is
    # never missed; only what is needed to reach MIN_CARDS is appended.
    or_lines, _or_seen, _or_hits = run_search(
        con, words, q_or, project, now,
        max_lines=None, snippet_chars=snippet_chars, only_ids=only_ids,
        common_out=common_out)
    added = 0
    for l in or_lines:
        if not l.startswith("[card] "):
            continue
        sid = l.split()[1]
        if sid in seen:
            continue
        seen.add(sid)
        card_hits.append(sid)
        lines.append(l)
        added += 1
        if n_cards + added >= MIN_CARDS:
            break
    if not added:
        return lines, seen, card_hits, "and"
    return lines, seen, card_hits, "and+or"


def main():
    argv = sys.argv[1:]
    project = None
    touch = False
    words = []
    for a in argv:
        if a.startswith("--project="):
            project = a.split("=", 1)[1]
        elif a == "--project":
            sys.exit("--project needs a value: --project NAME")
        elif a == "--touch":
            touch = True
        else:
            words.append(a)
    if not words:
        sys.exit(__doc__)
    db_path = os.environ.get("LIBRARY_DB") or os.path.join(
        os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "data", "library.db"
    )
    # default: read-only, no access recorded; --touch is the only writer
    mode = "rw" if touch else "ro"
    con = sqlite3.connect(f"file:{db_path}?mode={mode}", uri=True)
    t0 = time.monotonic()
    now = datetime.datetime.now(datetime.timezone.utc)
    # The ONE AND→OR decision (top-up rule), shared with the server:
    # search_with_fallback. mode: and / or / and+or.
    common_tokens = []
    lines, seen, _card_hits, search_mode = search_with_fallback(
        con, words, project, now, common_out=common_tokens)
    # The footer names the query form that returned the results; only the
    # whole-OR fallback (mode "or") reports the OR query.
    q_used = fts_query(" ".join(words), or_mode=(search_mode == "or"))

    ms = (time.monotonic() - t0) * 1000
    if touch and seen:
        for sid in seen:
            con.execute(
                "UPDATE cards SET access_count = access_count + 1, last_accessed = ? "
                "WHERE id = ?",
                (now.strftime("%Y-%m-%dT%H:%M:%S"), sid),
            )
        con.commit()
    con.close()
    n = len(lines)
    if not lines:
        lines = ["(no results)"]
    text = "\n".join(lines) + "\n"
    sys.stdout.write(text)
    proj = f", project: {project}" if project else ""
    touch_note = ", touch" if touch else ""
    zone = ", %s" % zone_note() if n else ""
    trailer = (f"[{n} results, {len(text.encode('utf-8'))} bytes, {ms:.1f} ms, "
               f"query: {q_used}{proj}{touch_note}, mode={search_mode}{zone}]")
    # Coverage-ranked output (mode or / and+or): name the tokens the cov
    # count left out because they are common (> 50% of the cards).
    if common_tokens and search_mode != "and":
        trailer += ", common (not counted in cov): %s" % ", ".join(common_tokens)
    print(trailer)


if __name__ == "__main__":
    main()

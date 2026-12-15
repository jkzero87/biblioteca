#!/usr/bin/env python3
"""last_answer: the final visible assistant text of EACH turn (joined in
order) is a card field, is indexed in cards_fts, and is reported as
matched=last_answer:observed.

Pins the change that adds last_answer (extract.py + build_index.py +
search.py):
  1. extract: last_answer holds the FINAL visible assistant text of EACH
     turn — the last visible text before the turn ends (turn/end) or before
     the next user turn (user/message source.kind == 'user') — joined in
     order with extract.LAST_ANSWER_JOIN; a turn answer longer than
     extract.LAST_ANSWER_TURN_CHARS keeps its first and last
     extract.LAST_ANSWER_TURN_KEEP chars; over
     extract.LAST_ANSWER_SESSION_CHARS total the session keeps the most
     recent turns. Reasoning-only, tool-call-only and whitespace-only
     messages never set a turn's answer; a session with no visible
     assistant text -> None.
  2. index: build_index.insert_card stores last_answer in cards and in
     cards_fts; a word that appears ONLY in last_answer is found by
     search.run_search and reported as matched=last_answer:observed.
  3. schema guard: an existing db that predates last_answer (23-col cards,
     5-col cards_fts) is migrated by insert_card (ALTER TABLE + cards_fts
     rebuild from cards); the old card survives with last_answer NULL and
     stays searchable through its original columns.
  4. rebuild: build_index.main() preserves a card from a pre-last_answer db
     (row padded with NULL last_answer, FTS row padded with ""), not deletes
     it, and keeps its access stamp.
  5. echo filtering: when a turn's answer is captured, pasted
     search-result lines are dropped — lines whose stripped text is only a
     progress marker (^STEP \\d+/\\d+$), lines whose stripped text, after an
     optional list/number marker ("#1 ", "1. ", "- "), starts with
     "[card] " or "[familiar] ", and lines carrying both "matched=" and
     "score="; prose, code fences and every other line are kept
     unchanged (extract.strip_result_echoes). A report that merely QUOTES
     search results can no longer outrank the session holding the finding.

Hermetic: fixture dbs in a temp dir; never touches data/.

Run: python3 -m pytest src/test_last_answer.py -q
     python3 src/test_last_answer.py
"""
import contextlib
import datetime
import io
import json
import os
import pytest
import sqlite3
import sys
import tempfile

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
SRC = os.path.join(ROOT, "src")
if SRC not in sys.path:
    sys.path.insert(0, SRC)

import build_index
import extract
import search

NOW = datetime.datetime(2026, 12, 14, 12, 0, 0, tzinfo=datetime.timezone.utc)

# The cards / cards_fts schema as it was BEFORE last_answer was added
# (23 cards columns, 5 cards_fts columns). Used to build "existing" dbs that
# predate the column, so the migration and rebuild paths are exercised.
OLD_SCHEMA = """
CREATE TABLE cards (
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
    source_map TEXT
);
CREATE VIRTUAL TABLE cards_fts USING fts5(
    id, first_message, files_text, commands_text, cwd_text,
    tokenize='unicode61');
CREATE VIRTUAL TABLE familiar_fts USING fts5(
    id, terms_text, tokenize='unicode61');
"""


def _session(sid="session-lastanswer"):
    return json.dumps({"type": "session", "id": sid,
                       "cwd": "/home/jkzero/work", "time": 1734200000000})


def _user(text):
    return json.dumps({"type": "user/message", "time": 1734200001000,
                       "data": {"source": {"kind": "user"}, "content": text}})


def _amsg(blocks, t):
    return json.dumps({"type": "assistant/message", "time": t,
                       "data": {"message": {"role": "assistant",
                                            "content": blocks}}})


def _turn_end(t):
    return json.dumps({"type": "turn/end", "time": t})


def _huser(text, kind, t):
    """A harness-injected user/message (NOT a real user turn): kind is one
    of agent-instructions, runtime-context, time-context, compact-checkpoint,
    todo-restore. It must never flush a turn's answer."""
    return json.dumps({"type": "user/message", "time": t,
                       "data": {"source": {"kind": kind}, "content": text}})


def _make_card(sid, **over):
    """A complete card dict (every key insert_card reads) with overrides."""
    card = {
        "id": sid, "source": "dsh", "start": "2026-12-01T10:00:00",
        "end": "2026-12-01T11:00:00", "cwd": "/home/jkzero/work",
        "first_message": "hello world", "files_touched": [],
        "bash_commands": [], "familiar_terms": [], "familiar_classes": [],
        "tool_call_count": 0, "error_count": 0, "commit_hashes": [],
        "n_writes": 0, "n_commits": 0, "n_new_files": 0, "n_retrieval": 0,
        "command_classes": [], "file_classes": [], "source_map": {},
        "last_answer": None,
    }
    card.update(over)
    return card


# --- 1. extract -----------------------------------------------------------

def test_extract_two_turns_both_answers_in_order():
    """Two tasks = two turns: the final visible answer of EACH turn is kept
    (a session-wide 'last answer only' would lose the first turn's), joined
    in order with LAST_ANSWER_JOIN. A harness user/message inside the turn
    (agent-instructions, runtime-context, ...) never splits it."""
    lines = [
        _session(),
        _user("task one"),
        _amsg([{"type": "text", "text": "first turn report"}], 2000),
        _huser("<system-reminder> injected context", "agent-instructions",
               2500),
        _amsg([{"type": "text", "text": "first turn final"}], 3000),
        _turn_end(4000),
        _user("task two"),
        _amsg([{"type": "text", "text": "second turn report"}], 5000),
        _turn_end(6000),
    ]
    card = extract.extract_card("/fake/session.v4.jsonl.zstd", lines=lines)
    la = card["last_answer"]
    assert la == ("first turn final" + extract.LAST_ANSWER_JOIN
                  + "second turn report"), la
    # the turn's LAST visible text wins, and the harness message did not
    # split the turn into two answers
    assert "first turn report" not in la, la
    assert la.count(extract.LAST_ANSWER_JOIN) == 1, la


def test_extract_next_user_turn_ends_previous_turn():
    """Without turn/end events, the next real user turn is the boundary: the
    previous turn's last visible text is still kept; the final turn is
    flushed at end of log."""
    lines = [
        _session(),
        _user("task one"),
        _amsg([{"type": "text", "text": "one report"}], 2000),
        _user("task two"),
        _amsg([{"type": "text", "text": "two report"}], 3000),
    ]
    card = extract.extract_card("/fake/x.zstd", lines=lines)
    assert card["last_answer"] == ("one report"
                                   + extract.LAST_ANSWER_JOIN
                                   + "two report"), card["last_answer"]


def test_extract_last_visible_within_turn():
    """Within a turn the LAST non-empty visible assistant text wins;
    reasoning-only, tool-call-only and whitespace-only messages never set
    it."""
    lines = [
        _session(),
        _user("fix the zeppelin"),
        _amsg([{"type": "text", "text": "  first conclusion  "}], 2000),
        _amsg([{"type": "reasoning", "text": "hidden chain of thought"}],
              3000),
        _amsg([{"type": "text", "text": "conclusion two"},
               {"type": "tool-call", "name": "bash"}], 4000),
        _amsg([{"type": "text", "text": "   "}], 5000),
    ]
    card = extract.extract_card("/fake/session.v4.jsonl.zstd", lines=lines)
    assert card["last_answer"] == "conclusion two", card["last_answer"]
    assert card["first_message"] == "fix the zeppelin", card["first_message"]


def test_extract_reasoning_only_last_does_not_overwrite():
    """A reasoning-only (or tool-call-only) message AFTER the turn's answer,
    as the turn's last message, does not overwrite that turn's answer."""
    lines = [
        _session(),
        _user("task"),
        _amsg([{"type": "text", "text": "the real answer"}], 2000),
        _amsg([{"type": "reasoning", "text": "hidden chain of thought"}],
              3000),
        _amsg([{"type": "tool-call", "name": "bash"}], 4000),
        _turn_end(5000),
    ]
    card = extract.extract_card("/fake/x.zstd", lines=lines)
    assert card["last_answer"] == "the real answer", card["last_answer"]


def test_extract_answer_under_turn_cap_is_kept_whole():
    """The old 2000-char head cap is gone: a turn answer within
    LAST_ANSWER_TURN_CHARS is stored whole (stripped)."""
    lines = [_session(),
             _user("task"),
             _amsg([{"type": "text", "text": "  " + "y" * 2500 + "  "}],
                   2000),
             _turn_end(3000)]
    card = extract.extract_card("/fake/x.zstd", lines=lines)
    assert card["last_answer"] == "y" * 2500, len(card["last_answer"])


def test_extract_long_answer_keeps_head_and_tail():
    """A turn answer over LAST_ANSWER_TURN_CHARS keeps its first and last
    LAST_ANSWER_TURN_KEEP chars: a finding near the END of a long report
    survives the cap."""
    head = "h" * extract.LAST_ANSWER_TURN_KEEP
    tail = "t" * extract.LAST_ANSWER_TURN_KEEP
    long = head + "M" * (10000 - 2 * extract.LAST_ANSWER_TURN_KEEP) + tail
    assert len(long) == 10000
    lines = [_session(),
             _user("task"),
             _amsg([{"type": "text", "text": long}], 2000),
             _turn_end(3000)]
    card = extract.extract_card("/fake/x.zstd", lines=lines)
    la = card["last_answer"]
    assert len(la) == extract.LAST_ANSWER_TURN_CHARS, len(la)
    assert la.startswith(head), la[:20]
    assert la.endswith(tail), la[-20:]
    assert "M" not in la, "the dropped middle must not be kept"


def test_extract_session_cap_keeps_most_recent_turns():
    """Over LAST_ANSWER_SESSION_CHARS total, the session keeps the MOST
    RECENT turns (whole), not the oldest ones."""
    sep = extract.LAST_ANSWER_JOIN
    per = extract.LAST_ANSWER_TURN_CHARS          # 8000 per turn answer
    n_turns = 5
    lines = [_session()]
    for i in range(1, n_turns + 1):
        lines.append(_user("task %d" % i))
        lines.append(_amsg([{"type": "text", "text": str(i) * per}],
                           2000 + i))
        lines.append(_turn_end(3000 + i))
    # 5 turns x 8000 + 4 seps = 40028 > 32000; drop turn 1 -> 32021 > 32000;
    # drop turn 2 -> 3 turns = 24014 <= 32000: turns 3, 4, 5 are kept
    expected = (str(3) * per + sep + str(4) * per + sep + str(5) * per)
    assert len(sep.join([str(i) * per for i in range(1, 6)])) == 40028
    card = extract.extract_card("/fake/x.zstd", lines=lines)
    la = card["last_answer"]
    assert la == expected, (len(la), la[:20])
    assert len(la) == 24014, len(la)
    assert str(1) * per not in la and str(2) * per not in la


def test_extract_no_visible_assistant_text():
    """A session with no visible assistant text has last_answer None."""
    lines = [_session(),
             _amsg([{"type": "reasoning", "text": "h"}], 2000),
             _amsg([{"type": "tool-call", "name": "bash"}], 3000)]
    card = extract.extract_card("/fake/x.zstd", lines=lines)
    assert card["last_answer"] is None


# --- 5. echo filtering: pasted search-result lines -------------------------

def test_strip_result_echoes_markers_prefixes_and_pairs():
    """Unit: a line is dropped when its stripped text — after an optional
    list/number marker ("#1 ", "1. ", "- ", "* ", "> ") — starts with
    "[card] " or "[familiar] ", or when it carries both "matched=" and
    "score=". Code fences and every other line are kept unchanged."""
    text = "\n".join([
        "Prose mentioning matched and score in a sentence.",   # kept
        "[card] session-x  snippet, no factors",               # prefix rule
        "[familiar] session-y  snippet",                       # prefix rule
        "  - [card] session-z  snippet",                       # marker + prefix
        "#1 [card] session-w  snippet",                        # marker + prefix
        "1. [card] session-v  snippet",                        # marker + prefix
        "* [familiar] session-u  snippet",                     # marker + prefix
        "```",                                                 # fence kept
        "code line",                                           # kept
        "```",                                                 # fence kept
        "matched=a and score=b together",                      # pair rule
        "score= alone is kept",                                # kept
        "matched= alone is kept",                              # kept
    ])
    out = extract.strip_result_echoes(text)
    assert out == "\n".join([
        "Prose mentioning matched and score in a sentence.",
        "```",
        "code line",
        "```",
        "score= alone is kept",
        "matched= alone is kept",
    ]), out


def test_strip_result_echoes_drops_bare_step_markers():
    """A session indexed mid-turn can store a bare progress marker
    ("STEP 3/4") as its whole final text: lines whose stripped text is
    only ^STEP \\d+/\\d+$ are dropped; markers mentioned inside a prose
    sentence stay."""
    text = ("STEP 3/4\n"
            "STEP 12/17\n"
            "  STEP 1/2  \n"
            "Prose mentioning STEP 4/9 inline.\n"
            "[card] session-x  matched=a:observed  score=1.0")
    assert extract.strip_result_echoes(text) == "Prose mentioning STEP 4/9 inline."


def test_extract_report_with_pasted_results_keeps_only_prose():
    """A report with prose + 3 pasted "[card] ..." lines + a numbered
    "#1 ... cov=5/7 score=..." line: only the prose survives into
    last_answer; the code fences around the paste stay."""
    report = "\n".join([
        "Top 3 for the AND query:",
        "```",
        "[card] session-19979264  2026-12-14T10:20:05  matched=last_answer:observed  bm25=6.20 recency=0.999 salience=2.0 session_sal=3.0 score=12.395  finding",
        "[card] session-ea0d5d35  2026-12-14T19:45:37  matched=last_answer:observed  bm25=10.74 recency=1.000 salience=1.0 session_sal=3.0 score=10.732  report",
        "[card] session-3ecd2aa2  2026-12-14T20:24:23  matched=last_answer:observed  bm25=10.12 recency=1.000 salience=1.0 session_sal=3.0 score=10.115  done",
        "#1 session-dade2544  matched=last_answer:observed  bm25=14.47 recency=1.000 salience=1.0 session_sal=2.6 cov=5/7 score=14.464  quote",
        "```",
        "The real finding lives in session-19979264: is_dropped_path drops every path under /tmp/.",
    ])
    lines = [_session(), _user("task"),
             _amsg([{"type": "text", "text": report}], 2000),
             _turn_end(3000)]
    card = extract.extract_card("/fake/x.zstd", lines=lines)
    la = card["last_answer"]
    expected = ("Top 3 for the AND query:\n```\n```\n"
                "The real finding lives in session-19979264: "
                "is_dropped_path drops every path under /tmp/.")
    assert la == expected, la
    for frag in ("[card]", "[familiar]", "matched=", "score=", "cov="):
        assert frag not in la, (frag, la)


def test_extract_prose_mentioning_matched_or_score_survives():
    """Prose that merely mentions 'matched' or 'score' in a sentence is
    indexed unchanged: only lines carrying BOTH 'matched=' and 'score='
    (or the [card]/[familiar] prefixes) are dropped."""
    report = ("The report showed which fields matched and printed the score "
              "of every hit.\nA sentence about ranking may say matched or "
              "score without being a result line.")
    lines = [_session(), _user("task"),
             _amsg([{"type": "text", "text": report}], 2000),
             _turn_end(3000)]
    card = extract.extract_card("/fake/x.zstd", lines=lines)
    assert card["last_answer"] == report, card["last_answer"]


# --- 2. index -------------------------------------------------------------

def test_index_last_answer_searchable():
    """A word present ONLY in last_answer is found by run_search and tagged
    matched=last_answer:observed."""
    tmp = tempfile.mkdtemp(prefix="libtest-lastanswer-")
    db = os.path.join(tmp, "library.db")
    con = sqlite3.connect(db)
    build_index.create_schema(con)
    word = "quendorphic"
    card = _make_card("session-aaaa1111",
                      last_answer="the %s conclusion" % word,
                      source_map={"last_answer": "observed"})
    # the word must appear ONLY in last_answer, nowhere else indexed
    assert word not in card["first_message"]
    assert word not in " ".join(card["files_touched"])
    assert word not in " ".join(card["bash_commands"])
    assert word not in card["cwd"]
    build_index.insert_card(con, card, "orphan", None, 0)
    con.commit()
    q = search.fts_query(word)
    lines, seen, hits = search.run_search(con, [word], q, None, NOW,
                                          max_lines=None)
    con.close()
    assert hits == ["session-aaaa1111"], hits
    assert any("matched=last_answer:observed" in l for l in lines), lines


# --- 3. schema guard (migration) ------------------------------------------

def test_insert_card_migrates_pre_last_answer_db():
    """insert_card migrates an existing pre-last_answer db (ALTER cards +
    rebuild cards_fts from cards) before inserting; the old card survives
    with last_answer NULL and stays searchable via its original columns."""
    tmp = tempfile.mkdtemp(prefix="libtest-lastanswer-")
    db = os.path.join(tmp, "old.db")
    con = sqlite3.connect(db)
    con.executescript(OLD_SCHEMA)
    con.execute(
        "INSERT INTO cards (id, first_message, start, end, cwd, files,"
        " bash_commands, familiar_terms, familiar_classes, command_classes,"
        " file_classes, commit_hashes, source_map, project)"
        " VALUES ('session-old1', 'oldcardtoken here',"
        " '2026-12-01T09:00:00', '2026-12-01T09:30:00', '/home/jkzero/work',"
        " '[]', '[]', '[]', '[]', '[]', '[]', '[]', '{}', 'orphan')")
    con.execute("INSERT INTO cards_fts VALUES"
                " ('session-old1', 'oldcardtoken here', '', '', '')")
    con.execute("INSERT INTO familiar_fts VALUES ('session-old1', '')")
    con.commit()
    # inserting a new card must migrate the db first
    word = "migrationworks"
    build_index.insert_card(con, _make_card("session-new2", last_answer=word),
                            "orphan", None, 0)
    con.commit()
    cols = [r[1] for r in con.execute("PRAGMA table_info(cards)")]
    fts = [r[1] for r in con.execute("PRAGMA table_info(cards_fts)")]
    assert cols[-1] == "last_answer", cols
    assert fts == ["id", "first_message", "files_text", "commands_text",
                   "cwd_text", "last_answer"], fts
    # the old card survived the cards_fts rebuild with last_answer NULL
    la = con.execute("SELECT last_answer FROM cards"
                     " WHERE id = 'session-old1'").fetchone()
    assert la == (None,), la
    # ... and is still searchable through its original first_message column
    q_old = search.fts_query("oldcardtoken")
    lines_old, _, hits_old = search.run_search(con, ["oldcardtoken"], q_old,
                                               None, NOW, max_lines=None)
    assert hits_old == ["session-old1"], hits_old
    # the new card is searchable through last_answer
    q_new = search.fts_query(word)
    lines_new, _, hits_new = search.run_search(con, [word], q_new, None, NOW,
                                               max_lines=None)
    assert hits_new == ["session-new2"], hits_new
    assert any("matched=last_answer:observed" in l for l in lines_new)
    con.close()


# --- 4. rebuild preserves a pre-last_answer card --------------------------

def test_rebuild_preserves_pre_last_answer_card():
    """build_index.main() preserves a card from a pre-last_answer db (padded
    with NULL last_answer, FTS row padded with ""), keeping its access stamp,
    instead of deleting it."""
    tmp = tempfile.mkdtemp(prefix="libtest-lastanswer-")
    db = os.path.join(tmp, "library.db")
    cards_jsonl = os.path.join(tmp, "cards.jsonl")
    # an existing pre-last_answer db with one stamped card
    con = sqlite3.connect(db)
    con.executescript(OLD_SCHEMA)
    con.execute(
        "INSERT INTO cards (id, first_message, start, end, cwd, files,"
        " bash_commands, familiar_terms, familiar_classes, command_classes,"
        " file_classes, commit_hashes, source_map, project, last_accessed,"
        " access_count)"
        " VALUES ('session-preserved', 'preservedtoken',"
        " '2026-12-01T09:00:00', '2026-12-01T09:30:00', '/home/jkzero/work',"
        " '[]', '[]', '[]', '[]', '[]', '[]', '[]', '{}', 'orphan',"
        " '2026-12-01T00:00:00', 7)")
    con.execute("INSERT INTO cards_fts VALUES"
                " ('session-preserved', 'preservedtoken', '', '', '')")
    con.execute("INSERT INTO familiar_fts VALUES ('session-preserved', '')")
    con.commit()
    con.close()
    # the new jsonl holds a DIFFERENT card, so 'session-preserved' must be
    # preserved (padded), not deleted
    with open(cards_jsonl, "w") as f:
        f.write(json.dumps(_make_card("session-newjsonl",
                                      last_answer="fresh answer")) + "\n")
    orig = build_index.find_git_repos
    build_index.find_git_repos = lambda: []
    argv = sys.argv
    sys.argv = ["build_index.py", "--cards", cards_jsonl, "--db", db]
    try:
        with contextlib.redirect_stdout(io.StringIO()):
            build_index.main()
    finally:
        sys.argv = argv
        build_index.find_git_repos = orig
    con = sqlite3.connect(db)
    ids = [r[0] for r in con.execute("SELECT id FROM cards ORDER BY id")]
    assert ids == ["session-newjsonl", "session-preserved"], ids
    la, ac, la_col = con.execute(
        "SELECT last_accessed, access_count, last_answer FROM cards"
        " WHERE id = 'session-preserved'").fetchone()
    assert (la, ac) == ("2026-12-01T00:00:00", 7), (la, ac)
    assert la_col is None, la_col          # padded with NULL
    # the preserved card's FTS row survived (not dropped, not orphaned)
    n = con.execute("SELECT COUNT(*) FROM cards_fts"
                    " WHERE id = 'session-preserved'").fetchone()[0]
    assert n == 1, n
    con.close()


def main():
    tests = [test_extract_two_turns_both_answers_in_order,
             test_extract_next_user_turn_ends_previous_turn,
             test_extract_last_visible_within_turn,
             test_extract_reasoning_only_last_does_not_overwrite,
             test_extract_answer_under_turn_cap_is_kept_whole,
             test_extract_long_answer_keeps_head_and_tail,
             test_extract_session_cap_keeps_most_recent_turns,
             test_extract_no_visible_assistant_text,
             test_strip_result_echoes_markers_prefixes_and_pairs,
             test_strip_result_echoes_drops_bare_step_markers,
             test_extract_report_with_pasted_results_keeps_only_prose,
             test_extract_prose_mentioning_matched_or_score_survives,
             test_index_last_answer_searchable,
             test_insert_card_migrates_pre_last_answer_db,
             test_rebuild_preserves_pre_last_answer_card]
    for t in tests:
        t()
        print("PASS %s" % t.__name__)
    print("PASS: all last_answer tests (%d)" % len(tests))


if __name__ == "__main__":
    main()
#!/usr/bin/env python3
"""library_open's query anchor picks the event covering the most terms.

2026-12-15 real case: library_open(id="claude-code-882dfc1a-...", query=
"hold electron 44.7.0 Linux port reason") anchored on unrelated events:
the old loop accepted ANY event containing ANY term and kept the first of
the highest CLASS_RANK, so common words ("linux", "port") plus a commit
class beat the event actually naming the query. The anchor now scores
each event by (number of distinct NON-COMMON query terms it contains,
CLASS_RANK): a term present in more than 50% of the session's events is
common and does not count (same idea as the search coverage of commit
09343ad); when every term is common, all of them count. Events with no
counted term are never anchors; a full tie keeps the earliest event.

The window rendering is observed through its cut point: OPEN_CHAR_CAP is
monkeypatched small so the window ends AT the anchor (the event after it
does not fit), and the trailer line "next: from_seq=<seq>" names the
first event past the window. Events carry unique markers (M1, M2, ...)
in their text/cmd; which markers appear tells which event was anchored.

Cases:
  a. a commit-class event containing only "linux port" loses to a bash
     event covering "hold electron 44.7.0" ("linux" is common: present
     in more than half of the events);
  b. a term present in every event does not make an event win (a
     commit-class event with only the common term is no longer the
     anchor);
  c. equal coverage -> higher class wins; equal coverage and class ->
     the earliest event wins;
  d. no event matches any term -> the existing error message;
  e. all terms common -> they all count (the fallback), coverage still
     ranks.

Hermetic: Claude Code .jsonl fixtures in a temp directory and a cards
row in a temp sqlite db; never touches data/library.db.

Run: .venv/bin/python -m pytest -q src/test_library_open_anchor.py
"""
import collections
import os
import sqlite3
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
import library_server as L  # noqa: E402
from test_library_open_cc import write_jsonl  # noqa: E402

FILL = "x" * 600  # long enough that the event after the anchor is cut


def user_line(text):
    return {"type": "user", "message": {"role": "user", "content": text}}


def tool_lines(n, cmd, result="ok"):
    """One Bash tool_use line + its matching tool_result line."""
    return [
        {"type": "assistant", "message": {"role": "assistant", "content": [
            {"type": "tool_use", "id": "tu_%d" % n, "name": "Bash",
             "input": {"command": cmd}}]}},
        {"type": "user", "message": {"role": "user", "content": [
            {"type": "tool_result", "tool_use_id": "tu_%d" % n,
             "is_error": False,
             "content": [{"type": "text", "text": result}]}]}},
    ]


def open_case(tmp_path, monkeypatch, sid, lines, query):
    """Run library_open through the server's code path on a fixture:
    a Claude Code .jsonl in tmp_path plus a cards row pointing at it in
    a temp sqlite db. READONLY and a small OPEN_CHAR_CAP keep the run
    hermetic and cut the window right after the anchor."""
    monkeypatch.setattr(L, "READONLY", True)
    monkeypatch.setattr(L, "OPEN_CHAR_CAP", 500)
    L._BUDGET.clear()
    path = str(tmp_path / (sid + ".jsonl"))
    write_jsonl(path, lines)
    db_path = str(tmp_path / "library.db")
    con = sqlite3.connect(db_path)
    con.execute("CREATE TABLE cards (id TEXT PRIMARY KEY, source TEXT,"
                " start TEXT, end TEXT, project TEXT, first_message TEXT)")
    con.execute("INSERT INTO cards VALUES (?, ?, '2026-12-15T10:00:00',"
                " '2026-12-15T11:00:00', 'fake-proj', 'fixture')",
                (sid, path))
    con.commit()
    con.close()
    db = L.Db(db_path)
    try:
        return L.library_open(db, sid, query, collections.OrderedDict())
    finally:
        db.close()


def text_of(res):
    assert res.get("isError") is False, res
    return res["content"][0]["text"]


def test_anchor_is_the_event_covering_the_most_terms(tmp_path, monkeypatch):
    # "linux" is in 4 of 5 events -> common, does not count. Event A
    # (commit class) covers only "port"; event B (bash other) covers
    # "hold electron 44.7.0". The old any-term + highest-class loop
    # anchored A and rendered its predecessor (M2); the new loop must
    # anchor B: the window is M3 (before) + M4 (anchor), cut before M5.
    lines = (
        [user_line("linux problem M1")]                        # seq 1
        + tool_lines(1, "ls linux M2")                         # seq 2
        + tool_lines(2, "git commit -m 'fix linux port M3'")   # seq 4, commit
        + tool_lines(3, "hold electron at 44.7.0 on linux M4")  # seq 6, other
        + [user_line("M5 " + FILL)]                            # seq 8
    )
    text = text_of(open_case(
        tmp_path, monkeypatch, "anchor-cover", lines,
        "hold electron 44.7.0 linux port reason"))
    assert "M4" in text            # the anchor is rendered
    assert "next: from_seq=8" in text  # the window ends at the anchor
    assert "M2" not in text        # the old anchor (commit) would show it
    assert "M5" not in text        # nothing past the anchor fits


def test_term_in_every_event_does_not_win(tmp_path, monkeypatch):
    # "the" is in every event -> common. The commit-class event with only
    # "the" is no longer the anchor (the old loop picked it); the bash
    # event with "fix" is. The window is M2 (before) + M3 (anchor), cut
    # before M4; M1 only appeared when the anchor was the earlier event.
    lines = (
        [user_line("the M1 linux thing")]                      # seq 1
        + tool_lines(1, "git commit -m 'the M2 build'")        # seq 2, commit
        + tool_lines(2, "echo 'the M3 fix applied'")           # seq 4, other
        + [user_line("the M4 " + FILL)]                        # seq 6
    )
    text = text_of(open_case(
        tmp_path, monkeypatch, "anchor-common", lines, "the fix"))
    assert "M3" in text
    assert "next: from_seq=6" in text
    assert "M1" not in text
    assert "M4" not in text


def test_equal_coverage_higher_class_wins(tmp_path, monkeypatch):
    # "alpha" and "beta" each occur once -> both counted, coverage 1 for
    # the bash-other event (M2) and the commit event (M3). Equal
    # coverage: the higher class anchors. The window is M2 (before) +
    # M3 (anchor); M1 only appeared if the earlier event anchored.
    lines = (
        [user_line("M1 setup")]                                # seq 1
        + tool_lines(1, "echo M2 alpha")                       # seq 2, other
        + tool_lines(2, "git commit -m 'M3 beta'")             # seq 4, commit
        + [user_line("M4 " + FILL)]                            # seq 6
    )
    text = text_of(open_case(
        tmp_path, monkeypatch, "anchor-class", lines, "alpha beta"))
    assert "M3" in text
    assert "next: from_seq=6" in text
    assert "M1" not in text
    assert "M4" not in text


def test_equal_coverage_and_class_earliest_wins(tmp_path, monkeypatch):
    # Two bash-other events, coverage 1 each (alpha / beta): the tie
    # keeps the earliest. The window is M1 (before) + M2 (anchor), cut
    # before the long M3 event; M1 appears only when the earlier event
    # is the anchor, and the trailer names the long event's seq.
    lines = (
        [user_line("M1 setup")]                                # seq 1
        + tool_lines(1, "echo M2 alpha")                       # seq 2, other
        + tool_lines(2, "echo M3 " + FILL + " beta")           # seq 4, other
        + [user_line("M4 tail")]                               # seq 6
    )
    text = text_of(open_case(
        tmp_path, monkeypatch, "anchor-earliest", lines, "alpha beta"))
    assert "M2" in text
    assert "M1" in text            # the predecessor of the earlier event
    assert "next: from_seq=4" in text  # the window ends at the earlier event
    assert "M3" not in text        # the later tied event is cut


def test_no_match_keeps_the_error_message(tmp_path, monkeypatch):
    lines = [user_line("nothing relevant M1")] + tool_lines(1, "echo M2")
    res = open_case(tmp_path, monkeypatch, "anchor-nomatch", lines,
                    "zzz qqq")
    assert res.get("isError") is True
    assert res["content"][0]["text"] == (
        "no event in anchor-nomatch contains any of: zzz, qqq")


def test_all_terms_common_counts_them_all(tmp_path, monkeypatch):
    # "alpha" and "beta" each occur in 3 of 4 events -> both common ->
    # the fallback counts them all. Coverage then ranks: the first event
    # covers both (like the last one) and wins the tie by order. Without
    # the fallback every event would cover 0 terms and the call would
    # error out.
    lines = (
        [user_line("alpha beta M1")]                           # seq 1, cov 2
        + tool_lines(1, "echo alpha M2")                       # seq 2, cov 1
        + tool_lines(2, "echo beta M3")                        # seq 4, cov 1
        + [user_line("alpha beta M4 " + FILL)]                 # seq 6, cov 2
    )
    text = text_of(open_case(
        tmp_path, monkeypatch, "anchor-fallback", lines, "alpha beta"))
    assert "M1" in text and "M2" in text  # the window starts at the anchor
    assert "next: from_seq=6" in text
    assert "M4" not in text
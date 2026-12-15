#!/usr/bin/env python3
"""Claude Code session logs are indexed as library cards with the SAME card
fields and rules as dsh cards (task 9.2, extract_cc.py).

Pins the extractor on small synthetic .jsonl fixtures written inside the
tests (hermetic: temp dirs, never touches data/):
  1. first_message: only the REAL HUMAN prompt fills it — a tool-result
     line (top-level toolUseResult or tool_result blocks), an isMeta line
     and a sidechain line are never the user, and harness-prefixed text is
     never the user (extract.HARNESS_PREFIXES, the dsh rule). Unparseable
     lines are skipped and counted (bad_lines), like dsh.
  2. files/bash: Edit -> write files first, Read -> read (cap 40, dsh
     order); Bash commands salience-ordered with retrieval excluded
     (n_retrieval counts them, they stay in familiar_terms); commit hashes
     come from non-error tool_result content (extract.COMMIT_RE), like dsh.
  3. last_answer: one answer per REAL HUMAN turn (the latest assistant text,
     text blocks only, never sidechain), echoes stripped, joined in order
     with extract.LAST_ANSWER_JOIN (dsh rules).
  4. id = "claude-code-" + the .jsonl file stem, unique per FILE (the
     sessionId stays out of the id: two files can share one sessionId);
     source = absolute path of the .jsonl (refresh/indexed_logs key on it).
     Two same-sessionId files also pin the rebuild flow: extract.main +
     build_index.main do not crash on them.
  5. find_cc_logs: *.jsonl directly inside each project folder (one level);
     deeper .jsonl files are counted and reported on stderr, never indexed;
     a missing root is skipped silently.
  6. first_message strips pasted-content wrapper tags (task 9.3): the inner
     text stays, leading blank lines around the tags go.

Run: python3 -m pytest src/test_extract_cc.py -q
     python3 src/test_extract_cc.py
"""
import contextlib
import io
import json
import os
import sqlite3
import sys
import tempfile

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
SRC = os.path.join(ROOT, "src")
if SRC not in sys.path:
    sys.path.insert(0, SRC)

import build_index
import extract
import extract_cc

SID = "8464dedf-deb0-466f-be55-9ce4e693f184"
T0 = "2026-12-14T10:00:00Z"


def _user(content, ts=T0, **over):
    """A type=='user' line (Claude Code log shape)."""
    ev = {"type": "user", "timestamp": ts, "cwd": "/repo/work",
          "sessionId": SID, "isSidechain": False,
          "message": {"role": "user", "content": content}}
    ev.update(over)
    return json.dumps(ev)


def _assistant(blocks, ts=T0, **over):
    """A type=='assistant' line (Claude Code log shape)."""
    ev = {"type": "assistant", "timestamp": ts, "cwd": "/repo/work",
          "sessionId": SID, "isSidechain": False,
          "message": {"role": "assistant", "content": blocks}}
    ev.update(over)
    return json.dumps(ev)


def _text(t):
    return {"type": "text", "text": t}


def _tool_use(tid, name, **inp):
    return {"type": "tool_use", "id": tid, "name": name, "input": inp}


def _tool_result(tid, content, is_error=False):
    b = {"type": "tool_result", "tool_use_id": tid, "content": content}
    if is_error:
        b["is_error"] = True
    return b


def _fixture(d, lines, name=SID + ".jsonl"):
    """Write the fixture lines to <d>/<name>.jsonl and return the path."""
    path = os.path.join(d, name)
    with open(path, "w") as f:
        f.write("\n".join(lines) + "\n")
    return path


# --- 1. first_message ------------------------------------------------------

def test_first_message_only_real_human_prompt():
    """toolUseResult/tool_result lines, isMeta and sidechain lines are never
    the user; harness-prefixed text is never the user (dsh rule). Unparseable
    lines are counted (bad_lines), like dsh. cwd/start come from the log."""
    lines = [
        # a tool result (top-level toolUseResult + tool_result block)
        _user([_tool_result("t1", "ok")], toolUseResult={"stdout": "ok"}),
        # a tool result without toolUseResult
        _user([_tool_result("t2", "ok too")]),
        # harness-injected (isMeta) and sidechain lines: not the user
        _user("meta note", isMeta=True),
        _user("sidechain note", isSidechain=True),
        # harness-prefixed text is never the user (dsh rule)
        _user("<system-reminder> injected context"),
        "not json at all",
        # the REAL HUMAN prompt
        _user("fix the zeppelin"),
    ]
    with tempfile.TemporaryDirectory() as d:
        card = extract_cc.extract_cc_card(_fixture(d, lines))
    assert card["first_message"] == "fix the zeppelin", card["first_message"]
    assert card.get("bad_lines") == 1, card.get("bad_lines")
    assert card["cwd"] == "/repo/work", card["cwd"]
    assert card["start"] == "2026-12-14T10:00:00", card["start"]
    assert card["end"] == "2026-12-14T10:00:00", card["end"]


# --- 2. files and bash commands (dsh rules) --------------------------------

def test_files_and_bash_commands_follow_dsh_rules():
    """Edit -> write files first, Read -> read (dsh order and cap); Bash
    commands salience-ordered, retrieval excluded from bash_commands but
    counted (n_retrieval) and kept in familiar_terms; commit hashes from
    non-error tool_result content (COMMIT_RE), like dsh."""
    lines = [
        _user("edit, read and run", ts="2026-12-14T10:00:00Z"),
        _assistant([
            _tool_use("t1", "Edit", file_path="/repo/a.py"),
            _tool_use("t2", "Read", file_path="/repo/b.py"),
            _tool_use("t3", "Bash", command="git commit -m x"),
            _tool_use("t4", "Bash", command="grep zeppelin src"),
            _tool_use("t5", "Bash", command="ls"),
        ], ts="2026-12-14T10:00:05Z"),
        _user([_tool_result("t1", "updated"),
               _tool_result("t3", "[main 1a2b3c4] feat: thing")],
              toolUseResult={}, ts="2026-12-14T10:00:06Z"),
        _user([_tool_result("t4", "src/a.py:42:zeppelin"),
               _tool_result("t5", "oops", is_error=True)],
              ts="2026-12-14T10:00:07Z"),
    ]
    with tempfile.TemporaryDirectory() as d:
        card = extract_cc.extract_cc_card(_fixture(d, lines))
    # files: written first, then read (dsh order)
    assert card["files_touched"] == ["/repo/a.py", "/repo/b.py"], \
        card["files_touched"]
    assert card["file_classes"] == ["write", "read"], card["file_classes"]
    # bash: salience order — the errored "ls" (0) before "git commit -m x"
    # (1); the retrieval "grep zeppelin src" never appears (dsh rule)
    assert card["bash_commands"] == ["ls", "git commit -m x"], \
        card["bash_commands"]
    assert card["command_classes"] == ["error", "commit"], \
        card["command_classes"]
    assert card["commit_hashes"] == ["1a2b3c4"], card["commit_hashes"]
    assert card["n_commits"] == 1, card["n_commits"]
    assert card["error_count"] == 1, card["error_count"]
    assert card["tool_call_count"] == 5, card["tool_call_count"]
    assert card["n_writes"] == 1, card["n_writes"]
    assert card["n_retrieval"] == 1, card["n_retrieval"]
    # familiar_terms is lossless: retrieval commands stay in
    assert card["familiar_terms"] == ["/repo/a.py", "/repo/b.py",
                                      "git commit -m x", "grep zeppelin src",
                                      "ls"], card["familiar_terms"]
    assert card["familiar_classes"] == ["write", "read", "commit",
                                        "retrieval", "error"], \
        card["familiar_classes"]


# --- 3. last_answer (dsh turn rules) ----------------------------------------

def test_last_answer_two_turns_joined_echoes_stripped():
    """One answer per REAL HUMAN turn (the latest assistant text, text
    blocks only, never sidechain), pasted search-result lines stripped,
    joined in order with LAST_ANSWER_JOIN (dsh rules)."""
    lines = [
        _user("task one", ts="2026-12-14T10:00:00Z"),
        _assistant([_text("answer one\n"
                          "[card] sid-x matched=last_answer:observed "
                          "score=1.5")], ts="2026-12-14T10:00:01Z"),
        # a sidechain assistant text never becomes the turn's answer
        _assistant([_text("sidechain noise")], isSidechain=True,
                   ts="2026-12-14T10:00:02Z"),
        _user("task two", ts="2026-12-14T10:00:03Z"),
        # thinking blocks are not visible text (dsh visible_text rule)
        _assistant([_text("answer two"),
                    {"type": "thinking", "thinking": "hidden"}],
                   ts="2026-12-14T10:00:04Z"),
    ]
    with tempfile.TemporaryDirectory() as d:
        card = extract_cc.extract_cc_card(_fixture(d, lines))
    la = card["last_answer"]
    assert la == ("answer one" + extract.LAST_ANSWER_JOIN + "answer two"), la
    assert "score=" not in la, la          # echo lines stripped
    assert "sidechain noise" not in la, la
    assert "hidden" not in la, la


# --- 4. id and source -------------------------------------------------------

def test_first_message_paste_wrapper_tags_stripped():
    """Task 9.3: pasted-content wrapper tags never reach first_message —
    the inner text stays. Real logs carry <pasted_content id="..."> ...
    </pasted_content id="..."> (1188 occurrences, probed 2026-12-14); the
    bare <pasted_content> form also occurs. Leading blank lines around the
    tags go too."""
    text = ('\n\n<pasted_content id="401b">\n'
            'HILO B — confirm the runner before step 2.\n'
            'Formato: lo hecho / lo bloqueado.\n'
            '</pasted_content id="401b">\n')
    lines = [_user(text), _assistant([_text("ok")])]
    with tempfile.TemporaryDirectory() as d:
        card = extract_cc.extract_cc_card(_fixture(d, lines))
    fm = card["first_message"]
    assert "pasted_content" not in fm, fm
    assert fm == ("HILO B — confirm the runner before step 2.\n"
                  "Formato: lo hecho / lo bloqueado.\n\n"), fm
    # the bare-tag form: same rule (helper level)
    assert extract_cc.strip_paste_wrappers(
        "a<pasted_content>b</pasted_content>c") == "abc"


def test_id_prefix_and_source_is_path():
    """id = 'claude-code-' + the file stem (the sessionId stays OUT of the
    id: two files can share one sessionId and a duplicate id crashes
    build_index); source = absolute path of the .jsonl (refresh/indexed_logs
    key on it)."""
    lines = [_user("hi")]
    with tempfile.TemporaryDirectory() as d:
        path = _fixture(d, lines, name="deadbeef-0000-1111-2222-333344445555.jsonl")
        card = extract_cc.extract_cc_card(path)
    assert card["id"] == ("claude-code-deadbeef-0000-1111-2222-333344445555"), card["id"]
    assert SID not in card["id"], card["id"]
    assert card["source"] == path, card["source"]
    assert os.path.isabs(card["source"]), card["source"]


def test_same_session_id_two_files_two_ids_and_rebuild_does_not_crash():
    """Two log files sharing one sessionId (forked/rewritten segments, 3 of
    the 81 real logs) get two distinct ids — the stem, not the sessionId —
    and the rebuild flow extract.main -> build_index.main does not crash on
    them (a duplicate id fails with UNIQUE cards.id)."""
    with tempfile.TemporaryDirectory() as d:
        cc_root = os.path.join(d, "cc")
        proj = os.path.join(cc_root, "-repo-work")
        os.makedirs(proj)
        lines = [_user("hello"), _assistant([_text("hi")])]
        _fixture(proj, lines, name="aaaa1111-0000-1111-2222-333344445555.jsonl")
        _fixture(proj, lines, name="bbbb2222-0000-1111-2222-333344445555.jsonl")
        dsh_root = os.path.join(d, "dsh")  # empty: no dsh logs
        os.makedirs(dsh_root)
        cards_jsonl = os.path.join(d, "cards.jsonl")
        db = os.path.join(d, "library.db")
        # this test sets its own CC root (conftest points it at an empty dir)
        old_env = os.environ.get("BIBLIOTECA_CC_ROOT")
        old_argv = sys.argv
        old_repos = build_index.find_git_repos
        os.environ["BIBLIOTECA_CC_ROOT"] = cc_root
        build_index.find_git_repos = lambda: []
        try:
            sys.argv = ["extract.py", "--root", dsh_root, "--out", cards_jsonl]
            with contextlib.redirect_stdout(io.StringIO()):
                extract.main()
            sys.argv = ["build_index.py", "--cards", cards_jsonl, "--db", db]
            with contextlib.redirect_stdout(io.StringIO()):
                build_index.main()
        finally:
            sys.argv = old_argv
            build_index.find_git_repos = old_repos
            if old_env is None:
                os.environ.pop("BIBLIOTECA_CC_ROOT", None)
            else:
                os.environ["BIBLIOTECA_CC_ROOT"] = old_env
        cards = [json.loads(l) for l in open(cards_jsonl, encoding="utf-8")]
        assert len(cards) == 2, cards
        ids = sorted(c["id"] for c in cards)
        assert ids == ["claude-code-aaaa1111-0000-1111-2222-333344445555",
                       "claude-code-bbbb2222-0000-1111-2222-333344445555"], ids
        assert all(SID not in c["id"] for c in cards), ids
        con = sqlite3.connect(db)
        rows = sorted(r[0] for r in con.execute("SELECT id FROM cards"))
        con.close()
        assert rows == ids, rows


# --- 5. find_cc_logs --------------------------------------------------------

def test_find_cc_logs_one_level_and_deeper_count():
    """*.jsonl directly inside each project folder (one level) are returned;
    deeper .jsonl files are counted and printed, never returned; a missing
    root is skipped silently."""
    with tempfile.TemporaryDirectory() as d:
        root = os.path.join(d, "projects")
        os.makedirs(os.path.join(root, "-repo-a"))
        os.makedirs(os.path.join(root, "-repo-b", "sub", "agents"))
        open(os.path.join(root, "-repo-a", "s1.jsonl"), "w").write("{}")
        open(os.path.join(root, "-repo-a", "s2.jsonl"), "w").write("{}")
        open(os.path.join(root, "-repo-b", "s3.jsonl"), "w").write("{}")
        open(os.path.join(root, "-repo-b", "sub", "agents", "deep.jsonl"),
             "w").write("{}")
        open(os.path.join(root, "loose.jsonl"), "w").write("{}")
        buf = io.StringIO()
        with contextlib.redirect_stderr(buf):
            logs = extract_cc.find_cc_logs(root)
        assert logs == [os.path.join(root, "-repo-a", "s1.jsonl"),
                        os.path.join(root, "-repo-a", "s2.jsonl"),
                        os.path.join(root, "-repo-b", "s3.jsonl")], logs
        assert "1 deeper" in buf.getvalue(), buf.getvalue()
        # a missing root: skipped silently (no error, no print)
        buf2 = io.StringIO()
        with contextlib.redirect_stderr(buf2):
            assert extract_cc.find_cc_logs(os.path.join(d, "missing")) == []
        assert buf2.getvalue() == "", buf2.getvalue()


def main():
    tests = [test_first_message_only_real_human_prompt,
             test_first_message_paste_wrapper_tags_stripped,
             test_files_and_bash_commands_follow_dsh_rules,
             test_last_answer_two_turns_joined_echoes_stripped,
             test_id_prefix_and_source_is_path,
             test_same_session_id_two_files_two_ids_and_rebuild_does_not_crash,
             test_find_cc_logs_one_level_and_deeper_count]
    for t in tests:
        t()
        print("PASS %s" % t.__name__)
    print("PASS: all extract_cc tests (%d)" % len(tests))


if __name__ == "__main__":
    main()
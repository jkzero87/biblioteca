#!/usr/bin/env python3
"""Index Claude Code session logs as library cards (task 9.2).

Claude Code keeps one JSONL log per session under
~/.claude/projects/<project>/<uuid>.jsonl (override the root with the
BIBLIOTECA_CC_ROOT env var). This module turns those logs into cards with
EXACTLY the same fields and rules as the dsh cards (extract.extract_card),
reusing its helpers (strip_result_echoes, join_turn_answers, is_retrieval,
salience_prio, COMMIT_RE via add_commit_hashes, the caps) — no search,
scoring or schema change.

Log format (probed 2026-12-14, task 9.1):
  - every line is a JSON object with a top-level "type"; only "user" and
    "assistant" lines matter, every other type is bookkeeping (queue-
    operation, attachment, system, file-history-snapshot, cost-state,
    custom-title, agent-name, last-prompt, atis-latch, ...) and is ignored.
  - "timestamp" (ISO 8601, UTC), "cwd", "sessionId" and "gitBranch" are
    top-level on user/assistant lines.
  - a user line is a TOOL RESULT when it has a top-level "toolUseResult"
    key or message.content carries "tool_result" blocks; it is a REAL HUMAN
    prompt when type=="user", no toolUseResult, content is a str or
    text/image blocks, isMeta is not true and isSidechain is not true.
  - assistant message.content blocks: "text", "thinking", "tool_use"
    (Bash -> input.command; Read/Edit/Write/MultiEdit -> input.file_path;
    NotebookEdit -> input.notebook_path).

Card fields (same as dsh):
  id               <- "claude-code-" + the .jsonl file stem, unique per FILE:
                      real sessions can span two files with the SAME
                      sessionId (forked/rewritten segments, 3 of 81 logs on
                      2026-12-14), and a duplicate id crashes build_index
                      (UNIQUE cards.id), so the sessionId stays out of the id
  source           <- absolute path of the .jsonl (indexed_logs keys on it)
  start / end      <- min / max timestamp over user/assistant lines only,
                      same output format as dsh (extract.format_card_time)
  cwd              <- cwd of the first user line
  first_message    <- first REAL HUMAN prompt text, [:300]; harness text
                      (extract.HARNESS_PREFIXES) is never the user, like dsh;
                      pasted-content wrapper tags stripped, inner text stays
                      (strip_paste_wrappers, task 9.3)
  last_answer      <- per REAL HUMAN turn, the latest assistant text (text
                      blocks only, never sidechain), strip_result_echoes,
                      then cap_turn_answer + join_turn_answers (dsh rules)
  files_touched    <- Edit/Write/MultiEdit/NotebookEdit -> "write", Read ->
                      "read"; writes first, cap 40 (dsh order)
  bash_commands    <- Bash commands with the dsh rules (salience order,
                      retrieval excluded, cap 30 x 120 chars)
  familiar_terms   <- file paths of those tools + every distinct bash
                      command (each [:300]), lossless, first-seen order
  tool_call_count  <- tool_use blocks
  error_count      <- tool_result blocks with is_error true
  commit_hashes    <- COMMIT_RE over non-error tool_result content, cap 20
  n_writes/n_commits/n_retrieval/n_new_files/source_map: dsh semantics

Usage:
  python3 -c "import extract_cc; print(len(extract_cc.find_cc_logs()))"
"""
import datetime
import json
import os
import re
import sys
from collections import OrderedDict

from extract import (
    FAMILIAR_CMD_CHARS,
    add_commit_hashes,
    build_familiar_classes,
    files_display_lists,
    format_card_time,
    is_retrieval,
    join_turn_answers,
    select_bash_commands,
    starts_with_harness_prefix,
    strip_result_echoes,
    text_of,
    visible_text,
    SOURCE_MAP,
)

DEFAULT_CC_ROOT = os.path.expanduser("~/.claude/projects")

# Claude Code tools that write files (task 9.2): Edit/Write/MultiEdit carry
# input.file_path, NotebookEdit carries input.notebook_path. Read only reads.
CC_WRITE_TOOLS = {"Edit": "file_path", "Write": "file_path",
                  "MultiEdit": "file_path", "NotebookEdit": "notebook_path"}
CC_READ_TOOLS = {"Read": "file_path"}

# Claude Code wraps pasted content in <pasted_content id="..."> ... </...>
# tags (probed 2026-12-14: 1188 occurrences in the real logs, always the
# id-attribute form or bare). first_message keeps the inner text, never the
# wrapper tags (task 9.3).
PASTE_TAG_RE = re.compile(r"<\/?pasted_content[^>]*>")


def strip_paste_wrappers(text):
    """Remove pasted-content wrapper tags (task 9.3): <pasted_content ...>
    and </pasted_content ...> (with or without the id attribute), plus the
    leading blank lines around them. The inner text stays."""
    text = PASTE_TAG_RE.sub("", text)
    lines = text.split("\n")
    while lines and not lines[0].strip():
        lines.pop(0)
    return "\n".join(lines)


def cc_root():
    """The Claude Code projects root: env BIBLIOTECA_CC_ROOT or the default."""
    return os.environ.get("BIBLIOTECA_CC_ROOT") or DEFAULT_CC_ROOT


def find_cc_logs(root=None):
    """The Claude Code session logs to index: *.jsonl files directly inside
    each project folder (one level) under root (default: env
    BIBLIOTECA_CC_ROOT or ~/.claude/projects). .jsonl files deeper than one
    level (e.g. subagent logs in <project>/<uuid>/subagents/) are counted
    and reported on stderr, never indexed (stdout belongs to the MCP server
    when refresh runs inside it). A missing root is skipped silently:
    refresh must never fail on it."""
    if root is None:
        root = cc_root()
    if not os.path.isdir(root):
        return []
    logs = []
    deeper = 0
    for name in sorted(os.listdir(root)):
        pdir = os.path.join(root, name)
        if not os.path.isdir(pdir):
            continue
        for fname in sorted(os.listdir(pdir)):
            if fname.endswith(".jsonl"):
                logs.append(os.path.join(pdir, fname))
        for dirpath, _dirnames, filenames in os.walk(pdir):
            if dirpath == pdir:
                continue  # the one level is already collected above
            deeper += sum(1 for f in filenames if f.endswith(".jsonl"))
    print("cc logs: %d file(s) under %s; %d deeper .jsonl not indexed"
          % (len(logs), root, deeper), file=sys.stderr)
    return logs


def _parse_timestamp(ts):
    """ISO-8601 Claude Code timestamp -> aware UTC datetime; None when
    missing or unparseable."""
    if not isinstance(ts, str):
        return None
    try:
        dt = datetime.datetime.fromisoformat(ts.replace("Z", "+00:00"))
    except ValueError:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=datetime.timezone.utc)
    return dt


def _user_line_kind(ev):
    """'tool_result' | 'human' | 'other' for a type=='user' line.

    tool_result: a top-level "toolUseResult" key, or message.content
    carrying "tool_result" blocks — the result of a tool Claude Code ran.
    human: content is a str or text/image blocks, isMeta and isSidechain are
    not true — a REAL prompt typed by the user.
    other: harness-injected (isMeta) or sidechain lines; never a prompt.
    """
    if "toolUseResult" in ev:
        return "tool_result"
    m = ev.get("message")
    content = m.get("content") if isinstance(m, dict) else None
    if isinstance(content, str):
        kind = "human"
    elif isinstance(content, list):
        types = {b.get("type") for b in content if isinstance(b, dict)}
        if "tool_result" in types:
            return "tool_result"
        if not types or not types <= {"text", "image"}:
            return "other"
        kind = "human"
    else:
        return "other"
    if ev.get("isMeta") is True or ev.get("isSidechain") is True:
        return "other"
    return kind


def extract_cc_card(path):
    """One card per Claude Code session log, with exactly the dsh card
    fields. Plain read: the logs are .jsonl, not zstd. Unparseable lines
    are skipped and counted (bad_lines), like dsh."""
    card = {
        "id": None,
        "source": path,
        "start": None,
        "end": None,
        "cwd": None,
        "first_message": None,
        "last_answer": None,
        "files_touched": [],
        "bash_commands": [],
        "familiar_terms": [],
        "familiar_classes": [],
        "tool_call_count": 0,
        "error_count": 0,
        "commit_hashes": [],
    }
    written = OrderedDict()   # path -> first-seen order (write tool calls)
    readonly = OrderedDict()  # path -> first-seen order (Read)
    familiar = OrderedDict()  # lossless terms (paths + bash commands)
    bash_calls = []           # (full_command, tool_use id) in order
    call_errors = {}          # tool_use id -> True if its result is_error
    commits = OrderedDict()
    paths_seen = set()        # every file path in this session (n_new_files)
    n_writes = 0              # write tool calls carrying a path
    n_retrieval = 0           # bash calls that only search (never evidence)
    bad_lines = 0
    min_t = None
    max_t = None
    first_user = False
    turn_answers = []
    current_turn_answer = None
    with open(path, "r", encoding="utf-8", errors="replace") as f:
        for raw in f:
            line = raw.strip()
            if not line:
                continue
            try:
                ev = json.loads(line)
            except Exception:
                bad_lines += 1
                continue
            if not isinstance(ev, dict):
                bad_lines += 1
                continue
            et = ev.get("type")
            if et not in ("user", "assistant"):
                continue  # every other type is bookkeeping: never indexed
            ts = _parse_timestamp(ev.get("timestamp"))
            if ts is not None:
                if min_t is None or ts < min_t:
                    min_t = ts
                if max_t is None or ts > max_t:
                    max_t = ts
            if et == "user":
                if not first_user:
                    first_user = True
                    card["cwd"] = ev.get("cwd")
                kind = _user_line_kind(ev)
                if kind == "human":
                    # a real human turn starts here: the previous turn is
                    # over, so its latest assistant text is that turn's
                    # answer (the dsh turn boundary)
                    if current_turn_answer is not None:
                        turn_answers.append(current_turn_answer)
                        current_turn_answer = None
                    if not card["first_message"]:
                        m = ev.get("message")
                        text = text_of(m.get("content")) if isinstance(m, dict) else ""
                        # harness text (HARNESS_PREFIXES) is never the user,
                        # and an empty text says nothing: neither fills
                        # first_message; the next non-empty prompt does.
                        # Pasted-content wrapper tags are stripped, the
                        # inner text stays (task 9.3)
                        if text.strip() and not starts_with_harness_prefix(text):
                            card["first_message"] = strip_paste_wrappers(text)[:300]
                elif kind == "tool_result":
                    m = ev.get("message")
                    content = m.get("content") if isinstance(m, dict) else None
                    if isinstance(content, list):
                        for b in content:
                            if not isinstance(b, dict) or b.get("type") != "tool_result":
                                continue
                            if b.get("is_error") is True:
                                card["error_count"] += 1
                                tid = b.get("tool_use_id")
                                if tid is not None:
                                    call_errors[str(tid)] = True
                            else:
                                add_commit_hashes(commits, text_of(b.get("content")))
            else:  # assistant
                m = ev.get("message") if isinstance(ev.get("message"), dict) else {}
                # the turn's answer: the latest assistant text (text blocks
                # only, never sidechain), echoes stripped at capture — the
                # dsh visible_text/strip_result_echoes rules
                if ev.get("isSidechain") is not True:
                    text = visible_text(m)
                    if text.strip():
                        cleaned = strip_result_echoes(text.strip())
                        if cleaned.strip():
                            current_turn_answer = cleaned
                content = m.get("content")
                if isinstance(content, list):
                    for b in content:
                        if not isinstance(b, dict) or b.get("type") != "tool_use":
                            continue
                        card["tool_call_count"] += 1
                        name = b.get("name")
                        inp = b.get("input") if isinstance(b.get("input"), dict) else {}
                        if name == "Bash":
                            cmd = inp.get("command")
                            if isinstance(cmd, str):
                                tid = b.get("id")
                                bash_calls.append(
                                    (cmd, str(tid) if tid is not None else None))
                                if is_retrieval(cmd):
                                    n_retrieval += 1
                                # familiar_terms is lossless: retrieval stays here
                                if cmd[:FAMILIAR_CMD_CHARS] not in familiar:
                                    familiar[cmd[:FAMILIAR_CMD_CHARS]] = None
                        elif name in CC_WRITE_TOOLS:
                            v = inp.get(CC_WRITE_TOOLS[name])
                            if isinstance(v, str) and v:
                                if v not in familiar:
                                    familiar[v] = None
                                paths_seen.add(v)
                                if v not in written:
                                    written[v] = None
                                    readonly.pop(v, None)
                                n_writes += 1
                        elif name in CC_READ_TOOLS:
                            v = inp.get(CC_READ_TOOLS[name])
                            if isinstance(v, str) and v:
                                if v not in familiar:
                                    familiar[v] = None
                                paths_seen.add(v)
                                if v not in readonly:
                                    readonly[v] = None
    # the last turn may have no following prompt (the log ends inside it):
    # flush its pending answer, then build last_answer with the dsh rules
    if current_turn_answer is not None:
        turn_answers.append(current_turn_answer)
    card["last_answer"] = join_turn_answers(turn_answers)
    # the id is unique per FILE (the stem), never the sessionId: two files
    # can share a sessionId (forked/rewritten segments) and a duplicate id
    # would crash build_index (UNIQUE cards.id)
    card["id"] = "claude-code-" + os.path.splitext(os.path.basename(path))[0]
    card["start"] = format_card_time(min_t) if min_t else None
    card["end"] = format_card_time(max_t) if max_t else None
    # display files: written first, then only-read, chronological inside each
    # group (the dsh order and cap)
    files_display, file_classes = files_display_lists(written, readonly)
    card["files_touched"] = files_display
    card["file_classes"] = file_classes
    # display bash commands: salience-ordered, deterministic; RETRIEVAL
    # commands never appear (searching is not evidence)
    card["bash_commands"], card["command_classes"] = select_bash_commands(
        bash_calls, call_errors)
    # one class per familiar term (the dsh fix pass 2 rule)
    card["familiar_terms"] = list(familiar)
    card["familiar_classes"] = build_familiar_classes(
        familiar, written, readonly, bash_calls, call_errors, OrderedDict())
    card["commit_hashes"] = list(commits)
    card["n_writes"] = n_writes
    card["n_commits"] = len(commits)
    card["n_retrieval"] = n_retrieval
    card["source_map"] = dict(SOURCE_MAP)
    card["_paths"] = paths_seen  # consumed by main()/refresh() for n_new_files
    if bad_lines:
        card["bad_lines"] = bad_lines
    return card
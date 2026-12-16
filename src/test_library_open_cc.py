#!/usr/bin/env python3
"""decode_session reads plain Claude Code .jsonl logs directly (src/library_server.py).

2026-12-15: the claude-code-<stem> cards (extract_cc) have source = a plain
Claude Code .jsonl, not a zstd dsh session log. decode_session always ran
`zstd -dc` on it, so library_open failed with "zstd: unsupported format"
(real case: claude-code-e32eaa83-d361-4411-946a-ee2c8372f5bc). decode_session
now branches on the extension: ".jsonl" is read as UTF-8 text and parsed with
parse_cc_events (the same event shapes as parse_events, seq = 1-based line
number, reusing the extract_cc helpers); everything else keeps the zstd path.

Tests:
  1. a synthetic Claude Code log (human prompt, assistant text + Bash
     tool_use, matching tool_result, final assistant text, a thinking-only
     line) decodes to exactly user, assistant, tool (result filled),
     assistant — with seq = line numbers and nothing for the thinking line;
  2. a non-Bash tool keeps its name with json.dumps of its input, and an
     is_error tool_result marks the tool event;
  3. a ".zstd" path still goes through zstd -dc (unchanged behaviour).

Hermetic: fixtures in a temp directory; never touches data/library.db.

Run: python3 -m pytest -q src/test_library_open_cc.py
"""
import collections
import json
import os
import subprocess
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
import library_server as L  # noqa: E402


def write_jsonl(path, lines):
    """One JSON object per line (the Claude Code log format)."""
    with open(path, "w", encoding="utf-8") as f:
        for ev in lines:
            f.write(json.dumps(ev) + "\n")


def test_decode_cc_jsonl(tmp_path):
    path = str(tmp_path / "e32eaa83-d361-4411-946a-ee2c8372f5bc.jsonl")
    write_jsonl(path, [
        # 1: real human prompt (pasted-content wrapper tags stripped)
        {"type": "user", "message": {"role": "user",
         "content": '<pasted_content id="p1">fix the decoder</pasted_content>'}},
        # 2: assistant text block + a Bash tool_use
        {"type": "assistant", "message": {"role": "assistant", "content": [
            {"type": "text", "text": "Looking at the decoder."},
            {"type": "tool_use", "id": "tu_1", "name": "Bash",
             "input": {"command": "ls -la"}}]}},
        # 3: the matching tool_result (is_error false) fills the tool event
        {"type": "user", "message": {"role": "user", "content": [
            {"type": "tool_result", "tool_use_id": "tu_1", "is_error": False,
             "content": [{"type": "text", "text": "total 0"}]}]}},
        # 4: assistant final text
        {"type": "assistant", "message": {"role": "assistant", "content": [
            {"type": "text", "text": "Done."}]}},
        # 5: thinking-only assistant line: never an event
        {"type": "assistant", "message": {"role": "assistant", "content": [
            {"type": "thinking", "thinking": "hmm"}]}},
    ])
    cache = collections.OrderedDict()
    events = L.decode_session(path, cache)
    assert events == [
        {"kind": "user", "seq": 1, "text": "fix the decoder"},
        {"kind": "assistant", "seq": 2, "text": "Looking at the decoder."},
        {"kind": "tool", "seq": 2, "name": "bash", "cmd": "ls -la",
         "result": "total 0", "is_error": False},
        {"kind": "assistant", "seq": 4, "text": "Done."},
    ]
    # same LRU cache: the second call returns the cached events
    assert L.decode_session(path, cache) is events


def test_decode_cc_non_bash_tool_and_error(tmp_path):
    path = str(tmp_path / "cccc0000-0000-0000-0000-00000000000c.jsonl")
    write_jsonl(path, [
        {"type": "user", "message": {"role": "user", "content": "read it"}},
        {"type": "assistant", "message": {"role": "assistant", "content": [
            {"type": "tool_use", "id": "tu_r", "name": "Read",
             "input": {"file_path": "/tmp/x.py"}}]}},
        {"type": "user", "message": {"role": "user", "content": [
            {"type": "tool_result", "tool_use_id": "tu_r", "is_error": True,
             "content": "file not found"}]}},
    ])
    events = L.decode_session(path, collections.OrderedDict())
    assert events == [
        {"kind": "user", "seq": 1, "text": "read it"},
        {"kind": "tool", "seq": 2, "name": "Read",
         "cmd": '{"file_path": "/tmp/x.py"}',
         "result": "file not found", "is_error": True},
    ]


# dsh log shapes (parse_events), zstd-compressed: the .zstd path is untouched
ZSTD_LINES = [
    {"type": "user/message", "seq": 1,
     "data": {"source": {"kind": "user"},
              "content": [{"type": "text", "text": "hola"}]}},
    {"type": "assistant/message", "seq": 2,
     "data": {"message": {"content": [{"type": "text", "text": "hola también"}]}}},
    {"type": "tool/call", "seq": 3,
     "data": {"name": "bash", "arguments": {"command": "ls"},
              "message": {"toolCallId": "c1"}}},
    {"type": "tool/result", "seq": 4,
     "data": {"message": {"toolCallId": "c1",
                          "content": [{"type": "text", "text": "out"}],
                          "isError": False}}},
]


def test_zstd_path_still_goes_through_zstd(tmp_path):
    path = str(tmp_path / "session.v4.jsonl.zstd")
    payload = "".join(json.dumps(e) + "\n" for e in ZSTD_LINES).encode()
    proc = subprocess.run(["zstd", "-q", "-f"], input=payload,
                          stdout=subprocess.PIPE, check=True)
    with open(path, "wb") as f:
        f.write(proc.stdout)
    events = L.decode_session(path, collections.OrderedDict())
    assert events == [
        {"kind": "user", "seq": 1, "text": "hola"},
        {"kind": "assistant", "seq": 2, "text": "hola también"},
        {"kind": "tool", "seq": 3, "name": "bash", "cmd": "ls",
         "result": "out", "is_error": False},
    ]
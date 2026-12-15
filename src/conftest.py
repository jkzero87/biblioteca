#!/usr/bin/env python3
"""Test-session isolation for the Claude Code log indexer (task 9.2).

extract_cc.find_cc_logs() reads BIBLIOTECA_CC_ROOT at call time. Point it
at an empty temp dir for every test so the rebuild/refresh tests stay
hermetic: they must never index the real ~/.claude/projects logs (81 files
on 2026-12-14) into fixture dbs, and the spawned shadow servers must not
write CC cards into their copies. A test that needs CC logs sets its own
root (os.environ set/restore, or monkeypatch.setenv).
"""
import os
import tempfile

os.environ["BIBLIOTECA_CC_ROOT"] = tempfile.mkdtemp(prefix="biblioteca-cc-root-")
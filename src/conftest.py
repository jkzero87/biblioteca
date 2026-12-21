#!/usr/bin/env python3
"""Test-session isolation for the log indexers (task 9.2 and piece B1).

extract_cc.find_cc_logs() reads BIBLIOTECA_CC_ROOT at call time, and
extract.dsh_rs_root() reads BIBLIOTECA_DSH_RS_ROOT at call time. Point
both at an empty temp dir for every test so the rebuild/refresh tests stay
hermetic: they must never index the real ~/.claude/projects logs (81 files
on 2026-12-14) or the real ~/.local/share/dsh-rs/sessions logs (28 files
on 2026-12-21) into fixture dbs, and the spawned shadow servers must not
write CC or dsh-rs cards into their copies. A test that needs logs of
either kind sets its own root (os.environ set/restore, or
monkeypatch.setenv).
"""
import os
import tempfile

os.environ["BIBLIOTECA_CC_ROOT"] = tempfile.mkdtemp(prefix="biblioteca-cc-root-")
os.environ["BIBLIOTECA_DSH_RS_ROOT"] = tempfile.mkdtemp(
    prefix="biblioteca-dsh-rs-root-")
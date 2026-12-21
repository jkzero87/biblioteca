#!/usr/bin/env python3
"""Read-only command line for the biblioteca library (piece B1).

  python3 src/cli.py search [QUERY] [--path P] [--project NAME]
  python3 src/cli.py open ID [--query Q] [--from-seq N | --at end]

Every call goes through library_server.dispatch(), the same entry point
the MCP server uses, so the text printed is exactly the tool's text.

The CLI is read-only by construction and works on a read-only checkout:
it sets BIBLIOTECA_READONLY=1 BEFORE importing library_server (the
module reads the mode from the environment at import), the database is
opened mode=ro, and no counters, refresh, tree update, lock or status
file is touched — those all live in library_server.main(), which this
never calls.

Exit codes:
  0  ok — the tool returned a result
  1  the tool returned an error (its own text goes to stdout)
  2  wrong arguments — the command line itself (argparse's usage text
     goes to stderr). Value checks that belong to the tool (empty
     query, non-integer from_seq, --from-seq with --at, unknown
     session id) are the tool's: exit 1 with the tool's text.
"""

import argparse
import collections
import os
import sys

# Read-only BEFORE library_server is imported: READONLY is read from the
# environment at import time (library_server.py). The CLI is always
# read-only, whatever the environment says.
os.environ["BIBLIOTECA_READONLY"] = "1"

import library_server as L  # noqa: E402


def _parser():
    p = argparse.ArgumentParser(
        prog="cli.py",
        description="Read-only command line for the biblioteca library: "
                    "the same text as the MCP tools library_search and "
                    "library_open.")
    sub = p.add_subparsers(dest="command", required=True, metavar="COMMAND")
    s = sub.add_parser("search", help="search the library")
    s.add_argument("query", nargs="?",
                   help="words to search for (omit for --path mode)")
    s.add_argument("--path", help="list sessions that touched this path")
    s.add_argument("--project", help="restrict to one project")
    o = sub.add_parser("open", help="read a session")
    o.add_argument("id", help="session id (session-...)")
    o.add_argument("--query", help="search inside the session")
    o.add_argument("--from-seq", help="paging: start at this seq")
    o.add_argument("--at", help='paging marker: "end"')
    return p


def main(argv=None):
    args = _parser().parse_args(argv)
    if args.command == "search":
        tool = "library_search"
        call = {"query": args.query, "path": args.path,
                "project": args.project}
    else:
        tool = "library_open"
        call = {"id": args.id, "query": args.query, "at": args.at}
        from_seq = args.from_seq
        if from_seq is not None:
            try:
                from_seq = int(from_seq)
            except ValueError:
                pass  # not an integer: dispatch answers with the tool's text
        call["from_seq"] = from_seq
    # Omitted options are left out entirely; dispatch's args.get() sees
    # the same None either way, so this is identical to the MCP call.
    call = {k: v for k, v in call.items() if v is not None}

    db = L.Db(L.DB_PATH)  # mode=ro: READONLY is set above
    cache = collections.OrderedDict()  # decode LRU, like library_server.main
    try:
        res = L.dispatch("tools/call",
                         {"name": tool, "arguments": call}, db, cache)
    finally:
        db.close()
    text = res["content"][0]["text"]
    sys.stdout.write(text)
    sys.stdout.flush()
    return 1 if res["isError"] else 0


if __name__ == "__main__":
    sys.exit(main())
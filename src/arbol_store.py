#!/usr/bin/env python3
"""Topic-tree storage: migrations, storing the built tree, integrity and embedding-model checks.

  arbol_store.py up    [--db PATH]   apply every pending migration in src/migrations, in order
  arbol_store.py down  [--db PATH]   revert the latest applied migration
  arbol_store.py store [--db PATH] [--tree FILE] [--replace]
                                     write nodes, card_node, card_merge and card_embedding (and, after 0003,
                                     session_summary with assign_source / merge_source) from a built tree file
                                     in one transaction; refuses a non-empty tree unless --replace
  arbol_store.py check [--db PATH]   integrity plus the embedding-model check; exit 1 on any problem

Migrations run with foreign_keys OFF (0002 rebuilds nodes). Back up library.db before `up`.
"""
import argparse
import datetime as dt
import json
import os
import sqlite3
import sys

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
MIGRATIONS_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), "migrations")
MIGRATIONS = ("0001_arbol", "0002_arbol_v2", "0003_arbol_v5")
MODEL = "intfloat/multilingual-e5-small"


def applied_ids(con):
    has = con.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='schema_migrations'").fetchone()
    return {r[0] for r in con.execute("SELECT id FROM schema_migrations")} if has else set()


def applied(con, name=MIGRATIONS[0]):
    """Whether one migration is applied (default: the first, 0001_arbol)."""
    return name in applied_ids(con)


def _run(con, name, direction):
    with open(os.path.join(MIGRATIONS_DIR, "%s.%s.sql" % (name, direction))) as fh:
        sql = fh.read()
    con.execute("PRAGMA foreign_keys = OFF")
    con.executescript("BEGIN;\n" + sql + "\nCOMMIT;")


def up(con, until=None):
    """Apply pending migrations in order, up to and including `until` (default: all). Refuses when none is pending."""
    done = applied_ids(con)
    pending = [m for m in MIGRATIONS if m not in done]
    if until is not None:
        pending = [m for m in pending if MIGRATIONS.index(m) <= MIGRATIONS.index(until)]
    if not pending:
        raise SystemExit("no pending migration")
    for name in pending:
        _run(con, name, "up")
    return pending


def down(con):
    """Revert the latest applied migration; returns its name, or None when none is applied."""
    done = applied_ids(con)
    latest = next((m for m in reversed(MIGRATIONS) if m in done), None)
    if latest is not None:
        _run(con, latest, "down")
    return latest


def current_revision(name=MODEL):
    """Hugging Face commit of the cached model (refs/main), or 'unknown'."""
    home = os.environ.get("HF_HOME") or os.path.join(os.path.expanduser("~"), ".cache", "huggingface")
    try:
        with open(os.path.join(home, "hub", "models--" + name.replace("/", "--"), "refs", "main")) as fh:
            return fh.read().strip() or "unknown"
    except OSError:  # no cached model: nothing to compare against
        return "unknown"


def embedding_model_problems(con, model=MODEL, revision=None):
    """Problems when the stored tree was embedded with another model or revision than the current one.

    Every node and every card_embedding row records its model and revision; any row that differs from
    (model, revision) means the vectors are stale and the tree must be recomputed.
    """
    revision = current_revision(model) if revision is None else revision
    problems = []
    for table, mcol, rcol in (("nodes", "embedding_model", "embedding_model_revision"),
                              ("card_embedding", "model", "revision")):
        for m, r, n in con.execute("SELECT %s, %s, COUNT(*) FROM %s GROUP BY 1, 2" % (mcol, rcol, table)):
            if m != model or r != revision:
                problems.append("%s: %d rows embedded with %s@%s, current is %s@%s; recompute the tree"
                                % (table, n, m, r, model, revision))
    return problems


def integrity(con, expected_cards=None):
    """Problems with the stored tree, as strings; empty when it is sound.

    One root at depth 0; every parent exists, depth = parent depth + 1, no cycle; no slug repeats an ancestor's
    slug; every card is in exactly one
    node, either through card_node or merged (card_merge) into a canonical card that is in card_node in the same
    node, never both; cards sit only on nodes without children; no node has an empty subtree.
    """
    problems = []
    nodes = {r[0]: (r[1], r[2]) for r in con.execute("SELECT id, parent_id, depth FROM nodes")}
    roots = [i for i, (p, _) in nodes.items() if p is None]
    if len(roots) != 1:
        problems.append("expected one root, found %d" % len(roots))
    children = {}
    for i, (p, d) in nodes.items():
        if p is None:
            if d != 0:
                problems.append("root %d has depth %d" % (i, d))
            continue
        if p not in nodes:
            problems.append("node %d has missing parent %d" % (i, p))
            continue
        children.setdefault(p, []).append(i)
        if d != nodes[p][1] + 1:
            problems.append("node %d depth %d under parent depth %d" % (i, d, nodes[p][1]))
    slugs = dict(con.execute("SELECT id, slug FROM nodes").fetchall())
    for i in nodes:  # a slug never repeats an ancestor's slug
        cur = nodes[i][0]
        hops = 0
        while cur is not None and cur in nodes and hops <= len(nodes):
            if slugs[cur] == slugs[i]:
                problems.append("node %d slug %r repeats ancestor %d" % (i, slugs[i], cur))
                break
            cur = nodes[cur][0]
            hops += 1
    for i in nodes:
        seen, cur = set(), i
        while cur is not None and cur in nodes:
            if cur in seen:
                problems.append("cycle through node %d" % i)
                break
            seen.add(cur)
            cur = nodes[cur][0]
    linked = dict(con.execute("SELECT card_id, node_id FROM card_node").fetchall())
    has_merge = con.execute("SELECT 1 FROM sqlite_master WHERE name='card_merge'").fetchone()
    merged = {r[0]: (r[1], r[2]) for r in con.execute("SELECT card_id, canonical_id, node_id FROM card_merge")} \
        if has_merge else {}
    holding = {}
    for card, node in linked.items():
        holding[node] = holding.get(node, 0) + 1
        if node not in nodes:
            problems.append("card %s points to missing node %d" % (card, node))
    for card, (canon, node) in merged.items():
        if card in linked:
            problems.append("card %s is both linked and merged" % card)
        if linked.get(canon) != node:
            problems.append("card %s is merged into %s, which is not in node %d" % (card, canon, node))
    cards = set(expected_cards) if expected_cards is not None else {r[0] for r in con.execute("SELECT id FROM cards")}
    for card in sorted(cards):
        n = (card in linked) + (card in merged)
        if n != 1:
            problems.append("card %s is in %d nodes" % (card, n))
    for card in sorted((set(linked) | set(merged)) - cards):
        problems.append("tree names unknown card %s" % card)
    for node in holding:
        if children.get(node):
            problems.append("node %d holds cards and has children" % node)

    def subtree_cards(i):
        total, stack, seen = 0, [i], set()
        while stack:
            cur = stack.pop()
            if cur in seen:
                continue
            seen.add(cur)
            total += holding.get(cur, 0)
            stack.extend(children.get(cur, []))
        return total
    for i in nodes:
        if subtree_cards(i) == 0:
            problems.append("node %d is empty" % i)
    return problems


def store(con, tree_path, replace):
    """Write the built tree (tree_v2.json) in one transaction; node ids are the tree's ids."""
    import numpy as np
    with open(tree_path) as fh:
        tree = json.load(fh)
    model, revision = tree["model"], tree["revision"]
    if con.execute("SELECT COUNT(*) FROM nodes").fetchone()[0] and not replace:
        raise SystemExit("nodes is not empty; pass --replace to overwrite the tree")
    now = dt.datetime.now(dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    con.execute("PRAGMA foreign_keys = ON")
    con.execute("BEGIN")
    try:
        v5 = "session_summary" in {r[0] for r in con.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        for table in ("card_merge", "card_node", "card_embedding", "nodes") + (("session_summary",) if v5 else ()):
            con.execute("DELETE FROM %s" % table)
        assign_source = tree.get("assign_source", {})
        for n in sorted(tree["nodes"], key=lambda n: n["depth"]):
            con.execute(
                "INSERT INTO nodes (id, parent_id, slug, title, description, aliases, key_identifiers, depth, created_at,"
                " updated_at, embedding_model, embedding_model_revision, name_source, centroid)"
                " VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (n["id"], n["parent"], n["slug"], n["title"], n["description"], json.dumps(n.get("aliases", [])),
                 json.dumps(n.get("key_identifiers", []), ensure_ascii=False), n["depth"], now, now, model, revision,
                 n["name_source"], np.asarray(n["centroid"], dtype="<f4").tobytes()))
            for card in n["cards"]:
                if v5:
                    con.execute("INSERT INTO card_node (card_id, node_id, assign_source) VALUES (?, ?, ?)",
                                (card, n["id"], assign_source.get(card)))
                else:
                    con.execute("INSERT INTO card_node VALUES (?, ?)", (card, n["id"]))
            for m in n.get("merges", []):
                if v5:
                    con.execute("INSERT INTO card_merge (card_id, canonical_id, node_id, cosine, merge_source)"
                                " VALUES (?, ?, ?, ?, ?)", (m["card"], m["canonical"], n["id"], m["cosine"], m.get("source")))
                else:
                    con.execute("INSERT INTO card_merge VALUES (?, ?, ?, ?)", (m["card"], m["canonical"], n["id"], m["cosine"]))
        for card, s in (tree.get("summaries") or {}).items() if v5 else ():
            con.execute("INSERT INTO session_summary VALUES (?,?,?,?,?,?,?,?,?,?,?)",
                        (card, s["tema"], s["proyecto"], s["que_se_hizo"], json.dumps(s["entidades"], ensure_ascii=False),
                         s["tipo"], float(s["confianza"]), json.dumps(s["signals"], ensure_ascii=False), s["source"],
                         s.get("model"), s["created_at"]))
        emb = np.load(tree["embeddings"])
        for card, vec in zip(emb["ids"], emb["vectors"]):
            con.execute("INSERT INTO card_embedding VALUES (?,?,?,?)",
                        (str(card), model, revision, np.asarray(vec, dtype="<f4").tobytes()))
        problems = integrity(con, expected_cards=[str(c) for c in emb["ids"]])
        if problems:
            raise RuntimeError("integrity: " + "; ".join(problems[:10]))
        con.execute("COMMIT")
    except BaseException:
        con.execute("ROLLBACK")
        raise


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("command", choices=["up", "down", "store", "check"])
    ap.add_argument("--db", default=os.path.join(ROOT, "data", "library.db"))
    ap.add_argument("--tree", default=os.path.join(ROOT, "data", "arbol", "tree_v2.json"))
    ap.add_argument("--replace", action="store_true")
    args = ap.parse_args()
    con = sqlite3.connect(args.db, isolation_level=None)
    try:
        if args.command == "up":
            print("applied: %s" % ", ".join(up(con)))
            return 0
        if args.command == "down":
            print("reverted: %s" % down(con))
            return 0
        if args.command == "store":
            store(con, args.tree, args.replace)
        problems = integrity(con) + embedding_model_problems(con)
        for p in problems:
            print(p)
        n = con.execute("SELECT depth, COUNT(*) FROM nodes GROUP BY depth ORDER BY depth").fetchall()
        print("nodes per depth: %s; cards linked: %d; merged: %d; problems: %d" % (
            dict(n), con.execute("SELECT COUNT(*) FROM card_node").fetchone()[0],
            con.execute("SELECT COUNT(*) FROM card_merge").fetchone()[0], len(problems)))
        return 1 if problems else 0
    finally:
        con.close()


if __name__ == "__main__":
    sys.exit(main())

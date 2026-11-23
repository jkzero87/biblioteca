#!/usr/bin/env python3
"""Tree phase 1, step 4: apply/revert migration 0001_arbol, store the named tree, and check its integrity.

  arbol_store.py up    [--db PATH]   apply src/migrations/0001_arbol.up.sql (refuses if already applied)
  arbol_store.py down  [--db PATH]   apply 0001_arbol.down.sql (drops nodes, card_node, card_embedding)
  arbol_store.py store [--db PATH] [--dir DIR] [--replace]
                                     write nodes, card_node and card_embedding from data/arbol/{tree,names}.json
                                     and embeddings.npz in one transaction; refuses a non-empty tree unless --replace
  arbol_store.py check [--db PATH]   integrity: print problems, exit 1 if any

Back up library.db before `up` (the phase 1 run copied it to data/library.db.bak-pre-arbol-<date>).
"""
import argparse
import datetime as dt
import json
import os
import sqlite3
import sys

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
MIGRATIONS = os.path.join(os.path.dirname(os.path.abspath(__file__)), "migrations")
NAME = "0001_arbol"


def applied(con):
    has = con.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='schema_migrations'").fetchone()
    return bool(has) and bool(con.execute("SELECT 1 FROM schema_migrations WHERE id=?", (NAME,)).fetchone())


def up(con):
    """Apply the up migration in one transaction."""
    if applied(con):
        raise SystemExit("%s is already applied" % NAME)
    con.executescript("BEGIN;\n" + open(os.path.join(MIGRATIONS, NAME + ".up.sql")).read() + "\nCOMMIT;")


def down(con):
    """Apply the down migration in one transaction."""
    con.executescript("BEGIN;\n" + open(os.path.join(MIGRATIONS, NAME + ".down.sql")).read() + "\nCOMMIT;")


def integrity(con, expected_cards=None):
    """Problems with the stored tree, as strings; empty when it is sound.

    Checks: exactly one root at depth 0; every parent exists and depth = parent depth + 1 (which rules out
    cycles, and they are also walked explicitly); every card of `cards` (or of expected_cards) is in exactly one
    node; cards sit only on nodes without children; no node has an empty subtree.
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
    for i in nodes:  # explicit cycle walk
        seen, cur = set(), i
        while cur is not None and cur in nodes:
            if cur in seen:
                problems.append("cycle through node %d" % i)
                break
            seen.add(cur)
            cur = nodes[cur][0]
    links = con.execute("SELECT card_id, node_id FROM card_node").fetchall()
    per_card = {}
    holding = {}
    for card, node in links:
        per_card[card] = per_card.get(card, 0) + 1
        holding[node] = holding.get(node, 0) + 1
        if node not in nodes:
            problems.append("card %s points to missing node %d" % (card, node))
    cards = set(expected_cards) if expected_cards is not None else {r[0] for r in con.execute("SELECT id FROM cards")}
    for card in sorted(cards):
        if per_card.get(card, 0) != 1:
            problems.append("card %s is in %d nodes" % (card, per_card.get(card, 0)))
    for card in sorted(set(per_card) - cards):
        problems.append("card_node names unknown card %s" % card)
    for node in holding:
        if children.get(node):
            problems.append("node %d holds cards and has children" % node)

    def subtree_cards(i):
        """Cards in i's subtree, walking each node once, so a cycle cannot recurse forever."""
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


def store(con, directory, replace):
    """Write the named tree; the ids of tree.json become node ids."""
    import numpy as np
    tree = json.load(open(os.path.join(directory, "tree.json")))
    names = json.load(open(os.path.join(directory, "names.json")))["names"]
    emb = np.load(os.path.join(directory, "embeddings.npz"))
    model, revision = str(emb["model"]), str(emb["revision"])
    if con.execute("SELECT COUNT(*) FROM nodes").fetchone()[0] and not replace:
        raise SystemExit("nodes is not empty; pass --replace to overwrite the tree")
    now = dt.datetime.now(dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    con.execute("BEGIN")
    try:
        con.execute("DELETE FROM card_node")
        con.execute("DELETE FROM card_embedding")
        con.execute("DELETE FROM nodes")
        for n in sorted(tree["nodes"], key=lambda n: n["depth"]):
            name = names[str(n["id"])]
            key_ids = [n["project"]] if n["project"] else []
            con.execute(
                "INSERT INTO nodes (id, parent_id, slug, title, description, aliases, key_identifiers, depth, created_at,"
                " updated_at, embedding_model, embedding_model_revision, name_source, centroid)"
                " VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (n["id"], n["parent"], name["slug"], name["title"], name["description"], "[]", json.dumps(key_ids),
                 n["depth"], now, now, model, revision, "rule" if n["parent"] is None else "model",
                 np.asarray(n["centroid"], dtype="<f4").tobytes()))
            for card in n["cards"]:
                con.execute("INSERT INTO card_node VALUES (?, ?)", (card, n["id"]))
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
    ap.add_argument("--dir", default=os.path.join(ROOT, "data", "arbol"))
    ap.add_argument("--replace", action="store_true")
    args = ap.parse_args()
    con = sqlite3.connect(args.db, isolation_level=None)
    con.execute("PRAGMA foreign_keys = ON")
    try:
        if args.command == "up":
            up(con)
        elif args.command == "down":
            down(con)
        elif args.command == "store":
            store(con, args.dir, args.replace)
        problems = integrity(con) if args.command in ("store", "check") else []
        for p in problems:
            print(p)
        if args.command in ("store", "check"):
            n = con.execute("SELECT depth, COUNT(*) FROM nodes GROUP BY depth ORDER BY depth").fetchall()
            print("nodes per depth: %s; cards linked: %d; problems: %d" % (
                dict(n), con.execute("SELECT COUNT(*) FROM card_node").fetchone()[0], len(problems)))
        return 1 if problems else 0
    finally:
        con.close()


if __name__ == "__main__":
    sys.exit(main())

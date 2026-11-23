#!/usr/bin/env python3
"""Tree phase 1, step 5: the proposal report, read from the stored tree in library.db (read-only).

The tree as an indented list (slug, title, description, card count), with the 2 most representative cards of
each leaf (highest cosine to the leaf's stored centroid), then the 15 cards with the lowest cosine to their own
node's centroid. Cosines are in the raw e5 space of card_embedding and nodes.centroid; e5 compresses them into a
narrow high band, so compare them with each other, not with 1.0.
Usage: arbol_report.py --out FILE [--db PATH] [--header FILE]
"""
import argparse
import os
import sqlite3
import sys

import numpy as np

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def short(text, n):
    text = " ".join((text or "").split())
    return text if len(text) <= n else text[: n - 1] + "…"


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--db", default=os.path.join(ROOT, "data", "library.db"))
    ap.add_argument("--out", required=True)
    ap.add_argument("--header", help="Markdown file put before the tree")
    args = ap.parse_args()
    con = sqlite3.connect("file:%s?mode=ro" % args.db, uri=True)
    nodes = {r[0]: r for r in con.execute(
        "SELECT id, parent_id, slug, title, description, depth, centroid FROM nodes")}
    children = {}
    for nid, row in nodes.items():
        if row[1] is not None:
            children.setdefault(row[1], []).append(nid)
    node_of = dict(con.execute("SELECT card_id, node_id FROM card_node").fetchall())
    vec = {c: np.frombuffer(v, dtype="<f4") for c, v in con.execute("SELECT card_id, vector FROM card_embedding")}
    first = dict(con.execute("SELECT id, first_message FROM cards").fetchall())
    start = dict(con.execute("SELECT id, start FROM cards").fetchall())
    con.close()
    cent = {nid: np.frombuffer(row[6], dtype="<f4") for nid, row in nodes.items()}
    cards_of = {}
    for c, n in node_of.items():
        cards_of.setdefault(n, []).append(c)

    def count(nid):
        return len(cards_of.get(nid, [])) + sum(count(ch) for ch in children.get(nid, []))

    lines = []

    def walk(nid, indent):
        _, _, slug, title, desc, depth, _ = nodes[nid]
        kids = sorted(children.get(nid, []), key=lambda k: (-count(k), nodes[k][2]))
        tag = "hoja" if not kids else "%d hijos" % len(kids)
        lines.append("%s- **%s** — %s · %s · %d tarjetas (%s)" % ("  " * indent, slug, title, desc, count(nid), tag))
        if not kids:
            ranked = sorted(cards_of.get(nid, []), key=lambda c: -float(vec[c] @ cent[nid]))
            for c in ranked[:2]:
                lines.append("%s  - `%s` %s (cos %.3f): «%s»" % ("  " * indent, c[8:16], (start.get(c) or "")[:10],
                                                                 float(vec[c] @ cent[nid]), short(first.get(c), 110)))
        for k in kids:
            walk(k, indent + 1)

    root = next(n for n, r in nodes.items() if r[1] is None)
    walk(root, 0)
    fit = sorted(((float(vec[c] @ cent[n]), c, n) for c, n in node_of.items()))
    worst = ["| %d | `%s` | %.3f | %s | «%s» |" % (i + 1, c[8:16], s, "/".join(path(nodes, n)), short(first.get(c), 90))
             for i, (s, c, n) in enumerate(fit[:15])]
    all_fit = np.array([f[0] for f in fit])
    with open(args.out, "w") as out:
        if args.header:
            out.write(open(args.header).read().rstrip() + "\n\n")
        out.write("## Árbol completo\n\nFormato: **slug** — título · descripción · tarjetas. Bajo cada hoja, sus 2 tarjetas"
                  " más representativas (id corto, fecha, coseno con el centroide de la hoja, primer mensaje).\n\n")
        out.write("\n".join(lines) + "\n\n")
        out.write("## Las 15 tarjetas con peor ajuste a su nodo\n\nCoseno con el centroide de su propio nodo (espacio e5 sin"
                  " centrar). Distribución de las 191: mínimo %.3f, mediana %.3f, máximo %.3f.\n\n" % (
                      all_fit.min(), float(np.median(all_fit)), all_fit.max()))
        out.write("| # | Tarjeta | Coseno | Nodo | Primer mensaje |\n|---|---|---|---|---|\n" + "\n".join(worst) + "\n")
    print("wrote %s: %d nodes, %d cards" % (args.out, len(nodes), len(node_of)))
    return 0


def path(nodes, nid):
    out = []
    while nid is not None:
        out.append(nodes[nid][2])
        nid = nodes[nid][1]
    return list(reversed(out))[1:]


if __name__ == "__main__":
    sys.exit(main())

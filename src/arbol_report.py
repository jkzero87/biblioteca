#!/usr/bin/env python3
"""Topic tree v2 report, read from the stored tree in library.db (read-only).

Sections: the tree as an indented list (slug, title, description, name source, cards and repeats, the 2 cards
closest to each node's centroid); assignment quality (share of cards whose most similar leaf, among all leaves,
is their own leaf); the merged duplicate groups; the 15 cards with the lowest cosine to their own leaf; nodes
still pending a name. Cosines are in the raw e5 space of card_embedding and nodes.centroid, a narrow high band:
compare them with each other, not with 1.0.
Usage: arbol_report.py --out FILE [--db PATH] [--header FILE] [--tree data/arbol/tree_v2.json]
"""
import argparse
import json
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
    ap.add_argument("--header")
    ap.add_argument("--tree", default=os.path.join(ROOT, "data", "arbol", "tree_v2.json"))
    args = ap.parse_args()
    con = sqlite3.connect("file:%s?mode=ro" % args.db, uri=True)
    nodes = {r[0]: r for r in con.execute(
        "SELECT id, parent_id, slug, title, description, depth, centroid, name_source FROM nodes")}
    children = {}
    for nid, row in nodes.items():
        if row[1] is not None:
            children.setdefault(row[1], []).append(nid)
    linked = dict(con.execute("SELECT card_id, node_id FROM card_node").fetchall())
    merges = con.execute("SELECT card_id, canonical_id, node_id, cosine FROM card_merge").fetchall()
    vec = {c: np.frombuffer(v, dtype="<f4") for c, v in con.execute("SELECT card_id, vector FROM card_embedding")}
    first = dict(con.execute("SELECT id, first_message FROM cards").fetchall())
    start = dict(con.execute("SELECT id, start FROM cards").fetchall())
    con.close()
    cent = {nid: np.frombuffer(row[6], dtype="<f4") for nid, row in nodes.items()}
    node_of = dict(linked)
    merged_into = {}
    for card, canon, node, _ in merges:
        node_of[card] = node
        merged_into.setdefault(canon, []).append(card)
    cards_of = {}
    for c, n in node_of.items():
        cards_of.setdefault(n, []).append(c)

    def subtree(nid):
        out = list(cards_of.get(nid, []))
        for ch in children.get(nid, []):
            out += subtree(ch)
        return out

    def path(nid):
        out = []
        while nid is not None:
            out.append(nodes[nid][2])
            nid = nodes[nid][1]
        return "/".join(reversed(out[:-1]))

    def label(c):
        return "`%s` %s «%s»" % (c[8:16], (start.get(c) or "sin fecha")[:10], short(first.get(c) or "(sin mensaje de usuario)", 100))

    lines = []

    def walk(nid, indent):
        _, _, slug, title, desc, depth, _, src = nodes[nid]
        cards = subtree(nid)
        canon = [c for c in cards if c in linked]
        kids = sorted(children.get(nid, []), key=lambda k: (-len(subtree(k)), nodes[k][2]))
        tag = "hoja" if not kids else "%d hijos" % len(kids)
        lines.append("%s- **%s** — %s · %s · `%s` · %d tarjetas (%d tras fusionar duplicados) · %s"
                     % ("  " * indent, slug, title, desc, src, len(cards), len(canon), tag))
        for c in sorted(canon, key=lambda c: -float(vec[c] @ cent[nid]))[:2]:
            reps = len(merged_into.get(c, []))
            lines.append("%s  - %s (cos %.3f%s)" % ("  " * indent, label(c), float(vec[c] @ cent[nid]),
                                                     ", ×%d" % (reps + 1) if reps else ""))
        for k in kids:
            walk(k, indent + 1)

    root = next(n for n, r in nodes.items() if r[1] is None)
    walk(root, 0)
    leaves = [n for n in nodes if not children.get(n)]
    leaf_ids = np.array(leaves)
    leaf_mat = np.stack([cent[n] for n in leaves])
    own = [(c, n) for c, n in node_of.items()]
    best = {c: int(leaf_ids[int(np.argmax(leaf_mat @ vec[c]))]) for c, _ in own}
    hit = sum(1 for c, n in own if best[c] == n)
    hit_canon = sum(1 for c, n in own if c in linked and best[c] == n)
    fit = sorted((float(vec[c] @ cent[n]), c, n) for c, n in own)
    allfit = np.array([f[0] for f in fit])
    tree = json.load(open(args.tree)) if os.path.exists(args.tree) else {}
    naming = tree.get("naming", {})
    with open(args.out, "w") as out:
        if args.header:
            out.write(open(args.header).read().rstrip() + "\n\n")
        out.write("## Árbol completo\n\nFormato: **slug** — título · descripción · `name_source` · tarjetas. Bajo cada"
                  " nodo, sus 2 tarjetas canónicas más cercanas al centroide (×N = repeticiones fusionadas).\n\n")
        out.write("\n".join(lines) + "\n\n")
        out.write("## Calidad de asignación\n\nPara cada tarjeta, la hoja con mayor coseno entre las %d hojas (centroides"
                  " guardados), comparada con la hoja que le tocó.\n\n" % len(leaves))
        out.write("| Conjunto | Tarjetas | Su hoja es la más parecida | % |\n|---|---|---|---|\n")
        out.write("| Todas (incluidas las fusionadas) | %d | %d | %.1f %% |\n" % (len(own), hit, 100 * hit / len(own)))
        out.write("| Solo canónicas | %d | %d | %.1f %% |\n\n" % (len(linked), hit_canon, 100 * hit_canon / len(linked)))
        out.write("## Grupos de duplicados fusionados\n\n%d tarjetas fusionadas en %d grupos (coseno de cada par > umbral,"
                  " enlace completo). Se muestra la canónica y cuántas repeticiones absorbe.\n\n"
                  % (len(merges), len(merged_into)))
        out.write("| Nodo | Canónica | Repeticiones | Coseno mínimo | Primer mensaje |\n|---|---|---|---|---|\n")
        for canon, ms in sorted(merged_into.items(), key=lambda kv: (-len(kv[1]), kv[0])):
            cos = min(m[3] for m in merges if m[1] == canon)
            out.write("| %s | `%s` | %d | %.3f | «%s» |\n" % (path(linked[canon]), canon[8:16], len(ms) + 1, cos,
                                                            short(first.get(canon) or "(sin mensaje de usuario)", 80)))
        out.write("\n## Las 15 tarjetas con peor ajuste a su hoja\n\nCoseno con el centroide de su propia hoja."
                  " Distribución de las %d: mínimo %.3f, mediana %.3f, máximo %.3f.\n\n"
                  % (len(allfit), allfit.min(), float(np.median(allfit)), allfit.max()))
        out.write("| # | Tarjeta | Coseno | Hoja | Hoja más parecida | Primer mensaje |\n|---|---|---|---|---|---|\n")
        for i, (s, c, n) in enumerate(fit[:15]):
            out.write("| %d | `%s` | %.3f | %s | %s | «%s» |\n" % (i + 1, c[8:16], s, path(n),
                      "(la suya)" if best[c] == n else path(best[c]), short(first.get(c) or "(sin mensaje de usuario)", 70)))
        pend = [n for n, r in nodes.items() if r[7] == "pending"]
        out.write("\n## Nodos con nombre pendiente\n\n")
        if not pend:
            out.write("Ninguno: todos los nodos de niveles 3 y 4 pasaron la validación del slug.\n")
        for p in naming.get("pending", []):
            out.write("- `%s` bajo %s — propuestas rechazadas: %s\n" % (nodes[p["id"]][2], p["path"],
                                                                       ", ".join("`%s`" % x for x in p["proposals"])))
    print("wrote %s: %d nodes, %d cards, assignment %.1f %%" % (args.out, len(nodes), len(own), 100 * hit / len(own)))
    return 0


if __name__ == "__main__":
    sys.exit(main())

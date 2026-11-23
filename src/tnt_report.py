#!/usr/bin/env python3
"""v5 report and gold CSV, from the stored tree (library.db, read-only) and the v5 working files in data/arbol/.

Writes the proposal Markdown (--out) with: the tree as an indented list (summary topics of the 2 canonical cards
closest to each node's centroid), taxonomy convergence per round, the distribution of tipo, the cheap classifier's
cross-validated accuracy, changes against v4, the 10 cases where the cheap classifier and the 27B disagree,
duplicates (rule / 27B), assignment sources, and step timings. Also writes the gold CSV (--gold): one row per v4
canonical card with its first message, summary topic, touched project paths, v4 and v5 destinations, and empty
gold_dominio / gold_proyecto columns for the owner.
Usage: tnt_report.py --out FILE --gold FILE [--db PATH] [--dir DIR] [--header FILE] [--timings FILE]
"""
import argparse
import csv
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
    ap.add_argument("--dir", default=os.path.join(ROOT, "data", "arbol"))
    ap.add_argument("--out", required=True)
    ap.add_argument("--gold", required=True)
    ap.add_argument("--header")
    ap.add_argument("--timings", help="JSON with wall-clock step timings")
    args = ap.parse_args()
    con = sqlite3.connect("file:%s?mode=ro" % args.db, uri=True)
    nodes = {r[0]: r for r in con.execute(
        "SELECT id, parent_id, slug, title, description, depth, centroid, name_source FROM nodes")}
    children = {}
    for nid, row in nodes.items():
        if row[1] is not None:
            children.setdefault(row[1], []).append(nid)
    linked = {r[0]: (r[1], r[2]) for r in con.execute("SELECT card_id, node_id, assign_source FROM card_node")}
    merges = con.execute("SELECT card_id, canonical_id, node_id, cosine, merge_source FROM card_merge").fetchall()
    vec = {c: np.frombuffer(v, dtype="<f4") for c, v in con.execute("SELECT card_id, vector FROM card_embedding")}
    first = dict(con.execute("SELECT id, first_message FROM cards").fetchall())
    summ = {r[0]: {"tema": r[1], "proyecto": r[2], "tipo": r[3], "confianza": r[4], "signals": json.loads(r[5])}
            for r in con.execute("SELECT card_id, tema, proyecto, tipo, confianza, signals FROM session_summary")}
    con.close()
    cent = {nid: np.frombuffer(row[6], dtype="<f4") for nid, row in nodes.items()}
    node_of = {c: n for c, (n, _) in linked.items()}
    merged_into = {}
    for card, canon, node, _, _ in merges:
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

    lines = []

    def walk(nid, indent):
        _, _, slug, title, desc, depth, _, src = nodes[nid]
        cards = subtree(nid)
        canon = [c for c in cards if c in linked]
        kids = sorted(children.get(nid, []), key=lambda k: (-len(subtree(k)), nodes[k][2]))
        lines.append("%s- **%s** — %s · %s · `%s` · %d tarjetas (%d canónicas) · %s"
                     % ("  " * indent, slug, title, desc, src, len(cards), len(canon), "hoja" if not kids else "%d hijos" % len(kids)))
        for c in sorted(canon, key=lambda c: -float(vec[c] @ cent[nid]))[:2]:
            reps = len(merged_into.get(c, []))
            lines.append("%s  - `%s` «%s» (ficha: %s%s)" % ("  " * indent, c[8:16], short(first.get(c) or "(sin mensaje)", 80),
                                                         short(summ.get(c, {}).get("tema", ""), 60), "; ×%d" % (reps + 1) if reps else ""))
        for k in kids:
            walk(k, indent + 1)

    root = next(n for n, r in nodes.items() if r[1] is None)
    walk(root, 0)
    tax = json.load(open(os.path.join(args.dir, "taxonomy.json")))
    cheap = json.load(open(os.path.join(args.dir, "cheap_report.json")))
    dedup = json.load(open(os.path.join(args.dir, "dedup.json")))
    fich = json.load(open(os.path.join(args.dir, "fichas.json")))
    assign = json.load(open(os.path.join(args.dir, "assignments.json")))
    v4 = json.load(open(os.path.join(args.dir, "v4_destinations.json")))
    timings = json.load(open(args.timings)) if args.timings and os.path.exists(args.timings) else {}
    dest5 = {c: path(n) for c, n in node_of.items()}
    with open(args.out, "w") as out:
        w = out.write
        if args.header:
            w(open(args.header).read().rstrip() + "\n\n")
        w("## Árbol completo\n\nFormato: **slug** — título · descripción · `name_source` · tarjetas. Bajo cada nodo, sus 2 tarjetas"
          " canónicas más cercanas al centroide, con el tema de su ficha.\n\n" + "\n".join(lines) + "\n\n")
        w("## Convergencia de la taxonomía\n\n%d fichas no-prueba en %d lotes de hasta 25 por ronda (semilla %d). Cada ronda está"
          " en `docs/taxonomy-rounds/round-<n>.json`.\n\n| Ronda | Nodos niveles 2-4 | Agregados | Quitados | ¿Cambió? | Lotes rechazados | Segundos |\n"
          "|---|---|---|---|---|---|---|\n" % (tax["items"], tax["batches"], tax["seed"]))
        for h in tax["history"]:
            w("| %d | %d | %d | %d | %s | %d | %.0f |\n" % (h["round"], h["nodes"], h["added"], h["removed"],
              "sí" if h["changed"] else "no", h["rejected_batches"], h["seconds"]))
        w("\n## Distribución de tipo\n\n| Tipo | Fichas |\n|---|---|\n")
        kinds = {}
        for c, rec in fich["fichas"].items():
            k = (rec["ficha"] or {}).get("tipo", "fallida") if rec["source"] != "rule" else "prueba (sesión vacía, sin modelo)"
            kinds[k] = kinds.get(k, 0) + 1
        for k, n in sorted(kinds.items(), key=lambda kv: -kv[1]):
            w("| %s | %d |\n" % (k, n))
        big = [c for c, s in fich["group_size"].items() if s >= 3]
        bk = {}
        for c in big:
            k = (fich["fichas"][c]["ficha"] or {}).get("tipo", "fallida")
            bk[k] = bk.get(k, 0) + 1
        w("\nDe las %d sesiones con grupo de duplicados ≥ 3 (señal que recibió el modelo): %s.\n"
          % (len(big), ", ".join("%s %d" % kv for kv in sorted(bk.items(), key=lambda kv: -kv[1]))))
        w("\n## Clasificador barato (e5-small + regresión logística, validación cruzada de 5 particiones)\n\n"
          "| Nivel | Tarjetas | Clases | Exactitud CV | Base (clase mayoritaria) | Particiones |\n|---|---|---|---|---|---|\n")
        for lvl, r in cheap["report"].items():
            if "accuracy_cv5" in r:
                w("| %s | %d | %d | %.1f %% | %.1f %% | %s |\n" % (lvl, r["cards"], r["classes"], 100 * r["accuracy_cv5"],
                  100 * r["majority_baseline"], r["folds"]))
            else:
                w("| %s | %d | — | — | — | %s |\n" % (lvl, r["cards"], r["note"]))
        w("\nModelo guardado en `data/arbol/cheap_classifier.joblib` (con el nombre y la revisión del modelo de embeddings).\n")
        w("\n### 10 casos donde el clasificador barato y el 27B no coinciden (hoja)\n\n%d desacuerdos en total.\n\n"
          "| # | Tarjeta | Tema de la ficha | 27B | Clasificador barato | Origen 27B |\n|---|---|---|---|---|---|\n" % len(cheap["disagreements"]))
        for i, d in enumerate(cheap["disagreements"][:10]):
            w("| %d | `%s` | %s | %s | %s | %s |\n" % (i + 1, d["card"][8:16], short(summ.get(d["card"], {}).get("tema", ""), 50),
              d["llm"], d["cheap"], d["source"]))
        w("\n## Asignación\n\n| Origen | Tarjetas |\n|---|---|\n")
        src = {}
        for c, a in assign["assignments"].items():
            src[a["source"]] = src.get(a["source"], 0) + 1
        for k, n in sorted(src.items(), key=lambda kv: -kv[1]):
            w("| %s | %d |\n" % (k, n))
        w("\n## Duplicados (sobre las fichas)\n\n%d tarjetas fusionadas en %d grupos: por regla %d, decididas por el 27B %d."
          " El 27B evaluó %d pares casi-duplicados y dijo «mismo tema» en %d.\n\n"
          % (len(merges), len(merged_into), sum(1 for m in merges if m[4] == "rule"), sum(1 for m in merges if m[4] == "llm"),
             len(dedup["decisions"]), sum(1 for d in dedup["decisions"] if d["mismo_tema"])))
        if dedup["decisions"]:
            w("| Coseno | Jaccard | Entidades distintas | ¿Mismo tema? | A | B |\n|---|---|---|---|---|---|\n")
            for d in sorted(dedup["decisions"], key=lambda d: -d["cos"])[:15]:
                w("| %.3f | %.2f | %s | %s | %s | %s |\n" % (d["cos"], d["jaccard"], ", ".join(d["entities_diff"]) or "—",
                  "sí" if d["mismo_tema"] else "no", short(summ.get(d["a"], {}).get("tema", ""), 45), short(summ.get(d["b"], {}).get("tema", ""), 45)))
        w("\n## Cambios frente a v4\n\n")
        same_dom = sum(1 for c in dest5 if v4["dest"].get(c, "").split("/")[0] == dest5[c].split("/")[0])
        w("Dominio igual que en v4: %d de %d tarjetas.\n\n| Dominio v4 → v5 | Tarjetas |\n|---|---|\n" % (same_dom, len(dest5)))
        trans = {}
        for c in dest5:
            k = (v4["dest"].get(c, "?").split("/")[0], dest5[c].split("/")[0])
            if k[0] != k[1]:
                trans[k] = trans.get(k, 0) + 1
        for (a, b), n in sorted(trans.items(), key=lambda kv: -kv[1]):
            w("| %s → %s | %d |\n" % (a, b, n))
        proj_v5 = {}
        for c in dest5:
            parts = dest5[c].split("/")
            if len(parts) > 1:
                proj_v5[parts[1]] = proj_v5.get(parts[1], 0) + 1
        w("\nTarjetas por nodo de nivel 2 en v5: %s.\n" % ", ".join("%s %d" % kv for kv in sorted(proj_v5.items(), key=lambda kv: -kv[1])))
        if timings:
            w("\n## Tiempos\n\n| Paso | Inicio | Fin | Segundos |\n|---|---|---|---|\n")
            for t in timings["steps"]:
                w("| %s | %s | %s | %s |\n" % (t["paso"], t.get("inicio", ""), t.get("fin", ""), t.get("segundos", "")))
    with open(args.gold, "w", newline="", encoding="utf-8") as fh:
        wr = csv.writer(fh)
        wr.writerow(["card_id", "primer_mensaje", "tema_ficha", "rutas_tocadas", "destino_v4", "destino_v5", "gold_dominio", "gold_proyecto"])
        for c in sorted(v4["canonical"]):
            s = summ.get(c, {})
            touched = ";".join("%s:%s" % (p, "|".join(f)) for p, f in sorted((s.get("signals") or {}).get("rutas_de_proyecto_tocadas", {}).items()))
            wr.writerow([c, " ".join((first.get(c) or "").split())[:300], s.get("tema", ""), touched, v4["dest"].get(c, ""),
                         dest5.get(c, ""), "", ""])
    print("wrote %s and %s (%d gold rows)" % (args.out, args.gold, len(v4["canonical"])))
    return 0


if __name__ == "__main__":
    sys.exit(main())

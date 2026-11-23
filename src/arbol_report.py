#!/usr/bin/env python3
"""Topic tree v3 report, read from the stored tree in library.db (read-only) and the built tree file.

Sections: the tree as an indented list (slug, title, description, name source, cards and repeats, the 2 canonical
cards closest to each node's centroid); assignment quality with leave-one-out centroids; duplicates (before/after,
removals per condition, largest groups, rejected pairs, Venezuela/Colombia check); the content of
pruebas-y-evaluaciones; the folder-prior calibration; and pending names. Cosines are in the raw e5 space.
Usage: arbol_report.py --out FILE [--db PATH] [--header FILE] [--tree FILE] [--before-merges N --before-groups N]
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


def unit(v):
    n = np.linalg.norm(v)
    return v / n if n > 0 else v


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--db", default=os.path.join(ROOT, "data", "library.db"))
    ap.add_argument("--out", required=True)
    ap.add_argument("--header")
    ap.add_argument("--tree", default=os.path.join(ROOT, "data", "arbol", "tree_v2.json"))
    ap.add_argument("--before-merges", type=int)
    ap.add_argument("--before-groups", type=int)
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
    cwd = dict(con.execute("SELECT id, cwd FROM cards").fetchall())
    con.close()
    tree = json.load(open(args.tree))
    cent = {nid: np.frombuffer(row[6], dtype="<f4") for nid, row in nodes.items()}
    node_of = dict(linked)
    merged_into = {}
    for card, canon, node, _ in merges:
        node_of[card] = node
        merged_into.setdefault(canon, []).append(card)
    group_of = {c: [c] + merged_into.get(c, []) for c in linked}
    for canon, ms in merged_into.items():
        for m in ms:
            group_of[m] = group_of[canon]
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

    def msg(c, n=100):
        return short(first.get(c) or "(sin mensaje de usuario)", n)

    lines = []

    def walk(nid, indent):
        _, _, slug, title, desc, depth, _, src = nodes[nid]
        cards = subtree(nid)
        canon = [c for c in cards if c in linked]
        kids = sorted(children.get(nid, []), key=lambda k: (-len(subtree(k)), nodes[k][2]))
        tag = "hoja" if not kids else "%d hijos" % len(kids)
        lines.append("%s- **%s** — %s · %s · `%s` · %d tarjetas (%d tras fusionar) · %s"
                     % ("  " * indent, slug, title, desc, src, len(cards), len(canon), tag))
        for c in sorted(canon, key=lambda c: -float(vec[c] @ cent[nid]))[:2]:
            reps = len(merged_into.get(c, []))
            lines.append("%s  - `%s` %s «%s» (cos %.3f%s)" % ("  " * indent, c[8:16], (start.get(c) or "sin fecha")[:10],
                                                           msg(c), float(vec[c] @ cent[nid]), ", ×%d" % (reps + 1) if reps else ""))
        for k in kids:
            walk(k, indent + 1)

    root = next(n for n, r in nodes.items() if r[1] is None)
    walk(root, 0)

    # leave-one-out assignment quality
    leaves = [n for n in nodes if not children.get(n)]
    leaf_cards = {n: subtree(n) for n in leaves}
    leaf_sum = {n: np.sum([vec[c] for c in leaf_cards[n]], axis=0) for n in leaves}

    def loo_hit(card, removed):
        own = node_of[card]
        best, best_n = -9.0, None
        for n in leaves:
            s = leaf_sum[n]
            if n == own:
                rest = [c for c in leaf_cards[n] if c not in removed]
                if not rest:
                    continue  # the leaf has nothing left once the card is removed: it cannot win
                s = s - np.sum([vec[c] for c in removed if c in leaf_cards[n]], axis=0)
            score = float(vec[card] @ unit(s))
            if score > best:
                best, best_n = score, n
        return best_n == own, best_n
    loo_all = {c: loo_hit(c, {c}) for c in node_of}
    loo_group = {c: loo_hit(c, set(group_of[c])) for c in linked}
    fit = sorted((float(vec[c] @ cent[n]), c, n) for c, n in node_of.items())
    allfit = np.array([f[0] for f in fit])
    stats = tree.get("stats", {})
    rejected = tree.get("rejected_pairs", [])
    routing = tree.get("test_routing", {})
    naming = tree.get("naming", {})
    with open(args.out, "w") as out:
        w = out.write
        if args.header:
            w(open(args.header).read().rstrip() + "\n\n")
        w("## Árbol completo\n\nFormato: **slug** — título · descripción · `name_source` · tarjetas. Bajo cada nodo, sus 2"
          " tarjetas canónicas más cercanas al centroide (×N = repeticiones fusionadas).\n\n")
        w("\n".join(lines) + "\n\n")
        w("## Calidad de asignación (validación cruzada)\n\nPara cada tarjeta se recalcula el centroide de su propia hoja"
          " SIN ella y se busca la hoja de mayor coseno entre las %d hojas. Una hoja que se queda vacía al quitar la"
          " tarjeta no puede ganar (cuenta como fallo).\n\n" % len(leaves))
        w("| Variante | Tarjetas | Su hoja gana | % |\n|---|---|---|---|\n")
        a = sum(1 for h, _ in loo_all.values() if h)
        g = sum(1 for h, _ in loo_group.values() if h)
        w("| Cada tarjeta fuera de su hoja (196, incluidas las fusionadas, cuyos duplicados siguen dentro) | %d | %d | %.1f %% |\n"
          % (len(loo_all), a, 100 * a / len(loo_all)))
        w("| Cada canónica fuera junto con todo su grupo de duplicados (estricta) | %d | %d | %.1f %% |\n\n"
          % (len(loo_group), g, 100 * g / len(loo_group)))
        by_dom = {}
        for c, (h, _) in loo_group.items():
            dom = path(node_of[c]).split("/")[0]
            t = by_dom.setdefault(dom, [0, 0])
            t[0] += h
            t[1] += 1
        w("Variante estricta por dominio: " + "; ".join("%s %d/%d" % (d, v[0], v[1]) for d, v in sorted(by_dom.items())) + ".\n\n")

        w("## Duplicados\n\n")
        if args.before_merges is not None:
            w("- **Antes (v2, solo coseno > 0,92):** %d tarjetas fusionadas en %d grupos.\n" % (args.before_merges, args.before_groups))
        w("- **Después (v3, a + b + c):** %d tarjetas fusionadas en %d grupos.\n" % (len(merges), len(merged_into)))
        mc = stats.get("merged_by_conditions", {})
        if mc:
            w("- **Fusiones que haría cada combinación** sobre el árbol v3 (mismos nodos, enlace completo): solo a) %d;"
              " a)+b) %d; a)+c) %d; a)+b)+c) %d. La condición b) quita %d fusiones por sí sola, c) quita %d, y las dos juntas"
              " %d.\n" % (mc["a"], mc["ab"], mc["ac"], mc["abc"], mc["a"] - mc["ab"], mc["a"] - mc["ac"], mc["a"] - mc["abc"]))
        rb = stats.get("rejected_by", {})
        w("- **Pares que pasan a) pero se rechazan:** %d (falla solo b): %d; falla solo c): %d; fallan las dos: %d).\n"
          % (len(rejected), rb.get("b", 0), rb.get("c", 0), rb.get("bc", 0)))
        mixed = [canon for canon, ms in merged_into.items()
                 if any("venez" in (first.get(x) or "").lower() for x in [canon] + ms)
                 and any("colomb" in (first.get(x) or "").lower() for x in [canon] + ms)]
        w("- **Venezuela frente a Colombia:** %s.\n\n" % ("ningún grupo mezcla las dos" if not mixed
          else "MEZCLADAS en %s" % ", ".join(mixed)))
        w("### Los 20 grupos más grandes\n\n| # | Hoja | Canónica | Tarjetas | Coseno mínimo | Primer mensaje |\n|---|---|---|---|---|---|\n")
        big = sorted(merged_into.items(), key=lambda kv: (-len(kv[1]), kv[0]))[:20]
        for i, (canon, ms) in enumerate(big):
            cos = min(m[3] for m in merges if m[1] == canon)
            w("| %d | %s | `%s` | %d | %.3f | «%s» |\n" % (i + 1, path(linked[canon]), canon[8:16], len(ms) + 1, cos, msg(canon, 70)))
        w("\n### 30 pares que pasaron a) y se rechazaron\n\nLos de mayor coseno, alternando entre los rechazados por b) y por c).\n\n"
          "| # | Coseno | Rechazo | Tarjeta A | Tarjeta B |\n|---|---|---|---|---|\n")
        pool = {k: sorted((r for r in rejected if "".join(r["failed"]) == k), key=lambda r: -r["cos"]) for k in ("b", "c", "bc")}
        picked = []
        while len(picked) < 30 and any(pool.values()):
            for k in ("b", "c", "bc"):
                if pool[k] and len(picked) < 30:
                    picked.append(pool[k].pop(0))
        names = {"b": "b) entidades distintas", "c": "c) Jaccard < 0,60", "bc": "b) y c)"}
        for i, r in enumerate(picked):
            w("| %d | %.3f | %s | «%s» | «%s» |\n" % (i + 1, r["cos"], names["".join(r["failed"])], msg(r["a"], 60), msg(r["b"], 60)))

        w("\n## Contenido de pruebas-y-evaluaciones\n\n")
        reasons = {}
        for c, why in routing.items():
            reasons.setdefault(why, []).append(c)
        w("%d tarjetas enrutadas antes del descenso: %s.\n\n" % (len(routing), ", ".join(
            "%s %d" % (k, len(v)) for k, v in sorted(reasons.items()))))
        w("| Motivo | Carpeta | Tarjetas | Ejemplos (canónicas, primer mensaje) |\n|---|---|---|---|\n")
        by_folder = {}
        for c, why in routing.items():
            by_folder.setdefault((why, cwd.get(c) or "?"), []).append(c)
        for (why, folder), cs in sorted(by_folder.items(), key=lambda kv: (kv[0][0], -len(kv[1]))):
            ex = sorted({msg(c, 45) for c in cs if c in linked})[:4]
            w("| %s | `%s` | %d | %s |\n" % (why, folder.replace("/home/jkzero", "~"), len(cs), " · ".join("«%s»" % e for e in ex)))
        w("\nTarjetas de trabajo real que la regla de carpeta mete en pruebas (canónicas de `~/dsh-scratch` con al menos 12"
          " palabras de contenido en sus mensajes):\n\n")
        sw = tree.get("short_words", {})
        real = sorted((c for c, why in routing.items() if why == "folder" and c in linked and sw.get(c, 0) >= 12
                       and (cwd.get(c) or "").startswith("/home/jkzero/dsh-scratch")), key=lambda c: start.get(c) or "")
        for c in real:
            w("- `%s` %s · %s: «%s»\n" % (c[8:16], (start.get(c) or "")[:10], path(linked[c]), msg(c, 90)))

        cal = stats.get("prior_calibration", {})
        if cal:
            w("\n## Prior de carpeta calibrado\n\nUmbral τ = **%.4f** (coseno del contenido contra el nodo del proyecto de su"
              " carpeta). Calibración: entre las %d tarjetas no de prueba con carpeta de proyecto, positivas = tocaron"
              " archivos dentro de esa carpeta (%d), negativas = no (%d). τ maximiza J de Youden = %.3f (verdaderos"
              " positivos %d de %d, falsos positivos %d de %d). El prior (+%.2f) se aplicó a %d tarjetas y cambió %d dominios"
              " y %d proyectos.\n" % (cal["threshold"], cal["positives"] + cal["negatives"], cal["positives"], cal["negatives"],
                                      cal["youden_j"], cal["tp_at_threshold"], cal["positives"], cal["fp_at_threshold"],
                                      cal["negatives"], tree["config"]["placement"]["folder_prior"], stats["prior_applied"],
                                      stats["prior_changed_domain"], stats["prior_changed_project"]))

        w("\n## Las 15 tarjetas con peor ajuste a su hoja\n\nCoseno con el centroide guardado de su hoja. Distribución: mínimo %.3f,"
          " mediana %.3f, máximo %.3f.\n\n| # | Tarjeta | Coseno | Hoja | Hoja ganadora con validación cruzada | Primer mensaje |\n"
          "|---|---|---|---|---|---|\n" % (allfit.min(), float(np.median(allfit)), allfit.max()))
        for i, (s, c, n) in enumerate(fit[:15]):
            best = loo_all[c][1]
            w("| %d | `%s` | %.3f | %s | %s | «%s» |\n" % (i + 1, c[8:16], s, path(n), "(la suya)" if best == n else
              (path(best) if best is not None else "—"), msg(c, 60)))
        w("\n## Nombres\n\n%d peticiones al 27B, %d reintentos, %d pendientes.\n" % (naming.get("requests", 0),
          naming.get("retries", 0), len(naming.get("pending", []))))
        retried = [n for n in tree["nodes"] if len(n.get("naming_attempts", [])) > 1]
        for n in retried:
            w("- nodo #%d: propuestas %s → `%s`\n" % (n["id"], " → ".join("`%s`" % x for x in n["naming_attempts"]), n["slug"]))
    print("wrote %s: %d nodes, %d cards; LOO all %.1f %%, strict %.1f %%" % (
        args.out, len(nodes), len(node_of), 100 * a / len(loo_all), 100 * g / len(loo_group)))
    return 0


if __name__ == "__main__":
    sys.exit(main())

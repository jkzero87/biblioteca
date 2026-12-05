#!/usr/bin/env python3
"""Assemble the tree file that src/arbol_store.py stores (v5: data/arbol/tree_v5.json; v6: --src data/arbol/v6 --out tree_v6.json).

Nodes: the root ('raiz', rule), the 7 level-1 domains (human), and the final taxonomy's nodes (project nodes
'rule', model-created and split nodes 'model'); 'pruebas-y-evaluaciones' is a leaf domain unless a v6 split divided it. Only nodes with at least one
card below them are kept, since the store forbids empty nodes. Cards go to their assigned leaf
(assign_source), duplicates follow data/arbol/dedup.json (merge_source), and summaries go to session_summary.
Centroids use the raw card embeddings of card_embedding (data/arbol/embeddings.npz).
taxonomy.json, assignments.json and dedup.json come from --src (default --dir); fichas and embeddings from --dir.
Usage: tnt_build.py [--dir DIR] [--src DIR] [--out NAME] [--config DIR]
"""
import argparse
import json
import os
import sys

import numpy as np
import yaml

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def unit(v):
    n = np.linalg.norm(v)
    return v / n if n > 0 else v


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--dir", default=os.path.join(ROOT, "data", "arbol"))
    ap.add_argument("--config", default=os.path.join(ROOT, "config"))
    ap.add_argument("--src", default=None)
    ap.add_argument("--out", default="tree_v5.json")
    args = ap.parse_args()
    src = args.src or args.dir
    skel = yaml.safe_load(open(os.path.join(args.config, "skeleton.yaml")))
    aliases = yaml.safe_load(open(os.path.join(args.config, "aliases.yaml")))
    tax = json.load(open(os.path.join(src, "taxonomy.json")))
    assign = json.load(open(os.path.join(src, "assignments.json")))["assignments"]
    dedup = json.load(open(os.path.join(src, "dedup.json")))
    fichas = json.load(open(os.path.join(args.dir, "fichas.json")))["fichas"]
    emb = np.load(os.path.join(args.dir, "embeddings.npz"))
    vec = {str(c): emb["vectors"][i] for i, c in enumerate(emb["ids"])}
    fixed = set(tax["fixed"])
    info = {d["slug"]: {"title": d["title"], "description": d["description"], "source": "human",
                        "keys": d.get("keywords", [])} for d in skel["domains"]}
    for n in tax["nodes"]:
        info[n["path"]] = {"title": n["titulo"], "description": n["descripcion"],
                           "source": "rule" if n["path"] in fixed else "model", "keys": []}
    for path in fixed:
        slug = path.split("/")[-1]
        info[path]["keys"] = [f for f, p in aliases["folders"].items() if p == slug and f]
    merged = {m["card"]: m for m in dedup["merges"]}
    canon_at = {}
    for c, a in assign.items():
        if c not in merged:
            canon_at.setdefault(a["path"], []).append(c)
    needed = set()
    for path in list(canon_at):
        parts = path.split("/")
        for k in range(1, len(parts) + 1):
            needed.add("/".join(parts[:k]))
    nodes, id_of = [], {}

    def add(path, parent):
        meta = info[path]
        n = {"id": len(nodes), "parent": parent, "depth": path.count("/") + 1, "slug": path.split("/")[-1],
             "title": meta["title"], "description": meta["description"], "name_source": meta["source"],
             "key_identifiers": meta["keys"], "aliases": [], "children": [], "cards": [], "merges": []}
        nodes.append(n)
        id_of[path] = n["id"]
        if parent is not None:
            nodes[parent]["children"].append(n["id"])
        return n

    root = {"id": 0, "parent": None, "depth": 0, "slug": "raiz", "title": "Raíz", "description": "Raíz: todos los temas.",
            "name_source": "rule", "key_identifiers": [], "aliases": [], "children": [], "cards": [], "merges": []}
    nodes.append(root)
    for path in sorted(needed, key=lambda p: (p.count("/"), p)):
        parent = 0 if "/" not in path else id_of[path.rsplit("/", 1)[0]]
        add(path, parent)
    for path, cards in canon_at.items():
        nodes[id_of[path]]["cards"] = sorted(cards)
    for m in dedup["merges"]:
        nodes[id_of[assign[m["canonical"]]["path"]]]["merges"].append(m)
    for n in nodes:
        if n["children"] and n["cards"]:
            raise SystemExit("node %s holds cards and has children: the taxonomy leaves are inconsistent" % n["slug"])

    def subtree(n):
        out = list(n["cards"]) + [m["card"] for m in n["merges"]]
        for ch in n["children"]:
            out += subtree(nodes[ch])
        return out
    for n in nodes:
        cards = subtree(n)
        n["n_cards"] = len(cards)
        n["centroid"] = unit(np.mean([vec[c] for c in cards], axis=0)).tolist()
    summaries = {}
    for c, rec in fichas.items():
        f = rec["ficha"] or {"tema": "(ficha fallida)", "proyecto": "ninguno", "que_se_hizo": "", "entidades": [],
                             "tipo": "prueba", "confianza": 0.0}
        summaries[c] = {**f, "signals": rec["signals"], "source": "rule" if rec["source"] != "llm" else "llm",
                        "model": rec.get("model"), "created_at": rec["created_at"]}
    out = {"model": str(emb["model"]), "revision": str(emb["revision"]),
           "embeddings": os.path.join(args.dir, "embeddings.npz"), "nodes": nodes,
           "assign_source": {c: a["source"].replace("+split+split", "+split") for c, a in assign.items()}, "summaries": summaries}
    json.dump(out, open(os.path.join(args.dir, args.out), "w"), ensure_ascii=False)
    per_depth = {}
    for n in nodes:
        per_depth[n["depth"]] = per_depth.get(n["depth"], 0) + 1
    print(json.dumps({"nodes": len(nodes), "per_depth": per_depth, "leaves": sum(1 for n in nodes if not n["children"]),
                      "canonical": sum(len(n["cards"]) for n in nodes), "merged": len(dedup["merges"]),
                      "dropped_empty_taxonomy_nodes": len([p for p in info if p not in needed and p not in id_of])}))
    return 0


if __name__ == "__main__":
    sys.exit(main())

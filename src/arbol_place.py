#!/usr/bin/env python3
"""Topic tree v2: top-down placement of the cards (docs/design-arbol.md, decisions of 2026-11-23).

1. Level 1 is fixed (config/skeleton.yaml, name_source 'human'). Level 2 holds the projects of
   config/aliases.yaml (name_source 'rule') plus one 'general' node per domain for cards that match none of its
   projects. Nodes without cards are not created.
2. A card descends by content: at each level it takes the child whose description embedding has the highest
   cosine with the card. The project its working folder maps to (cwd -> aliases.folders) adds
   placement.folder_prior to that project's domain and to that project; it never decides alone.
3. Duplicates: inside the node a card lands in, cards whose pairwise cosines are all above
   placement.duplicate_cosine (complete linkage) are merged into the earliest card of the group; the others go to card_merge. No card is deleted.
4. Ward clustering is used only to split a leaf holding more than placement.max_leaf_cards canonical cards into
   2..max_children topics (k by cosine silhouette, vectors centered on the leaf's mean), down to max_depth.
   Split topics (levels 3-4) are named later by src/arbol_name.py.

Reads data/arbol/embeddings.npz, the cards' cwd and start from library.db (read-only) and the two YAML files;
writes data/arbol/tree_v2_unnamed.json and prints placement statistics.
Usage: arbol_place.py [--db PATH] [--dir DIR] [--config DIR]
"""
import argparse
import json
import os
import sqlite3
import sys

import numpy as np
import yaml
from sklearn.cluster import AgglomerativeClustering
from sklearn.metrics import silhouette_score

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def unit(v):
    n = np.linalg.norm(v)
    return v / n if n > 0 else v


def node_text(title, description, keywords=()):
    text = "%s. %s" % (title, description)
    if keywords:
        text += " Palabras clave: " + ", ".join(keywords) + "."
    return text


def split_labels(vectors, max_children):
    """Ward labels for 2..max_children clusters with the best cosine silhouette, on leaf-centered vectors."""
    x = vectors - vectors.mean(axis=0, keepdims=True)
    x = x / np.maximum(np.linalg.norm(x, axis=1, keepdims=True), 1e-12)
    best = None
    for k in range(2, min(max_children, len(x) - 1) + 1):
        labels = AgglomerativeClustering(n_clusters=k, linkage="ward").fit_predict(x)
        score = silhouette_score(x, labels, metric="cosine")
        if best is None or score > best[0] + 1e-9:
            best = (score, labels)
    return best


def merge_duplicates(cards, vec, start, threshold):
    """Groups of duplicate cards: complete linkage, so every pair inside a group has cosine > threshold (single
    linkage would chain near neighbours into one group). Returns (canonicals, merges); the canonical card of a
    group is its earliest card."""
    groups = [[c] for c in cards]
    if len(cards) > 1:
        x = np.array([vec[c] for c in cards])
        labels = AgglomerativeClustering(n_clusters=None, metric="cosine", linkage="complete",
                                         distance_threshold=1.0 - threshold).fit_predict(x)
        by = {}
        for c, label in zip(cards, labels):
            by.setdefault(int(label), []).append(c)
        groups = list(by.values())
    canonicals, merges = [], []
    for members in groups:
        members.sort(key=lambda c: ((start.get(c) or "9999"), c))
        canon = members[0]
        # complete linkage with distance_threshold merges clusters whose max distance is below the threshold;
        # re-check every pair against the strict > rule and leave out a member that fails it
        keep = [m for m in members[1:] if all(float(vec[m] @ vec[o]) > threshold for o in members if o != m)]
        canonicals.append(canon)
        canonicals += [m for m in members[1:] if m not in keep]
        for m in keep:
            merges.append({"card": m, "canonical": canon, "cosine": round(float(vec[m] @ vec[canon]), 4)})
    return sorted(canonicals), merges


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--db", default=os.path.join(ROOT, "data", "library.db"))
    ap.add_argument("--dir", default=os.path.join(ROOT, "data", "arbol"))
    ap.add_argument("--config", default=os.path.join(ROOT, "config"))
    ap.add_argument("--duplicate-cosine", type=float, help="override placement.duplicate_cosine (analysis only)")
    ap.add_argument("--out", help="output file (default DIR/tree_v2_unnamed.json)")
    args = ap.parse_args()
    skel = yaml.safe_load(open(os.path.join(args.config, "skeleton.yaml")))
    aliases = yaml.safe_load(open(os.path.join(args.config, "aliases.yaml")))
    cfg = dict(skel["placement"])
    if args.duplicate_cosine is not None:
        cfg["duplicate_cosine"] = args.duplicate_cosine
    emb = np.load(os.path.join(args.dir, "embeddings.npz"))
    ids = [str(x) for x in emb["ids"]]
    vec = {c: emb["vectors"][i] for i, c in enumerate(ids)}
    con = sqlite3.connect("file:%s?mode=ro" % args.db, uri=True)
    cwd = dict(con.execute("SELECT id, cwd FROM cards").fetchall())
    start = dict(con.execute("SELECT id, start FROM cards").fetchall())
    con.close()
    from sentence_transformers import SentenceTransformer
    model = SentenceTransformer(str(emb["model"]), device="cpu")

    def embed(text):
        return model.encode(["passage: " + text], normalize_embeddings=True, convert_to_numpy=True)[0]

    home = aliases["home"].rstrip("/") + "/"
    folders = aliases.get("folders") or {}
    projects = aliases["projects"]

    def folder_project(cid):
        path = cwd.get(cid) or ""
        if path.rstrip("/") == home.rstrip("/"):
            return folders.get("")
        if not path.startswith(home):
            return None
        return folders.get(path[len(home):].split("/")[0])

    domains = skel["domains"]
    dom_vec = {d["slug"]: embed(node_text(d["title"], d["description"], d.get("keywords", []))) for d in domains}
    proj_vec = {p: embed(node_text(v["title"], v["description"])) for p, v in projects.items()}
    prior = float(cfg["folder_prior"])
    stats = {"cards": len(ids), "prior_changed_domain": 0, "prior_changed_project": 0, "folder_project": 0}
    placed = {}  # card -> (domain, project or None)
    for c in ids:
        fp = folder_project(c)
        stats["folder_project"] += fp is not None
        fdom = projects[fp]["domain"] if fp else None
        raw = {d: float(vec[c] @ v) for d, v in dom_vec.items()}
        dom = max(raw, key=lambda d: raw[d] + (prior if d == fdom else 0.0))
        stats["prior_changed_domain"] += dom != max(raw, key=raw.get)
        cands = {p: float(vec[c] @ proj_vec[p]) for p, v in projects.items() if v["domain"] == dom}
        cands[None] = raw[dom]
        proj = max(cands, key=lambda p: cands[p] + (prior if p is not None and p == fp else 0.0))
        stats["prior_changed_project"] += proj != max(cands, key=cands.get)
        placed[c] = (dom, proj)

    nodes = []

    def add(parent, depth, slug, title, description, source, keys=()):
        n = {"id": len(nodes), "parent": parent, "depth": depth, "slug": slug, "title": title,
             "description": description, "name_source": source, "key_identifiers": list(keys), "aliases": [],
             "children": [], "cards": [], "merges": []}
        nodes.append(n)
        if parent is not None:
            nodes[parent]["children"].append(n["id"])
        return n

    root = add(None, 0, "biblioteca", "Biblioteca", "Raíz: todos los temas.", "rule")
    max_leaf, max_children, max_depth = int(cfg["max_leaf_cards"]), int(cfg["max_children"]), int(cfg["max_depth"])

    def fill(node, canonicals):
        if len(canonicals) <= max_leaf or node["depth"] >= max_depth:
            node["cards"] = sorted(canonicals)
            return
        score, labels = split_labels(np.array([vec[c] for c in canonicals]), max_children)
        node["split_silhouette"] = round(float(score), 4)
        groups = {}
        for c, label in zip(canonicals, labels):
            groups.setdefault(int(label), []).append(c)
        for _, members in sorted(groups.items(), key=lambda kv: (-len(kv[1]), kv[1][0])):
            fill(add(node["id"], node["depth"] + 1, None, None, None, "pending"), members)

    all_merges = []
    for d in domains:
        dom_cards = [c for c in ids if placed[c][0] == d["slug"]]
        if not dom_cards:
            continue
        dn = add(root["id"], 1, d["slug"], d["title"], d["description"], "human", d.get("keywords", []))
        groups = {}
        for c in dom_cards:
            groups.setdefault(placed[c][1], []).append(c)
        for proj in [p for p in projects if p in groups] + ([None] if None in groups else []):
            if proj is None:
                pn = add(dn["id"], 2, cfg["general_slug"], cfg["general_title"],
                         "Sesiones de %s que no son de ninguno de sus proyectos." % d["title"].lower(), "rule")
            else:
                pv = projects[proj]
                keys = [f for f, p in folders.items() if p == proj and f]
                pn = add(dn["id"], 2, proj, pv["title"], pv["description"], "rule", keys)
            canonicals, merges = merge_duplicates(sorted(groups[proj]), vec, start, float(cfg["duplicate_cosine"]))
            all_merges += merges
            fill(pn, canonicals)
    leaf_of = {c: n["id"] for n in nodes for c in n["cards"]}
    for m in all_merges:  # a merged card lives with its canonical, in the leaf the canonical ended in
        nodes[leaf_of[m["canonical"]]]["merges"].append(m)

    def subtree(n):
        out = list(n["cards"]) + [m["card"] for m in n["merges"]]
        for ch in n["children"]:
            out += subtree(nodes[ch])
        return out
    for n in nodes:
        cards = subtree(n)
        n["n_cards"] = len(cards)
        n["centroid"] = unit(np.mean([vec[c] for c in cards], axis=0)).tolist()
    stats.update({"nodes": len(nodes), "merged_cards": len(all_merges),
                  "merge_groups": len({m["canonical"] for m in all_merges}),
                  "per_depth": {str(k): sum(1 for n in nodes if n["depth"] == k) for k in range(max_depth + 1)},
                  "leaves": sum(1 for n in nodes if not n["children"]),
                  "max_leaf_cards": max(len(n["cards"]) for n in nodes if not n["children"]),
                  "to_name": sum(1 for n in nodes if n["name_source"] == "pending")})
    out = {"model": str(emb["model"]), "revision": str(emb["revision"]),
           "embeddings": os.path.join(args.dir, "embeddings.npz"), "config": {"placement": cfg}, "stats": stats,
           "nodes": nodes}
    json.dump(out, open(args.out or os.path.join(args.dir, "tree_v2_unnamed.json"), "w"), ensure_ascii=False)
    print(json.dumps(stats))
    return 0


if __name__ == "__main__":
    sys.exit(main())

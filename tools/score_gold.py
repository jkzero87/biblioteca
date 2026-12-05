#!/usr/bin/env python3
"""Score the v4, v5 and v6 trees against the owner's gold labels.

Reads ~/dsh-compare/arbol-gold-20261123.csv (or the path given): one row per v4 canonical card with destino_v4,
destino_v5, destino_v6 (tree paths; every destino_* column is scored) and gold_dominio / gold_proyecto, which the owner fills. Only rows with a gold value are
scored. A destination's domain is its first path segment; its project is its second segment when that is a
project slug of config/aliases.yaml, else "ninguno". Prints accuracy per tree and level, plus the rows where any
tree disagrees with the gold.
Usage: python3 tools/score_gold.py [CSV] [--aliases config/aliases.yaml]
"""
import argparse
import csv
import os
import sys

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def projects_from(aliases_path):
    """Project slugs of aliases.yaml, read without a YAML library (the 'projects:' block's 2-space keys)."""
    slugs, inside = set(), False
    for line in open(aliases_path, encoding="utf-8"):
        if line.startswith("projects:"):
            inside = True
            continue
        if inside:
            if line and not line.startswith(" ") and line.strip():
                break
            if line.startswith("  ") and not line.startswith("   ") and line.strip().endswith(":"):
                slugs.add(line.strip()[:-1])
    return slugs


def split(dest, projects):
    parts = (dest or "").split("/")
    domain = parts[0] if parts and parts[0] else ""
    project = parts[1] if len(parts) > 1 and parts[1] in projects else "ninguno"
    return domain, project


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("csv", nargs="?", default=os.path.expanduser("~/dsh-compare/arbol-gold-20261123.csv"))
    ap.add_argument("--aliases", default=os.path.join(ROOT, "config", "aliases.yaml"))
    args = ap.parse_args()
    projects = projects_from(args.aliases)
    rows = list(csv.DictReader(open(args.csv, encoding="utf-8")))
    for level, col, idx in (("dominio", "gold_dominio", 0), ("proyecto", "gold_proyecto", 1)):
        scored = [r for r in rows if (r.get(col) or "").strip()]
        if not scored:
            print("%s: sin etiquetas gold todavía (0 de %d filas)" % (level, len(rows)))
            continue
        trees = [k[len("destino_"):] for k in rows[0] if k.startswith("destino_")]
        for tree in trees:
            hits = sum(1 for r in scored if split(r["destino_" + tree], projects)[idx] == r[col].strip())
            print("%s %s: %d/%d = %.1f %%" % (level, tree, hits, len(scored), 100 * hits / len(scored)))
        for r in scored:
            got = {t: split(r["destino_" + t], projects)[idx] for t in trees}
            if any(g != r[col].strip() for g in got.values()):
                print("  %s gold=%s %s «%s»" % (r["card_id"][:16], r[col].strip(),
                                               " ".join("%s=%s" % kv for kv in got.items()), r["primer_mensaje"][:60]))
    return 0


if __name__ == "__main__":
    sys.exit(main())

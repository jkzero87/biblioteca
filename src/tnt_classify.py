#!/usr/bin/env python3
"""v5 step 3: assign every summary to a leaf of the final taxonomy with the 27B.

- tipo 'prueba' (including empty sessions) -> 'pruebas-y-evaluaciones' (assign_source 'rule').
- A summary whose session touched project paths has its project fixed: the model only chooses among the leaves
  under the touched project(s) (assign_source 'paths+llm'; 'paths' when that leaves a single option).
- Otherwise the model chooses among all leaves (assign_source 'llm').
The answer is a JSON object whose "ruta" is constrained by an enum to the allowed leaf paths.
A leaf is a taxonomy node without children, a project node without children, or a domain without children.
Writes data/arbol/assignments.json.
Usage: tnt_classify.py [--dir DIR] [--config DIR]
"""
import argparse
import json
import os
import sys

import yaml

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import tnt_lib  # noqa: E402

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
SYSTEM = ("Clasificas fichas de sesiones de trabajo en una taxonomía de temas. Elige la hoja que mejor describe de qué"
          " trató la sesión. Responde SOLO el JSON pedido, con una de las rutas de la lista.")


def leaves_of(taxonomy, domains):
    paths = {n["path"] for n in taxonomy} | set(domains)
    parents = {p.rsplit("/", 1)[0] for p in paths if "/" in p}
    return sorted(p for p in paths if p not in parents)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--dir", default=os.path.join(ROOT, "data", "arbol"))
    ap.add_argument("--config", default=os.path.join(ROOT, "config"))
    args = ap.parse_args()
    aliases = yaml.safe_load(open(os.path.join(args.config, "aliases.yaml")))
    tests = yaml.safe_load(open(os.path.join(args.config, "test_sessions.yaml")))
    tax = json.load(open(os.path.join(args.dir, "taxonomy.json")))
    fichas = json.load(open(os.path.join(args.dir, "fichas.json")))["fichas"]
    taxonomy = tax["nodes"]
    desc = {n["path"]: n["descripcion"] for n in taxonomy}
    leaves = leaves_of(taxonomy, tax["domains"])
    proj_path = {slug: "%s/%s" % (p["domain"], slug) for slug, p in aliases["projects"].items()}
    timer = tnt_lib.Timer()
    log = {}
    out = {}
    for c, rec in sorted(fichas.items()):
        f = rec["ficha"]
        if f is None or f["tipo"] == "prueba":
            out[c] = {"path": tests["domain"], "source": "rule"}
            continue
        touched = sorted(rec["signals"]["rutas_de_proyecto_tocadas"])
        allowed = leaves
        source = "llm"
        if touched:
            roots = [proj_path[p] for p in touched if p in proj_path]
            sub = [l for l in leaves if any(l == r or l.startswith(r + "/") for r in roots)]
            if sub:
                allowed, source = sub, "paths+llm"
        if len(allowed) == 1:
            out[c] = {"path": allowed[0], "source": "paths"}
            continue
        listing = "\n".join("- %s: %s" % (l, desc.get(l, "dominio")) for l in allowed)
        prompt = ("Ficha:\n- tema: %s\n- proyecto: %s\n- qué se hizo: %s\n- entidades: %s\n\nHojas posibles:\n%s"
                  % (f["tema"], f["proyecto"], f["que_se_hizo"], ", ".join(f["entidades"]), listing))
        schema = {"type": "object", "properties": {"ruta": {"type": "string", "enum": allowed}},
                  "required": ["ruta"], "additionalProperties": False}
        obj, attempts = tnt_lib.ask_json([{"role": "system", "content": SYSTEM}, {"role": "user", "content": prompt}],
                                         schema, "clasificacion", max_tokens=80,
                                         validate=lambda o: [] if o.get("ruta") in allowed else ["ruta fuera de la lista"],
                                         log=log)
        out[c] = {"path": obj["ruta"] if obj else allowed[0], "source": source if obj else source + ":fallback",
                  "options": len(allowed)}
    t = timer.mark("classify")
    by = {}
    for v in out.values():
        by[v["source"]] = by.get(v["source"], 0) + 1
    json.dump({"assignments": out, "leaves": leaves, "llm": log, "seconds": t}, open(os.path.join(args.dir, "assignments.json"), "w"),
              ensure_ascii=False, indent=1)
    print(json.dumps({"by_source": by, "leaves": len(leaves), "seconds": t, "llm": log}))
    return 0


if __name__ == "__main__":
    sys.exit(main())

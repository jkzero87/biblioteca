#!/usr/bin/env python3
"""v5 step 2: TnT-LLM-style taxonomy generation for levels 2-4 (Wan et al., 2024).

Level 1 is the owner's fixed skeleton (config/skeleton.yaml). The starting taxonomy holds the projects of
config/aliases.yaml as fixed level-2 nodes. The non-test summaries (tipo != 'prueba') are shuffled with a fixed
seed and passed to the 27B in batches of 25 together with the current taxonomy; the model returns the whole
updated taxonomy (add, merge, rename or move nodes, one-line description each) as a flat list of paths.
tnt_lib.taxonomy_problems checks every proposal (Spanish-style slugs, no slug equal to an ancestor's, 2-8
children for model-created parents, fixed nodes kept); an invalid proposal is retried up to twice and, if still
invalid, the batch keeps the previous taxonomy. A round is one pass over all batches; the loop stops when a
whole round leaves the set of paths unchanged, or after 4 rounds. Every round is saved to
docs/taxonomy-rounds/round-<n>.json. Writes data/arbol/taxonomy.json.
Usage: tnt_taxonomy.py [--dir DIR] [--config DIR] [--rounds-dir DIR]
"""
import argparse
import json
import os
import random
import sys

import yaml

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import tnt_lib  # noqa: E402

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
BATCH = 25
MAX_ROUNDS = 4
SEED = 20261123
SYSTEM = (
    "Mantienes la taxonomía de temas de una biblioteca de sesiones de trabajo de un agente de programación. "
    "El nivel 1 (dominios) es fijo y no se toca. Los nodos marcados como fijos (proyectos) no se quitan ni se "
    "renombran, pero pueden tener hijos. Tu trabajo: con las fichas del lote, actualizar los niveles 2 a 4: agregar,"
    " fusionar, renombrar o mover nodos para que cada ficha tenga un lugar claro, sin crear nodos para una sola"
    " ficha si cabe en uno existente. Reglas: cada ruta es dominio/slug[/slug[/slug]], máximo 4 niveles; slugs en"
    " español, minúsculas, sin tildes, con guiones, cortos; ningún slug igual al de un ancestro; un nodo creado por ti"
    " que tenga hijos debe tener entre 2 y 8 hijos; cada nodo lleva un título corto y una descripción de UNA línea."
    " Devuelve la taxonomía COMPLETA (todos los nodos de niveles 2-4, incluidos los fijos) y la lista de cambios."
)
SCHEMA = {
    "type": "object",
    "properties": {
        "nodos": {"type": "array", "items": {
            "type": "object",
            "properties": {"path": {"type": "string"}, "titulo": {"type": "string"}, "descripcion": {"type": "string"}},
            "required": ["path", "titulo", "descripcion"], "additionalProperties": False}},
        "cambios": {"type": "array", "items": {"type": "string"}},
    },
    "required": ["nodos", "cambios"],
    "additionalProperties": False,
}


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--dir", default=os.path.join(ROOT, "data", "arbol"))
    ap.add_argument("--config", default=os.path.join(ROOT, "config"))
    ap.add_argument("--rounds-dir", default=os.path.join(ROOT, "docs", "taxonomy-rounds"))
    args = ap.parse_args()
    skel = yaml.safe_load(open(os.path.join(args.config, "skeleton.yaml")))
    aliases = yaml.safe_load(open(os.path.join(args.config, "aliases.yaml")))
    tests = yaml.safe_load(open(os.path.join(args.config, "test_sessions.yaml")))
    fichas = json.load(open(os.path.join(args.dir, "fichas.json")))["fichas"]
    domains = [d for d in skel["domains"] if d["slug"] != tests["domain"]]
    fixed = {"%s/%s" % (p["domain"], slug): p for slug, p in aliases["projects"].items()}
    taxonomy = [{"path": path, "titulo": p["title"], "descripcion": p["description"]} for path, p in sorted(fixed.items())]
    items = [(c, f["ficha"]) for c, f in sorted(fichas.items()) if f["ficha"] and f["ficha"]["tipo"] != "prueba"]
    random.Random(SEED).shuffle(items)
    batches = [items[i:i + BATCH] for i in range(0, len(items), BATCH)]
    os.makedirs(args.rounds_dir, exist_ok=True)
    timer = tnt_lib.Timer()
    log = {}
    domain_text = "\n".join("- %s: %s" % (d["slug"], d["description"]) for d in domains)
    json.dump({"round": 0, "nodes": taxonomy, "note": "punto de partida: proyectos fijos de config/aliases.yaml"},
              open(os.path.join(args.rounds_dir, "round-0.json"), "w"), ensure_ascii=False, indent=1)
    history = []
    for rnd in range(1, MAX_ROUNDS + 1):
        start_paths = {n["path"] for n in taxonomy}
        batch_log = []
        for b, batch in enumerate(batches):
            cards = "\n".join("- [%s] tema: %s | proyecto: %s | %s" % (c[8:16], f["tema"], f["proyecto"], f["que_se_hizo"])
                              for c, f in batch)
            prompt = ("Dominios fijos (nivel 1):\n%s\n\nNodos fijos (proyectos): %s\n\nTaxonomía actual (niveles 2-4):\n%s\n\n"
                      "Lote %d/%d de la ronda %d (%d fichas):\n%s"
                      % (domain_text, ", ".join(sorted(fixed)), json.dumps(taxonomy, ensure_ascii=False),
                         b + 1, len(batches), rnd, len(batch), cards))

            def validate(obj):
                nodes = obj.get("nodos", [])
                problems = tnt_lib.taxonomy_problems(nodes, set(fixed) | {d["slug"] for d in domains})
                bad = [n["path"] for n in nodes if n.get("path", "").split("/")[0] not in {d["slug"] for d in domains}]
                if bad:
                    problems.append("rutas fuera de los dominios fijos: %s" % ", ".join(bad[:5]))
                return problems[:12]
            obj, attempts = tnt_lib.ask_json([{"role": "system", "content": SYSTEM}, {"role": "user", "content": prompt}],
                                             SCHEMA, "taxonomia", max_tokens=6000, validate=validate, log=log)
            before = {n["path"] for n in taxonomy}
            if obj is not None:
                taxonomy = sorted(obj["nodos"], key=lambda n: n["path"])
                status = "ok"
            else:
                status = "rechazada: se mantiene la taxonomía anterior"
            after = {n["path"] for n in taxonomy}
            batch_log.append({"batch": b + 1, "attempts": attempts, "status": status, "added": sorted(after - before),
                              "removed": sorted(before - after), "changes": (obj or {}).get("cambios", [])})
            print("round %d batch %d/%d: %s, %d nodes (+%d -%d)" % (rnd, b + 1, len(batches), status, len(after),
                                                                   len(after - before), len(before - after)), flush=True)
        end_paths = {n["path"] for n in taxonomy}
        changed = end_paths != start_paths
        rec = {"round": rnd, "nodes": taxonomy, "batches": batch_log, "changed_paths": changed,
               "added": sorted(end_paths - start_paths), "removed": sorted(start_paths - end_paths)}
        json.dump(rec, open(os.path.join(args.rounds_dir, "round-%d.json" % rnd), "w"), ensure_ascii=False, indent=1)
        history.append({"round": rnd, "nodes": len(taxonomy), "added": len(end_paths - start_paths),
                        "removed": len(start_paths - end_paths), "changed": changed,
                        "rejected_batches": sum(1 for x in batch_log if x["status"] != "ok"), "seconds": timer.mark("round-%d" % rnd)})
        if not changed:
            break
    out = {"nodes": taxonomy, "fixed": sorted(fixed), "domains": [d["slug"] for d in domains], "history": history,
           "llm": log, "items": len(items), "batches": len(batches), "seed": SEED}
    json.dump(out, open(os.path.join(args.dir, "taxonomy.json"), "w"), ensure_ascii=False, indent=1)
    print(json.dumps({"history": history, "llm": log}, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    sys.exit(main())

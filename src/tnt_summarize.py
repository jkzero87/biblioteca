#!/usr/bin/env python3
"""v5 step 1: one summary (ficha) per session with the 27B, thinking off, strict JSON.

Input to the model: the session's user messages (cut to 1500 tokens in total) plus mechanical signals computed
first: project paths touched, whether it wrote files inside a project folder, whether it ran git, and the size of
its duplicate group (the v4 duplicate rule over first messages). A session without user messages gets
tipo='prueba', tema='sesión vacía' without a model call. Writes data/arbol/fichas.json.
Usage: tnt_summarize.py [--db PATH] [--dir DIR] [--config DIR]
"""
import argparse
import datetime as dt
import json
import os
import sqlite3
import sys

import numpy as np
import yaml

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import arbol_rules  # noqa: E402
import tnt_lib  # noqa: E402
from arbol_place import complete_groups  # noqa: E402
from extract import HARNESS_PREFIXES  # noqa: E402

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
TOKEN_BUDGET = 1500
SYSTEM = (
    "Resumes sesiones de trabajo de un agente de programación para una biblioteca de memoria. "
    "Responde SOLO el JSON pedido. Usa solo lo que dicen los mensajes y las señales; no inventes. "
    "tema: máximo 12 palabras, en español. que_se_hizo: máximo 40 palabras, en español, qué pidió el usuario y qué"
    " se hizo según los mensajes. entidades: nombres propios, proyectos, archivos, comandos o identificadores"
    " importantes. proyecto: uno de la lista o 'ninguno'. tipo: 'trabajo' si se modificó o construyó algo real,"
    " 'consulta' si fue una pregunta o investigación real, 'prueba' si fue una sesión para probar el agente o el"
    " modelo (preguntas repetidas de prueba, saludos, respuestas exactas). confianza: 0 a 1."
)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--db", default=os.path.join(ROOT, "data", "library.db"))
    ap.add_argument("--dir", default=os.path.join(ROOT, "data", "arbol"))
    ap.add_argument("--config", default=os.path.join(ROOT, "config"))
    args = ap.parse_args()
    aliases = yaml.safe_load(open(os.path.join(args.config, "aliases.yaml")))
    skel = yaml.safe_load(open(os.path.join(args.config, "skeleton.yaml")))
    cfg = skel["placement"]
    home = aliases["home"].rstrip("/") + "/"
    folders = aliases["folders"]
    projects = sorted(aliases["projects"])
    con = sqlite3.connect("file:%s?mode=ro" % args.db, uri=True)
    rows = {r[0]: r[1:] for r in con.execute("SELECT id, first_message, source, cwd FROM cards")}
    con.close()
    emb = np.load(os.path.join(args.dir, "embeddings.npz"))
    ids = [str(x) for x in emb["ids"]]
    vec = {c: emb["vectors"][i] for i, c in enumerate(ids)}
    first = {c: rows[c][0] or "" for c in ids}
    timer = tnt_lib.Timer()
    groups = complete_groups(ids, lambda a, b: arbol_rules.duplicate_verdict(
        float(vec[a] @ vec[b]), first[a], first[b], float(cfg["duplicate_cosine"]), float(cfg["duplicate_jaccard"])) is None)
    group_size = {c: len(g) for g in groups for c in g}
    signals = {c: tnt_lib.session_signals(rows[c][1], home, folders, HARNESS_PREFIXES) for c in ids}
    t_signals = timer.mark("signals")
    schema = tnt_lib.ficha_schema(projects)
    log = {}
    fichas = {}
    for i, c in enumerate(ids):
        s = signals[c]
        sig = {"rutas_de_proyecto_tocadas": s["projects_touched"], "escribio_en_carpeta_de_proyecto": s["wrote_in_project"],
               "uso_git": s["used_git"], "tamano_grupo_de_duplicados": group_size[c]}
        base = {"card_id": c, "signals": sig, "model": None, "created_at": dt.datetime.now(dt.timezone.utc).isoformat()}
        if not s["texts"]:
            fichas[c] = {**base, "ficha": {"tema": "sesión vacía", "proyecto": "ninguno", "que_se_hizo": "",
                                           "entidades": [], "tipo": "prueba", "confianza": 1.0}, "source": "rule"}
            continue
        text, ntok = tnt_lib.truncate_tokens(s["texts"], TOKEN_BUDGET)
        prompt = ("Proyectos válidos: %s.\nSeñales mecánicas de la sesión (calculadas, no las inventes): %s\n"
                  "Mensajes del usuario (%d tokens):\n%s" % (", ".join(projects), json.dumps(sig, ensure_ascii=False), ntok, text))
        obj, attempts = tnt_lib.ask_json([{"role": "system", "content": SYSTEM}, {"role": "user", "content": prompt}],
                                         schema, "ficha", max_tokens=500,
                                         validate=lambda o: tnt_lib.validate_ficha(o, projects), log=log)
        if obj is None:
            fichas[c] = {**base, "ficha": None, "source": "failed", "attempts": attempts}
        else:
            fichas[c] = {**base, "ficha": obj, "source": "llm", "attempts": attempts, "model": "Qwen3.8-27B-GSQ (llama-server :8092)",
                         "input_tokens": ntok}
        if (i + 1) % 20 == 0:
            print("fichas %d/%d" % (i + 1, len(ids)), flush=True)
    t_llm = timer.mark("summaries")
    out = {"fichas": fichas, "timing": {"signals_s": t_signals, "summaries_s": t_llm}, "llm": log,
           "group_size": group_size}
    json.dump(out, open(os.path.join(args.dir, "fichas.json"), "w"), ensure_ascii=False)
    kinds = {}
    for f in fichas.values():
        k = (f["ficha"] or {}).get("tipo", "failed")
        kinds[k] = kinds.get(k, 0) + 1
    print(json.dumps({"fichas": len(fichas), "empty": sum(1 for f in fichas.values() if f["source"] == "rule"),
                      "failed": sum(1 for f in fichas.values() if f["source"] == "failed"), "tipo": kinds,
                      "timing": out["timing"], "llm": log}, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    sys.exit(main())

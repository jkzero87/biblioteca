#!/usr/bin/env python3
"""Topic tree v2: name the split topics (levels 3 and 4) with the 27B on :8092, one node per request, thinking off.

Levels 0-2 are named by the owner (skeleton.yaml) or by rule (projects, general); only nodes the placement left
with name_source 'pending' are named here, top-down, so each prompt carries its parent's named path. The prompt
also lists the titles (first messages) of the node's 3 to 5 cards closest to its centroid.
- Validation: the slug must differ from the slug of every ancestor, and it must share at least one term with the
  node's cards (their embedding text: first message,
  project, file names). Terms are compared folded (no accents, lowercase); two terms match when equal, or when
  one starts with the other and the shorter has at least 5 characters (benchmark / benchmarks).
- An invalid answer is retried up to 2 times. After that the node keeps name_source 'pending' with slug
  'pendiente-<id>' and the last proposal as its title and description, and is listed for the owner.
- Siblings never share a slug (numeric suffix).
Reads data/arbol/tree_v2_unnamed.json and embeddings.npz; writes data/arbol/tree_v2.json.
Usage: arbol_name.py [--dir DIR] [--url http://127.0.0.1:8092]
"""
import argparse
import json
import os
import re
import sys
import time
import unicodedata
import urllib.request

import numpy as np

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
RETRIES = 2
SYSTEM = (
    "Nombras temas de una biblioteca de sesiones de trabajo de un agente de programación. "
    "Responde SOLO con un objeto JSON en una línea: "
    '{"slug": "...", "titulo": "...", "descripcion": "..."}. '
    "slug: 1 a 3 palabras en español, minúsculas, sin tildes, separadas por guiones, máximo 30 caracteres, "
    "y al menos una de esas palabras debe aparecer en el título de MAYOR peso. "
    "El nombre describe el grupo de mayor peso (el peso es el número de sesiones detrás de cada título). "
    "titulo: máximo 6 palabras. descripcion: UNA línea, máximo 150 caracteres. "
    "Usa solo lo que dicen los títulos dados; no inventes nombres ni cifras."
)


def fold(text):
    s = unicodedata.normalize("NFKD", text)
    return "".join(c for c in s if not unicodedata.combining(c)).lower()


def terms(text):
    return set(re.findall(r"[a-z0-9]+", fold(text)))


def slugify(text):
    s = re.sub(r"[^a-z0-9]+", "-", fold(text)).strip("-")
    while len(s) > 30 and "-" in s:
        s = s.rsplit("-", 1)[0]
    return s[:30]


def shares_term(slug, card_terms):
    """Whether a slug part matches a card term (equal, or prefix with the shorter at least 5 chars)."""
    for part in slug.split("-"):
        if len(part) < 3:
            continue
        for t in card_terms:
            if part == t:
                return True
            short, long_ = sorted((part, t), key=len)
            if len(short) >= 5 and long_.startswith(short):
                return True
    return False


def auth():
    key = os.environ.get("LLAMA_API_KEY", "").strip()
    if not key:
        try:
            with open(os.path.expanduser("~/.config/llama/api_key")) as fh:
                key = next((l.strip() for l in fh if l.strip() and not l.startswith("#")), "")
        except OSError:  # no key file: a server without --api-key accepts no header
            key = ""
    return {"Authorization": "Bearer %s" % key} if key else {}


def ask(url, messages):
    body = {"messages": messages, "reasoning_effort": "none", "temperature": 0.2, "max_tokens": 220}
    req = urllib.request.Request(url + "/v1/chat/completions", data=json.dumps(body).encode(),
                                 headers={"content-type": "application/json", **auth()})
    with urllib.request.urlopen(req, timeout=300) as resp:
        data = json.loads(resp.read())
    return data["choices"][0]["message"].get("content") or "", data.get("usage", {})


def parse(text):
    m = re.search(r"\{.*\}", text, re.S)
    if not m:
        return None
    try:
        obj = json.loads(m.group(0))
    except json.JSONDecodeError:
        return None
    slug = slugify(str(obj.get("slug", "")))
    title = " ".join(str(obj.get("titulo", "")).split())
    desc = " ".join(str(obj.get("descripcion", "")).split())
    return {"slug": slug, "title": title, "description": desc[:200]} if slug and title and desc else None


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--dir", default=os.path.join(ROOT, "data", "arbol"))
    ap.add_argument("--url", default="http://127.0.0.1:8092")
    args = ap.parse_args()
    tree = json.load(open(os.path.join(args.dir, "tree_v2_unnamed.json")))
    nodes = tree["nodes"]
    emb = np.load(tree["embeddings"])
    ids = [str(x) for x in emb["ids"]]
    vec = {c: emb["vectors"][i] for i, c in enumerate(ids)}
    text = {c: str(t) for c, t in zip(ids, emb["texts"])}
    by_id = {n["id"]: n for n in nodes}
    merged = [m for n in nodes for m in n.get("merges", [])]

    def ancestors(n):
        out = set()
        n = by_id.get(n["parent"])
        while n is not None:
            out.add(n["slug"])
            n = by_id.get(n["parent"])
        return out

    def path(n):
        out = []
        while n is not None:
            out.append(n["slug"])
            n = by_id.get(n["parent"])
        return "/".join(reversed(out[:-1]))

    def subtree_cards(n):
        out = list(n["cards"])
        for ch in n["children"]:
            out += subtree_cards(by_id[ch])
        return out

    t0 = time.monotonic()
    log = {"requests": 0, "retries": 0, "pending": [], "prompt_tokens": 0, "completion_tokens": 0}
    for n in sorted((n for n in nodes if n["name_source"] == "pending"), key=lambda n: (n["depth"], n["id"])):
        cards = subtree_cards(n)
        weight = {c: 1 + sum(1 for m in merged if m["canonical"] == c) for c in cards}
        ranked = sorted(cards, key=lambda c: (-weight[c], c))
        shown = ranked[:8]
        heavy = ranked[0]
        heavy_terms = terms(text[heavy].split(" | ")[0])
        prompt = ("Ruta del tema padre: %s\nTítulos de las sesiones de este tema con su peso (%d títulos, %d sesiones en total;"
                  " se muestran %d, de mayor a menor peso):\n%s"
                  % (path(by_id[n["parent"]]), len(cards), sum(weight.values()), len(shown),
                     "\n".join("- (peso %d) %s" % (weight[c], text[c].split(" | ")[0][:140]) for c in shown)))
        messages = [{"role": "system", "content": SYSTEM}, {"role": "user", "content": prompt}]
        got, proposals = None, []
        for attempt in range(1 + RETRIES):
            answer, usage = ask(args.url, messages)
            log["requests"] += 1
            log["retries"] += attempt > 0
            log["prompt_tokens"] += usage.get("prompt_tokens", 0)
            log["completion_tokens"] += usage.get("completion_tokens", 0)
            cand = parse(answer)
            proposals.append(cand["slug"] if cand else answer[:80])
            if cand and cand["slug"] in ancestors(n):
                problem = ("El slug «%s» repite el nombre de un tema superior de la ruta. Responde de nuevo el JSON con"
                           " un slug distinto de %s que use al menos una palabra de los títulos."
                           % (cand["slug"], ", ".join(sorted(ancestors(n)))))
            elif cand and shares_term(cand["slug"], heavy_terms):
                got = cand
                break
            else:
                problem = ("El slug no comparte ninguna palabra con el título de mayor peso («%s»). Responde de nuevo el"
                           " JSON con un slug que describa ese grupo y use al menos una de sus palabras."
                           % text[heavy].split(" | ")[0][:100])
            messages += [{"role": "assistant", "content": answer}, {"role": "user", "content": problem}]
        if got:
            n.update(slug=got["slug"], title=got["title"], description=got["description"], name_source="model")
        else:
            last = cand or {"title": "Pendiente de nombre", "description": "El 27B no dio un nombre válido."}
            n.update(slug="pendiente-%d" % n["id"], title=last["title"], description=last["description"],
                     name_source="pending")
            log["pending"].append({"id": n["id"], "path": path(by_id[n["parent"]]), "proposals": proposals})
        n["naming_attempts"] = proposals
        print("node #%d depth %d -> %s (%s)" % (n["id"], n["depth"], n["slug"], n["name_source"]), flush=True)
    for n in nodes:
        seen = {}
        for ch in n["children"]:
            c = by_id[ch]
            if c["slug"] in seen:
                seen[c["slug"]] += 1
                c["slug"] = "%s-%d" % (c["slug"], seen[c["slug"]])
            else:
                seen[c["slug"]] = 1
    log["seconds"] = round(time.monotonic() - t0, 1)
    tree["naming"] = log
    json.dump(tree, open(os.path.join(args.dir, "tree_v2.json"), "w"), ensure_ascii=False)
    print(json.dumps({k: v for k, v in log.items() if k != "pending"} | {"pending": len(log["pending"])}))
    return 0


if __name__ == "__main__":
    sys.exit(main())

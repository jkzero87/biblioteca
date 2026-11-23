#!/usr/bin/env python3
"""Mechanical text rules for the topic tree (docs/design-arbol.md, decisions of 2026-11-23, v3).

- entities(text): proper names (a capitalized word that does not start a sentence), numbers, paths, file names
  and identifiers (a token containing _ - . / or a digit, or written in camelCase). Normalized: lowercase, no
  accents, surrounding punctuation stripped.
- content_words(text): word tokens minus Spanish and English stop words, normalized the same way.
- duplicate_verdict(...): the three-condition duplicate rule. Two cards merge only if (a) cosine >= threshold,
  (b) their entity sets are identical, (c) the Jaccard index of their content words is >= jaccard_min.
- Test-session rules: a session is a test if its working folder is a listed test folder (path prefix), or one of
  its user messages matches a literal eval prompt, or its user messages hold fewer than min_content_words
  content words in total.
Pure functions except session_user_texts, which reads one session log with zstd.
"""
import json
import re
import subprocess
import unicodedata

STOP_ES = set("""
a al algo algun alguna algunas alguno algunos ante antes aqui asi aun bajo bien cada como con contra cual cuales
cuando de del desde donde dos e el ella ellas ello ellos en entre era eran es esa esas ese eso esos esta estaba
estado estan estar estas este esto estos fue fueron ha habia han hasta hay haz hacer hace la las le les lo los mas
me mi mis mucho muy nada ni no nos nosotros o otra otras otro otros para pero poco por porque que quien quienes se
sea ser si sin sobre solo son su sus tambien tan te tengo tiene tienen todo todos tu tus un una unas uno unos usa
usar y ya yo dame dime puedes podria quiero favor hola ok vale bueno gracias ahora luego
""".split())
STOP_EN = set("""
a about after again all also am an and any are as at be been before being both but by can could did do does doing
done down each few for from further had has have having he her here hers him his how i if in into is it its just
me more most my no nor not now of off on once only or other our out over own same she should so some such than that
the their them then there these they this those through to too under until up very was we were what when where
which while who whom why will with would you your please hello hi ok yes
""".split())
STOP = STOP_ES | STOP_EN
_SPLIT = re.compile(r"\s+")
_EDGE = re.compile(r"^[\"'«»“”‘’¿¡(\[{<,;:!?.…]+|[\"'«»“”‘’()\]}>,;:!?.…]+$")
_CAMEL = re.compile(r"[a-z][A-Z]")
_SENTENCE_END = re.compile(r"[.!?¿¡:\n]$")


def fold(text):
    """Lowercase without accents (NFKD, combining marks removed)."""
    s = unicodedata.normalize("NFKD", text or "")
    return "".join(c for c in s if not unicodedata.combining(c)).lower()


def entities(text):
    """Set of normalized entities in text (see module doc).

    A proper name is a word that starts with a capital and is not all capitals, outside sentence starts; an
    all-capitals word counts as a proper name (an acronym) only when the text is not written all in capitals.
    Stop words are never entities. Numbers are taken one by one, so "1,40" gives 1 and 40.
    """
    out = set()
    words = [w for w in re.findall(r"[^\W\d_]+", text or "")]
    shouting = bool(words) and sum(w.isupper() for w in words) > 0.6 * len(words)
    prev = ""
    for raw in _SPLIT.split(text or ""):
        if not raw:
            continue
        sentence_start = prev == "" or bool(_SENTENCE_END.search(prev)) or raw[:1] in "¿¡"
        tok = _EDGE.sub("", raw)
        prev = raw
        if not tok:
            continue
        out.update(re.findall(r"\d+", tok))
        if any(ch in tok for ch in "_-./") or any(ch.isdigit() for ch in tok) or _CAMEL.search(tok):
            out.add(fold(tok))
            continue
        if fold(tok) in STOP or sentence_start:
            continue
        titlecase = tok[:1].isupper() and not tok.isupper()
        acronym = tok.isupper() and len(tok) > 1 and not shouting
        if titlecase or acronym:
            out.add(fold(tok))
    return out


def content_words(text):
    """Set of normalized content words: letter/digit runs of 2+ chars that are not stop words."""
    return {w for w in re.findall(r"[a-z0-9]+", fold(text)) if len(w) >= 2 and w not in STOP}


def jaccard(a, b):
    """Jaccard index; two empty sets count as identical (1.0)."""
    if not a and not b:
        return 1.0
    return len(a & b) / len(a | b)


def duplicate_verdict(cos, text_a, text_b, cos_min, jaccard_min):
    """None when the pair passes all three conditions, else the list of failed ones among 'a', 'b', 'c'."""
    failed = []
    if cos < cos_min:
        failed.append("a")
    if entities(text_a) != entities(text_b):
        failed.append("b")
    if jaccard(content_words(text_a), content_words(text_b)) < jaccard_min:
        failed.append("c")
    return failed or None


def eval_prompt_patterns(prompts):
    """Compile literal eval prompts; a '{name}' placeholder matches any run of non-space characters."""
    pats = []
    for p in prompts:
        parts = re.split(r"\{[^}]*\}", " ".join(p.split()))
        pats.append(re.compile(r"\S+".join(re.escape(x) for x in parts), re.I))
    return pats


def session_user_texts(log_path, harness_prefixes):
    """Texts of the user-authored messages (source kind 'user', not harness text) of one session log."""
    raw = subprocess.run(["zstd", "-dqc", log_path], capture_output=True).stdout.decode("utf-8", "replace")
    out = []
    for line in raw.splitlines():
        try:
            ev = json.loads(line)
        except json.JSONDecodeError:
            continue  # a live session can end in a partial line
        if ev.get("type") != "user/message":
            continue
        data = ev.get("data") or {}
        if (data.get("source") or {}).get("kind") != "user":
            continue
        text = "".join(c.get("text", "") for c in data.get("content") or [] if isinstance(c, dict) and c.get("type") == "text")
        if text.strip() and not text.lstrip().startswith(tuple(harness_prefixes)):
            out.append(text)
    return out


def test_reason(cwd, user_texts, folders, patterns, min_content_words):
    """Why a session counts as a test ('folder', 'eval-prompt', 'short'), or None."""
    path = (cwd or "").rstrip("/")
    for f in folders:
        f = f.rstrip("/")
        if path == f or path.startswith(f + "/"):
            return "folder"
    joined = "\n".join(user_texts)
    if any(p.search(" ".join(joined.split())) for p in patterns):
        return "eval-prompt"
    if sum(len(content_words(t)) for t in user_texts) < min_content_words:
        return "short"
    return None

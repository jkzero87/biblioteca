#!/usr/bin/env python3
"""Mechanical text rules for the topic tree (docs/design-arbol.md, decisions of 2026-11-23, v3).

- entities(text): proper names (a capitalized word that does not start a sentence), numbers, paths, file names
  and identifiers (a token containing _ - . / or a digit, or written in camelCase). Normalized: lowercase, no
  accents, surrounding punctuation stripped.
- content_words(text): word tokens minus Spanish and English stop words, normalized the same way.
- duplicate_verdict(...): the three-condition duplicate rule. Two cards merge only if (a) cosine >= threshold,
  (b) their entity sets are identical (exact after normalization), (c) the typo-tolerant Jaccard index of their
  content words is >= jaccard_min (fuzzy_jaccard: two words of at least 5 letters match when
  rapidfuzz.fuzz.ratio >= 85).
- Real-work veto: a session that wrote or edited a file (write/edit/str_replace-style tools, or bash with >, >>,
  sed -i, tee, mv, cp, rm) or ran git (real_work_evidence).
- Probe prompts: normalized equality (or a "{name}" wildcard pattern) with the first user message.
Pure functions except session_activity / session_user_texts, which read one session log with zstd.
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


FUZZY_RATIO = 85.0
FUZZY_MIN_LETTERS = 5


def _fuzzy_equal(x, y):
    from rapidfuzz import fuzz
    letters = lambda w: sum(ch.isalpha() for ch in w)  # noqa: E731
    return letters(x) >= FUZZY_MIN_LETTERS and letters(y) >= FUZZY_MIN_LETTERS and fuzz.ratio(x, y) >= FUZZY_RATIO


def fuzzy_jaccard(a, b):
    """Jaccard index where two content words also count as equal when both have at least 5 letters and their
    normalized edit similarity (rapidfuzz.fuzz.ratio) is >= 85. Words are paired one to one: exact matches first,
    then the best remaining fuzzy pairs. Two empty sets count as identical (1.0)."""
    if not a and not b:
        return 1.0
    exact = a & b
    rest_a, rest_b = sorted(a - b), sorted(b - a)
    from rapidfuzz import fuzz
    pairs = sorted(((fuzz.ratio(x, y), x, y) for x in rest_a for y in rest_b if _fuzzy_equal(x, y)), reverse=True)
    used_a, used_b, fuzzy = set(), set(), 0
    for _, x, y in pairs:
        if x not in used_a and y not in used_b:
            used_a.add(x)
            used_b.add(y)
            fuzzy += 1
    matches = len(exact) + fuzzy
    return matches / (len(a) + len(b) - matches)


def duplicate_verdict(cos, text_a, text_b, cos_min, jaccard_min, fuzzy=True):
    """None when the pair passes all three conditions, else the list of failed ones among 'a', 'b', 'c'.
    fuzzy=False uses the exact Jaccard for (c) (the v3 rule, kept for diagnostics)."""
    failed = []
    if cos < cos_min:
        failed.append("a")
    if entities(text_a) != entities(text_b):
        failed.append("b")
    score = (fuzzy_jaccard if fuzzy else jaccard)(content_words(text_a), content_words(text_b))
    if score < jaccard_min:
        failed.append("c")
    return failed or None


WRITE_TOOLS = {"write", "edit", "str_replace", "str_replace_editor", "multi_edit", "apply_patch", "notebook_edit"}
_BASH_WRITE = [
    ("git", re.compile(r"(?:^|[\s;&|(`])git\s")),
    ("sed -i", re.compile(r"(?:^|[\s;&|(])sed\s+(?:-[a-zA-Z]*i\b|--in-place)")),
    ("tee", re.compile(r"(?:^|[\s;&|(])tee\s")),
    ("mv/cp/rm", re.compile(r"(?:^|[\s;&|(])(?:mv|cp|rm)\s")),
    # a redirect to a file: > or >> not part of ->, =>, >=, >& and not into /dev/null
    (">", re.compile(r"(?<![-=<>])>{1,2}(?![=>&])\s*(?!/dev/null\b)[^\s&|;>]")),
]


def real_work_evidence(tool_calls):
    """First (tool, reason) showing the session wrote or edited a file or ran git, or None.

    tool_calls: (name, arguments-dict) pairs. A bash call counts when its command contains git, sed -i, tee,
    mv, cp, rm, or a > / >> redirect to anything but /dev/null. Text inside quoted code (python -c "a > b") is
    not parsed out, so such a command also counts; the veto errs toward real work.
    """
    for name, args in tool_calls:
        if name in WRITE_TOOLS:
            return name, "tool"
        if name == "bash":
            cmd = str((args or {}).get("command") or "")
            for reason, pat in _BASH_WRITE:
                if pat.search(cmd):
                    return name, reason
    return None


def normalize_prompt(text):
    """Lowercase, no accents, whitespace collapsed, trailing punctuation dropped."""
    return re.sub(r"[\s.?!¿¡…]+$", "", " ".join(fold(text).split()))


def probe_matchers(prompts):
    """Matchers for normalized probe prompts; '{name}' matches any run of non-space characters."""
    out = []
    for p in prompts:
        parts = re.split(r"\{[^}]*\}", normalize_prompt(p))
        out.append(re.compile("^" + r"\S+".join(re.escape(x) for x in parts) + "$"))
    return out


def is_probe(first_message, matchers):
    norm = normalize_prompt(first_message or "")
    return bool(norm) and any(m.match(norm) for m in matchers)


def session_activity(log_path, harness_prefixes):
    """(user texts, tool calls) of one session log: user-authored message texts and (name, arguments) pairs."""
    raw = subprocess.run(["zstd", "-dqc", log_path], capture_output=True).stdout.decode("utf-8", "replace")
    texts, calls = [], []
    for line in raw.splitlines():
        try:
            ev = json.loads(line)
        except json.JSONDecodeError:
            continue  # a live session can end in a partial line
        data = ev.get("data") or {}
        if ev.get("type") == "tool/call":
            try:
                args = json.loads(data.get("arguments") or "{}")
            except (json.JSONDecodeError, TypeError):
                args = {"command": str(data.get("arguments"))}
            calls.append((data.get("name"), args if isinstance(args, dict) else {}))
        elif ev.get("type") == "user/message" and (data.get("source") or {}).get("kind") == "user":
            text = "".join(c.get("text", "") for c in data.get("content") or [] if isinstance(c, dict) and c.get("type") == "text")
            if text.strip() and not text.lstrip().startswith(tuple(harness_prefixes)):
                texts.append(text)
    return texts, calls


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

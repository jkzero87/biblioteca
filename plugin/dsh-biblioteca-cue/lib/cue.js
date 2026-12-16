/**
 * Pure cue logic for dsh-biblioteca-cue: tokenization, the IDF index over the library's familiarity terms, cue
 * selection with habituation and a per-turn cap, and the in-turn cue text. No harness or SQLite imports, so the
 * tests and tools/dry_run.mjs exercise exactly what the hook runs.
 */

/** Tokens shorter than this never cue. */
export const MIN_TOKEN_LENGTH = 4;

/**
 * Words that never cue even when rare in the index. The index holds tool arguments (paths, commands), so prose
 * words that appear in one stored path would otherwise score as rare.
 */
export const STOP_WORDS = new Set(`
this that with from have what when then them they your there their will would should could about into also just
only some more most other than such very each make made does done here were been being which while where para
como pero este esta esto estos estas porque cuando donde desde hasta sobre entre todo todos toda todas solo tambien
tiene tienen hace hacer puede pueden debe deben cada otro otra otros otras mismo misma algo nada mucho poco antes
despues ahora aqui alli bien usar usa usando sesion archivo archivos favor gracias como cual home jkzero file files
line lines true false none null name test tests error errors code read write edit bash step steps turn turns task
tasks output input result results check run runs using used need next last first
`.split(/\s+/).filter(Boolean));

/**
 * Split text the way SQLite FTS5's default unicode61 tokenizer does: NFKD with combining marks removed, lowercase,
 * maximal runs of Unicode letters and digits.
 * @param {string} text - any text.
 * @returns {string[]} tokens in order, duplicates kept.
 */
export function tokenize(text) {
  const folded = String(text).normalize("NFKD").replace(/\p{M}+/gu, "").toLowerCase();
  return folded.match(/[\p{L}\p{N}]+/gu) ?? [];
}

/**
 * Whether a token may ever cue, before rarity is considered.
 * @param {string} token - one token from {@link tokenize}.
 * @returns {boolean} true for tokens of at least {@link MIN_TOKEN_LENGTH} chars that are not digits or stop words.
 */
export function eligible(token) {
  return token.length >= MIN_TOKEN_LENGTH && !/^\p{N}+$/u.test(token) && !STOP_WORDS.has(token);
}

/**
 * Whether a familiar entry may contribute to the index: a file path only. Kept entries are absolute paths ("/...")
 * or tilde paths ("~/...") with no whitespace anywhere; command prose, bare words and paths with spaces are dropped.
 * @param {string} entry - one familiar entry (a full familiar term from the card's JSON lists).
 * @returns {boolean} true for whitespace-free absolute or tilde paths.
 */
export function isPathEntry(entry) {
  if (typeof entry !== "string") return false;
  const isAbsolute = entry.startsWith("/") && entry.length > 1;
  const isTilde = entry.startsWith("~/") && entry.length > 2;
  if (!isAbsolute && !isTilde) return false;
  return !/\s/.test(entry);
}

/**
 * Weight of one familiar entry by its class: commit 3, write 2, any other class 1.
 * @param {string} cls - the entry's class as stored in the card's familiar_classes list.
 * @returns {number} the entry's weight.
 */
function classWeight(cls) {
  return cls === "commit" ? 3 : cls === "write" ? 2 : 1;
}

/**
 * Parse a card's familiar entries from their two JSON lists (parallel, term-by-class).
 * @param {{familiarTerms?: string, familiarClasses?: string}} row - the card row.
 * @returns {{text: string, weight: number}[]} the entries that parse, weight per {@link classWeight}.
 */
function familiarEntries(row) {
  let terms = [], classes = [];
  try {
    const t = JSON.parse(row.familiarTerms ?? "[]");
    if (Array.isArray(t)) terms = t;
  } catch { /* unparseable terms: no entries */ }
  try {
    const c = JSON.parse(row.familiarClasses ?? "[]");
    if (Array.isArray(c)) classes = c;
  } catch { /* unparseable classes: no entries */ }
  const n = Math.min(terms.length, classes.length);
  const entries = [];
  for (let i = 0; i < n; i++) entries.push({ text: String(terms[i]), weight: classWeight(String(classes[i] ?? "")) });
  return entries;
}

/**
 * Build the in-memory cue index.
 * @param {{id: string, terms?: string, start: string | null, cwd?: string, familiarTerms?: string, familiarClasses?: string}[]} rows -
 *   one row per library card: the session id, its familiar_fts terms_text (ignored), the card start (ISO, UTC without a zone,
 *   as the library stores it), the card's familiar term/class JSON lists (optional), and the card's working directory (optional). The row's index terms come from
 *   the familiar entries that are file paths (see {@link isPathEntry}), rebuilt as the space-joined kept entries, so a
 *   command or prose entry never contributes tokens.
 * @returns {{n: number, df: Map<string, number>, cards: Map<string, {id: string, startMs: number, weight: number, cwd: string | null}[]>, folders: Set<string>}}
 *   the card count, per-token document frequency, per-token cards ranked by weight (commit 3, write 2, other 1,
 *   max over the card's path entries containing the token), then newest first, and the set of folder-name tokens
 *   collected from the path segments of every kept entry (never the file name), for the `folderWords` option of
 *   {@link selectCues}.
 */
export function buildIndex(rows) {
  const df = new Map();
  const cards = new Map();
  const folders = new Set();
  for (const row of rows) {
    const startMs = row.start ? Date.parse(/[zZ]|[+-]\d\d:?\d\d$/.test(row.start) ? row.start : `${row.start}Z`) : 0;
    const cwd = typeof row.cwd === "string" && row.cwd !== "" ? row.cwd : null;
    const entries = familiarEntries(row).filter((e) => isPathEntry(e.text));
    const termsText = entries.map((e) => e.text).join(" ");
    // Folder-name tokens: the path segments of every kept entry, except the file name (the last segment). A plain word
    // that is a folder name in some stored path is a candidate cue; a file name is not.
    for (const e of entries) {
      for (const segment of e.text.split("/").slice(0, -1)) {
        for (const token of tokenize(segment)) if (eligible(token)) folders.add(token);
      }
    }
    const tokenWeight = new Map();
    for (const e of entries) {
      for (const token of new Set(tokenize(e.text))) {
        if ((tokenWeight.get(token) ?? 0) < e.weight) tokenWeight.set(token, e.weight);
      }
    }
    for (const token of new Set(tokenize(termsText).filter(eligible))) {
      df.set(token, (df.get(token) ?? 0) + 1);
      const weight = tokenWeight.get(token) ?? 1;
      const list = cards.get(token);
      if (list) list.push({ id: row.id, startMs, weight, cwd });
      else cards.set(token, [{ id: row.id, startMs, weight, cwd }]);
    }
  }
  for (const list of cards.values()) list.sort((a, b) => b.weight - a.weight || b.startMs - a.startMs || (a.id < b.id ? -1 : 1));
  return { n: rows.length, df, cards, folders };
}

/**
 * Inverse document frequency of a token over the index: ln(n / df); 0 for a token no card holds.
 * @param {ReturnType<typeof buildIndex>} index - the cue index.
 * @param {string} token - one token.
 * @returns {number} the token's IDF.
 */
export function idf(index, token) {
  const df = index.df.get(token);
  return df === undefined || index.n === 0 ? 0 : Math.log(index.n / df);
}

/**
 * Extract path-like words from a message: words containing "/" or ending in a file extension (letters plus up to 4
 * more chars), with leading quotes/brackets stripped, trailing punctuation stripped, URLs dropped, and a leading "~/"
 * expanded against `home` when it is given. Words like "3.14" are kept only if they contain a "/" — the extension
 * test requires a letter after the dot, so version-like numbers are dropped.
 * @param {string} text - the user's message text.
 * @param {string} [home] - the user's home directory, used to expand "~/..." words.
 * @returns {string[]} the path-like words, in order.
 */
export function pathWords(text, home) {
  const out = [];
  for (const raw of String(text).split(/\s+/)) {
    const word = raw.replace(/^[`'"([{<]+/, "").replace(/[`'")\]}>,;:.!?]+$/, "");
    if (word === "") continue;
    const looksLikePath = word.includes("/") || /\.[A-Za-z][A-Za-z0-9]{0,4}$/.test(word);
    if (!looksLikePath || /^[a-z]+:\/\//i.test(word)) continue;
    out.push(home && word.startsWith("~/") ? `${home.replace(/\/+$/, "")}/${word.slice(2)}` : word);
  }
  return out;
}

/**
 * Whether `path` is `dir` or inside it (`dir` must come first in a path segment boundary).
 * @param {string} path - an absolute or relative path.
 * @param {string} dir - a directory path.
 * @returns {boolean} true if `path` equals `dir` or starts with `dir` at a path-segment boundary.
 */
function within(path, dir) {
  return path === dir || path.startsWith(dir.endsWith("/") ? dir : `${dir}/`);
}

/**
 * Choose the cues for one user message.
 * Every distinct eligible token whose IDF reaches `minIdf` and that is not habituated is a candidate; its card is
 * the card whose familiar entries containing it reach the highest weight (commit 3, write 2, any other class 1),
 * ties to the newest card, other than `excludeId` and started before `nowMs`. Candidates are ranked by IDF
 * (ties: newer card, then token), and at most `maxCues` are returned, one per card. When `workspace` is set,
 * cards outside the workspace are out of scope even if a token matches; naming the other repo's path explicitly
 * (absolute or ~) puts its card back in scope.
 * @param {ReturnType<typeof buildIndex>} index - the cue index.
 * @param {string} text - the user's message text.
 * @param {{minIdf: number, maxCues: number, habituated?: Set<string>, excludeId?: string, nowMs?: number, pathsOnly?: boolean, folderWords?: boolean, workspace?: string, home?: string}} options -
 *   threshold, per-turn cap, terms already cued in this session, the current session id, and the message time.
 *   When `pathsOnly` is set, only path-like words from the message (see {@link pathWords}) yield candidate tokens,
 *   so plain words never cue. When `folderWords` is set (and `pathsOnly` is on), a plain word that is a folder
 *   name in some stored path (see the index's `folders` set) also cues, but the file name never does. When `workspace` is set, only cards whose cwd is the workspace (or a subfolder of it) —
 *   or whose own path word lies inside the card's cwd — are in scope: naming the other repo's path explicitly lets
 *   its card in. `home` expands leading "~/" words.
 * @returns {{term: string, score: number, cardId: string, cardStartMs: number}[]} the cues, best first.
 */
export function selectCues(index, text, { minIdf, maxCues, habituated = new Set(), excludeId, nowMs = Infinity, pathsOnly = false, folderWords = false, workspace, home }) {
  const mentioned = new Map();
  if (pathsOnly) {
    for (const word of pathWords(text, home)) {
      for (const token of new Set(tokenize(word).filter(eligible))) {
        if (!mentioned.has(token)) mentioned.set(token, []);
        if (word.startsWith("/")) mentioned.get(token).push(word);
      }
    }
    // Folder words: a plain word that is the name of a folder in some stored path also cues (it is a candidate,
    // not a path, so no path segment is attached). File names never reach here: they are never in index.folders.
    if (folderWords) {
      for (const token of new Set(tokenize(text).filter(eligible))) {
        if (!mentioned.has(token) && index.folders?.has(token)) mentioned.set(token, []);
      }
    }
  } else {
    for (const token of new Set(tokenize(text).filter(eligible))) mentioned.set(token, []);
  }
  const inScope = (card, paths) => !workspace
    || (card.cwd !== null && (within(card.cwd, workspace) || paths.some((p) => within(p, card.cwd))));
  const candidates = [];
  for (const [token, paths] of mentioned) {
    if (habituated.has(token)) continue;
    const score = idf(index, token);
    if (score < minIdf) continue;
    const card = (index.cards.get(token) ?? []).find((c) => c.id !== excludeId && c.startMs < nowMs && inScope(c, paths));
    if (card) candidates.push({ term: token, score, cardId: card.id, cardStartMs: card.startMs });
  }
  candidates.sort((a, b) => b.score - a.score || b.cardStartMs - a.cardStartMs || (a.term < b.term ? -1 : 1));
  const cues = [];
  const usedCards = new Set();
  for (const cue of candidates) {
    if (cues.length >= maxCues) break;
    if (usedCards.has(cue.cardId)) continue;
    usedCards.add(cue.cardId);
    cues.push(cue);
  }
  return cues;
}

/**
 * Local calendar date of a card start.
 * @param {number} ms - epoch milliseconds.
 * @returns {string} YYYY-MM-DD in the process time zone.
 */
export function localDate(ms) {
  const d = new Date(ms);
  const pad = (v) => String(v).padStart(2, "0");
  return `${d.getFullYear()}-${pad(d.getMonth() + 1)}-${pad(d.getDate())}`;
}

/**
 * The model-facing text of one cue, in the approved wording.
 * @param {{term: string, cardId: string, cardStartMs: number}} cue - one selected cue.
 * @returns {string} one line.
 */
export function cueLine(cue) {
  return `Biblioteca: tienes notas sobre "${cue.term}" (sesión ${cue.cardId}, ${localDate(cue.cardStartMs)}). `
    + `Ábrelas con library_open("${cue.cardId}") si aplican.`;
}

/** Source kind of the injected messages; also the key habituation reads back from the log. */
export const CUE_SOURCE_KIND = "biblioteca-cue";

/**
 * Text of the user-authored messages among a step's proposed messages.
 * @param {readonly object[]} messages - the pre-step decision's messages.
 * @returns {string} their text blocks joined, or "" when the step carries no user-authored message.
 */
export function userText(messages) {
  return messages
    .filter((m) => m?.role === "user" && m.source?.kind === "user")
    .flatMap((m) => (Array.isArray(m.content) ? m.content : []))
    .filter((block) => block?.type === "text" && typeof block.text === "string")
    .map((block) => block.text)
    .join("\n");
}

/**
 * Terms already cued in a session, read from its logged cue messages.
 * @param {Iterable<object>} events - the session's logged events.
 * @returns {Set<string>} cued terms.
 */
export function habituatedTerms(events) {
  const terms = new Set();
  for (const event of events) {
    if (event?.type !== "user/message" || event.data?.source?.kind !== CUE_SOURCE_KIND) continue;
    for (const cue of event.data.source.cues ?? []) if (typeof cue?.term === "string") terms.add(cue.term);
  }
  return terms;
}

/**
 * Model-facing text of one turn's cues: one {@link cueLine} per cue.
 * @param {{term: string, cardId: string, cardStartMs: number}[]} cues - selected cues.
 * @returns {string} the lines joined by newlines.
 */
export function cueText(cues) {
  return cues.map(cueLine).join("\n");
}

/**
 * Logged source of one turn's cue message: a `notice` with a one-line summary (at most 120 chars) and one
 * record per cue, which measurement scripts and habituation read back.
 * @param {{term: string, score: number, cardId: string, cardStartMs: number}[]} cues - selected cues.
 * @returns {{kind: string, form: "notice", summary: string, cues: {term: string, score: number, cardId: string, cardStart: string}[]}} the source.
 */
export function cueSource(cues) {
  const summary = `biblioteca: ${cues.map((c) => `"${c.term}"`).join(", ")}`;
  return {
    kind: CUE_SOURCE_KIND,
    form: "notice",
    summary: summary.length <= 120 ? summary : `${summary.slice(0, 119)}…`,
    cues: cues.map((c) => ({
      term: c.term,
      score: Math.round(c.score * 1000) / 1000,
      cardId: c.cardId,
      cardStart: new Date(c.cardStartMs).toISOString(),
    })),
  };
}

/** Source kind of the injected place-map messages; also the key the once-per-session check reads back from the log. */
export const MAPA_SOURCE_KIND = "biblioteca-mapa";

/**
 * Logged source of an injected place-map message: a `notice` with a one-line summary and the map's size and cost.
 * @param {string} text - the map text that was appended.
 * @param {number} ms - how long the map command took.
 * @returns {{kind: string, form: "notice", summary: string, chars: number, ms: number}} the source.
 */
export function mapaSource(text, ms) {
  return { kind: MAPA_SOURCE_KIND, form: "notice", summary: "place map", chars: text.length, ms };
}

/**
 * Whether a place map was already injected in a session, read from its logged mapa messages.
 * @param {Iterable<object>} events - the session's logged events.
 * @returns {boolean} true when any logged user message carries the `biblioteca-mapa` source kind.
 */
export function mapaAlreadyInjected(events) {
  for (const event of events) {
    if (event?.type !== "user/message" || event.data?.source?.kind !== MAPA_SOURCE_KIND) continue;
    return true;
  }
  return false;
}

/** Source kind of the injected perfil-only messages; also the key the once-per-session check reads back from the log. */
export const PERFIL_SOURCE_KIND = "biblioteca-perfil";

/**
 * Logged source of an injected perfil-only message (perfil without a place map): a `notice` with a one-line summary
 * and the text's size and cost.
 * @param {string} text - the perfil text that was appended.
 * @param {number} ms - how long the perfil command took.
 * @returns {{kind: string, form: "notice", summary: string, chars: number, ms: number}} the source.
 */
export function perfilSource(text, ms) {
  return { kind: PERFIL_SOURCE_KIND, form: "notice", summary: "perfil", chars: text.length, ms };
}

/**
 * Whether perfil lines were already injected in a session, read from its logged perfil messages.
 * @param {Iterable<object>} events - the session's logged events.
 * @returns {boolean} true when any logged user message carries the `biblioteca-perfil` source kind.
 */
export function perfilAlreadyInjected(events) {
  for (const event of events) {
    if (event?.type !== "user/message" || event.data?.source?.kind !== PERFIL_SOURCE_KIND) continue;
    return true;
  }
  return false;
}

/**
 * Logged source of a combined session-start message (perfil lines above a place map): it keeps the
 * `biblioteca-mapa` kind so the once-per-session read-back and the map measurements keep working; chars and ms
 * are the map's.
 * @param {number} mapaChars - the map text's length.
 * @param {number} ms - how long the map command took.
 * @returns {{kind: string, form: "notice", summary: string, chars: number, ms: number}} the source.
 */
export function perfilMapaSource(mapaChars, ms) {
  return { kind: MAPA_SOURCE_KIND, form: "notice", summary: "perfil + place map", chars: mapaChars, ms };
}

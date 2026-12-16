/**
 * dsh-biblioteca-cue: on the first step of every turn, cross the user's message with the biblioteca familiarity
 * index and append up to `maxCuesPerTurn` one-line cues to that step's messages, as dsh-time-context appends its
 * clock reading. The cue is a logged `user/message` whose source kind is `biblioteca-cue`; its `cues` field records
 * term, IDF score and card id for measurement. The system prompt is never touched, and the model is never called.
 *
 * When `mapaNow` is configured, the first step of a session also injects, once per session, a place map produced by
 * `ses mapa-now` for the session's workspace, as one more logged `user/message` (source kind `biblioteca-mapa`).
 *
 * When `perfil` is configured, the same once-per-session injection also carries the `ses perfil` output (a daily
 * cache under `~/.cache/biblioteca/perfil.txt` stands in for a same-day run), first, in the same message as the
 * place map; with `mapaNow` off it is injected alone (source kind `biblioteca-perfil`).
 *
 * The index is read once at load and again whenever library.db changes (size, mtime or inode), from a read-only
 * SQLite connection. A term cued once in a session is not cued again in it (habituation, rebuilt from the log).
 */
import { execFile } from "node:child_process";
import { mkdirSync, readFileSync, statSync, writeFileSync } from "node:fs";
import { homedir } from "node:os";
import { dirname, isAbsolute, join } from "node:path";
import { DatabaseSync } from "node:sqlite";
import { promisify } from "node:util";
import { createUserMessage } from "@deepseek-ai/dsh-llm";
import { buildIndex, cueSource, cueText, habituatedTerms, mapaAlreadyInjected, mapaSource, perfilAlreadyInjected, perfilMapaSource, perfilSource, selectCues, userText } from "./cue.js";

const name = "biblioteca-cue";
const inject = ["workingDirectory"];
const execFileAsync = promisify(execFile);

/**
 * Validate the plugin config; misconfiguration fails at load.
 * @param {object} config - the row config.
 * @returns {{dbPath: string, minIdf: number, maxCuesPerTurn: number, mapaNow: {bin: string, budget: number, timeoutMs: number} | null, perfil: {bin: string, args: string[], timeoutMs: number} | null}} the resolved config; `mapaNow` and `perfil` are null when their features are off.
 */
export function resolveConfig(config) {
  const dbPath = config?.dbPath;
  if (typeof dbPath !== "string" || !isAbsolute(dbPath)) {
    throw new Error("dsh-biblioteca-cue: config.dbPath must be an absolute path to library.db");
  }
  const minIdf = config?.minIdf;
  if (typeof minIdf !== "number" || !Number.isFinite(minIdf) || minIdf <= 0) {
    throw new Error("dsh-biblioteca-cue: config.minIdf must be a positive number");
  }
  const maxCuesPerTurn = config?.maxCuesPerTurn ?? 2;
  if (!Number.isInteger(maxCuesPerTurn) || maxCuesPerTurn < 1) {
    throw new Error("dsh-biblioteca-cue: config.maxCuesPerTurn must be a positive integer");
  }
  const mapaNow = config?.mapaNow;
  let mapa = null;
  if (mapaNow !== undefined && mapaNow !== null) {
    const bin = mapaNow.bin;
    if (typeof bin !== "string" || !isAbsolute(bin)) {
      throw new Error("dsh-biblioteca-cue: config.mapaNow.bin must be an absolute path");
    }
    const budget = mapaNow.budget ?? 150;
    if (!Number.isInteger(budget) || budget < 1) {
      throw new Error("dsh-biblioteca-cue: config.mapaNow.budget must be a positive integer");
    }
    const timeoutMs = mapaNow.timeoutMs ?? 1000;
    if (!Number.isInteger(timeoutMs) || timeoutMs < 1) {
      throw new Error("dsh-biblioteca-cue: config.mapaNow.timeoutMs must be a positive integer");
    }
    mapa = { bin, budget, timeoutMs };
  }
  const perfil = config?.perfil;
  let perfilCfg = null;
  if (perfil !== undefined && perfil !== null) {
    const bin = perfil.bin;
    if (typeof bin !== "string" || !isAbsolute(bin)) {
      throw new Error("dsh-biblioteca-cue: config.perfil.bin must be an absolute path");
    }
    const args = perfil.args ?? ["perfil"];
    if (!Array.isArray(args) || args.some((a) => typeof a !== "string")) {
      throw new Error("dsh-biblioteca-cue: config.perfil.args must be an array of strings");
    }
    const timeoutMs = perfil.timeoutMs ?? 2000;
    if (!Number.isInteger(timeoutMs) || timeoutMs < 1) {
      throw new Error("dsh-biblioteca-cue: config.perfil.timeoutMs must be a positive integer");
    }
    perfilCfg = { bin, args, timeoutMs };
  }
  return { dbPath, minIdf, maxCuesPerTurn, mapaNow: mapa, perfil: perfilCfg };
}

/**
 * Read every card's familiarity terms, start and familiar class lists from library.db over a read-only connection.
 * @param {string} dbPath - absolute path to library.db.
 * @returns {{id: string, terms: string, start: string | null, familiarTerms: string, familiarClasses: string, cwd: string | null}[]} one row per card.
 */
export function readRows(dbPath) {
  const db = new DatabaseSync(dbPath, { readOnly: true });
  try {
    return db.prepare(
      "SELECT f.c0 AS id, f.c1 AS terms, c.start AS start, c.familiar_terms AS familiarTerms, c.familiar_classes AS familiarClasses, c.cwd AS cwd "
      + "FROM familiar_fts_content f JOIN cards c ON c.id = f.c0",
    ).all();
  } finally {
    db.close();
  }
}

/** Identity of the database file for change detection. */
function fileKey(dbPath) {
  const s = statSync(dbPath);
  return `${s.size}:${s.mtimeMs}:${s.ino}`;
}

/** Local calendar date as YYYY-MM-DD: the perfil cache's freshness key. */
function localDate(date = new Date()) {
  return `${date.getFullYear()}-${String(date.getMonth() + 1).padStart(2, "0")}-${String(date.getDate()).padStart(2, "0")}`;
}

/** Path of the perfil cache file under the current home, so a test's HOME redirect applies. */
function perfilCachePath() {
  return join(homedir(), ".cache", "biblioteca", "perfil.txt");
}

/**
 * Today's cached perfil text, or null when the cache is missing, dated another day or empty. The file holds a
 * `# YYYY-MM-DD` date line above the stored output.
 * @returns {string | null} the cached text.
 */
function readPerfilCache() {
  try {
    const raw = readFileSync(perfilCachePath(), "utf8");
    const newline = raw.indexOf("\n");
    if (newline < 0 || raw.slice(0, newline).trim() !== `# ${localDate()}`) return null;
    const text = raw.slice(newline + 1).trim();
    return text === "" ? null : text;
  } catch {
    return null;
  }
}

/**
 * Writes the perfil cache file: today's date line above the text.
 * @param {string} text - the perfil output to cache.
 */
function writePerfilCache(text) {
  const path = perfilCachePath();
  mkdirSync(dirname(path), { recursive: true });
  writeFileSync(path, `# ${localDate()}\n${text}\n`);
}

/**
 * The logged message for a set of cues.
 * @param {{term: string, score: number, cardId: string, cardStartMs: number}[]} cues - selected cues, at least one.
 * @returns {object} a user message with the cue lines and the `biblioteca-cue` notice source.
 */
function cueMessage(cues) {
  return createUserMessage({ content: [{ type: "text", text: cueText(cues) }], source: cueSource(cues) });
}

function apply(ctx, config) {
  const options = resolveConfig(config);
  let key = fileKey(options.dbPath);
  let index = buildIndex(readRows(options.dbPath));
  ctx.logger.info(`biblioteca-cue: index loaded, ${index.n} cards, ${index.df.size} terms, minIdf ${options.minIdf}`);

  /** Reload when library.db changed; a failed reload keeps the previous index. */
  function currentIndex() {
    try {
      const now = fileKey(options.dbPath);
      if (now !== key) {
        index = buildIndex(readRows(options.dbPath));
        key = now;
        ctx.logger.info(`biblioteca-cue: index reloaded, ${index.n} cards`);
      }
    } catch (error) {
      ctx.logger.warn(`biblioteca-cue: index reload failed (${error.message}); keeping ${index.n} cards`);
    }
    return index;
  }

  /**
   * The perfil lines for this session start: today's cache when present, else a fresh binary run whose output is
   * then written to the cache. null when the run fails, times out or prints nothing: the caller then injects
   * nothing for perfil and the rest of the turn continues.
   * @param {{bin: string, args: string[], timeoutMs: number}} perfil - the resolved perfil config.
   * @param {string} sessionId - the session id, for the log line.
   * @returns {Promise<{text: string, ms: number} | null>} the lines and their cost, or null.
   */
  async function perfilLines(perfil, sessionId) {
    const cached = readPerfilCache();
    if (cached !== null) {
      ctx.logger.info(`biblioteca-cue: perfil ${sessionId} ${cached.length} chars cached`);
      return { text: cached, ms: 0 };
    }
    const startedAt = Date.now();
    try {
      const { stdout } = await execFileAsync(perfil.bin, perfil.args, { timeout: perfil.timeoutMs });
      const text = stdout.trim();
      if (text === "") return null;
      try {
        writePerfilCache(text);
      } catch (error) {
        ctx.logger.warn(`biblioteca-cue: perfil cache write failed (${error.message}); using the fresh output`);
      }
      const ms = Date.now() - startedAt;
      ctx.logger.info(`biblioteca-cue: perfil ${sessionId} ${text.length} chars ${ms} ms`);
      return { text, ms };
    } catch (error) {
      ctx.logger.warn(`biblioteca-cue: perfil failed (${error.message})`);
      return null;
    }
  }

  ctx.on("agent/pre-step", async ({ agent, step, signal }, next) => {
    const decision = await next();
    if (decision.kind === "reject" || signal.aborted || step !== 1) return decision;
    let workspace;
    try {
      workspace = ctx.workingDirectory?.get?.(agent.session) || undefined;
    } catch {
      workspace = undefined;
    }
    // Session-start extras: once per session, on the first step, independent of the user text; a failure only
    // warns. The perfil lines ride first in the same message as the place map; perfil alone keeps its own kind.
    const extra = [];
    if ((options.mapaNow || options.perfil) && workspace
      && !mapaAlreadyInjected(agent.session.snapshotEvents())
      && !perfilAlreadyInjected(agent.session.snapshotEvents())) {
      let mapaText = null;
      let mapaMs = 0;
      if (options.mapaNow) {
        const startedAt = Date.now();
        try {
          const { stdout } = await execFileAsync(options.mapaNow.bin,
            ["mapa-now", "--cwd", workspace, "--budget", String(options.mapaNow.budget)],
            { timeout: options.mapaNow.timeoutMs });
          mapaMs = Date.now() - startedAt;
          const mapText = stdout.trim();
          if (mapText !== "") {
            mapaText = mapText;
            ctx.logger.info(`biblioteca-cue: mapa ${agent.session.id} ${mapaText.length} chars ${mapaMs} ms`);
          }
        } catch (error) {
          ctx.logger.warn(`biblioteca-cue: mapa-now failed (${error.message})`);
        }
      }
      const perfil = options.perfil ? await perfilLines(options.perfil, agent.session.id) : null;
      if (mapaText !== null) {
        const text = perfil === null ? mapaText : `${perfil.text}\n${mapaText}`;
        const source = perfil === null ? mapaSource(mapaText, mapaMs) : perfilMapaSource(mapaText.length, mapaMs);
        extra.push(createUserMessage({ content: [{ type: "text", text }], source }));
      } else if (perfil !== null) {
        extra.push(createUserMessage({ content: [{ type: "text", text: perfil.text }], source: perfilSource(perfil.text, perfil.ms) }));
      }
    }
    const text = userText(decision.messages);
    if (text === "") return extra.length ? { ...decision, messages: [...decision.messages, ...extra] } : decision;
    const cues = selectCues(currentIndex(), text, {
      minIdf: options.minIdf,
      maxCues: options.maxCuesPerTurn,
      habituated: habituatedTerms(agent.session.snapshotEvents()),
      excludeId: agent.session.id,
      nowMs: Date.now(),
      pathsOnly: true,
      folderWords: true,
      workspace,
      home: homedir(),
    });
    if (cues.length === 0) return extra.length ? { ...decision, messages: [...decision.messages, ...extra] } : decision;
    ctx.logger.info(`biblioteca-cue: ${agent.session.id} ${cues.map((c) => `${c.term}=${c.score.toFixed(2)}@${c.cardId}`).join(" ")}`);
    return { ...decision, messages: [...decision.messages, ...extra, cueMessage(cues)] };
  });
}

export { name, inject, apply };

/**
 * dsh-biblioteca-cue: on the first step of every turn, cross the user's message with the biblioteca familiarity
 * index and append up to `maxCuesPerTurn` one-line cues to that step's messages, as dsh-time-context appends its
 * clock reading. The cue is a logged `user/message` whose source kind is `biblioteca-cue`; its `cues` field records
 * term, IDF score and card id for measurement. The system prompt is never touched, and the model is never called.
 *
 * When `mapaNow` is configured, the first step of a session also injects, once per session, a place map produced by
 * `ses mapa-now` for the session's workspace, as one more logged `user/message` (source kind `biblioteca-mapa`).
 *
 * The index is read once at load and again whenever library.db changes (size, mtime or inode), from a read-only
 * SQLite connection. A term cued once in a session is not cued again in it (habituation, rebuilt from the log).
 */
import { execFile } from "node:child_process";
import { statSync } from "node:fs";
import { homedir } from "node:os";
import { isAbsolute } from "node:path";
import { DatabaseSync } from "node:sqlite";
import { promisify } from "node:util";
import { createUserMessage } from "@deepseek-ai/dsh-llm";
import { buildIndex, cueSource, cueText, habituatedTerms, mapaAlreadyInjected, mapaSource, selectCues, userText } from "./cue.js";

const name = "biblioteca-cue";
const inject = ["workingDirectory"];
const execFileAsync = promisify(execFile);

/**
 * Validate the plugin config; misconfiguration fails at load.
 * @param {object} config - the row config.
 * @returns {{dbPath: string, minIdf: number, maxCuesPerTurn: number, mapaNow: {bin: string, budget: number, timeoutMs: number} | null}} the resolved config; `mapaNow` is null when the feature is off.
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
  return { dbPath, minIdf, maxCuesPerTurn, mapaNow: mapa };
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

  ctx.on("agent/pre-step", async ({ agent, step, signal }, next) => {
    const decision = await next();
    if (decision.kind === "reject" || signal.aborted || step !== 1) return decision;
    let workspace;
    try {
      workspace = ctx.workingDirectory?.get?.(agent.session) || undefined;
    } catch {
      workspace = undefined;
    }
    // Optional place map: once per session, on the first step, independent of the user text; a failure only warns.
    const extra = [];
    if (options.mapaNow && workspace && !mapaAlreadyInjected(agent.session.snapshotEvents())) {
      const startedAt = Date.now();
      try {
        const { stdout } = await execFileAsync(options.mapaNow.bin,
          ["mapa-now", "--cwd", workspace, "--budget", String(options.mapaNow.budget)],
          { timeout: options.mapaNow.timeoutMs });
        const ms = Date.now() - startedAt;
        const mapText = stdout.trim();
        if (mapText !== "") {
          extra.push(createUserMessage({ content: [{ type: "text", text: mapText }], source: mapaSource(mapText, ms) }));
          ctx.logger.info(`biblioteca-cue: mapa ${agent.session.id} ${mapText.length} chars ${ms} ms`);
        }
      } catch (error) {
        ctx.logger.warn(`biblioteca-cue: mapa-now failed (${error.message})`);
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

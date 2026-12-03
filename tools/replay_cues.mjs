#!/usr/bin/env node
// replay_cues.mjs — replay the cues logged in real dsh sessions under three selection modes and compare.
//   A = path-only query + workspace scope   A+ = A plus plain words that are folder names (current hook)
//   B = any word + workspace scope   C = as before (any word, any repo)
// Usage: node tools/replay_cues.mjs <library.db> <sessions-root> <since-ISO> [home]
// Reads only. For each logged biblioteca-cue message it takes the user text that preceded it in the same session,
// rebuilds the cue with each mode (same index, nowMs = the cue's time, excludeId = the session), and prints a summary.
import { readdirSync, readFileSync, existsSync } from "node:fs";
import { join } from "node:path";
import { homedir } from "node:os";
import { execFileSync } from "node:child_process";
import * as zlib from "node:zlib";
import { DatabaseSync } from "node:sqlite";
import { buildIndex, selectCues } from "../plugin/dsh-biblioteca-cue/lib/cue.js";

const [dbPath, root, sinceIso, homeArg] = process.argv.slice(2);
if (!dbPath || !root || !sinceIso) {
  console.error("usage: replay_cues.mjs <library.db> <sessions-root> <since-ISO> [home]");
  process.exit(2);
}
const home = homeArg ?? homedir();
const sinceMs = Date.parse(sinceIso);

const db = new DatabaseSync(dbPath, { readOnly: true });
const rows = db.prepare("SELECT f.c0 AS id, c.start AS start, c.familiar_terms AS familiarTerms, "
  + "c.familiar_classes AS familiarClasses, c.cwd AS cwd FROM familiar_fts_content f JOIN cards c ON c.id = f.c0").all();
const cwdOf = new Map(db.prepare("SELECT id, cwd FROM cards").all().map((r) => [r.id, r.cwd]));
const knownCwds = [...new Set(db.prepare("SELECT DISTINCT cwd FROM cards WHERE cwd IS NOT NULL").all().map((r) => r.cwd))];
db.close();
const index = buildIndex(rows);

// Workspace slug: "--home-jkzero-local-llm-lab--" <- "/home/jkzero/local-llm-lab".
const slugOf = (cwd) => `-${cwd.replaceAll("/", "-")}--`;
function workspaceOfSlug(slug) {
  return knownCwds.find((c) => slugOf(c) === slug) ?? null;
}

// The session log is many zstd frames appended one after another. Node's zstd decoder stops after the first frame,
// so: use the zstd CLI when it exists (it decodes every frame); otherwise split the buffer at each frame's magic
// number and decode the pieces one by one (a piece that fails to decode is joined to the next one and retried).
const ZSTD_MAGIC = Buffer.from([0x28, 0xb5, 0x2f, 0xfd]);
function decodeFrames(buf) {
  const starts = [];
  for (let i = buf.indexOf(ZSTD_MAGIC); i !== -1; i = buf.indexOf(ZSTD_MAGIC, i + 1)) starts.push(i);
  const parts = [];
  let from = starts[0] ?? 0;
  for (let k = 1; k <= starts.length; k++) {
    const to = k < starts.length ? starts[k] : buf.length;
    try { parts.push(zlib.zstdDecompressSync(buf.subarray(from, to))); from = to; }
    catch { if (k === starts.length) throw new Error("could not decode the last zstd frame"); }
  }
  return Buffer.concat(parts).toString("utf8");
}
function hasZstdCli() {
  try { execFileSync("zstd", ["--version"], { stdio: "ignore" }); return true; } catch { return false; }
}
const ZSTD_CLI = hasZstdCli();
function readLog(file) {
  const text = ZSTD_CLI
    ? execFileSync("zstd", ["-dc", file], { maxBuffer: 1 << 30 }).toString("utf8")
    : decodeFrames(readFileSync(file));
  return text.split("\n").filter(Boolean).map((l) => { try { return JSON.parse(l); } catch { return null; } }).filter(Boolean);
}
const textOf = (ev) => (ev.data?.content ?? []).filter((b) => b?.type === "text").map((b) => b.text).join("\n");

const cases = [];
for (const slug of readdirSync(root)) {
  const workspace = workspaceOfSlug(slug);
  for (const sid of readdirSync(join(root, slug))) {
    const file = join(root, slug, sid, "session.v4.jsonl.zstd");
    if (!existsSync(file)) continue;
    let lastUser = null;
    for (const ev of readLog(file)) {
      if (ev.type !== "user/message") continue;
      const kind = ev.data?.source?.kind;
      if (kind === "user") lastUser = textOf(ev);
      else if (kind === "biblioteca-cue" && ev.time >= sinceMs && lastUser !== null) {
        cases.push({ sid, slug, workspace, time: ev.time, text: lastUser, logged: ev.data.source.cues ?? [] });
      }
    }
  }
}
cases.sort((a, b) => a.time - b.time);

const base = { minIdf: 5.0, maxCues: 2 };
const modes = {
  A: (c) => ({ ...base, pathsOnly: true, workspace: c.workspace ?? undefined, home }),
  "A+": (c) => ({ ...base, pathsOnly: true, folderWords: true, workspace: c.workspace ?? undefined, home }),
  B: (c) => ({ ...base, pathsOnly: false, workspace: c.workspace ?? undefined, home }),
  C: () => ({ ...base }),
};
const tally = {};
const lines = [];
for (const [m, optsOf] of Object.entries(modes)) tally[m] = { cues: 0, same: 0, other: 0 };
tally.logged = { cues: 0, same: 0, other: 0 };
const inWs = (cardId, ws) => { const cwd = cwdOf.get(cardId); return Boolean(ws && cwd && (cwd === ws || cwd.startsWith(`${ws}/`))); };
let cMatchesLogged = 0;
for (const c of cases) {
  const out = { logged: c.logged.map((q) => ({ term: q.term, cardId: q.cardId })) };
  for (const [m, optsOf] of Object.entries(modes)) {
    out[m] = selectCues(index, c.text, { ...optsOf(c), excludeId: c.sid, nowMs: c.time });
  }
  for (const k of ["logged", "A", "A+", "B", "C"]) {
    for (const q of out[k]) {
      tally[k].cues++;
      if (inWs(q.cardId, c.workspace)) tally[k].same++; else tally[k].other++;
    }
  }
  const key = (list) => list.map((q) => `${q.term}@${q.cardId}`).sort().join(",");
  if (key(out.C) === key(out.logged)) cMatchesLogged++;
  const fmt = (list) => list.length ? list.map((q) => `${q.term}${inWs(q.cardId, c.workspace) ? "" : "*"}`).join(" ") : "-";
  const hhmm = new Date(c.time).toISOString().slice(11, 16);
  lines.push(`${hhmm}Z ${c.sid.slice(8, 16)} logged[${fmt(out.logged)}] A[${fmt(out.A)}] A+[${fmt(out["A+"])}] B[${fmt(out.B)}] C[${fmt(out.C)}]`);
}
console.log(`decoder: ${ZSTD_CLI ? "zstd CLI" : "node frame-by-frame"}`);
console.log(`cue events replayed: ${cases.length} (since ${sinceIso}); C reproduces the logged cues in ${cMatchesLogged}/${cases.length}`);
console.log("mode    cues  same-workspace  other-workspace");
for (const k of ["logged", "A", "A+", "B", "C"]) {
  const t = tally[k];
  console.log(`${k.padEnd(7)} ${String(t.cues).padStart(4)}  ${String(t.same).padStart(14)}  ${String(t.other).padStart(15)}`);
}
console.log("per event (* = card from another workspace):");
for (const l of lines) console.log(l);

// Tests for folder words (2026-12-03): with pathsOnly, a plain word still cues when it is the name of a folder in
// some stored path ("arregla imgproxy"), but not when it is only a file name ("format", "convert").
import { test } from "node:test";
import assert from "node:assert/strict";
import { buildIndex, selectCues } from "../lib/cue.js";

const RUST = "/home/jkzero/rust-lab";
const RAG = "/home/jkzero/jira-rag";
const rows = [
  { id: "session-img", start: "2026-10-23T20:00:00", cwd: RUST,
    familiarTerms: JSON.stringify([`${RUST}/imgproxy/src/convert.rs`]), familiarClasses: JSON.stringify(["write"]) },
  { id: "session-rag", start: "2026-12-01T10:00:00", cwd: RAG,
    familiarTerms: JSON.stringify([`${RAG}/router/format.py`]), familiarClasses: JSON.stringify(["write"]) },
];
const index = buildIndex(rows);
const opts = { minIdf: 0.1, maxCues: 5, pathsOnly: true };

test("buildIndex collects folder-name tokens, not file-name tokens", () => {
  assert.ok(index.folders.has("imgproxy"));
  assert.ok(index.folders.has("router"));
  assert.ok(!index.folders.has("convert"));
  assert.ok(!index.folders.has("format"));
});

test("folderWords: a plain folder name cues ('arregla imgproxy')", () => {
  const cues = selectCues(index, "arregla imgproxy", { ...opts, folderWords: true });
  assert.deepEqual(cues.map((c) => [c.term, c.cardId]), [["imgproxy", "session-img"]]);
});

test("folderWords: a plain file name does not cue ('format', 'convert')", () => {
  assert.deepEqual(selectCues(index, "Report format and convert", { ...opts, folderWords: true }), []);
});

test("folderWords off (default): a plain folder name does not cue", () => {
  assert.deepEqual(selectCues(index, "arregla imgproxy", opts), []);
});

test("folderWords respects the workspace scope", () => {
  assert.deepEqual(selectCues(index, "arregla router", { ...opts, folderWords: true, workspace: RUST }), []);
  assert.equal(selectCues(index, "arregla router", { ...opts, folderWords: true, workspace: RAG }).length, 1);
});

test("a path word and a folder word in the same message both count", () => {
  const cues = selectCues(index, "see router/format.py and imgproxy", { ...opts, folderWords: true });
  assert.deepEqual(cues.map((c) => c.cardId).sort(), ["session-img", "session-rag"]);
});

// Tests for the path-only query and workspace scope of selectCues (2026-12-03).
// Real case: tasks in ~/local-llm-lab got cues from ~/jira-rag cards, triggered by plain words of the prompt
// ("format", "before", "schema") that happen to match stored file names.
import { test } from "node:test";
import assert from "node:assert/strict";
import { buildIndex, pathWords, selectCues } from "../lib/cue.js";

const LAB = "/home/jkzero/local-llm-lab";
const RAG = "/home/jkzero/jira-rag";
const rows = [
  { id: "session-lab-checker", start: "2026-12-02T10:00:00", cwd: LAB,
    familiarTerms: JSON.stringify([`${LAB}/manos/checker.py`]), familiarClasses: JSON.stringify(["commit"]) },
  { id: "session-rag-format", start: "2026-12-01T10:00:00", cwd: RAG,
    familiarTerms: JSON.stringify([`${RAG}/src/format.py`, `${RAG}/src/router.py`]), familiarClasses: JSON.stringify(["write", "write"]) },
  { id: "session-lab-format", start: "2026-11-20T10:00:00", cwd: LAB,
    familiarTerms: JSON.stringify([`${LAB}/tablero/format.js`]), familiarClasses: JSON.stringify(["read"]) },
  { id: "session-nocwd", start: "2026-11-01T10:00:00",
    familiarTerms: JSON.stringify(["/tmp/other/widget.py"]), familiarClasses: JSON.stringify(["read"]) },
];
const index = buildIndex(rows);
const opts = { minIdf: 0.1, maxCues: 5 };

test("pathWords keeps words with / or a file extension, strips quotes and punctuation, expands ~", () => {
  assert.deepEqual(
    pathWords('Fix `manos/checker.py`, then "Report format:" and see ~/jira-rag/src/router.py. Follow AGENTS.md', "/home/u"),
    ["manos/checker.py", "/home/u/jira-rag/src/router.py", "AGENTS.md"]);
});

test("pathWords ignores URLs, plain words and version-like numbers", () => {
  assert.deepEqual(pathWords("see https://example.com/a.py or 3.14 and format before", "/home/u"), []);
});

test("without pathsOnly and workspace, behaviour is unchanged (plain words still cue, any repo)", () => {
  const cues = selectCues(index, "Report format please", opts);
  assert.deepEqual(cues.map((c) => c.cardId), ["session-rag-format"]);
});

test("pathsOnly: a plain word like 'format' no longer cues", () => {
  assert.deepEqual(selectCues(index, "Report format: before you merge", { ...opts, pathsOnly: true }), []);
});

test("pathsOnly: a token from a file path in the message still cues", () => {
  const cues = selectCues(index, "Bug in manos/checker.py", { ...opts, pathsOnly: true });
  assert.deepEqual(cues.map((c) => [c.term, c.cardId]), [["checker", "session-lab-checker"]]);
});

test("workspace: a card from another repo is skipped, the same-repo card is used instead", () => {
  const cues = selectCues(index, "edit tablero/format.js", { ...opts, pathsOnly: true, workspace: LAB, home: "/home/jkzero" });
  assert.deepEqual(cues.map((c) => c.cardId), ["session-lab-format"]);
});

test("workspace: only another repo holds the token -> no cue", () => {
  assert.deepEqual(selectCues(index, "look at src/router.py", { ...opts, pathsOnly: true, workspace: LAB, home: "/home/jkzero" }), []);
});

test("workspace: naming an absolute or ~ path inside the other repo lets its card in", () => {
  const home = "/home/jkzero";
  for (const text of [`compare with ${RAG}/src/router.py`, "compare with ~/jira-rag/src/router.py"]) {
    const cues = selectCues(index, text, { ...opts, pathsOnly: true, workspace: LAB, home });
    assert.deepEqual(cues.map((c) => c.cardId), ["session-rag-format"], text);
  }
});

test("workspace: a card with no cwd is out of scope when a workspace is known", () => {
  assert.deepEqual(selectCues(index, "open widget.py", { ...opts, pathsOnly: true, workspace: LAB }), []);
  assert.equal(selectCues(index, "open widget.py", { ...opts, pathsOnly: true }).length, 1);
});

test("workspace: a card whose cwd is a subfolder of the workspace is in scope", () => {
  const sub = buildIndex([{ id: "session-sub", start: "2026-12-01T00:00:00", cwd: `${LAB}/manos`,
    familiarTerms: JSON.stringify([`${LAB}/manos/tasks.py`]), familiarClasses: JSON.stringify(["read"]) }]);
  assert.equal(selectCues(sub, "see manos/tasks.py", { minIdf: 0, maxCues: 2, pathsOnly: true, workspace: LAB }).length, 1);
});

// @deepseek-ai/dsh-llm resolves to test/stub-dsh-llm (devDependency); run `npm install` once before `npm test`.
import { test } from "node:test";
import assert from "node:assert/strict";
import { chmodSync, existsSync, mkdirSync, mkdtempSync, readFileSync, rmSync, writeFileSync } from "node:fs";
import { tmpdir } from "node:os";
import { join } from "node:path";
import { DatabaseSync } from "node:sqlite";

import { apply, resolveConfig } from "../lib/index.js";
import { MAPA_SOURCE_KIND, PERFIL_SOURCE_KIND, mapaAlreadyInjected, perfilAlreadyInjected } from "../lib/cue.js";

function writeDb(path, cards) {
  const db = new DatabaseSync(path);
  db.exec("CREATE TABLE IF NOT EXISTS cards (id TEXT PRIMARY KEY, start TEXT, familiar_terms TEXT, familiar_classes TEXT, cwd TEXT)");
  db.exec("CREATE TABLE IF NOT EXISTS familiar_fts_content (id INTEGER PRIMARY KEY, c0, c1)");
  db.exec("DELETE FROM cards; DELETE FROM familiar_fts_content;");
  for (const [id, start, terms, familiar] of cards) {
    db.prepare("INSERT INTO cards (id, start, familiar_terms, familiar_classes, cwd) VALUES (?, ?, ?, ?, NULL)")
      .run(id, start, JSON.stringify([familiar]), JSON.stringify(["read"]));
    db.prepare("INSERT INTO familiar_fts_content (c0, c1) VALUES (?, ?)").run(id, terms);
  }
  db.close();
}

function harness(config, workingDirectory) {
  const listeners = {};
  const logs = [];
  const ctx = {
    on: (event, fn) => { listeners[event] = fn; },
    logger: { info: (m) => logs.push(m), warn: (m) => logs.push(`WARN ${m}`) },
  };
  if (workingDirectory !== undefined) ctx.workingDirectory = { get: () => workingDirectory };
  apply(ctx, config);
  return { preStep: listeners["agent/pre-step"], logs };
}

const userMessage = (text) => ({ role: "user", source: { kind: "user" }, content: [{ type: "text", text }] });
const enter = (messages) => async () => ({ kind: "enter", messages });

/** Local date as YYYY-MM-DD, the cache freshness key the hook writes and reads. */
function todayLocal() {
  const d = new Date();
  return `${d.getFullYear()}-${String(d.getMonth() + 1).padStart(2, "0")}-${String(d.getDate()).padStart(2, "0")}`;
}

test("config fails loud on a relative path, a bad threshold or a bad cap", () => {
  assert.throws(() => resolveConfig({ dbPath: "library.db", minIdf: 1 }), /absolute/);
  assert.throws(() => resolveConfig({ dbPath: "/x.db", minIdf: 0 }), /minIdf/);
  assert.throws(() => resolveConfig({ dbPath: "/x.db", minIdf: 1, maxCuesPerTurn: 0 }), /maxCuesPerTurn/);
  assert.equal(resolveConfig({ dbPath: "/x.db", minIdf: 1 }).maxCuesPerTurn, 2);
});

test("hook: appends one logged cue message on step 1, nothing on later steps, then reloads a changed db", async () => {
  const dir = mkdtempSync(join(tmpdir(), "cue-"));
  try {
    const db = join(dir, "library.db");
    writeDb(db, [
      ["session-a", "2026-10-23T20:39:51", "cargo build -p imgproxy", "/home/jkzero/imgproxy/main.rs"],
      ["session-b", "2026-11-07T02:02:26", "adb shell gamenative", "/home/jkzero/gamenative/logcat.log"],
      ["session-c", "2026-11-07T02:02:26", "ls", "/home/jkzero/ls.txt"],
    ]);
    const { preStep, logs } = harness({ dbPath: db, minIdf: 1.0 });
    const agent = { session: { id: "session-now", snapshotEvents: () => [] } };
    const signal = new AbortController().signal;

    const out = await preStep({ agent, step: 1, signal }, enter([userMessage("arregla imgproxy/convert.rs y gamenative/logcat.log")]));
    assert.equal(out.messages.length, 2);
    const cue = out.messages[1];
    assert.equal(cue.source.kind, "biblioteca-cue");
    assert.deepEqual(cue.source.cues.map((c) => c.term).sort(), ["gamenative", "imgproxy"]);
    assert.match(cue.content[0].text, /library_open\("session-b"\)/);

    const later = await preStep({ agent, step: 2, signal }, enter([userMessage("imgproxy")]));
    assert.equal(later.messages.length, 1);

    const habituated = { session: { id: "session-now", snapshotEvents: () => [{ type: "user/message", data: cue }] } };
    const again = await preStep({ agent: habituated, step: 1, signal }, enter([userMessage("imgproxy gamenative")]));
    assert.equal(again.messages.length, 1);

    writeDb(db, [["session-d", "2026-11-18T19:00:00", "pytest jira", "/home/jkzero/pytest/run.py"], ["session-e", "2026-11-18T19:00:00", "ls", "/home/jkzero/ls.txt"], ["session-f", "2026-11-18T19:00:00", "ls", "/home/jkzero/ls2.txt"]]);
    const reloaded = await preStep({ agent, step: 1, signal }, enter([userMessage("pytest.ini")]));
    assert.equal(reloaded.messages[1].source.cues[0].cardId, "session-d");
    assert.ok(logs.some((l) => l.includes("index reloaded")));
  } finally {
    rmSync(dir, { recursive: true, force: true });
  }
});

test("hook: rejected decisions and steps without user text pass through unchanged", async () => {
  const dir = mkdtempSync(join(tmpdir(), "cue-"));
  try {
    const db = join(dir, "library.db");
    writeDb(db, [["session-a", "2026-10-23T20:39:51", "imgproxy", "/home/jkzero/imgproxy/main.rs"], ["session-b", "2026-10-23T20:39:51", "ls", "/home/jkzero/ls.txt"]]);
    const { preStep } = harness({ dbPath: db, minIdf: 0.5 });
    const agent = { session: { id: "x", snapshotEvents: () => [] } };
    const signal = new AbortController().signal;
    assert.deepEqual(await preStep({ agent, step: 1, signal }, async () => ({ kind: "reject" })), { kind: "reject" });
    const injected = { role: "user", source: { kind: "time-context" }, content: [{ type: "text", text: "imgproxy" }] };
    assert.equal((await preStep({ agent, step: 1, signal }, enter([injected]))).messages.length, 1);
  } finally {
    rmSync(dir, { recursive: true, force: true });
  }
});

test("config: mapaNow is optional; when present it needs an absolute bin and defaults budget 150 / timeoutMs 1000", () => {
  assert.equal(resolveConfig({ dbPath: "/x.db", minIdf: 1 }).mapaNow, null);
  assert.throws(() => resolveConfig({ dbPath: "/x.db", minIdf: 1, mapaNow: { bin: "ses" } }), /mapaNow\.bin/);
  assert.throws(() => resolveConfig({ dbPath: "/x.db", minIdf: 1, mapaNow: { bin: "/x/ses", budget: 0 } }), /budget/);
  assert.throws(() => resolveConfig({ dbPath: "/x.db", minIdf: 1, mapaNow: { bin: "/x/ses", timeoutMs: -1 } }), /timeoutMs/);
  assert.deepEqual(resolveConfig({ dbPath: "/x.db", minIdf: 1, mapaNow: { bin: "/x/ses" } }).mapaNow,
    { bin: "/x/ses", budget: 150, timeoutMs: 1000 });
});

test("mapaAlreadyInjected: true only for a logged biblioteca-mapa message", () => {
  const mapaEvent = { type: "user/message", data: { source: { kind: MAPA_SOURCE_KIND } } };
  const cueEvent = { type: "user/message", data: { source: { kind: "biblioteca-cue", cues: [] } } };
  assert.equal(mapaAlreadyInjected([]), false);
  assert.equal(mapaAlreadyInjected([cueEvent]), false);
  assert.equal(mapaAlreadyInjected([cueEvent, mapaEvent]), true);
});

test("hook with mapaNow: injects the map once per session on step 1, and a failed run only warns", async () => {
  const dir = mkdtempSync(join(tmpdir(), "cue-"));
  try {
    const db = join(dir, "library.db");
    writeDb(db, [["session-a", "2026-10-23T20:39:51", "imgproxy", "/home/jkzero/imgproxy/main.rs"]]);
    const bin = join(dir, "fake-map");
    writeFileSync(bin, "#!/bin/sh\nprintf 'Files you worked on before in %s:\\nsrc/: a.py\\n' \"$3\"\n");
    chmodSync(bin, 0o755);
    const badBin = join(dir, "bad-map");
    writeFileSync(badBin, "#!/bin/sh\nexit 1\n");
    chmodSync(badBin, 0o755);
    const { preStep, logs } = harness({ dbPath: db, minIdf: 1.0, mapaNow: { bin } }, "/work");
    const fresh = () => ({ session: { id: "session-now", snapshotEvents: () => [] } });
    const signal = new AbortController().signal;
    const text = "qwertyuiop"; // no cues in the index: only the map can be appended

    const out = await preStep({ agent: fresh(), step: 1, signal }, enter([userMessage(text)]));
    assert.equal(out.messages.length, 2);
    assert.equal(out.messages[1].source.kind, "biblioteca-mapa");
    assert.equal(out.messages[1].content[0].text, "Files you worked on before in /work:\nsrc/: a.py");
    assert.ok(logs.some((l) => l.includes("biblioteca-cue: mapa session-now")));

    // the map does not depend on the user text being non-empty
    const empty = await preStep({ agent: fresh(), step: 1, signal }, enter([userMessage("")]));
    assert.equal(empty.messages.length, 2);
    assert.equal(empty.messages[1].source.kind, "biblioteca-mapa");

    // a session whose log already holds a map is not injected again
    const logged = { session: { id: "session-now", snapshotEvents: () => [{ type: "user/message", data: out.messages[1] }] } };
    const once = await preStep({ agent: logged, step: 1, signal }, enter([userMessage(text)]));
    assert.equal(once.messages.length, 1);

    // later steps pass through unchanged
    const later = await preStep({ agent: fresh(), step: 2, signal }, enter([userMessage(text)]));
    assert.equal(later.messages.length, 1);

    // a failing binary: no map, no throw, a warning
    const failing = harness({ dbPath: db, minIdf: 1.0, mapaNow: { bin: badBin } }, "/work");
    const errOut = await failing.preStep({ agent: fresh(), step: 1, signal }, enter([userMessage(text)]));
    assert.equal(errOut.messages.length, 1);
    assert.ok(failing.logs.some((l) => l.startsWith("WARN") && l.includes("mapa-now failed")));
  } finally {
    rmSync(dir, { recursive: true, force: true });
  }
});

test("hook without mapaNow: messages are identical to before (no map, no regression)", async () => {
  const dir = mkdtempSync(join(tmpdir(), "cue-"));
  try {
    const db = join(dir, "library.db");
    writeDb(db, [
      ["session-a", "2026-10-23T20:39:51", "cargo build -p imgproxy", "/home/jkzero/imgproxy/main.rs"],
      ["session-b", "2026-11-07T02:02:26", "adb shell gamenative", "/home/jkzero/gamenative/logcat.log"],
      ["session-c", "2026-11-07T02:02:26", "ls", "/home/jkzero/ls.txt"],
    ]);
    const { preStep, logs } = harness({ dbPath: db, minIdf: 1.0 });
    const agent = { session: { id: "session-now", snapshotEvents: () => [] } };
    const signal = new AbortController().signal;
    const out = await preStep({ agent, step: 1, signal }, enter([userMessage("arregla imgproxy/convert.rs y gamenative/logcat.log")]));
    assert.equal(out.messages.length, 2);
    assert.equal(out.messages[1].source.kind, "biblioteca-cue");
    assert.ok(!logs.some((l) => l.includes("mapa")));
  } finally {
    rmSync(dir, { recursive: true, force: true });
  }
});

test("config: perfil is optional; when present it needs an absolute bin and defaults args [perfil] / timeoutMs 2000", () => {
  assert.equal(resolveConfig({ dbPath: "/x.db", minIdf: 1 }).perfil, null);
  assert.throws(() => resolveConfig({ dbPath: "/x.db", minIdf: 1, perfil: { bin: "ses" } }), /perfil\.bin/);
  assert.throws(() => resolveConfig({ dbPath: "/x.db", minIdf: 1, perfil: { bin: "/x/ses", args: "perfil" } }), /perfil\.args/);
  assert.throws(() => resolveConfig({ dbPath: "/x.db", minIdf: 1, perfil: { bin: "/x/ses", args: [1] } }), /perfil\.args/);
  assert.throws(() => resolveConfig({ dbPath: "/x.db", minIdf: 1, perfil: { bin: "/x/ses", timeoutMs: 0 } }), /perfil\.timeoutMs/);
  assert.deepEqual(resolveConfig({ dbPath: "/x.db", minIdf: 1, perfil: { bin: "/x/ses" } }).perfil,
    { bin: "/x/ses", args: ["perfil"], timeoutMs: 2000 });
});

test("perfilAlreadyInjected: true only for a logged biblioteca-perfil message", () => {
  const perfilEvent = { type: "user/message", data: { source: { kind: PERFIL_SOURCE_KIND } } };
  const mapaEvent = { type: "user/message", data: { source: { kind: MAPA_SOURCE_KIND } } };
  assert.equal(perfilAlreadyInjected([]), false);
  assert.equal(perfilAlreadyInjected([mapaEvent]), false);
  assert.equal(perfilAlreadyInjected([mapaEvent, perfilEvent]), true);
});

test("hook without perfil: with mapaNow on, nothing perfil-shaped is injected or logged", async () => {
  const dir = mkdtempSync(join(tmpdir(), "cue-perfil-"));
  try {
    const db = join(dir, "library.db");
    writeDb(db, [["session-a", "2026-10-23T20:39:51", "imgproxy", "/home/jkzero/imgproxy/main.rs"]]);
    const bin = join(dir, "fake-map");
    writeFileSync(bin, "#!/bin/sh\nprintf 'Files you worked on before in %s:\\nsrc/: a.py\\n' \"$3\"\n");
    chmodSync(bin, 0o755);
    const { preStep, logs } = harness({ dbPath: db, minIdf: 1.0, mapaNow: { bin } }, "/work");
    const agent = { session: { id: "session-now", snapshotEvents: () => [] } };
    const signal = new AbortController().signal;
    const out = await preStep({ agent, step: 1, signal }, enter([userMessage("qwertyuiop")]));
    assert.equal(out.messages.length, 2);
    assert.equal(out.messages[1].source.kind, "biblioteca-mapa");
    assert.ok(!out.messages[1].content[0].text.includes("perfil"));
    assert.ok(!logs.some((l) => l.includes("perfil")));
  } finally {
    rmSync(dir, { recursive: true, force: true });
  }
});

test("hook with perfil: a same-day cache is injected without running the binary", async () => {
  const dir = mkdtempSync(join(tmpdir(), "cue-perfil-"));
  const realHome = process.env.HOME;
  process.env.HOME = dir;
  try {
    mkdirSync(join(dir, "db"), { recursive: true });
    const db = join(dir, "db", "library.db");
    writeDb(db, [["session-a", "2026-10-23T20:39:51", "imgproxy", "/home/jkzero/imgproxy/main.rs"]]);
    const cacheDir = join(dir, ".cache", "biblioteca");
    mkdirSync(cacheDir, { recursive: true });
    writeFileSync(join(cacheDir, "perfil.txt"), `# ${todayLocal()}\ncached header\ncached projects\ncached files\n`);
    const marker = join(dir, "binary-ran");
    const bin = join(dir, "fake-perfil");
    writeFileSync(bin, `#!/bin/sh\ntouch ${marker}\nexit 9\n`);
    chmodSync(bin, 0o755);
    const { preStep, logs } = harness({ dbPath: db, minIdf: 1.0, perfil: { bin } }, "/work");
    const agent = { session: { id: "session-now", snapshotEvents: () => [] } };
    const signal = new AbortController().signal;
    const out = await preStep({ agent, step: 1, signal }, enter([userMessage("qwertyuiop")]));
    assert.equal(out.messages.length, 2);
    assert.equal(out.messages[1].source.kind, "biblioteca-perfil");
    assert.equal(out.messages[1].content[0].text, "cached header\ncached projects\ncached files");
    assert.equal(existsSync(marker), false);
    assert.ok(logs.some((l) => l.includes("biblioteca-cue: perfil session-now") && l.includes("cached")));
  } finally {
    process.env.HOME = realHome;
    rmSync(dir, { recursive: true, force: true });
  }
});

test("hook with perfil: a stale cache runs the binary and rewrites the cache with today's date", async () => {
  const dir = mkdtempSync(join(tmpdir(), "cue-perfil-"));
  const realHome = process.env.HOME;
  process.env.HOME = dir;
  try {
    mkdirSync(join(dir, "db"), { recursive: true });
    const db = join(dir, "db", "library.db");
    writeDb(db, [["session-a", "2026-10-23T20:39:51", "imgproxy", "/home/jkzero/imgproxy/main.rs"]]);
    const cacheDir = join(dir, ".cache", "biblioteca");
    mkdirSync(cacheDir, { recursive: true });
    writeFileSync(join(cacheDir, "perfil.txt"), "# 2020-01-01\nold header\nold projects\nold files\n");
    const bin = join(dir, "fake-perfil");
    writeFileSync(bin, "#!/bin/sh\nprintf 'fresh header\\nfresh projects\\nfresh files\\n'\n");
    chmodSync(bin, 0o755);
    const { preStep } = harness({ dbPath: db, minIdf: 1.0, perfil: { bin } }, "/work");
    const agent = { session: { id: "session-now", snapshotEvents: () => [] } };
    const signal = new AbortController().signal;
    const out = await preStep({ agent, step: 1, signal }, enter([userMessage("qwertyuiop")]));
    assert.equal(out.messages.length, 2);
    assert.equal(out.messages[1].content[0].text, "fresh header\nfresh projects\nfresh files");
    const cached = readFileSync(join(cacheDir, "perfil.txt"), "utf8");
    assert.ok(cached.startsWith(`# ${todayLocal()}\n`));
    assert.ok(cached.includes("fresh header\nfresh projects\nfresh files"));
    assert.ok(!cached.includes("old header"));
  } finally {
    process.env.HOME = realHome;
    rmSync(dir, { recursive: true, force: true });
  }
});

test("hook with perfil and mapaNow: perfil rides first in the same message as the map, once per session", async () => {
  const dir = mkdtempSync(join(tmpdir(), "cue-perfil-"));
  const realHome = process.env.HOME;
  process.env.HOME = dir;
  try {
    mkdirSync(join(dir, "db"), { recursive: true });
    const db = join(dir, "db", "library.db");
    writeDb(db, [["session-a", "2026-10-23T20:39:51", "imgproxy", "/home/jkzero/imgproxy/main.rs"]]);
    const cacheDir = join(dir, ".cache", "biblioteca");
    mkdirSync(cacheDir, { recursive: true });
    writeFileSync(join(cacheDir, "perfil.txt"), `# ${todayLocal()}\nperfil header\nperfil projects\nperfil files\n`);
    // a run of this binary would fail loudly, proving the same-day cache was used instead
    const perfilBin = join(dir, "fake-perfil");
    writeFileSync(perfilBin, "#!/bin/sh\nexit 9\n");
    chmodSync(perfilBin, 0o755);
    const mapaBin = join(dir, "fake-map");
    writeFileSync(mapaBin, "#!/bin/sh\nprintf 'Files you worked on before in %s:\\nsrc/: a.py\\n' \"$3\"\n");
    chmodSync(mapaBin, 0o755);
    const { preStep, logs } = harness({ dbPath: db, minIdf: 1.0, mapaNow: { bin: mapaBin }, perfil: { bin: perfilBin } }, "/work");
    const agent = { session: { id: "session-now", snapshotEvents: () => [] } };
    const signal = new AbortController().signal;
    const out = await preStep({ agent, step: 1, signal }, enter([userMessage("qwertyuiop")]));
    assert.equal(out.messages.length, 2);
    assert.equal(out.messages[1].source.kind, "biblioteca-mapa");
    assert.equal(out.messages[1].source.summary, "perfil + place map");
    assert.equal(out.messages[1].content[0].text,
      "perfil header\nperfil projects\nperfil files\nFiles you worked on before in /work:\nsrc/: a.py");
    assert.ok(logs.some((l) => l.includes("biblioteca-cue: mapa session-now")));
    // a session whose log already holds the combined message is not injected again
    const logged = { session: { id: "session-now", snapshotEvents: () => [{ type: "user/message", data: out.messages[1] }] } };
    const once = await preStep({ agent: logged, step: 1, signal }, enter([userMessage("qwertyuiop")]));
    assert.equal(once.messages.length, 1);
  } finally {
    process.env.HOME = realHome;
    rmSync(dir, { recursive: true, force: true });
  }
});

test("hook with perfil: a failing or timed-out run injects no perfil but the map still appears", async () => {
  const dir = mkdtempSync(join(tmpdir(), "cue-perfil-"));
  const realHome = process.env.HOME;
  process.env.HOME = dir;
  try {
    mkdirSync(join(dir, "db"), { recursive: true });
    const db = join(dir, "db", "library.db");
    writeDb(db, [["session-a", "2026-10-23T20:39:51", "imgproxy", "/home/jkzero/imgproxy/main.rs"]]);
    const badBin = join(dir, "bad-perfil");
    writeFileSync(badBin, "#!/bin/sh\nexit 1\n");
    chmodSync(badBin, 0o755);
    const slowBin = join(dir, "slow-perfil");
    writeFileSync(slowBin, "#!/bin/sh\nsleep 5\n");
    chmodSync(slowBin, 0o755);
    const mapaBin = join(dir, "fake-map");
    writeFileSync(mapaBin, "#!/bin/sh\nprintf 'Files you worked on before in %s:\\nsrc/: a.py\\n' \"$3\"\n");
    chmodSync(mapaBin, 0o755);
    const signal = new AbortController().signal;
    const agent = { session: { id: "session-now", snapshotEvents: () => [] } };
    const mapText = "Files you worked on before in /work:\nsrc/: a.py";
    for (const [label, perfil] of [["failed", { bin: badBin }], ["timed out", { bin: slowBin, timeoutMs: 100 }]]) {
      const { preStep, logs } = harness({ dbPath: db, minIdf: 1.0, mapaNow: { bin: mapaBin }, perfil }, "/work");
      const out = await preStep({ agent, step: 1, signal }, enter([userMessage("qwertyuiop")]));
      assert.equal(out.messages.length, 2, `${label}: only the map is appended`);
      assert.equal(out.messages[1].source.kind, "biblioteca-mapa");
      assert.equal(out.messages[1].source.summary, "place map");
      assert.equal(out.messages[1].content[0].text, mapText);
      assert.ok(logs.some((l) => l.startsWith("WARN") && l.includes("perfil failed")), `${label}: warns`);
      assert.ok(logs.some((l) => l.includes("biblioteca-cue: mapa session-now")), `${label}: the map still injects`);
      assert.equal(existsSync(join(dir, ".cache", "biblioteca", "perfil.txt")), false, `${label}: no cache written`);
    }
  } finally {
    process.env.HOME = realHome;
    rmSync(dir, { recursive: true, force: true });
  }
});

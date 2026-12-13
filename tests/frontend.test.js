"use strict";

// Unit tests for the pure logic in public/app.js. Run directly with
// `node --test tests/frontend.test.js`, or through pytest.

const test = require("node:test");
const assert = require("node:assert");
const fs = require("node:fs");
const path = require("node:path");
const vm = require("node:vm");

function load() {
  const context = vm.createContext({
    console, setTimeout, clearTimeout, setInterval, clearInterval,
    document: { addEventListener() {}, getElementById: () => null },
  });
  context.window = context;
  const source = fs.readFileSync(path.join(__dirname, "..", "public", "app.js"), "utf8");
  vm.runInContext(source, context);
  return context;
}

const item = (id, status = "pending") => ({ id, status });

test("only unseen pending transfers count as new arrivals", () => {
  const app = load();
  const ids = (list) => Array.from(list, (entry) => entry.id);
  assert.deepEqual(ids(app.newArrivals(null, [item("a")])), []);
  assert.deepEqual(ids(app.newArrivals(new Set(), [item("a")])), ["a"]);
  assert.deepEqual(ids(app.newArrivals(new Set(["a"]), [item("a"), item("b")])), ["b"]);
  assert.deepEqual(ids(app.newArrivals(new Set(), [item("a", "accepted")])), []);
});

test("tab title counts transfers waiting for an answer", () => {
  const app = load();
  assert.equal(app.pageTitle([]), "image-drop");
  assert.equal(app.pageTitle([item("a"), item("b"), item("c", "accepted")]), "(2) image-drop");
});

/* A page with just enough DOM and a fake AudioContext to drive the alerts. */
function loadWithSound({ state = "running", broken = false } = {}) {
  const app = load();
  const nodes = {};
  app.document.getElementById = (id) => (nodes[id] ||= { setAttribute() {}, hidden: false });
  app.chimes = 0;
  app.AudioContext = class {
    constructor() {
      if (broken) throw new Error("no audio device");
      this.state = state;
    }
    addEventListener() {}
    resume() { return new Promise(() => {}); }
  };
  vm.runInContext("scheduleChime = () => { chimes += 1; };", app);
  app.receive = (list) => {
    app.incomingNow = list;
    vm.runInContext("state.incoming = incomingNow; notifyIncoming();", app);
  };
  return app;
}

test("chimes once per arrival, never for what was there on load", () => {
  const app = loadWithSound();
  app.receive([item("a")]);
  assert.equal(app.chimes, 0);
  app.receive([item("a"), item("b"), item("c")]);
  assert.equal(app.chimes, 1);
  app.receive([item("a"), item("b"), item("c")]);
  assert.equal(app.chimes, 1);
  assert.equal(app.document.title, "(3) image-drop");
});

test("muted or still-blocked audio stays silent", () => {
  const muted = loadWithSound();
  muted.receive([]);
  vm.runInContext("alerts.muted = true", muted);
  muted.receive([item("a")]);
  assert.equal(muted.chimes, 0);

  const blocked = loadWithSound({ state: "suspended" });
  blocked.receive([]);
  blocked.receive([item("a")]);
  assert.equal(blocked.chimes, 0);
});

test("a broken audio device does not break the page", () => {
  const app = loadWithSound({ broken: true });
  app.console = { warn() {} };
  app.receive([]);
  app.receive([item("a")]);
  assert.equal(app.document.title, "(1) image-drop");
});

test("batches keep their files together and respect unticked ones", () => {
  const app = load();
  const entry = (id, batch_id, status = "pending") => ({ id, batch_id, status });
  const list = [entry("a", "1"), entry("b", "2"), entry("c", "1", "accepted"), entry("d", "1")];
  const groups = app.groupBatches(list);
  const plain = (value) => JSON.parse(JSON.stringify(value));
  assert.deepEqual(plain(groups).map((g) => g.map((i) => i.id)), [["a", "c", "d"], ["b"]]);
  assert.deepEqual(plain(app.pickedIn(groups[0], new Set(["d"]))),
    { all: false, some: true, pending: ["a"], accepted: ["c"] });
  assert.equal(app.zipUrl("1", ["a", "c"]), "/api/batches/1/zip?ids=a,c");
});

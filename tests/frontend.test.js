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
    navigator: { userAgent: "" },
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
  app.played = [];
  app.AudioContext = class {
    constructor() {
      if (broken) throw new Error("no audio device");
      this.state = state;
    }
    addEventListener() {}
    resume() { return new Promise(() => {}); }
    createBuffer() {}
    createBufferSource() { return { connect() {}, start() {} }; }
  };
  vm.runInContext("scheduleChime = (audio, kind, delay) => { played.push(delay ? `${kind} after ${delay}s` : kind); }; toast = () => {};", app);
  app.receive = (list) => {
    app.incomingNow = list;
    vm.runInContext("state.incoming = incomingNow; notifyRoom();", app);
  };
  app.room = (ids) => {
    app.devicesNow = ids.map((id) => ({ id, name: id, is_self: id === "me" }));
    vm.runInContext("state.devices = devicesNow; notifyRoom();", app);
  };
  return app;
}

test("chimes once per arrival, never for what was there on load", () => {
  const app = loadWithSound();
  app.receive([item("a")]);
  assert.deepEqual(app.played, []);
  app.receive([item("a"), item("b"), item("c")]);
  assert.deepEqual(app.played, ["file"]);
  app.receive([item("a"), item("b"), item("c")]);
  assert.deepEqual(app.played, ["file"]);
  assert.equal(app.document.title, "(3) image-drop");
});

test("muted or still-blocked audio stays silent", () => {
  const muted = loadWithSound();
  muted.receive([]);
  vm.runInContext("alerts.muted = true", muted);
  muted.receive([item("a")]);
  assert.deepEqual(muted.played, []);

  const blocked = loadWithSound({ state: "suspended" });
  blocked.receive([]);
  blocked.receive([item("a")]);
  assert.deepEqual(blocked.played, []);
});

test("the host PC plays the sound itself while its browser is blocked", async () => {
  const app = loadWithSound({ state: "suspended" });
  app.asked = [];
  vm.runInContext(`postJSON = async (path, body) => { asked.push([path, body.kind]); };
    state.room = { can_chime: true };`, app);
  app.receive([]);
  app.receive([item("a")]);
  await new Promise((resolve) => setTimeout(resolve, 20));
  assert.deepEqual(JSON.parse(JSON.stringify(app.asked)), [["/api/admin/chime", "file"]]);
  assert.deepEqual(app.played, []);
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
  const { picked, ...rest } = plain(app.pickedIn(groups[0], new Set(["d"])));
  assert.deepEqual(picked.map((i) => i.id), ["a", "c"]);
  assert.deepEqual(rest,
    { all: false, some: true, pending: ["a"], accepted: ["c"] });
  assert.equal(app.zipUrl("1", ["a", "c"]), "/api/batches/1/zip?ids=a,c");
});

test("joining plays its own sound, once per device", () => {
  const app = loadWithSound();
  app.room(["me", "pc"]); // already there on load
  assert.deepEqual(app.played, []);
  app.room(["me", "pc", "phone"]);
  assert.deepEqual(app.played, ["join"]);
  app.room(["me", "pc"]); // left, then came back
  app.room(["me", "pc", "phone"]);
  assert.deepEqual(app.played, ["join"]);

  // Someone joins and sends a file before the next look: both are heard.
  app.incomingNow = [item("a")];
  vm.runInContext("state.incoming = incomingNow", app);
  app.room(["me", "pc", "phone", "tablet"]);
  assert.deepEqual(app.played, ["join", "join", "file after 0.8s"]);
});

test("Save to Photos is offered only where it can work", () => {
  const app = load();
  const iPhone = { userAgent: "Mozilla/5.0 (iPhone; CPU iPhone OS 18_0)" };
  assert.ok(app.isIPhone(iPhone));
  assert.ok(app.isIPhone({ userAgent: "Macintosh", maxTouchPoints: 5 }));
  assert.ok(!app.isIPhone({ userAgent: "Macintosh", maxTouchPoints: 0 }));
  assert.ok(!app.isIPhone({ userAgent: "Android" }));

  const file = (mime) => ({ file: { mime } });
  assert.ok(app.isPhotoOrVideo(file("image/heic")));
  assert.ok(app.isPhotoOrVideo(file("video/quicktime")));
  assert.ok(!app.isPhotoOrVideo(file("image/svg+xml")));
  assert.ok(!app.isPhotoOrVideo(file("application/pdf")));

  Object.assign(app.navigator, iPhone, { canShare: () => true });
  app.isSecureContext = false;
  assert.ok(!app.canSavePhotos());
  assert.ok(app.isSavable(file("image/heic"))); // by touching and holding
  assert.ok(!app.isSavable(file("video/mp4")));
  app.isSecureContext = true;
  assert.ok(app.canSavePhotos());
  assert.ok(app.isSavable(file("video/mp4")));
  app.navigator.userAgent = "Android";
  assert.ok(!app.isSavable(file("image/jpeg")));
});

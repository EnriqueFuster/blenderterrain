"use strict";

// Development-only browser simulation. No external traffic or npm packages.
const assert = require("node:assert/strict");
const fs = require("node:fs");
const vm = require("node:vm");
const path = require("node:path");

async function harness({dpr = 1, bounds = null, mode = "POLYGON", width = 1920,
  height = 1080, source = null} = {}) {
  const frames = new Map(), timers = new Map(), images = [], elements = new Map();
  let time = 0, nextID = 1;
  function element(id) {
    const calls = [], events = {};
    const context = new Proxy({calls}, {get(target, key) {
      return key in target ? target[key] : (...args) => calls.push([key, ...args]);
    }});
    return {id, calls, events, style: {}, disabled: false, hidden: true, value: "",
      clientWidth: width, clientHeight: height, textContent: "",
      getContext: () => context, appendChild() {}, setPointerCapture() {}, releasePointerCapture() {},
      addEventListener(name, callback) { events[name] = callback; }};
  }
  const config = {mode, bounds, default_layer: "WORLD_IMAGERY", layers: [
    {id: "WORLD_IMAGERY", name: "World Imagery", max_zoom: 19,
      url: "https://server.arcgisonline.com/{z}/{x}/{y}", attribution: "Esri", attribution_url: "https://www.esri.com/"},
    {id: "OSM", name: "OSM", max_zoom: 19,
      url: "https://tile.openstreetmap.org/{z}/{x}/{y}.png", attribution: "OSM", attribution_url: "https://www.openstreetmap.org/copyright"},
  ]};
  const fetches = [], globalEvents = {};
  class FakeImage {
    constructor() { this.complete = false; this.naturalWidth = 0; this.naturalHeight = 0; }
    set src(url) { this.url = url; this.started = time; images.push(this); }
    get src() { return this.url; }
    removeAttribute() { this.done = true; this.aborted = true; }
  }
  const sandbox = {console, URLSearchParams, Math, Map, Set, Image: FakeImage,
    location: {search: "?token=private-test-token"}, devicePixelRatio: dpr,
    innerWidth: width, innerHeight: height, performance: {now: () => time},
    document: {getElementById(id) {
      if (!elements.has(id)) elements.set(id, element(id));
      return elements.get(id);
    }, createElement: id => element(id)},
    requestAnimationFrame(callback) { const id = nextID++; frames.set(id, callback); return id; },
    setTimeout(callback, delay = 0) { const id = nextID++; timers.set(id, {at: time + delay, callback}); return id; },
    clearTimeout(id) { timers.delete(id); },
    addEventListener(name, callback) { globalEvents[name] = callback; },
    fetch: async (url, options) => {
      fetches.push({url, options}); return {json: async () => url.startsWith("/config") ? config : {ok: true}};
    }, window: {close() {}},
  };
  const realm = vm.createContext(sandbox);
  vm.runInContext(source || fs.readFileSync(path.join(__dirname, "../blender_terrain/assets/roi_map.js"), "utf8"), realm);
  for (let index = 0; index < 8; index++) await Promise.resolve();
  function evaluate(code) { return vm.runInContext(code, realm); }
  function frame() {
    const pending = [...frames.values()]; frames.clear(); pending.forEach(callback => callback(time));
  }
  function advance(milliseconds) {
    const until = time + milliseconds;
    while (true) {
      const due = [...timers].filter(([, timer]) => timer.at <= until).sort((a, b) => a[1].at - b[1].at)[0];
      if (!due) break;
      timers.delete(due[0]); time = due[1].at; due[1].callback(); frame();
    }
    time = until; frame();
  }
  function finish(image, error = false) {
    if (image.done) return;
    image.done = true; image.complete = true;
    image.naturalWidth = image.naturalHeight = error ? 0 : 256;
    if (error) image.onerror?.(); else image.onload?.();
  }
  function finishAll(error = false) {
    let remaining = 2000;
    while (images.some(image => !image.done)) {
      assert(remaining-- > 0, "Unbounded request loop");
      images.filter(image => !image.done).forEach(image => finish(image, error)); frame();
    }
  }
  function event(name, values = {}) {
    elements.get("map").events[name]({clientX: width / 2, clientY: height / 2,
      button: 0, pointerId: 1, deltaMode: 0, preventDefault() {}, ...values});
  }
  frame();
  return {evaluate, frame, advance, finish, finishAll, event, images, elements, fetches,
    frames, timers, globalEvents, sandbox, get time() { return time; }};
}

async function tests() {
  const span = 300 / 4096;
  const bounds = {west: -0.3763 - span / 2, east: -0.3763 + span / 2,
    south: 39.4699 - span / 2, north: 39.4699 + span / 2};
  for (const dpr of [1, 1.25, 2]) {
    const map = await harness({dpr, bounds}); map.finishAll();
    assert.equal(map.images.length, 45, `Valencia z12 must use 45 logical tiles at DPR ${dpr}`);
    assert.equal(new Set(map.images.map(image => image.url)).size, 45);
  }
  const world = await harness({dpr: 1.25}); world.finishAll();
  assert.equal(world.images.length, 16, "Wrapped world copies must share requests");
  world.elements.get("zoom-out").onclick();
  assert.equal(world.evaluate("state.zoom"), 2);
  const edges = await harness({width: 512, height: 512}); edges.finishAll();
  assert.equal(edges.images.length, 4, "Exact right/bottom edges are exclusive");
  assert(edges.images.every(image => /\/2\/[12]\/[12]$/.test(image.url)));

  const priority = await harness({bounds});
  assert.equal(priority.images.filter(image => !image.done).length, 4);
  const closest = priority.evaluate("[...state.visible].sort((a,b)=>a.distance-b.distance)[0]");
  assert(priority.images[0].url.endsWith(`/${closest.z}/${closest.x}/${closest.y}`));
  priority.advance(349); assert.equal(priority.elements.get("loading").hidden, true);
  priority.advance(1); assert.equal(priority.elements.get("loading").hidden, false);
  const pendingImages = [...priority.images];
  priority.elements.get("map").calls.length = 0;
  pendingImages.reverse().forEach(image => priority.finish(image));
  assert.equal(priority.frames.size, 1);
  assert.equal(priority.elements.get("map").calls.length, 0);
  priority.frame(); priority.finishAll();
  assert.equal(priority.elements.get("loading").hidden, true);

  const obsolete = await harness({bounds});
  const previous = [...obsolete.images];
  obsolete.evaluate('state.centerX += 0.1; viewChanged("pan")');
  previous.forEach(image => obsolete.finish(image));
  assert.equal(obsolete.images.length, 4, "Loads must not restart obsolete queued requests");
  obsolete.advance(80); obsolete.finishAll();
  assert(obsolete.images.slice(4).every(image => !previous.some(old => old.url === image.url)));

  const rapid = await harness({dpr: 1.25, bounds}); rapid.finishAll();
  const initial = rapid.images.length;
  for (let index = 0; index < 5; index++) rapid.event("wheel", {deltaY: -80});
  assert.equal(rapid.images.length, initial, "Zoom paints immediately but postpones new demand");
  assert.equal(rapid.frames.size, 1, "One animation frame per burst");
  rapid.frame(); rapid.advance(119);
  assert.equal(rapid.images.length, initial);
  rapid.advance(1); rapid.finishAll();
  assert.equal(rapid.evaluate("state.zoom"), 17);
  assert.equal(rapid.images.length - initial, 48, "Only the final zoom view should be requested");
  for (const delta of [100, 120]) {
    const notches = await harness({bounds}); notches.finishAll();
    for (let index = 0; index < 5; index++) notches.event("wheel", {deltaY: -delta});
    assert.equal(notches.evaluate("state.zoom"), 17, "Mouse notches must not accumulate extra steps");
  }

  const anchored = await harness({bounds}); anchored.finishAll();
  const before = anchored.evaluate("screenToGeo(1400, 800)");
  anchored.event("wheel", {deltaY: -80, clientX: 1400, clientY: 800}); anchored.frame();
  const after = anchored.evaluate("screenToGeo(1400, 800)");
  assert(before.every((value, index) => Math.abs(value - after[index]) < 1e-10));
  assert(anchored.elements.get("map").calls.some(call => call[0] === "drawImage"));
  anchored.event("wheel", {deltaY: -10000});
  assert.equal(anchored.evaluate("state.zoom"), 15, "One wheel event is limited to two steps");

  const geometries = [];
  for (const dpr of [1, 1.25, 2]) {
    const map = await harness({dpr, bounds}); map.finishAll();
    const background = map.elements.get("map").calls; background.length = 0;
    for (const [clientX, clientY] of [[900, 500], [1000, 500], [1000, 600]]) {
      map.event("pointerdown", {clientX, clientY}); map.event("pointerup", {clientX, clientY}); map.frame();
    }
    assert.equal(background.length, 0, "Geometry edits must not repaint the background");
    assert.equal(map.images.length, 45);
    assert.equal(map.elements.get("use").disabled, false);
    await map.elements.get("use").onclick();
    geometries.push(JSON.parse(map.fetches.at(-1).options.body));
  }
  assert.deepEqual(geometries[0], geometries[1]); assert.deepEqual(geometries[0], geometries[2]);

  const rectangle = await harness({bounds, mode: "RECTANGLE"}); rectangle.finishAll();
  rectangle.event("pointerdown", {clientX: 800, clientY: 450});
  rectangle.event("pointermove", {clientX: 1100, clientY: 650}); rectangle.frame();
  rectangle.event("pointerup", {clientX: 1100, clientY: 650});
  assert.equal(rectangle.elements.get("use").disabled, false);
  const fixed = rectangle.evaluate("JSON.stringify(state.points)");
  rectangle.event("pointerdown", {shiftKey: true});
  for (let index = 1; index <= 10; index++) {
    rectangle.event("pointermove", {clientX: 960 + index * 80});
    rectangle.advance(20); rectangle.finishAll();
  }
  assert(rectangle.images.length > 45, "Continuous panning must refresh before pointerup");
  rectangle.event("pointerup");
  assert.equal(rectangle.evaluate("JSON.stringify(state.points)"), fixed);
  rectangle.sandbox.innerWidth = 1600; rectangle.sandbox.innerHeight = 900;
  for (const id of ["map", "selection"]) {
    rectangle.elements.get(id).clientWidth = 1600; rectangle.elements.get(id).clientHeight = 900;
  }
  rectangle.globalEvents.resize(); rectangle.frame();
  const roundTrip = rectangle.evaluate("geoToScreen(screenToGeo(300, 400))");
  assert(Math.abs(roundTrip[0] - 300) < 1e-6 && Math.abs(roundTrip[1] - 400) < 1e-6);
  rectangle.elements.get("undo").onclick(); assert.equal(rectangle.elements.get("use").disabled, true);
  rectangle.elements.get("clear").onclick(); assert.equal(rectangle.evaluate("state.points.length"), 0);
  await rectangle.elements.get("cancel").onclick();
  assert(rectangle.fetches.at(-1).url.startsWith("/cancel?token="));

  const failed = await harness({bounds}); failed.finishAll(true);
  const failures = failed.images.length; failed.advance(20000);
  assert.equal(failed.images.length, failures, "Errors must not trigger automatic retry loops");
  assert.equal(failed.evaluate("state.tiles.size"), 0);
  failed.evaluate('viewChanged("immediate")'); failed.finishAll();
  assert.equal(failed.images.length, failures * 2, "A later interaction can retry failed tiles");

  const changed = await harness({bounds});
  const oldImages = [...changed.images];
  changed.evaluate("state.points = [[0, 40], [1, 40], [1, 41]]");
  changed.elements.get("base-layer").value = "OSM";
  changed.elements.get("base-layer").onchange(); changed.frame();
  assert(oldImages.every(image => image.aborted), "A stalled layer must release request slots");
  assert(changed.images.some(image => image.url.includes("openstreetmap")));
  const background = changed.elements.get("map").calls; background.length = 0;
  oldImages.reverse().forEach(image => changed.finish(image)); changed.frame(); changed.finishAll();
  assert(!background.some(call => call[0] === "drawImage" && call[1].url?.includes("arcgisonline")));
  assert.equal(changed.evaluate("state.points.length"), 3);
  assert(changed.images.every(image => image.referrerPolicy === "origin"));
  assert(changed.images.every(image => !image.url.includes("private-test-token")));

  const memory = await harness({bounds}); memory.finishAll();
  for (let index = 0; index < 15; index++) {
    memory.evaluate('state.centerX += 0.01; viewChanged("immediate")'); memory.finishAll();
    assert(memory.evaluate("state.cacheBytes <= MAX_CACHE_BYTES"));
    assert(memory.evaluate("[...state.visibleKeys].every(key => state.tiles.has(key))"));
  }
  const requests = memory.images.length;
  memory.evaluate('viewChanged("immediate")'); memory.finishAll();
  assert.equal(memory.images.length, requests, "A warm view should not start new requests");
  memory.evaluate('state.centerY = 0; viewChanged("immediate")'); memory.finishAll();
  assert(memory.evaluate("state.visible.every(tile => tile.y >= 0 && tile.y < 2 ** tile.z)"));
  console.log("ROI map deterministic checks passed");
}

module.exports = {harness};
if (require.main === module) tests().catch(error => { console.error(error); process.exitCode = 1; });

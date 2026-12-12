"use strict";

const canvas = document.getElementById("map"), context = canvas.getContext("2d");
const selectionCanvas = document.getElementById("selection");
const selectionContext = selectionCanvas.getContext("2d");
const token = new URLSearchParams(location.search).get("token");
const MIN_ZOOM = 2, MAX_IN_FLIGHT = 4, MAX_CACHE_BYTES = 32 * 1024 * 1024;
const MAX_CACHE_TILES = 256, ZOOM_SETTLE_MS = 120, PAN_INTERVAL_MS = 80;
const ERROR_COOLDOWN_MS = 10000;
const state = {mode: null, zoom: MIN_ZOOM, centerX: 0.5, centerY: 0.5, points: [],
  dragStart: null, pointer: null, panning: false, panOrigin: null, centerOrigin: null,
  tiles: new Map(), cacheBytes: 0, inFlight: new Map(), failures: new Map(), queue: [],
  visible: [], visibleKeys: new Set(), layers: [], activeLayer: null, closed: false};
let framePending = false, backgroundDirty = false, selectionDirty = false;
let networkTimer = null, networkKind = null, loadingTimer = null, lastPlan = -Infinity;
let wheelRemainder = 0;

function lonToWorld(lon) { return (lon + 180) / 360; }
function latToWorld(lat) {
  const radians = Math.max(-85.0511287798066, Math.min(85.0511287798066, lat)) * Math.PI / 180;
  return (1 - Math.asinh(Math.tan(radians)) / Math.PI) / 2;
}
function worldToLon(x) { return (((x % 1) + 1) % 1) * 360 - 180; }
function worldToLat(y) {
  return Math.atan(Math.sinh(Math.PI * (1 - 2 * Math.max(0, Math.min(1, y))))) * 180 / Math.PI;
}
function scale() { return 256 * 2 ** state.zoom; }
function viewWidth() { return canvas.clientWidth; }
function viewHeight() { return canvas.clientHeight; }
function screenToGeo(x, y) {
  return [worldToLon(state.centerX + (x - viewWidth() / 2) / scale()),
    worldToLat(state.centerY + (y - viewHeight() / 2) / scale())];
}
function geoToScreen(point) {
  let dx = lonToWorld(point[0]) - state.centerX; dx -= Math.round(dx);
  return [dx * scale() + viewWidth() / 2,
    (latToWorld(point[1]) - state.centerY) * scale() + viewHeight() / 2];
}

function visibleTiles() {
  if (!state.activeLayer) return [];
  const count = 2 ** state.zoom, size = scale();
  const left = state.centerX - viewWidth() / 2 / size;
  const top = state.centerY - viewHeight() / 2 / size;
  const firstX = Math.floor(left * count), endX = Math.ceil((left + viewWidth() / size) * count);
  const firstY = Math.max(0, Math.floor(top * count));
  const endY = Math.min(count, Math.ceil((top + viewHeight() / size) * count));
  const tiles = [];
  for (let y = firstY; y < endY; y++) for (let x = firstX; x < endX; x++) {
    const wrappedX = ((x % count) + count) % count;
    const screenX = (x / count - left) * size, screenY = (y / count - top) * size;
    tiles.push({key: `${state.activeLayer.id}/${state.zoom}/${wrappedX}/${y}`,
      layer: state.activeLayer, z: state.zoom, x: wrappedX, y, screenX, screenY,
      distance: (screenX + 128 - viewWidth() / 2) ** 2 + (screenY + 128 - viewHeight() / 2) ** 2});
  }
  return tiles;
}

function requestPaint(background = true, selection = true) {
  backgroundDirty ||= background; selectionDirty ||= selection;
  if (framePending) return;
  framePending = true;
  requestAnimationFrame(() => {
    framePending = false;
    if (backgroundDirty) paintBackground();
    if (selectionDirty) drawSelection();
    backgroundDirty = false; selectionDirty = false;
  });
}

function viewChanged(kind = "zoom") {
  state.visible = visibleTiles(); state.visibleKeys = new Set(state.visible.map(tile => tile.key));
  // Discard old demand immediately, including while a zoom gesture is settling.
  state.queue = []; requestPaint();
  if (!state.activeLayer || state.closed) return;
  if (kind === "immediate") {
    clearTimeout(networkTimer); networkTimer = null; planTiles(); return;
  }
  if (kind === "pan" && networkTimer !== null && networkKind === "pan") return;
  clearTimeout(networkTimer); networkKind = kind;
  const delay = kind === "pan" ? Math.max(0, PAN_INTERVAL_MS - (performance.now() - lastPlan))
    : ZOOM_SETTLE_MS;
  networkTimer = setTimeout(() => { networkTimer = null; planTiles(); }, delay);
}

function planTiles() {
  lastPlan = performance.now();
  const unique = new Map();
  for (const tile of state.visible) {
    if (!unique.has(tile.key) || tile.distance < unique.get(tile.key).distance) unique.set(tile.key, tile);
  }
  for (const [key, until] of state.failures) if (until <= lastPlan) state.failures.delete(key);
  state.queue = [...unique.values()].filter(tile => !state.tiles.has(tile.key) &&
    !state.inFlight.has(tile.key) && !state.failures.has(tile.key))
    .sort((a, b) => a.distance - b.distance);
  trimCache(); pumpQueue();
}

function trimCache() {
  // Visible tiles are protected. History is bounded by the fixed budget; only
  // an exceptionally large viewport can require a larger active set.
  for (const [key, image] of state.tiles) {
    if (state.cacheBytes <= MAX_CACHE_BYTES && state.tiles.size <= MAX_CACHE_TILES) break;
    if (state.visibleKeys.has(key)) continue;
    state.tiles.delete(key); state.cacheBytes -= image.naturalWidth * image.naturalHeight * 4;
  }
}
function pumpQueue() {
  if (state.closed) return;
  while (state.inFlight.size < MAX_IN_FLIGHT && state.queue.length) {
    const tile = state.queue.shift();
    if (!state.visibleKeys.has(tile.key) || state.inFlight.has(tile.key) || state.tiles.has(tile.key)) continue;
    const image = new Image(); image.referrerPolicy = "origin"; image.tile = tile;
    state.inFlight.set(tile.key, image);
    function finished(ok) {
      state.inFlight.delete(tile.key); image.onload = null; image.onerror = null;
      if (ok) {
        state.tiles.set(tile.key, image);
        state.cacheBytes += image.naturalWidth * image.naturalHeight * 4; trimCache();
        if (state.visibleKeys.has(tile.key)) requestPaint(true, false);
      } else {
        state.failures.set(tile.key, performance.now() + ERROR_COOLDOWN_MS);
        if (state.failures.size > MAX_CACHE_TILES) state.failures.delete(state.failures.keys().next().value);
      }
      pumpQueue();
    }
    image.onload = () => finished(image.naturalWidth > 0);
    image.onerror = () => finished(false);
    image.src = tile.layer.url.replace("{z}", tile.z).replace("{x}", tile.x).replace("{y}", tile.y);
  }
  updateLoading();
}
function updateLoading() {
  const indicator = document.getElementById("loading");
  const pending = state.queue.length || [...state.inFlight.keys()].some(key => state.visibleKeys.has(key));
  if (pending) {
    if (loadingTimer === null) loadingTimer = setTimeout(() => {
      loadingTimer = null; indicator.textContent = "Loading map…"; indicator.hidden = false;
    }, 350);
  } else {
    clearTimeout(loadingTimer); loadingTimer = null;
    const failed = [...state.failures.keys()].some(key => state.visibleKeys.has(key));
    indicator.hidden = !failed;
    indicator.textContent = failed ? "Some map tiles could not load. Try another background." : "";
  }
}

function paintBackground() {
  const width = viewWidth(), height = viewHeight();
  context.fillStyle = "#c9d2d8"; context.fillRect(0, 0, width, height);
  if (!state.activeLayer) return;
  const size = scale(), left = state.centerX - width / 2 / size;
  const top = state.centerY - height / 2 / size;
  // Cached levels supply geographic references in both zoom directions. Draw
  // coarse images first, crop to the viewport, and never fetch fallback levels.
  const images = [...state.tiles].filter(([, image]) => image.tile.layer.id === state.activeLayer.id)
    .sort((a, b) => a[1].tile.z - b[1].tile.z);
  for (const [key, image] of images) {
    const tile = image.tile, count = 2 ** tile.z, tileSize = size / count;
    const y = (tile.y / count - top) * size;
    const y0 = Math.max(0, y), y1 = Math.min(height, y + tileSize);
    if (y1 <= y0) continue;
    const firstCopy = Math.floor(left - (tile.x + 1) / count) + 1;
    const endCopy = Math.ceil(left + width / size - tile.x / count);
    for (let copy = firstCopy; copy < endCopy; copy++) {
      const x = (tile.x / count + copy - left) * size;
      const x0 = Math.max(0, x), x1 = Math.min(width, x + tileSize);
      if (x1 <= x0) continue;
      context.drawImage(image,
        (x0 - x) / tileSize * image.naturalWidth, (y0 - y) / tileSize * image.naturalHeight,
        (x1 - x0) / tileSize * image.naturalWidth, (y1 - y0) / tileSize * image.naturalHeight,
        x0, y0, x1 - x0, y1 - y0);
      state.tiles.delete(key); state.tiles.set(key, image);
    }
  }
}
function resize() {
  const ratio = Math.max(1, devicePixelRatio || 1);
  for (const target of [canvas, selectionCanvas]) {
    target.width = Math.round(innerWidth * ratio); target.height = Math.round(innerHeight * ratio);
    target.style.width = `${innerWidth}px`; target.style.height = `${innerHeight}px`;
    target.getContext("2d").setTransform(
      target.width / innerWidth, 0, 0, target.height / innerHeight, 0, 0);
  }
  viewChanged("pan");
}

function selectionPoints() {
  if (state.mode === "RECTANGLE" && state.points.length) {
    const a = state.points[0], b = state.pointer || state.points[1];
    if (!b) return state.points;
    return [[a[0], a[1]], [b[0], a[1]], [b[0], b[1]], [a[0], b[1]]];
  }
  return state.points;
}
function drawSelection() {
  const ctx = selectionContext; ctx.clearRect(0, 0, viewWidth(), viewHeight());
  const points = selectionPoints(); if (!points.length) return;
  ctx.beginPath();
  points.forEach((point, index) => { const [x, y] = geoToScreen(point);
    if (index) ctx.lineTo(x, y); else ctx.moveTo(x, y); });
  if ((state.mode === "RECTANGLE" && points.length === 4) ||
      (state.mode === "POLYGON" && points.length >= 3)) ctx.closePath();
  ctx.fillStyle = "#1687ff42"; ctx.strokeStyle = "#0769d7"; ctx.lineWidth = 3;
  ctx.fill(); ctx.stroke();
  for (const point of state.points) { const [x, y] = geoToScreen(point); ctx.beginPath();
    ctx.arc(x, y, 5, 0, Math.PI * 2); ctx.fillStyle = "white"; ctx.fill();
    ctx.strokeStyle = "#0769d7"; ctx.stroke(); }
}
function updateControls() {
  const valid = state.mode === "RECTANGLE" ? state.points.length === 2 : state.points.length >= 3;
  document.getElementById("use").disabled = !valid;
  document.getElementById("undo").disabled = !state.points.length;
  document.getElementById("clear").disabled = !state.points.length;
  document.getElementById("status").textContent = state.points.length
    ? `${state.points.length} point${state.points.length === 1 ? "" : "s"} selected` : "No area selected";
}

canvas.addEventListener("pointerdown", event => {
  canvas.setPointerCapture(event.pointerId);
  if (event.shiftKey || event.button === 1 || event.button === 2) {
    state.panning = true; state.panOrigin = [event.clientX, event.clientY];
    state.centerOrigin = [state.centerX, state.centerY]; return;
  }
  state.dragStart = [event.clientX, event.clientY];
  if (state.mode === "RECTANGLE") { state.points = [screenToGeo(event.clientX, event.clientY)];
    state.pointer = state.points[0]; requestPaint(false, true); }
});
canvas.addEventListener("pointermove", event => {
  if (state.panning) {
    state.centerX = state.centerOrigin[0] - (event.clientX - state.panOrigin[0]) / scale();
    state.centerY = Math.max(0, Math.min(1,
      state.centerOrigin[1] - (event.clientY - state.panOrigin[1]) / scale()));
    viewChanged("pan"); return;
  }
  if (state.mode === "RECTANGLE" && state.dragStart) {
    state.pointer = screenToGeo(event.clientX, event.clientY); requestPaint(false, true);
  }
});
canvas.addEventListener("pointerup", event => {
  if (state.panning) { state.panning = false; return; }
  if (!state.dragStart) return;
  if (state.mode === "RECTANGLE") {
    const end = screenToGeo(event.clientX, event.clientY);
    if (Math.hypot(event.clientX - state.dragStart[0], event.clientY - state.dragStart[1]) > 4)
      state.points = [state.points[0], end];
    state.pointer = null;
  } else if (state.mode === "POLYGON") state.points.push(screenToGeo(event.clientX, event.clientY));
  state.dragStart = null; updateControls(); requestPaint(false, true);
});
canvas.addEventListener("pointercancel", () => {
  state.panning = false; state.dragStart = null; state.pointer = null;
  updateControls(); requestPaint(false, true);
});
canvas.addEventListener("contextmenu", event => event.preventDefault());
canvas.addEventListener("wheel", event => {
  event.preventDefault();
  const unit = event.deltaMode === 1 ? 16 : event.deltaMode === 2 ? viewHeight() : 1;
  const pixels = event.deltaY * unit;
  // Mouse notches vary by browser/device. Accumulating large deltas creates
  // unintended extra steps; only small trackpad deltas need accumulation.
  if (Math.abs(pixels) >= 60 || (event.deltaMode && pixels)) {
    wheelRemainder = 0;
    zoom(-Math.sign(pixels) * (Math.abs(pixels) >= 160 ? 2 : 1), event.clientX, event.clientY);
    return;
  }
  wheelRemainder += pixels;
  const steps = Math.trunc(wheelRemainder / 80);
  if (steps) { wheelRemainder -= steps * 80; zoom(-steps, event.clientX, event.clientY); }
}, {passive: false});
function zoom(delta, x = viewWidth() / 2, y = viewHeight() / 2) {
  if (!state.activeLayer) return;
  const next = Math.max(MIN_ZOOM, Math.min(state.activeLayer.max_zoom, state.zoom + delta));
  if (next === state.zoom) return;
  const anchorX = state.centerX + (x - viewWidth() / 2) / scale();
  const anchorY = state.centerY + (y - viewHeight() / 2) / scale();
  state.zoom = next; state.centerX = anchorX - (x - viewWidth() / 2) / scale();
  state.centerY = Math.max(0, Math.min(1, anchorY - (y - viewHeight() / 2) / scale()));
  viewChanged();
}
document.getElementById("zoom-in").onclick = () => zoom(1);
document.getElementById("zoom-out").onclick = () => zoom(-1);
document.getElementById("undo").onclick = () => { state.points.pop(); state.pointer = null;
  updateControls(); requestPaint(false, true); };
document.getElementById("clear").onclick = () => { state.points = []; state.pointer = null;
  updateControls(); requestPaint(false, true); };
function cancelInFlight() {
  for (const image of state.inFlight.values()) {
    image.onload = null; image.onerror = null; image.removeAttribute("src");
  }
  state.inFlight.clear();
}
function stopRequests() {
  state.closed = true; state.queue = []; clearTimeout(networkTimer);
  clearTimeout(loadingTimer); cancelInFlight();
  document.getElementById("loading").hidden = true;
}
document.getElementById("cancel").onclick = async () => {
  await fetch(`/cancel?token=${encodeURIComponent(token)}`, {method: "POST"});
  stopRequests(); window.close();
};
document.getElementById("use").onclick = async () => {
  let points = state.points;
  if (state.mode === "RECTANGLE") { const [a, b] = points;
    points = [[a[0], a[1]], [b[0], a[1]], [b[0], b[1]], [a[0], b[1]]]; }
  const ring = [...points, points[0]];
  const response = await fetch(`/result?token=${encodeURIComponent(token)}`, {method: "POST",
    headers: {"Content-Type": "application/json"}, body: JSON.stringify({type: "Polygon", coordinates: [ring]})});
  const result = await response.json();
  if (result.ok) { stopRequests(); document.getElementById("status").textContent = "Area sent to Blender. You can close this tab.";
    document.getElementById("use").disabled = true; setTimeout(() => window.close(), 600); }
  else document.getElementById("status").textContent = result.error;
};
fetch(`/config?token=${encodeURIComponent(token)}`).then(response => response.json()).then(config => {
  state.mode = config.mode; state.layers = config.layers;
  state.activeLayer = state.layers.find(layer => layer.id === config.default_layer);
  const selector = document.getElementById("base-layer");
  for (const layer of state.layers) {
    const option = document.createElement("option"); option.value = layer.id;
    option.textContent = layer.name; option.selected = layer.id === state.activeLayer.id;
    selector.appendChild(option);
  }
  selector.onchange = () => {
    // A stalled provider must not occupy all slots after switching backgrounds.
    cancelInFlight();
    state.activeLayer = state.layers.find(layer => layer.id === selector.value);
    state.zoom = Math.min(state.zoom, state.activeLayer.max_zoom);
    updateAttribution(); viewChanged("immediate");
  };
  updateAttribution();
  const bounds = config.bounds;
  if (bounds) {
    state.centerX = lonToWorld((bounds.west + bounds.east) / 2);
    state.centerY = latToWorld((bounds.south + bounds.north) / 2);
    const span = Math.max(bounds.east - bounds.west, bounds.north - bounds.south);
    state.zoom = Math.max(MIN_ZOOM, Math.min(state.activeLayer.max_zoom,
      Math.floor(Math.log2(300 / Math.max(span, 0.001)))));
  }
  document.getElementById("help").textContent = state.mode === "RECTANGLE"
    ? "Drag to draw a rectangle. Hold Shift and drag to pan; use the wheel to zoom."
    : "Click to add polygon vertices. Use Undo for the last point; hold Shift and drag to pan.";
  updateControls(); viewChanged("immediate");
}).catch(() => { document.getElementById("status").textContent = "Cannot connect to Blender."; });
function updateAttribution() {
  const attribution = document.getElementById("attribution");
  attribution.textContent = state.activeLayer.attribution;
  attribution.href = state.activeLayer.attribution_url;
}
addEventListener("resize", resize); resize();

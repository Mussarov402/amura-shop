// Scanner lifecycle regression tests for both shipped HTML pages, with real bundled ZXing.
// Run: node --test tests/test_scanner_camera.cjs (no npm dependencies).
const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const vm = require('node:vm');
const { test } = require('node:test');

const root = path.resolve(__dirname, '..');
const vendor = fs.readFileSync(path.join(root, 'vendor/zxing.min.js'), 'utf8');
const BARCODE = '8801234567890';
const item = { barcode: BARCODE };
const flush = () => new Promise(resolve => setImmediate(resolve));
function deferred() {
  let resolve, reject;
  const promise = new Promise((a, b) => { resolve = a; reject = b; });
  return { promise, resolve, reject };
}
function camera({ delayedPlayback = false, code = null } = {}) {
  const tracks = Array.from({ length: 2 }, () => ({
    readyState: 'live', stop() { this.readyState = 'ended'; },
  }));
  return { tracks, delayedPlayback, code, getTracks: () => tracks, getVideoTracks: () => tracks };
}
const ended = s => assert.ok(s.tracks.every(t => t.readyState === 'ended'), 'all camera tracks must stop');
const live = s => assert.ok(s.tracks.every(t => t.readyState === 'live'), 'new session must keep its camera');

function harness(file, native = false) {
  const source = fs.readFileSync(path.join(root, file), 'utf8');
  const from = source.indexOf('/* ===== Сканер штрихкода в поиске');
  const to = source.indexOf('\n})();', from);
  assert.ok(from >= 0 && to > from, 'scanner script not found');
  const requests = [], detections = [], opened = [], videos = [], timers = new Map();
  let box, now = 0, nextTimer = 0, decodes = 0;
  const documentEvents = new Map(), windowEvents = new Map();
  class Video {
    constructor(owner) {
      this.owner = owner;
      this.srcObject = null;
      this.events = new Map();
      this.pendingPlay = deferred();
      videos.push(this);
    }
    cloneNode() { return new Video(this.owner); }
    replaceWith(v) { this.owner.video = v; }
    setAttribute() {}
    removeAttribute() {}
    addEventListener(name, fn) {
      if (!this.events.has(name)) this.events.set(name, new Set());
      this.events.get(name).add(fn);
    }
    removeEventListener(name, fn) { this.events.get(name)?.delete(fn); }
    play() {
      if (!this.srcObject?.delayedPlayback) this.finishPlay();
      return this.pendingPlay.promise;
    }
    finishPlay() {
      this.currentTime = 1; this.paused = false; this.readyState = 4;
      for (const fn of this.events.get('playing') || []) fn();
      this.pendingPlay.resolve();
    }
  }
  function newBox() {
    const classes = new Set();
    const controls = {
      '.scan-x': {}, '.scan-m': {}, '.scan-again': {},
      '.scan-in': { querySelector: () => ({ value: BARCODE }) },
    };
    const b = {
      classList: { add: (...xs) => xs.forEach(x => classes.add(x)), remove: (...xs) => xs.forEach(x => classes.delete(x)), contains: x => classes.has(x) },
      setAttribute() {},
      remove() { if (box === this) box = null; },
      querySelector(sel) { return sel === 'video' ? this.video : controls[sel]; },
    };
    b.video = new Video(b);
    return b;
  }
  const btn = {}, q = { blur() {} };
  const ctx = vm.createContext({
    console, HTMLVideoElement: Video,
    navigator: { mediaDevices: { getUserMedia() { const d = deferred(); requests.push(d); return d.promise; } } },
    matchMedia: () => ({ matches: true }),
    document: {
      body: { appendChild: b => { box = b; } },
      createElement: tag => { assert.equal(tag, 'div'); return newBox(); },
      addEventListener: (name, fn) => documentEvents.set(name, fn),
      removeEventListener: name => documentEvents.delete(name),
    },
    addEventListener: (name, fn) => windowEvents.set(name, fn),
    $: sel => sel === '#qcam' ? btn : q,
    esc: String, codeKey: String, exactItem: () => null, ALL: [item],
    openProduct: result => opened.push(result),
    setTimeout(fn, delay = 0) { const id = ++nextTimer; timers.set(id, { fn, at: now + Math.max(1, delay) }); return id; },
    clearTimeout(id) { timers.delete(id); },
  });
  ctx.window = ctx;
  vm.runInContext(vendor, ctx, { filename: 'vendor/zxing.min.js' });
  // Use the actual ZXing acquisition, attach, playback and reset implementation.
  // Only replace optical decoding, so no real camera or image fixture is needed.
  ctx.ZXing.BrowserMultiFormatReader.prototype.decode = function(v) {
    decodes++;
    if (v.srcObject?.code) return { getText: () => v.srcObject.code };
    throw new ctx.ZXing.NotFoundException();
  };
  if (native) ctx.BarcodeDetector = class {
    static async getSupportedFormats() { return ['ean_13', 'qr_code']; }
    detect() { const d = deferred(); detections.push(d); return d.promise; }
  };
  vm.runInContext(source.slice(from, to + '\n})();'.length), ctx, { filename: file });
  return {
    requests, detections, opened, videos,
    get box() { return box; }, get decodes() { return decodes; },
    async open() { btn.onclick({ preventDefault() {}, stopPropagation() {} }); await flush(); },
    close() { box.querySelector('.scan-x').onclick(); },
    escape() { documentEvents.get('keydown')({ key: 'Escape' }); },
    hide() { windowEvents.get('pagehide')(); },
    background() { ctx.document.hidden = true; documentEvents.get('visibilitychange')(); },
    async retry() { box.querySelector('.scan-again').onclick(); await flush(); },
    manual(value) {
      box.querySelector('.scan-in').onsubmit({ preventDefault() {}, target: { querySelector: () => ({ value }) } });
    },
    async grant(i, s) { requests[i].resolve(s); await flush(); },
    async deny(i) { requests[i].reject(Object.assign(new Error('permission denied'), { name: 'NotAllowedError' })); await flush(); },
    async advance(ms) {
      const target = now + ms;
      for (;;) {
        const next = [...timers].filter(([, t]) => t.at <= target).sort((a, b) => a[1].at - b[1].at)[0];
        if (!next) break;
        const [id, t] = next; timers.delete(id); now = t.at; t.fn(); await flush();
      }
      now = target;
    },
  };
}

for (const file of ['index.html', 'opt/index.html']) {
  test(file + ': ZXing permission granted after close stops every track', async () => {
    const h = harness(file);
    await h.open();
    const old = h.box.video, s = camera();
    assert.equal(h.requests.length, 1);
    h.close();
    await h.grant(0, s);
    ended(s);
    assert.equal(old.srcObject, null);
    assert.equal(h.decodes, 0);
    assert.equal(h.box, null);
  });

  test(file + ': reopening while old permission is pending isolates both streams', async () => {
    const h = harness(file), old = camera({ code: BARCODE }), current = camera();
    await h.open();
    const oldVideo = h.box.video;
    h.close();
    await h.open();
    const currentVideo = h.box.video;
    await h.grant(1, current);
    await h.grant(0, old);
    await h.advance(200);
    ended(old); live(current);
    assert.equal(oldVideo.srcObject, null);
    assert.equal(h.box.video, currentVideo);
    assert.equal(currentVideo.srcObject, current);
    assert.equal(h.opened.length, 0);
    h.close(); ended(current);
  });

  test(file + ': stale permission denial cannot close or show an error in the new scanner', async () => {
    const h = harness(file), current = camera();
    await h.open(); h.close(); await h.open();
    await h.grant(1, current);
    const b = h.box, message = b.querySelector('.scan-m').innerHTML;
    await h.deny(0);
    assert.equal(h.box, b);
    assert.equal(b.querySelector('.scan-m').innerHTML, message);
    assert.equal(b.classList.contains('off'), false);
    live(current); h.close(); ended(current);
  });

  test(file + ': closing during ZXing video playback setup releases the stream immediately', async () => {
    const h = harness(file), old = camera({ delayedPlayback: true }), current = camera();
    await h.open(); await h.grant(0, old);
    const oldVideo = h.box.video;
    assert.equal(oldVideo.srcObject, old);
    h.close(); ended(old);
    await h.open(); await h.grant(1, current);
    const currentVideo = h.box.video;
    // Simulate the old video starting after reset(), while the new video is active.
    oldVideo.finishPlay(); await flush(); await h.advance(200);
    assert.equal(oldVideo.srcObject, null);
    assert.equal(currentVideo.srcObject, current);
    assert.equal(h.opened.length, 0);
    live(current); h.close(); ended(current);
  });

  test(file + ': manual miss and retry in the same modal cancel old permission', async () => {
    const h = harness(file), old = camera(), current = camera();
    await h.open();
    const oldVideo = h.box.video;
    h.manual('0000000000000');
    assert.equal(h.box.classList.contains('off'), true);
    await h.retry();
    const currentVideo = h.box.video;
    await h.grant(1, current); await h.grant(0, old);
    assert.notEqual(currentVideo, oldVideo);
    ended(old); live(current);
    assert.equal(oldVideo.srcObject, null);
    assert.equal(currentVideo.srcObject, current);
    h.close(); ended(current);
  });

  test(file + ': close during the success timer and scan the same barcode again', async () => {
    const h = harness(file), old = camera({ code: BARCODE }), current = camera();
    await h.open(); await h.grant(0, old);
    assert.equal(h.box.classList.contains('ok'), true);
    h.close(); ended(old);
    await h.open(); await h.grant(1, current);
    await h.advance(150);
    assert.equal(h.opened.length, 0);
    live(current);
    // Close/reopen and detect the same code immediately (not blocked by old debounce).
    h.close(); ended(current);
    const again = camera({ code: BARCODE });
    await h.open(); await h.grant(2, again); await h.advance(120);
    assert.deepEqual(h.opened, [item]);
    assert.equal(h.box, null); ended(again);
  });

  test(file + ': denial retains manual barcode lookup', async () => {
    const h = harness(file);
    await h.open(); await h.deny(0);
    assert.match(h.box.querySelector('.scan-m').innerHTML, /Разрешите доступ к камере/);
    h.manual(BARCODE);
    assert.deepEqual(h.opened, [item]);
    assert.equal(h.box, null);
  });

  for (const method of ['escape', 'hide', 'background']) {
    test(file + ': ' + method + ' releases an active ZXing camera', async () => {
      const h = harness(file), s = camera();
      await h.open(); await h.grant(0, s);
      h[method]();
      ended(s); assert.equal(h.box, null);
    });
  }

  test(file + ': native detector ignores stale permission after reopening', async () => {
    const h = harness(file, true), old = camera(), current = camera();
    await h.open(); h.close(); await h.open();
    await h.grant(1, current); await h.grant(0, old);
    ended(old); live(current);
    assert.equal(h.box.video.srcObject, current);
    h.close(); ended(current);
  });

  test(file + ': native detector ignores stale in-flight recognition', async () => {
    const h = harness(file, true), old = camera(), current = camera();
    await h.open(); await h.grant(0, old);
    assert.equal(h.detections.length, 1);
    h.close(); ended(old);
    await h.open(); await h.grant(1, current);
    h.detections[0].resolve([{ rawValue: BARCODE }]); await flush();
    await h.advance(200);
    assert.equal(h.opened.length, 0); live(current);
    h.detections[1].resolve([{ rawValue: BARCODE }]); await flush(); await h.advance(120);
    assert.deepEqual(h.opened, [item]); ended(current);
    assert.equal(h.box, null);
  });
}

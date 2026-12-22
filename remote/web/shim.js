// UnderCover Remote: the tunnel shim, loaded first in the sealed frame (before any page script).
//
// The sealed frame is <iframe sandbox="allow-scripts allow-forms allow-downloads" srcdoc="..."> with an opaque origin
// and connect-src 'none', so the page has no network for data. This shim gives the page back fetch, XMLHttpRequest,
// EventSource, audio and image sources, theme sheets, downloads and localStorage by sending everything over one
// MessagePort to the shell (the parent page), which maps it onto the encrypted tunnel to the PC. It also keeps the
// frame from leaving.
//
// The frame's head, as the shell writes it: the CSP meta, <base href="/v/<hash>/">, <meta name="uc-seed"
// content="{JSON}">, this script, then the page's own head. The seed is {"store": {key: string}, "client", "person",
// "owner", "version"}; the shim reads it synchronously (the page reads localStorage while it loads), fills its
// in-memory localStorage from store (strings only, 256 KB at most, never evaluated or used as HTML) and removes the meta.
//
// The port protocol (both sides follow it):
// - Handover: the shell posts the port once: frame.contentWindow.postMessage({t:"uc-port"}, "*", [port]). The shim
//   takes the first such message from its parent that carries a port, then ignores every window message.
// - Shell to frame, first: {t:"hello", client, person, owner, store, version}. Its store seeds localStorage only when
//   the page had no uc-seed meta. Until the hello, everything the frame sends waits in a queue.
// - A request, frame to shell: {t:"req", id, m, p, h, n}: id counts up from 1; m is GET/POST/PUT/DELETE/PATCH/HEAD;
//   p is the path and query (always starting "/"); h holds lower-case headers (content-type, range, if-none-match,
//   x-filename, x-name only; an EventSource adds accept); n is the body length in bytes. If n > 0, the body follows as
//   {t:"body", id, b} (an ArrayBuffer, at most 65,536 bytes) and then {t:"end", id}. The shim never sends more body
//   than it has been granted: 1 MiB up front, plus each {t:"credit", id, n} from the shell. Upload progress counts
//   the bytes the shell has granted credit for (the bytes the PC accepted).
// - A static request, for a path inside the frame's version folder: {t:"static", id, p}. A "/static/..." path is the
//   same file in the version folder.
// - The answer, shell to frame: {t:"res", id, s, h}, then {t:"body", id, b} any number of times, then {t:"end", id};
//   or {t:"err", id, msg} at any point (a network failure). The shim sends {t:"credit", id, n} for answer bytes the
//   page has consumed.
// - Cancel, either way: {t:"cancel", id}.
// - Pushed status, shell to frame: {t:"state", status, jobs, fresh, ask}. For fresh ms after one (10 s if it has no
//   fresh; 0 drops it), a GET of exactly /api/status or /api/jobs is answered from it with no traffic. A part that is
//   undefined isn't known: while the state is fresh, that GET reaches the PC once and its answer is given again until
//   the part is named in ask (the PC's "it changed, too large to push"), which lets one more through: at most one
//   every ASK_FLOOR (15 s) a part, counted from that part's last fetch; an ask sooner is put off to then, never dropped
//   (the page is given the last answer meanwhile). Nothing else polls while the state is fresh: the PC says when
//   something changed. The seed's "polls" may set "ask" too.
// - Polls: without a fresh pushed state, those two GETs still reach the PC only now and then (every relay message
//   counts against the account's day): /api/jobs every POLL_JOBS_BUSY while the last answer shows a job running or
//   queued and every POLL_JOBS_IDLE otherwise, /api/status every POLL_STATUS, and never while the page is hidden
//   (unless nothing is kept yet). In between, the last answer is given again at once. Both go in the same tick when
//   both are due. A request that changes something (POST, PUT, DELETE, PATCH) lets the next of each through at once.
//   The seed may set the intervals: "polls": {"jobs_busy": ms, "jobs_idle": ms, "status": ms, "feed": ms}.
// - An EventSource waits at least "feed" (3 s) before it connects again, whatever the stream's retry says, twice as
//   long for each stream in a row that ended within 10 s; after 5 of those it is closed for good.
// - Storage, frame to shell: {t:"store", data:{all localStorage keys: values}}, 500 ms after the last change.
// - Leaving, frame to shell: {t:"open", url} for a link or a new window the page would have opened. The shell
//   decides; the frame itself never navigates.
"use strict";
(function () {
  const W = window, D = document;
  // WebRTC is outside every policy the frame has (connect-src doesn't govern it; Chrome doesn't enforce webrtc
  // 'block'): its constructors go before any page script runs, and the frame can make no other window to find them
  // in (the maintainers' notes, CounterIntelligence, CI-107)
  for (const k of Object.getOwnPropertyNames(W)) {
    if (!/^(webkit)?RTC/.test(k)) continue;
    try { delete W[k]; } catch (e) { /* kept below */ }
    if (k in W) try { Object.defineProperty(W, k, { value: undefined, writable: false, configurable: false }); } catch (e) { /* none left to try */ }
  }
  // ---- markup cleaning begins (the one place the shim touches HTML text; tests/smoke.py reads it apart)
  // Resource hints are outside it too: a <link rel=preconnect> (or dns-prefetch) reaches its host whatever the policy
  // says. The page puts HTML text into itself only with innerHTML and insertAdjacentHTML (tests/smoke.py checks that);
  // both are parsed once, into a detached copy of the context element (same document, same name: the same parse), every
  // <link> whose rel isn't one the page uses (stylesheet, icon), every frame, object or embed (a nested document the shim
  // isn't in, and a connection before frame-src refuses it) and every <meta http-equiv> (a refresh leaves the page) is
  // taken out of that tree, and the nodes are moved in. Text is never written back and parsed twice. Every other way to
  // parse HTML text, and shadow roots, throw here (the maintainers' notes, CounterIntelligence, CI-107). Text that names
  // none of those elements (in any case) passes as before.
  (function () {
    const KEEP = new Set(["stylesheet", "icon"]);
    const RISKY = /<(link|i?frame|object|embed|meta)/i;   // text that could make one of them (a tag name is never an entity)
    const GONE = "iframe, frame, frameset, object, embed, meta[http-equiv]";
    const own = (o, k) => o && Object.getOwnPropertyDescriptor(o, k);
    const inner = own(Element.prototype, "innerHTML"), adjacent = own(Element.prototype, "insertAdjacentHTML").value;
    function scrub(root) {   // root: a detached element or fragment, never the live page
      for (const l of root.querySelectorAll("link")) {
        const rel = (l.getAttribute("rel") || "").toLowerCase().split(/[\t\n\f\r ]+/).filter(Boolean);
        if (!rel.length || !rel.every(r => KEEP.has(r))) l.remove();
      }
      for (const e of root.querySelectorAll(GONE)) e.remove();
      for (const e of root.querySelectorAll("*")) {
        if (e.content instanceof DocumentFragment) scrub(e.content);   // a template's contents
        if (e.shadowRoot) scrub(e.shadowRoot);
      }
    }
    function parsed(ctx, text) {   // the nodes the text makes in ctx, cleaned, as a fragment
      const copy = ctx.cloneNode(false);
      inner.set.call(copy, text);
      const from = copy instanceof HTMLTemplateElement ? copy.content : copy;   // (a template's text becomes its contents)
      scrub(from);
      holdLinks(from);   // (and a link to another site never goes in with its address live)
      const frag = D.createDocumentFragment();
      frag.append(...from.childNodes);
      return frag;
    }
    Object.defineProperty(Element.prototype, "innerHTML", Object.assign({}, inner, { set(v) {
      const s = String(v);
      if (!RISKY.test(s)) return inner.set.call(this, s);
      const frag = parsed(this, s);
      if (this instanceof HTMLTemplateElement) this.content.replaceChildren(frag); else this.replaceChildren(frag);
    } }));
    Object.defineProperty(Element.prototype, "insertAdjacentHTML", { value: function (where, v) {
      const s = String(v), w = String(where).toLowerCase();
      const out = w === "beforebegin" || w === "afterend";
      if (!RISKY.test(s) || !["beforebegin", "afterbegin", "beforeend", "afterend"].includes(w) || (out && (!this.parentNode || this.parentNode.nodeType === 9))) {
        return adjacent.call(this, where, s);   // (as before: nothing risky, or the browser's own error)
      }
      let ctx = out ? this.parentNode : this;   // (a fragment's child, or the html element: parsed under a body, as the browser does)
      if (!(ctx instanceof Element) || (ctx.localName === "html" && ctx.namespaceURI === "http://www.w3.org/1999/xhtml")) ctx = this.ownerDocument.createElement("body");
      const frag = parsed(ctx, s);
      if (w === "beforebegin") this.before(frag); else if (w === "afterbegin") this.prepend(frag);
      else if (w === "beforeend") this.append(frag); else this.after(frag);
    }, writable: true, configurable: true });
    const refuse = (o, k, how) => {
      const d = own(o, k);
      if (!d) return;
      const no = function () { throw new DOMException(`${k} isn't available in the sealed frame.`, "NotSupportedError"); };
      Object.defineProperty(o, k, Object.assign({}, d, how === "set" ? { set: no } : { value: no }));
    };
    refuse(Element.prototype, "outerHTML", "set");
    refuse(Element.prototype, "setHTMLUnsafe");
    refuse(Element.prototype, "attachShadow");
    if (W.ShadowRoot) { refuse(ShadowRoot.prototype, "innerHTML", "set"); refuse(ShadowRoot.prototype, "setHTMLUnsafe"); }
    refuse(Range.prototype, "createContextualFragment");
    refuse(Document.prototype, "write");
    refuse(Document.prototype, "writeln");
    refuse(Document.prototype, "execCommand");
    refuse(DOMParser.prototype, "parseFromString");
    refuse(Document, "parseHTMLUnsafe");
  })();
  // ---- markup cleaning ends
  const CHUNK = 65536, FIRST_GRANT = 1 << 20, STORE_CAP = 256 * 1024, BLOB_CAP = 200 * 1024 * 1024;
  const BODY_CAP = 2 * 1024 * 1024 * 1024, XHR_CAP = 256 * 1024 * 1024, ES_CAP = 4 * 1024 * 1024, CSS_CAP = 2 * 1024 * 1024;
  const SEED_CAP = 1024 * 1024, STATE_FRESH = 10000, STATE_MAX = 3615000;
  const ES_FLOOR = 3000, ES_SHORT = 10000, ES_QUICK = 5;   // an EventSource waits at least 3 s; 5 streams under 10 s in a row end it
  const POLL_JOBS_BUSY = 15000, POLL_JOBS_IDLE = 60000, POLL_STATUS = 60000;   // ms between polls that reach the PC
  const POLL_FLOOR = 50, POLL_CEILING = 3600000, POLL_CAP = 4 * 1024 * 1024;   // a seed's intervals are held inside these
  const ASK_FLOOR = 15000;   // a pushed part named in ask reaches the PC at most this often (the maintainers' notes, CounterIntelligence, CI-115)
  const WRITES = new Set(["POST", "PUT", "DELETE", "PATCH"]);
  const METHODS = new Set(["GET", "POST", "PUT", "DELETE", "PATCH", "HEAD"]);
  const PASS = new Set(["content-type", "range", "if-none-match", "x-filename", "x-name"]);
  const MEDIA_TYPES = new Set(["audio/mpeg", "audio/mp3", "audio/wav", "audio/wave", "audio/x-wav", "audio/flac", "audio/x-flac",
    "audio/ogg", "audio/opus", "audio/mp4", "audio/aac", "audio/webm", "image/png", "image/jpeg", "image/gif", "image/webp",
    "image/svg+xml", "image/x-icon", "image/vnd.microsoft.icon"]);
  const BASE = new URL(D.baseURI);
  const DIR = BASE.pathname.replace(/[^/]*$/, "");   // the version folder, "/v/<hash>/"
  const enc = new TextEncoder();

  // ------------------------------------------------------------ storage: in memory, seeded by the shell, saved by it
  class MemoryStorage {
    constructor(onChange) { this._m = new Map(); this._size = 0; this._on = onChange; }
    get length() { return this._m.size; }
    key(i) { const k = [...this._m.keys()][i >>> 0]; return k === undefined ? null : k; }
    getItem(k) { const v = this._m.get(String(k)); return v === undefined ? null : v; }
    _put(k, v) {   // -> false when it doesn't fit
      const old = this._m.get(k), grow = 2 * (k.length + v.length - (old === undefined ? 0 : k.length + old.length));   // bytes, as the shell's store counts them
      if (this._size + grow > STORE_CAP) return false;
      this._m.set(k, v); this._size += grow;
      return true;
    }
    setItem(k, v) {
      k = String(k); v = String(v);
      const old = this._m.get(k);
      if (!this._put(k, v)) throw new DOMException("UnderCover Remote keeps at most 256 KB here", "QuotaExceededError");
      if (old !== v && this._on) this._on();
    }
    removeItem(k) {
      k = String(k);
      const old = this._m.get(k);
      if (old === undefined) return;
      this._m.delete(k); this._size -= k.length + old.length;
      if (this._on) this._on();
    }
    clear() { const had = this._m.size; this._m.clear(); this._size = 0; if (had && this._on) this._on(); }
  }
  let storeTimer = 0;
  const local = new MemoryStorage(() => {
    clearTimeout(storeTimer);
    storeTimer = setTimeout(() => {
      const data = {};
      for (const [k, v] of local._m) data[k] = v;
      post({ t: "store", data });
    }, 500);
  });
  const session = new MemoryStorage(null);
  function seed(store) {
    if (!store || typeof store !== "object" || Array.isArray(store)) return;
    let i = 0;
    for (const k of Object.keys(store)) {
      if (++i > 10000) break;
      if (typeof store[k] === "string") local._put(k, store[k]);   // what doesn't fit is dropped
    }
  }
  const every = { jobs_busy: POLL_JOBS_BUSY, jobs_idle: POLL_JOBS_IDLE, status: POLL_STATUS, feed: ES_FLOOR, ask: ASK_FLOOR };
  function pollTimes(o) {
    if (!o || typeof o !== "object") return;
    for (const k of Object.keys(every)) {
      const v = o[k];
      if (typeof v === "number" && Number.isFinite(v)) every[k] = Math.min(POLL_CEILING, Math.max(POLL_FLOOR, Math.round(v)));
    }
  }
  let seeded = false;
  const seedMeta = D.querySelector('meta[name="uc-seed"]');
  if (seedMeta) {
    const text = seedMeta.getAttribute("content") || "";
    seedMeta.remove();
    seeded = true;
    if (text.length <= SEED_CAP) {
      let s = null;
      try { s = JSON.parse(text); } catch (e) { s = null; }
      if (s && typeof s === "object") { seed(s.store); pollTimes(s.polls); }
    }
  }
  Object.defineProperty(W, "localStorage", { configurable: true, enumerable: true, get: () => local });
  Object.defineProperty(W, "sessionStorage", { configurable: true, enumerable: true, get: () => session });

  // ------------------------------------------------------------ the port
  let port = null, ready = false, state = null, nextId = 1;
  const queue = [], calls = new Map();

  function post(msg, transfer) {
    if (ready) port.postMessage(msg, transfer || []);
    else queue.push([msg, transfer || []]);
  }

  function onWindow(e) {
    const d = e.data;
    if (e.source !== W.parent || !d || typeof d !== "object" || d.t !== "uc-port" || !e.ports || !e.ports[0]) return;
    e.stopImmediatePropagation();
    W.removeEventListener("message", onWindow, true);
    port = e.ports[0];
    port.onmessage = onPort;
  }
  W.addEventListener("message", onWindow, true);

  const isInt = v => Number.isSafeInteger(v) && v > 0;

  function onPort(e) {
    const d = e.data;
    if (!d || typeof d !== "object") return;
    if (d.t === "hello") {
      if (ready) return;
      if (!seeded) seed(d.store);
      seeded = ready = true;
      for (const [m, tr] of queue.splice(0)) port.postMessage(m, tr);
      return;
    }
    if (d.t === "state") {
      const fresh = typeof d.fresh === "number" && Number.isFinite(d.fresh) ? Math.min(Math.max(d.fresh, 0), STATE_MAX) : STATE_FRESH;
      state = fresh > 0 ? { status: d.status, jobs: d.jobs, at: Date.now(), fresh } : null;
      if (Array.isArray(d.ask)) for (const k of d.ask) if (ASK.has(k)) polls.get(ASK.get(k)).asked = true;
      return;
    }
    if (!isInt(d.id)) return;
    const c = calls.get(d.id);
    if (!c) return;
    if (d.t === "credit") {
      if (!isInt(d.n)) return;
      c.limit += d.n;
      c.accepted = Math.min(c.n, c.accepted + d.n);
      if (c.cb.progress) c.cb.progress(c.accepted, c.n);
      pump(c);
    } else if (d.t === "res") {
      if (c.gotRes || !Number.isInteger(d.s) || d.s < 100 || d.s > 599) return fail(c, "a bad answer", true);
      c.gotRes = true;
      c.cb.res(d.s, cleanHeaders(d.h));
    } else if (d.t === "body") {
      if (!c.gotRes || !(d.b instanceof ArrayBuffer)) return fail(c, "a bad answer", true);
      if (d.b.byteLength) c.cb.body(new Uint8Array(d.b));
    } else if (d.t === "end") {
      if (!c.gotRes) return fail(c, "a bad answer", true);
      finish(c);
      c.cb.end();
    } else if (d.t === "err" || d.t === "cancel") {
      fail(c, typeof d.msg === "string" ? d.msg.slice(0, 200) : d.t === "cancel" ? "cancelled" : "network error", false);
    }
  }

  function cleanHeaders(h) {
    const out = {};
    if (!h || typeof h !== "object") return out;
    let i = 0;
    for (const k of Object.keys(h)) {
      if (++i > 100) break;
      const v = h[k];
      if (typeof v === "string" && k.length <= 200 && v.length <= 8192) out[k.toLowerCase()] = v;
    }
    return out;
  }

  // ------------------------------------------------------------ where a URL goes
  // a URL the page names, with "/static/..." moved into the version folder (the page and the PC still say /static/)
  function resolve(url) {
    let u;
    try { u = new URL(String(url), D.baseURI); } catch (e) { return null; }
    if (u.origin === BASE.origin && u.pathname.startsWith("/static/")) u = new URL(DIR + u.pathname.slice(8) + u.search + u.hash, BASE);
    return u;
  }
  // -> {p, abs, stat, url} for a URL the tunnel carries (static: inside the version folder), or null
  function where(url) {
    const u = resolve(url);
    if (!u || u.origin !== BASE.origin) return null;
    return { p: u.pathname + u.search, abs: u.href, stat: u.pathname.startsWith(DIR), url: u };
  }
  const tunneled = url => { const w = where(url); return w && !w.stat ? w : null; };
  const mapped = url => { const u = resolve(url); return u ? u.href : String(url); };   // the URL to hand the browser

  // ------------------------------------------------------------ requests
  function finish(c) { c.done = true; calls.delete(c.id); }
  function fail(c, msg, tell) { if (c.done) return; finish(c); if (tell && !c.local) post({ t: "cancel", id: c.id }); c.cb.err(msg); }
  function cancel(c) { if (c.done) return; finish(c); if (!c.local) post({ t: "cancel", id: c.id }); }
  function credit(c, n) { if (!c.done && !c.local && n > 0) post({ t: "credit", id: c.id, n }); }

  // start(spec, cb): spec {m, p, h, stat, src (Uint8Array | Blob | null)}; cb {res(s, h), body(u8), end(), err(msg), progress?}
  function start(spec, cb) {
    const id = nextId++;
    if (!spec.stat && WRITES.has(spec.m)) {   // the page changes something: its next polls must see it
      stale();
      const res = cb.res, err = cb.err;   // and again when the PC has answered, before the page hears it
      cb = Object.assign({}, cb, { res(st, h) { stale(); res(st, h); }, err(msg) { stale(); err(msg); } });
    }
    const src = spec.src || null, n = src ? (src instanceof Blob ? src.size : src.byteLength) : 0;
    const c = { id, cb, n, src, sent: 0, limit: FIRST_GRANT, accepted: 0, reading: false, done: false, gotRes: false, local: false };
    calls.set(id, c);
    if (spec.m === "GET" && !spec.stat && !spec.raw && polls.has(spec.p)) {
      c.local = true;
      const s = pushed() ? (spec.p === "/api/status" ? state.status : state.jobs) : undefined;
      if (s !== undefined) {   // answered from the pushed state, with no traffic
        let text;
        try { text = JSON.stringify(s); } catch (e) { text = "null"; }
        answer(c, 200, { "content-type": "application/json" }, enc.encode(text));
      } else poll(spec.p, c);
      return c;
    }
    if (spec.stat) post({ t: "static", id, p: spec.p });
    else post({ t: "req", id, m: spec.m, p: spec.p, h: spec.h || {}, n });
    pump(c);
    return c;
  }

  // an answer the shim already has, given as if it came
  function answer(c, s, h, bytes) {
    setTimeout(() => {
      if (c.done) return;
      c.gotRes = true;
      c.cb.res(s, Object.assign({}, h));
      if (!c.done && bytes.byteLength) c.cb.body(bytes.slice());
      if (!c.done) { finish(c); c.cb.end(); }
    }, 0);
  }

  // ------------------------------------------------------------ polls: /api/status and /api/jobs, kept and throttled
  const polls = new Map([["/api/status", {}], ["/api/jobs", {}]]);
  const ASK = new Map([["status", "/api/status"], ["jobs", "/api/jobs"]]);   // a pushed part's name -> its poll (never a path built from it)
  const running = j => !!j && typeof j === "object" && !j.final && !["done", "error", "cancelled", "paused", "lost"].includes(j.state);
  function busyIn(bytes) {   // the jobs answer shows one running or queued (jobs.js's isRunning)
    try {
      const v = JSON.parse(new TextDecoder().decode(bytes));
      const list = Array.isArray(v) ? v : v && Array.isArray(v.jobs) ? v.jobs : [];
      return list.some(running);
    } catch (e) { return false; }
  }
  function stale() { for (const q of polls.values()) q.dirty = true; }
  function pushed() { return !!state && Date.now() - state.at < state.fresh; }   // the PC tells us when things change
  function due(p) {
    const q = polls.get(p);
    if (!q.last && !q.at) return true;   // never tried
    if (q.asked) {   // the PC said it changed: once the floor since this part's last fetch is up
      const wait = q.at + every.ask - Date.now();
      if (wait <= 0) return true;
      later(p, wait);
    }
    if (!q.last) return Date.now() - q.at >= every.ask;   // tried, never arrived: once a floor (the maintainers' notes, CounterIntelligence, CI-115)
    if (pushed()) return false;   // (a write of the page's own is pushed within a second: no poll needed for it)
    if (q.dirty) return true;
    if (D.hidden) return false;
    const wait = p === "/api/status" ? every.status : q.busy ? every.jobs_busy : every.jobs_idle;
    return Date.now() - q.at >= wait;
  }
  function go(p) {   // one poll to the PC -> a promise of {s, h, body}
    const q = polls.get(p), at = Date.now(), asked = q.asked;
    q.dirty = q.asked = false; q.at = at;
    const job = collect({ m: "GET", p, h: {}, raw: true }, POLL_CAP).then(r => {
      const last = { s: r.s, h: r.h, body: concat(r.chunks), at };
      const keep = asked && r.s !== 200 && q.last && q.last.s === 200;   // (a good answer isn't replaced by an asked one that failed)
      if (!keep && (!q.last || q.last.at <= at)) { q.last = last; q.busy = p === "/api/jobs" && busyIn(last.body); }
      if (asked && r.s !== 200) q.asked = true;   // (an asked part that didn't come is asked for again, after the floor)
      return last;
    }, e => { if (asked) q.asked = true; throw e; });
    q.job = job;
    const done = () => { if (q.job === job) q.job = null; };
    job.then(done, done);
    return job;
  }
  function later(p, wait) {   // an ask inside the floor: one fetch a part waits for the floor, then goes by itself
    const q = polls.get(p);
    if (q.later) return;
    q.later = setTimeout(() => {
      q.later = null;
      if (!q.asked) return;
      if (q.job) return void q.job.then(() => later(p, 0), () => later(p, 0));
      if (due(p)) go(p).catch(() => {});
    }, Math.max(wait, 0));
  }
  function retry(p) {   // a part that never arrived (it failed, ended or overfilled): the next try waits out the floor, shared
    const q = polls.get(p), wait = q.at + every.ask - Date.now();
    const job = new Promise(r => setTimeout(r, Math.max(wait, 0))).then(() => q.job || go(p));
    q.retry = job;
    const done = () => { if (q.retry === job) q.retry = null; };
    job.then(done, done);
    return job;
  }
  function poll(p, c) {
    const q = polls.get(p);
    let job;
    if (q.job && (!q.dirty || pushed())) job = q.job;   // one is on its way: share it (pushed, one at a time even if asked again)
    else if (q.retry) job = q.retry;
    else if (due(p)) {
      job = go(p);
      if (!pushed()) for (const o of polls.keys()) if (o !== p && !polls.get(o).job && due(o)) go(o).catch(() => {});   // the other, in the same tick
    } else if (!q.last) job = retry(p);
    else job = Promise.resolve(q.last);
    job.then(r => answer(c, r.s, r.h, r.body), e => fail(c, (e && e.message) || "network error", false));
  }

  // send the body as far as the credit allows, 64 KB at a time
  function pump(c) {
    while (!c.done && !c.reading && c.sent < c.n && c.sent < c.limit) {
      const size = Math.min(CHUNK, c.limit - c.sent, c.n - c.sent), at = c.sent;
      if (c.src instanceof Blob) {
        c.reading = true;
        c.src.slice(at, at + size).arrayBuffer().then(ab => {
          c.reading = false;
          if (c.done) return;
          if (ab.byteLength !== size) return fail(c, "the file changed while it was sent", true);
          sent(c, ab);
          pump(c);
        }, () => { c.reading = false; fail(c, "the file could not be read", true); });
        return;
      }
      sent(c, c.src.slice(at, at + size).buffer);
    }
  }
  function sent(c, ab) {
    c.sent += ab.byteLength;
    post({ t: "body", id: c.id, b: ab }, [ab]);
    if (c.sent >= c.n) post({ t: "end", id: c.id });
  }

  // a request's body as bytes or a Blob, with the content type it implies; FormData and streams are refused
  function toBody(b) {
    if (b == null) return { src: null, type: null };
    let r;
    if (typeof b === "string") r = { src: enc.encode(b), type: "text/plain;charset=UTF-8" };
    else if (b instanceof Blob) r = { src: b, type: b.type || null };
    else if (b instanceof ArrayBuffer) r = { src: new Uint8Array(b.slice(0)), type: null };
    else if (ArrayBuffer.isView(b)) r = { src: new Uint8Array(b.buffer, b.byteOffset, b.byteLength).slice(), type: null };
    else if (b instanceof URLSearchParams) r = { src: enc.encode(String(b)), type: "application/x-www-form-urlencoded;charset=UTF-8" };
    else if (b instanceof FormData) throw new TypeError("UnderCover Remote can't send FormData");
    else if (typeof ReadableStream === "function" && b instanceof ReadableStream) throw new TypeError("UnderCover Remote can't send a stream");
    else r = { src: enc.encode(String(b)), type: "text/plain;charset=UTF-8" };
    if ((r.src instanceof Blob ? r.src.size : r.src.byteLength) > BODY_CAP) throw new TypeError("the body is too large");
    return r;
  }

  // the page's headers, lower-case, only the ones that pass
  function passHeaders(entries, type) {
    const h = {};
    for (const [k, v] of entries) {
      const name = String(k).toLowerCase();
      if (PASS.has(name)) h[name] = String(v).slice(0, 8192);
    }
    if (type && !h["content-type"]) h["content-type"] = type;
    return h;
  }

  // the whole answer, capped: {s, h, chunks}
  function collect(spec, cap) {
    return new Promise((ok, no) => {
      let s = 0, h = {}, size = 0;
      const chunks = [];
      const c = start(spec, {
        res(st, hd) { s = st; h = hd; },
        body(u8) {
          size += u8.byteLength;
          if (size > cap) { cancel(c); return no(new TypeError("the file is too large")); }
          chunks.push(u8);
          credit(c, u8.byteLength);
        },
        end() { ok({ s, h, chunks }); },
        err(msg) { no(new TypeError(msg)); },
      });
    });
  }

  // ------------------------------------------------------------ fetch
  const abortError = sig => (sig && sig.reason !== undefined ? sig.reason : new DOMException("The request was aborted.", "AbortError"));

  W.fetch = async function fetch(input, init) {
    init = init || {};
    let url, method = "GET", hdrs = new Headers(), body = null, signal = null;
    if (input instanceof Request) {
      url = input.url; method = input.method; hdrs = new Headers(input.headers); signal = input.signal;
      if (input.body !== null && init.body === undefined) body = await input.blob();
    } else url = String(input);
    if (init.method !== undefined) method = String(init.method).toUpperCase();
    if (init.headers !== undefined) hdrs = new Headers(init.headers);
    if (init.signal !== undefined) signal = init.signal;
    if (init.body != null) body = init.body;
    if (!METHODS.has(method)) throw new TypeError("UnderCover Remote doesn't send " + method);
    if (body != null && (method === "GET" || method === "HEAD")) throw new TypeError("a GET or HEAD request has no body");
    const w = where(url);
    if (!w) throw new TypeError("Failed to fetch: the sealed frame reaches only its own PC");
    if (w.stat && method !== "GET") throw new TypeError("the page's own files are read-only");
    const b = toBody(body);
    if (signal && signal.aborted) throw abortError(signal);
    return new Promise((resolve, reject) => {
      const q = [];
      let wake = null, ended = false, error = null, settled = false, c = null;
      const step = ctl => {   // hand the reader one chunk (and credit it), or the end
        if (q.length) { const u = q.shift(); ctl.enqueue(u); credit(c, u.byteLength); return true; }
        if (error) { ctl.error(error); return true; }
        if (ended) { ctl.close(); return true; }
        return false;
      };
      const stream = new ReadableStream({
        pull(ctl) { if (!step(ctl)) return new Promise(r => { wake = () => { if (step(ctl)) { wake = null; r(); } }; }); },
        cancel() { cancel(c); },
      }, { highWaterMark: 0 });
      const kick = () => { if (wake) wake(); };
      const onAbort = () => {
        const e = abortError(signal);
        cancel(c);
        if (!settled) { settled = true; reject(e); } else { error = e; kick(); }
      };
      const unhook = () => { if (signal) signal.removeEventListener("abort", onAbort); };
      c = start({ m: method, p: w.p, h: passHeaders(hdrs, b.type), stat: w.stat, src: b.src }, {
        res(s, h) {
          if (settled) return;
          settled = true;
          if (s < 200) { cancel(c); unhook(); return reject(new TypeError("Failed to fetch")); }
          const empty = method === "HEAD" || s === 204 || s === 205 || s === 304;
          const headers = new Headers();
          for (const k of Object.keys(h)) { try { headers.append(k, h[k]); } catch (e) { /* a header the browser won't hold */ } }
          resolve(new Response(empty ? null : stream, { status: s, statusText: "", headers }));
        },
        body(u8) { q.push(u8); kick(); },
        end() { ended = true; kick(); unhook(); },
        err(msg) {
          const e = new TypeError("Failed to fetch (" + msg + ")");
          if (!settled) { settled = true; reject(e); } else { error = e; kick(); }
          unhook();
        },
      });
      if (signal) signal.addEventListener("abort", onAbort, { once: true });
    });
  };

  // ------------------------------------------------------------ event handler properties (onload and the like)
  function handlers(proto, names) {
    const store = new WeakMap();
    for (const name of names) {
      Object.defineProperty(proto, "on" + name, {
        configurable: true, enumerable: true,
        get() { const m = store.get(this); return (m && m[name] && m[name].fn) || null; },
        set(fn) {
          let m = store.get(this);
          if (!m) store.set(this, m = {});
          if (m[name]) this.removeEventListener(name, m[name].wrap);
          m[name] = null;
          if (typeof fn === "function") {
            const self = this, wrap = function (e) { return fn.call(self, e); };
            m[name] = { fn, wrap };
            this.addEventListener(name, wrap);
          }
        },
      });
    }
  }
  const progress = (type, loaded, total) => new ProgressEvent(type, { lengthComputable: total > 0, loaded, total });

  // ------------------------------------------------------------ XMLHttpRequest (app.js's upload with progress)
  class XMLHttpRequestUpload extends EventTarget {}
  handlers(XMLHttpRequestUpload.prototype, ["loadstart", "progress", "load", "loadend", "error", "abort", "timeout"]);

  class XMLHttpRequest extends EventTarget {
    constructor() {
      super();
      this.upload = new XMLHttpRequestUpload();
      this.readyState = 0; this.status = 0; this.statusText = ""; this.responseURL = "";
      this.responseType = ""; this.timeout = 0;
      this._h = {}; this._rh = {}; this._chunks = []; this._size = 0; this._c = null; this._resp = null; this._timer = 0; this._sent = false;
    }
    open(method, url, async) {
      if (async === false) throw new DOMException("UnderCover Remote has no synchronous requests", "InvalidAccessError");
      this._abortCall();
      this._m = String(method).toUpperCase();
      if (!METHODS.has(this._m)) throw new DOMException("unknown method", "SyntaxError");
      this._w = where(url);
      this.responseURL = "";
      this._h = {}; this._rh = {}; this._chunks = []; this._size = 0; this._resp = null; this.status = 0; this._sent = false;
      this._state(1);
    }
    setRequestHeader(k, v) {
      if (this.readyState !== 1 || this._sent) throw new DOMException("open() first", "InvalidStateError");
      const name = String(k).toLowerCase();
      if (PASS.has(name)) this._h[name] = String(v).slice(0, 8192);
    }
    overrideMimeType() {}
    getResponseHeader(k) { const v = this._rh[String(k).toLowerCase()]; return this.readyState >= 2 && v !== undefined ? v : null; }
    getAllResponseHeaders() { return this.readyState >= 2 ? Object.keys(this._rh).map(k => k + ": " + this._rh[k] + "\r\n").join("") : ""; }
    get responseText() {
      if (this.responseType !== "" && this.responseType !== "text") throw new DOMException("not a text response", "InvalidStateError");
      return this._text();
    }
    get response() {
      const t = this.responseType;
      if (t === "" || t === "text") return this._text();
      if (this.readyState !== 4 || !this.status) return null;
      if (this._resp === null) {
        if (t === "json") { try { this._resp = JSON.parse(this._text()); } catch (e) { this._resp = null; } }
        else if (t === "blob") this._resp = new Blob(this._chunks, { type: this._rh["content-type"] || "" });
        else if (t === "arraybuffer") this._resp = this._bytes().buffer;
      }
      return this._resp;
    }
    _bytes() { const out = new Uint8Array(this._size); let i = 0; for (const u of this._chunks) { out.set(u, i); i += u.byteLength; } return out; }
    _text() { return this.readyState >= 3 ? new TextDecoder().decode(this._bytes()) : ""; }
    _state(n) { this.readyState = n; this.dispatchEvent(new Event("readystatechange")); }
    send(body) {
      if (this.readyState !== 1 || this._sent) throw new DOMException("open() first", "InvalidStateError");
      if (this._m === "GET" || this._m === "HEAD") body = null;
      const b = toBody(body);   // throws for FormData, which the page never sends
      this._sent = true;
      const h = Object.assign({}, this._h);
      if (b.type && !h["content-type"]) h["content-type"] = b.type;
      const total = b.src ? (b.src instanceof Blob ? b.src.size : b.src.byteLength) : 0;
      this.dispatchEvent(progress("loadstart", 0, 0));
      if (total) this.upload.dispatchEvent(progress("loadstart", 0, total));
      const w = this._w;
      if (!w || (w.stat && this._m !== "GET")) { setTimeout(() => this._error("error", total, false), 0); return; }
      this.responseURL = w.abs;
      this._total = total; this._upDone = !total;
      const upEnd = () => {
        if (this._upDone) return;
        this._upDone = true;
        this.upload.dispatchEvent(progress("progress", total, total));
        this.upload.dispatchEvent(progress("load", total, total));
        this.upload.dispatchEvent(progress("loadend", total, total));
      };
      if (this.timeout > 0) this._timer = setTimeout(() => { this._abortCall(); this._error("timeout", total, this._upDone); }, this.timeout);
      const c = this._c = start({ m: this._m, p: w.p, h, stat: w.stat, src: b.src }, {
        progress: (done, all) => { if (!this._upDone && done < all) this.upload.dispatchEvent(progress("progress", done, all)); },
        res: (s, hd) => { upEnd(); this.status = s; this._rh = hd; this._state(2); },
        body: u8 => {
          this._size += u8.byteLength;
          if (this._size > XHR_CAP) { this._abortCall(); return this._error("error", total, true); }
          this._chunks.push(u8);
          credit(c, u8.byteLength);
          if (this.readyState === 2) this._state(3); else this.dispatchEvent(new Event("readystatechange"));
          this.dispatchEvent(progress("progress", this._size, +this._rh["content-length"] || 0));
        },
        end: () => {
          clearTimeout(this._timer); this._c = null;
          if (this.readyState === 2) this._state(3);
          this._state(4);
          this.dispatchEvent(progress("load", this._size, this._size));
          this.dispatchEvent(progress("loadend", this._size, this._size));
        },
        err: () => { clearTimeout(this._timer); this._c = null; this._error("error", total, this._upDone); },
      });
    }
    _abortCall() { clearTimeout(this._timer); if (this._c) { cancel(this._c); this._c = null; } }
    _error(type, total, upDone) {
      this.status = 0; this._rh = {}; this._chunks = []; this._size = 0;
      this._state(4);
      if (total && !upDone) {
        this.upload.dispatchEvent(progress(type, 0, 0));
        this.upload.dispatchEvent(progress("loadend", 0, 0));
      }
      this.dispatchEvent(progress(type, 0, 0));
      this.dispatchEvent(progress("loadend", 0, 0));
    }
    abort() {
      const busy = this._c !== null;
      this._abortCall();
      if (busy) this._error("abort", this._total, this._upDone);
      this.readyState = 0;
    }
  }
  for (const [k, v] of [["UNSENT", 0], ["OPENED", 1], ["HEADERS_RECEIVED", 2], ["LOADING", 3], ["DONE", 4]]) {
    Object.defineProperty(XMLHttpRequest, k, { value: v }); Object.defineProperty(XMLHttpRequest.prototype, k, { value: v });
  }
  handlers(XMLHttpRequest.prototype, ["readystatechange", "loadstart", "progress", "load", "loadend", "error", "abort", "timeout"]);
  W.XMLHttpRequest = XMLHttpRequest;
  W.XMLHttpRequestUpload = XMLHttpRequestUpload;

  // ------------------------------------------------------------ EventSource (the job feed)
  class EventSource extends EventTarget {
    constructor(url) {
      super();
      const w = where(url);
      this.url = w ? w.abs : String(url);
      this.readyState = 0;
      this._w = w; this._retry = every.feed; this._last = ""; this._c = null; this._timer = 0; this._quick = 0; this._at = 0;
      if (!w || w.stat) { setTimeout(() => { this.readyState = 2; this.dispatchEvent(new Event("error")); }, 0); return; }
      this._connect();
    }
    _connect() {
      this._timer = 0; this._at = Date.now();
      this.readyState = 0;
      let buf = "", data = "", type = "", id = this._last, bad = false;
      const dec = new TextDecoder();
      const line = l => {
        if (l === "") {   // a blank line sends the event
          this._last = id;
          if (data) this.dispatchEvent(new MessageEvent(type || "message", { data: data.slice(0, -1), lastEventId: this._last, origin: BASE.origin }));
          data = ""; type = "";
          return;
        }
        if (l[0] === ":") return;   // a comment
        const i = l.indexOf(":");
        const f = i < 0 ? l : l.slice(0, i);
        let v = i < 0 ? "" : l.slice(i + 1);
        if (v[0] === " ") v = v.slice(1);
        if (f === "data") { data += v + "\n"; if (data.length > ES_CAP) bad = true; }
        else if (f === "event") type = v;
        else if (f === "id") { if (!v.includes("\0")) id = v; }
        else if (f === "retry") { if (/^\d+$/.test(v)) this._retry = Math.min(Math.max(+v, every.feed), 3600000); }
      };
      const feed = text => {
        buf += text;
        let at = 0;
        const m = /\r\n|\r|\n/g;
        for (;;) {
          m.lastIndex = at;
          const r = m.exec(buf);
          if (!r) break;
          if (r[0] === "\r" && r.index === buf.length - 1) break;   // a \r at the end may be half of \r\n
          line(buf.slice(at, r.index));
          at = r.index + r[0].length;
          if (this.readyState === 2 || bad) return;
        }
        buf = buf.slice(at);
        if (buf.length > ES_CAP) bad = true;
      };
      const c = this._c = start({ m: "GET", p: this._w.p, h: { accept: "text/event-stream" } }, {
        res: (s, h) => {
          if (s !== 200 || !/^text\/event-stream\b/i.test(h["content-type"] || "")) {   // not a stream: give up for good
            cancel(c); this._c = null;
            this.readyState = 2;
            this.dispatchEvent(new Event("error"));
            return;
          }
          this.readyState = 1;
          this.dispatchEvent(new Event("open"));
        },
        body: u8 => {
          if (this.readyState === 2) return;
          feed(dec.decode(u8, { stream: true }));
          if (bad) { cancel(c); this._c = null; this.readyState = 2; this.dispatchEvent(new Event("error")); return; }
          credit(c, u8.byteLength);
        },
        end: () => this._lost(),
        err: () => this._lost(),
      });
    }
    _lost() {
      this._c = null;
      if (this.readyState === 2) return;
      this.readyState = 0;
      this.dispatchEvent(new Event("error"));
      if (this.readyState === 2) return;   // the page closed it in onerror
      // every reconnect costs the relay's day: streams that keep ending quickly wait longer each time, and after
      // ES_QUICK of them in a row the feed is closed for good (the page falls back to its job polls)
      this._quick = Date.now() - this._at < ES_SHORT ? this._quick + 1 : 0;
      if (this._quick >= ES_QUICK) { this.close(); this.dispatchEvent(new Event("error")); return; }
      this._timer = setTimeout(() => { if (this.readyState !== 2) this._connect(); }, this._retry * 2 ** this._quick);
    }
    close() {
      this.readyState = 2;
      clearTimeout(this._timer);
      if (this._c) { cancel(this._c); this._c = null; }
    }
  }
  for (const [k, v] of [["CONNECTING", 0], ["OPEN", 1], ["CLOSED", 2]]) {
    Object.defineProperty(EventSource, k, { value: v }); Object.defineProperty(EventSource.prototype, k, { value: v });
  }
  handlers(EventSource.prototype, ["open", "message", "error"]);
  W.EventSource = EventSource;

  // ------------------------------------------------------------ audio and images: whole files, played from blob: URLs
  const cache = new Map();   // path -> {url, size, job}, least recently used first
  let cacheBytes = 0;

  function blobOf(p) {
    const old = cache.get(p);
    if (old) { cache.delete(p); cache.set(p, old); return old.job; }
    const e = { url: null, size: 0, job: null };
    e.job = collect({ m: "GET", p, h: {} }, BLOB_CAP).then(r => {
      if (r.s !== 200) throw new TypeError("the PC answered " + r.s);
      const type = (r.h["content-type"] || "").split(";")[0].trim().toLowerCase();
      const blob = new Blob(r.chunks, { type: MEDIA_TYPES.has(type) ? type : "application/octet-stream" });
      if (cache.get(p) !== e) return URL.createObjectURL(blob);   // dropped while it came
      e.url = URL.createObjectURL(blob); e.size = blob.size; cacheBytes += e.size;
      for (const [k, v] of cache) {
        if (cacheBytes <= BLOB_CAP) break;
        if (!v.url || v === e) continue;
        cache.delete(k); cacheBytes -= v.size; URL.revokeObjectURL(v.url);
      }
      return e.url;
    });
    e.job.catch(() => { if (cache.get(p) === e) cache.delete(p); });
    cache.set(p, e);
    return e.job;
  }

  const realSetAttr = Element.prototype.setAttribute, realRemoveAttr = Element.prototype.removeAttribute;
  const realLoad = HTMLMediaElement.prototype.load, realPlay = HTMLMediaElement.prototype.play;
  const want = new WeakMap();   // element -> {abs, p, url, job}: the tunnel URL the page set, and its blob
  const isMedia = el => el instanceof HTMLMediaElement;
  const takesSrc = el => isMedia(el) || el instanceof HTMLImageElement || el instanceof HTMLSourceElement;

  function setSrc(el, value) {
    const w = tunneled(value);
    if (!w) { want.delete(el); realSetAttr.call(el, "src", value === "" ? "" : mapped(value)); return; }
    const cur = want.get(el);
    if (cur && cur.abs === w.abs) return;
    const rec = { abs: w.abs, p: w.p, url: null, job: null };
    want.set(el, rec);
    realRemoveAttr.call(el, "src");   // what played before stops now
    if (isMedia(el)) realLoad.call(el);
    const lazy = (isMedia(el) && el.getAttribute("preload") === "none") ||
      (el instanceof HTMLSourceElement && el.parentElement && el.parentElement.getAttribute("preload") === "none");
    if (!lazy) fill(el, rec).catch(() => {});
  }

  function fill(el, rec) {
    if (!rec.job) {
      rec.job = blobOf(rec.p).then(url => {
        if (want.get(el) !== rec) return;
        rec.url = url;
        realSetAttr.call(el, "src", url);
        const parent = el.parentElement;
        if (el instanceof HTMLSourceElement && parent && isMedia(parent) && (parent.networkState === 0 || parent.networkState === 3)) realLoad.call(parent);
      }, e => {
        if (want.get(el) === rec) rec.job = null;   // a later play() tries again
        if (!(el instanceof HTMLSourceElement)) el.dispatchEvent(new Event("error"));
        throw e;
      });
    }
    return rec.job;
  }

  function srcProperty(proto) {
    const d = Object.getOwnPropertyDescriptor(proto, "src");
    Object.defineProperty(proto, "src", {
      configurable: true, enumerable: true,
      get() { const rec = want.get(this); return rec ? rec.abs : d.get.call(this); },
      set(v) { setSrc(this, String(v)); },
    });
  }
  srcProperty(HTMLMediaElement.prototype);
  srcProperty(HTMLImageElement.prototype);
  srcProperty(HTMLSourceElement.prototype);

  HTMLMediaElement.prototype.load = function load() {
    const rec = want.get(this);
    if (rec && !rec.url) { fill(this, rec).catch(() => {}); return; }
    return realLoad.call(this);
  };
  HTMLMediaElement.prototype.play = function play() {
    const jobs = [];
    const own = want.get(this);
    if (own && !own.url) jobs.push(fill(this, own));
    for (const s of this.querySelectorAll("source")) { const r = want.get(s); if (r && !r.url) jobs.push(fill(s, r)); }
    if (!jobs.length) return realPlay.call(this);
    return Promise.all(jobs).then(() => realPlay.call(this), () => { throw new DOMException("The file could not be fetched from the PC.", "NotSupportedError"); });
  };

  // a new Audio(url) is an <audio> whose src goes through the setter above
  const Audio = function Audio(src) {
    const a = D.createElement("audio");
    realSetAttr.call(a, "preload", "auto");
    if (src !== undefined) a.src = src;
    return a;
  };
  Audio.prototype = HTMLAudioElement.prototype;
  W.Audio = Audio;

  // ------------------------------------------------------------ style sheets: /static/ into the version folder, the PC's themes as <style>
  const sheets = new WeakMap();   // <link> -> {abs, style}: a sheet fetched through the tunnel
  const linkHref = Object.getOwnPropertyDescriptor(HTMLLinkElement.prototype, "href");

  function dropSheet(link) {
    const rec = sheets.get(link);
    if (!rec) return;
    sheets.delete(link);
    if (rec.style) rec.style.remove();
  }
  function setHref(link, value) {
    dropSheet(link);
    const w = tunneled(value);
    if (!w || !/(^|\s)stylesheet(\s|$)/i.test(link.rel)) { realSetAttr.call(link, "href", value === "" ? "" : mapped(value)); return; }
    const rec = { abs: w.abs, style: null };
    sheets.set(link, rec);
    realRemoveAttr.call(link, "href");
    // the PC's sheet arrives as whatever type it says (the shell passes it on) and goes in as text, never as markup
    collect({ m: "GET", p: w.p, h: {} }, CSS_CAP).then(r => {
      if (sheets.get(link) !== rec) return;
      if (r.s !== 200) throw new TypeError("the PC answered " + r.s);
      const st = D.createElement("style");
      const media = link.getAttribute("media");
      if (media) realSetAttr.call(st, "media", media);
      st.textContent = new TextDecoder().decode(concat(r.chunks));
      rec.style = st;
      if (link.parentNode) link.after(st); else (D.head || D.documentElement).appendChild(st);
      link.dispatchEvent(new Event("load"));
    }).catch(() => { if (sheets.get(link) === rec) link.dispatchEvent(new Event("error")); });
  }
  function concat(chunks) {
    let n = 0;
    for (const u of chunks) n += u.byteLength;
    const out = new Uint8Array(n);
    let i = 0;
    for (const u of chunks) { out.set(u, i); i += u.byteLength; }
    return out;
  }
  Object.defineProperty(HTMLLinkElement.prototype, "href", {
    configurable: true, enumerable: true,
    get() { const rec = sheets.get(this); return rec ? rec.abs : linkHref.get.call(this); },
    set(v) { setHref(this, String(v)); },
  });

  // ------------------------------------------------------------ links to other sites: the address is kept off the live href
  // Chrome connects to a link's host when a button is pressed on it, before any listener runs (and whether or not the
  // click follows). So a link to another site never holds that address in a live href in the frame: the address is
  // kept here, the live href is "#", and a click hands the kept address to the shell as before. Set by markup, by the
  // href property, by setAttribute or any other way (the observer, before the next input) (the maintainers' notes,
  // CounterIntelligence, CI-107).
  const away = new WeakMap();   // <a>/<area> -> the other site's address it shows
  const isLink = el => el instanceof Element && (el.localName === "a" || el.localName === "area");
  function outside(v) { const u = typeof v === "string" ? resolve(v) : null; return !!u && /^https?:$/.test(u.protocol) && u.origin !== BASE.origin; }
  function holdHref(a, v) {
    if (outside(v)) { away.set(a, v); realSetAttr.call(a, "href", "#"); }
    else { away.delete(a); realSetAttr.call(a, "href", v); }
  }
  function looksLink(a) {
    const x = a.getAttribute("xlink:href");   // (an SVG link's older form, by its qualified name)
    if (x !== null && outside(x)) { realRemoveAttr.call(a, "xlink:href"); away.set(a, x); realSetAttr.call(a, "href", "#"); return; }
    const v = a.getAttribute("href");
    if (v === null) return void away.delete(a);
    if (v === "#" && away.has(a)) return;
    if (outside(v)) holdHref(a, v); else away.delete(a);
  }
  function holdLinks(root) {   // every link in a tree: markup before it goes in, the observer after
    if (isLink(root)) looksLink(root);
    for (const a of root.querySelectorAll("a, area")) looksLink(a);
  }
  for (const C of [HTMLAnchorElement, HTMLAreaElement]) {
    const d = Object.getOwnPropertyDescriptor(C.prototype, "href");
    Object.defineProperty(C.prototype, "href", {
      configurable: true, enumerable: true,
      get() { const v = away.get(this); if (v === undefined) return d.get.call(this); const u = resolve(v); return u ? u.href : v; },
      set(v) { holdHref(this, String(v)); },
    });
  }

  Element.prototype.setAttribute = function setAttribute(name, value) {
    const n = String(name).toLowerCase();
    if (n === "src" && takesSrc(this)) return setSrc(this, String(value));
    if (n === "href" && this instanceof HTMLLinkElement) return setHref(this, String(value));
    if ((n === "href" || n === "xlink:href") && isLink(this)) return holdHref(this, String(value));
    return realSetAttr.call(this, name, value);
  };
  Element.prototype.removeAttribute = function removeAttribute(name) {
    const n = String(name).toLowerCase();
    if (n === "src") want.delete(this);
    if (n === "href" && this instanceof HTMLLinkElement) dropSheet(this);
    if (n === "href" && isLink(this)) away.delete(this);
    return realRemoveAttr.call(this, name);
  };

  // markup (the parser, innerHTML) sets src and href without the setters: the observer catches it
  const needs = v => { const u = resolve(v); return !!u && u.origin === BASE.origin && !u.pathname.startsWith(DIR); };
  const looks = el => {
    if (takesSrc(el)) { const v = el.getAttribute("src"); if (v && (tunneled(v) || needs(v))) setSrc(el, v); }
    else if (el instanceof HTMLLinkElement) { const v = el.getAttribute("href"); if (v && needs(v)) setHref(el, v); }
    else if (isLink(el)) looksLink(el);
  };
  new MutationObserver(records => {
    for (const r of records) {
      if (r.type === "attributes") { looks(r.target); continue; }
      for (const n of r.addedNodes) {
        if (n.nodeType !== 1) continue;
        looks(n);
        for (const el of n.querySelectorAll("audio[src],video[src],source[src],img[src],link[href],a,area")) looks(el);
      }
      for (const n of r.removedNodes) if (n instanceof HTMLLinkElement && !n.isConnected) dropSheet(n);
    }
  }).observe(D, { childList: true, subtree: true, attributes: true, attributeFilter: ["src", "href", "xlink:href"] });

  // ------------------------------------------------------------ the frame never leaves: history, links, windows, forms
  // About:srcdoc can only take its own fragments: "#x" is resolved against it, not against the <base>; other URLs are
  // dropped quietly (the state is kept, the address isn't changed).
  for (const name of ["pushState", "replaceState"]) {
    const real = History.prototype[name];
    History.prototype[name] = function (st, title, url) {
      if (url === undefined || url === null) return real.call(this, st, title);
      const s = String(url).trim();
      if (s[0] === "#") return real.call(this, st, title, location.href.replace(/#.*$/, "") + s);
      return real.call(this, st, title);
    };
  }

  const opens = url => { if (/^(https?|mailto):/i.test(url)) post({ t: "open", url: url.slice(0, 8192) }); };

  function fileName(a, w, h) {
    let name = (a && a.getAttribute("download")) || "";
    const cd = h["content-disposition"] || "";
    const star = /filename\*\s*=\s*UTF-8''([^;]+)/i.exec(cd), plain = /filename\s*=\s*"?([^";]+)"?/i.exec(cd);
    if (!name && star) { try { name = decodeURIComponent(star[1]); } catch (e) { /* keep looking */ } }
    if (!name && plain) name = plain[1];
    if (!name) { try { name = decodeURIComponent(w.url.pathname.split("/").pop()); } catch (e) { name = ""; } }
    name = name.replace(/[\\/:*?"<>|\u0000-\u001f]/g, "_").trim().slice(0, 200);
    return name || "download";
  }

  function download(a, w) {
    collect({ m: "GET", p: w.p, h: {} }, BODY_CAP).then(r => {
      if (r.s !== 200) throw new TypeError("the PC answered " + r.s);
      const url = URL.createObjectURL(new Blob(r.chunks, { type: "application/octet-stream" }));
      const t = D.createElement("a");
      t.href = url; t.download = fileName(a, w, r.h); t.hidden = true;
      (D.body || D.documentElement).appendChild(t);
      t.click(); t.remove();
      setTimeout(() => URL.revokeObjectURL(url), 60000);
    }).catch(e => console.warn("UnderCover Remote: the download failed:", e && e.message));
  }

  W.addEventListener("click", e => {
    let a = null;
    for (const n of e.composedPath()) { if (n instanceof Element && n.matches("a[href], area[href]")) { a = n; break; } }
    if (!a) return;
    const raw = (away.has(a) ? away.get(a) : a.getAttribute("href") || "").trim();   // (a link to another site: its kept address)
    const u = resolve(raw);
    if (u && (u.protocol === "blob:" || u.protocol === "data:") && a.hasAttribute("download")) return;   // a file the page made: the browser saves it
    e.preventDefault();   // any other link would take the frame away: the shim decides, after the page's own handlers
    let pagePrevented = false;
    e.preventDefault = () => { pagePrevented = true; };
    setTimeout(() => {
      if (pagePrevented || !u) return;
      if (raw[0] === "#") {   // this page: about:srcdoc#name, not the <base>'s folder
        if (raw.length > 1) { try { location.hash = raw; } catch (e2) { /* stay */ } }
        return;
      }
      const w = tunneled(u.href);
      if (w && (a.hasAttribute("download") || /^\/(api|files)\//.test(w.url.pathname))) return download(a, w);
      opens(u.href);
    }, 0);
  }, true);

  W.addEventListener("submit", e => e.preventDefault(), true);
  HTMLFormElement.prototype.submit = function submit() {};
  W.open = function open(url) {
    if (url === undefined || url === null || url === "") return null;
    const u = resolve(url);
    if (u) opens(u.href);
    return null;
  };

  // ------------------------------------------------------------ no service worker in the frame
  try { delete Navigator.prototype.serviceWorker; } catch (e) { /* already gone */ }
  if ("serviceWorker" in navigator) { try { Object.defineProperty(navigator, "serviceWorker", { value: undefined, configurable: true }); } catch (e) { /* stays */ } }
})();

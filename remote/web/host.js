// The sealed frame: one PC's own page, shown inside the shell with no network, no storage and no way out but the port
// (the maintainers' notes, Remote, "The sealed frame"). The shell builds it from the released page folder for the PC's
// version, hands it one end of a MessageChannel at its first load, and from then on answers it only on that port:
// requests become streams on the PC's session (session.js); the page's own files come from its version folder here.
//
// Everything the frame says is untrusted too (a page fed a hostile PC's data could be made to say anything): shapes
// are checked, sizes capped, and the worst it can do is drive that one PC's tunnel. Everything the PC answers is
// filtered before the frame sees it (headers and types on an allow-list).

import { SITE } from "./config.js";

const RES_HEADERS = ["content-type", "content-length", "content-range", "accept-ranges", "cache-control", "content-disposition", "etag"];
const TYPES = [/^application\/json\b/, /^text\/event-stream\b/, /^text\/plain\b/, /^audio\/[a-z0-9.+-]+/, /^image\/(png|jpeg|webp)\b/,
               /^application\/zip\b/, /^application\/octet-stream\b/];
const FRAME_WINDOW = 1 << 20;     // body bytes the frame may send before we grant more (as shim.js assumes)
const MAX_FRAME_CHUNK = 65536;
const MAX_STATIC = 8 << 20;
const PAGE_MAX = 2 << 20;
const WATCH_GRACE = 15000;      // a pushed state stays fresh for HELLO's "watch" plus this, without a STATE
const WATCH_RETRY = 60000;      // after the PC said "off", one new WATCH a minute

export class FrameError extends Error {}

// "1.2.10" > "1.2.9"; anything that isn't digits and dots sorts as 0.
export function cmpVersion(a, b) {
  const p = v => String(v).split(".").map(x => /^\d{1,6}$/.test(x) ? +x : 0);
  const x = p(a), y = p(b);
  for (let i = 0; i < Math.max(x.length, y.length); i++) { const d = (x[i] || 0) - (y[i] || 0); if (d) return Math.sign(d); }
  return 0;
}

// The folder for a PC's version, or why there isn't one. versions.json: {min, versions: {"1.2.1": "<hash>", ...}}.
export function pickFolder(versions, app) {
  if (!versions || typeof versions !== "object" || !versions.versions || typeof versions.versions !== "object") throw new FrameError("This site's page list is unreadable. Try again later.");
  if (!/^\d{1,6}(\.\d{1,6}){1,3}$/.test(app || "")) throw new FrameError("The PC didn't say which UnderCover it runs.");
  if (typeof versions.min === "string" && cmpVersion(app, versions.min) < 0)
    throw new FrameError(`This PC runs UnderCover ${app}, which is too old to open from here safely. Update UnderCover on the PC.`);
  const hash = versions.versions[app];
  if (typeof hash === "string" && /^[0-9a-f]{16,64}$/.test(hash)) return hash;
  const newest = Object.keys(versions.versions).sort(cmpVersion).pop();
  if (newest && cmpVersion(app, newest) > 0) throw new FrameError(`This PC runs UnderCover ${app}, newer than this site knows yet. Try again in a little while.`);
  throw new FrameError(`This site no longer has the page for UnderCover ${app}. Update UnderCover on the PC.`);
}

// The frame's own policy, on top of the shell's (which it inherits). Exported for the checks.
export function frameCsp(hash) {
  const dir = `${SITE}/v/${hash}/`;
  return [`default-src 'none'`, `script-src ${dir} ${SITE}/shim.js`, `style-src ${dir} 'unsafe-inline'`, `img-src ${dir} blob: data:`,
          `media-src blob:`, `font-src data:`, `connect-src 'none'`, `frame-src 'none'`, `child-src 'none'`, `worker-src 'none'`,
          `object-src 'none'`, `form-action 'none'`, `base-uri ${dir}`, `webrtc 'block'`].join("; ");
}

// The srcdoc: the released page with the policy, the base, the seed and the shim put first in its head. The seed is
// the PC's saved settings and who is visiting, as JSON in an attribute: the page reads its settings while it loads,
// before the port exists, so shim.js reads them from here (strings only, capped; never run, never used as HTML: C9).
export function buildSrcdoc(page, hash, seed = {}) {
  if (typeof page !== "string" || page.length > PAGE_MAX) throw new FrameError("The page for this version is unreadable.");
  const m = /<head(\s[^>]*)?>/i.exec(page);
  if (!m) throw new FrameError("The page for this version is unreadable.");
  const esc = s => s.replace(/&/g, "&amp;").replace(/"/g, "&quot;").replace(/</g, "&lt;").replace(/>/g, "&gt;");
  const first = `<meta http-equiv="Content-Security-Policy" content="${esc(frameCsp(hash))}">` +
                `<meta http-equiv="x-dns-prefetch-control" content="off">` +
                `<base href="/v/${hash}/"><meta name="uc-seed" content="${esc(JSON.stringify(seed))}">` +
                `<script src="${SITE}/shim.js"></script>`;
  return page.slice(0, m.index + m[0].length) + first + page.slice(m.index + m[0].length);
}

export function cleanHeaders(h) {
  const out = {};
  for (const k of RES_HEADERS) if (typeof h[k] === "string") out[k] = h[k].slice(0, 1024);
  if (out["content-type"] !== undefined) {
    const t = out["content-type"].toLowerCase().trim();
    if (!TYPES.some(re => re.test(t))) out["content-type"] = "application/octet-stream";
  }
  return out;
}

const PATH = /^\/[\x21-\x7e]{0,2047}$/;

// A file the frame may have from the site: inside its own version folder once the browser has resolved it (fetch reads
// %2e%2e as ".."), with no percent sign at all (no released file has one). -> the path to fetch, or null.
export function staticPath(p, dir) {
  if (typeof p !== "string" || !PATH.test(p) || !p.startsWith(dir) || p.includes("..") || p.includes("\\") || p.includes("%")) return null;
  let u;
  try { u = new URL(p, SITE); } catch { return null; }
  if (u.origin !== SITE || !u.pathname.startsWith(dir) || u.pathname + u.search !== p) return null;
  return p;
}

export class SealedFrame {
  // parent: the element to put the frame in; session: an open Session; hash: the version folder; page: page.txt's text;
  // hello: the PC's hello (person, owner...); saved: the PC's saved settings; on: {store(data), open(url), end(reason)}.
  constructor({ parent, session, hash, page, hello, saved, on }) {
    Object.assign(this, { session, hash, hello, saved, on, streams: new Map(), port: null, ended: false, loads: 0, statics: new Map() });
    this.dir = `/v/${hash}/`;
    const f = this.el = document.createElement("iframe");
    f.setAttribute("sandbox", "allow-scripts allow-forms allow-downloads");
    f.setAttribute("referrerpolicy", "no-referrer");
    f.setAttribute("allow", "autoplay");
    f.className = "pc-page";
    f.title = "Your PC's UnderCover";
    f.addEventListener("load", () => this._load());
    // A navigation the shell's policy blocks (frame-src 'none': C7) sends nothing, but Chrome swaps the page for an
    // error page without a second load event: the policy's report is how the shell hears the frame has left.
    this._csp = e => { if (/^(frame|child)-src/.test(e.effectiveDirective || "")) this.end(new Error("The PC's page tried to go somewhere else, so it was closed."), true); };
    document.addEventListener("securitypolicyviolation", this._csp);
    f.srcdoc = buildSrcdoc(page, hash, { store: saved || {}, client: "remote", person: hello.person, owner: hello.owner, version: hello.app });
    parent.appendChild(f);
    session.closed.then(err => this.end(err && err.message ? err : new Error("The connection ended.")));
    this._watchStart();
  }

  // ---- pushed status (the maintainers' notes, Remote, "Pushed, not polled"). The PC tells this session when its
  // status or jobs change; the frame's shim answers the page's polls of /api/status and /api/jobs from that, and
  // polls as before whenever it isn't fresh. Kept here, per session: the merged state (a part the PC said was too
  // large is unknown until a STATE carries it again; the shim fetches it once per "ask").
  _watchStart() {
    const s = this.session, every = (this.hello.watch || 0) * 1000;
    if (!every || this.ended) return;
    this.pushed = { status: undefined, jobs: undefined, fresh: every + WATCH_GRACE, on: false, lost: null, retry: null };
    s.onState = st => this._stateIn(st);
    this._vis = () => { if (this.pushed.on) s.watch({ hidden: document.hidden }); };
    document.addEventListener("visibilitychange", this._vis);
    this._watchOn();
  }

  _watchOn() {
    const w = this.pushed;
    if (this.ended || !this.session.watch({ hidden: document.hidden })) return;
    w.on = true;
    this._silence();
  }

  _silence() {   // no STATE within the promise: stop trusting pushes for the rest of this session
    clearTimeout(this.pushed.lost);
    this.pushed.lost = setTimeout(() => this._watchStop(false), this.pushed.fresh);
  }

  // retry: the PC ended it ("off"), so a new WATCH in a minute; otherwise (silence, a STATE that didn't read) we
  // tell the PC to stop and poll for the rest of the session.
  _watchStop(retry) {
    const w = this.pushed;
    if (!w || !w.on) return;
    w.on = false;
    w.status = w.jobs = undefined;
    clearTimeout(w.lost);
    if (!retry) this.session.watch({ on: false });
    else w.retry = setTimeout(() => this._watchOn(), WATCH_RETRY);
    this._post({ t: "state", fresh: 0 });
  }

  _stateIn(st) {
    const w = this.pushed;
    if (this.ended || !w || !w.on) return;   // (a STATE already on its way when we stopped)
    if (!st) return this._watchStop(false);
    if (st.off) return this._watchStop(true);
    if ("status" in st) w.status = st.status;
    if ("jobs" in st) w.jobs = st.jobs;
    for (const k of st.ask || []) { if (k === "status") w.status = undefined; else if (k === "jobs") w.jobs = undefined; }
    this._silence();
    this._postState(st.ask || []);
  }

  _postState(ask) {
    const w = this.pushed;
    if (w && w.on && (w.status !== undefined || w.jobs !== undefined || ask.length)) this._post({ t: "state", status: w.status, jobs: w.jobs, fresh: w.fresh, ask });
  }

  _load() {
    if (this.ended) return;
    if (++this.loads > 1) return this.end(new Error("The PC's page reloaded itself, so it was closed."), true);
    const ch = new MessageChannel();
    this.port = ch.port1;
    this.port.onmessage = ev => { try { this._msg(ev.data); } catch (e) { this.end(new Error("The page sent something this shell won't take."), true); } };
    this.el.contentWindow.postMessage({ t: "uc-port" }, "*", [ch.port2]);
    const h = this.hello;
    this._post({ t: "hello", client: "remote", person: h.person, owner: h.owner, version: h.app });
    this._postState([]);   // what the PC has pushed so far (its first STATE often comes before the page is up)
  }

  _post(m, transfer) { if (!this.ended && this.port) this.port.postMessage(m, transfer || []); }

  _msg(m) {
    if (this.ended || !m || typeof m !== "object") return;
    const id = m.id;
    const okId = Number.isInteger(id) && id > 0 && id < 2 ** 31;
    switch (m.t) {
      case "req": {
        if (!okId || this.streams.has(id)) throw new FrameError("a bad request id");
        const p = typeof m.p === "string" ? m.p : "";
        const n = Number.isInteger(m.n) && m.n >= 0 && m.n <= 2 ** 40 ? m.n : -1;
        if (!PATH.test(p) || n < 0) return this._post({ t: "err", id, msg: "That request can't go to the PC." });
        const h = {};
        if (m.h && typeof m.h === "object") for (const [k, v] of Object.entries(m.h)) if (typeof v === "string") h[k] = v;
        let st;
        const self = this;
        try {
          st = this.session.request({ m: String(m.m || "GET").toUpperCase(), p, h, n }, {
            res(s, hh) { self._post({ t: "res", id, s, h: cleanHeaders(hh) }); },
            body(b) { self._post({ t: "body", id, b: b.buffer }, [b.buffer]); },
            end() { self.streams.delete(id); self._post({ t: "end", id }); },
            err(e) { self.streams.delete(id); self._post({ t: "err", id, msg: e.kind === "busy" ? "Too many requests at once." : "The PC didn't answer that." }); },
          });
        } catch (e) { return this._post({ t: "err", id, msg: e && e.kind === "busy" ? "Too many requests at once." : "That request can't go to the PC." }); }
        this.streams.set(id, { st, n, got: 0, granted: FRAME_WINDOW, chain: Promise.resolve() });
        if (n === 0) st.finish();
        return;
      }
      case "body": {
        const s = okId && this.streams.get(id);
        if (!s) return;
        if (!(m.b instanceof ArrayBuffer) || m.b.byteLength > MAX_FRAME_CHUNK) throw new FrameError("a bad body");
        s.got += m.b.byteLength;
        if (s.got > s.n || s.got > s.granted) throw new FrameError("more body than allowed");
        const bytes = new Uint8Array(m.b);
        s.chain = s.chain.then(() => s.st.write(bytes)).then(() => { s.granted += bytes.length; this._post({ t: "credit", id, n: bytes.length }); })
                         .catch(() => {});
        return;
      }
      case "end": {
        const s = okId && this.streams.get(id);
        if (!s) return;
        s.chain = s.chain.then(() => s.st.finish()).catch(() => { s.st.cancel(); });
        return;
      }
      case "credit": {
        const s = okId && this.streams.get(id);
        if (s && Number.isInteger(m.n) && m.n > 0 && m.n <= 1 << 24) s.st.grant(m.n);
        return;
      }
      case "cancel": {
        const s = okId && this.streams.get(id);
        if (s) { this.streams.delete(id); s.st.cancel(); }
        return;
      }
      case "static": return void this._static(id, m.p);
      case "store": return this.on.store && this.on.store(m.data);
      case "open": {
        if (typeof m.url !== "string" || m.url.length > 2048) return;
        let u;
        try { u = new URL(m.url); } catch { return; }
        if (u.protocol === "https:" || u.protocol === "http:") this.on.open && this.on.open(u.href);
        return;
      }
      default: return;
    }
  }

  // The page's own files, from its version folder on this site (fetched once, kept for the frame's life).
  async _static(id, p) {
    if (!Number.isInteger(id) || id <= 0) return;
    const at = staticPath(p, this.dir);
    if (!at) return this._post({ t: "res", id, s: 404, h: { "content-type": "text/plain" } }), this._post({ t: "end", id });
    p = at;
    try {
      let got = this.statics.get(p);
      if (!got) {
        const r = await fetch(p, { credentials: "omit", cache: "force-cache" });
        const buf = await r.arrayBuffer();
        if (buf.byteLength > MAX_STATIC) throw new Error("too big");
        got = { s: r.status, h: cleanHeaders({ "content-type": r.headers.get("content-type") || "application/octet-stream" }), buf };
        if (r.ok) this.statics.set(p, got);
      }
      const copy = got.buf.slice(0);
      this._post({ t: "res", id, s: got.s, h: got.h });
      this._post({ t: "body", id, b: copy }, [copy]);
      this._post({ t: "end", id });
    } catch { this._post({ t: "err", id, msg: "A file of the page didn't load." }); }
  }

  end(err, closeSession = false) {
    if (this.ended) return;
    this.ended = true;
    document.removeEventListener("securitypolicyviolation", this._csp);
    if (this.pushed) { clearTimeout(this.pushed.lost); clearTimeout(this.pushed.retry); this.pushed.on = false; this.session.onState = null; }
    if (this._vis) document.removeEventListener("visibilitychange", this._vis);
    for (const s of this.streams.values()) s.st.cancel();
    this.streams.clear();
    try { this.port && this.port.close(); } catch { /* closed */ }
    this.el.remove();
    if (closeSession) this.session.close();
    this.on.end && this.on.end(err);
  }
}

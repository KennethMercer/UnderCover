// The tunnel shim's headless test, in two roles. In shim.html (the top page) it plays the shell and a fake PC: it
// builds the sealed frame as the shell does, hands over the port and answers on it. Inside that frame it plays the
// page: it uses fetch, XMLHttpRequest, EventSource, Audio, images, links and storage as undercover/web does, and
// sends what it saw to the top page. The top page judges both sides and writes "PASS n" or "FAIL <what>" in its title.
"use strict";
(function () {
  const UPLOAD = 3 * 1024 * 1024, GRANT = 256 * 1024, FIRST = 1 << 20;
  const SEED = { "uc-theme": "dark", "uc-odd": "a\"<b>&'", "uc-num": 5 };
  const byteAt = i => (i * 7 + (i >> 11)) & 255;

  if (window.parent === window) shell(); else page();

  // ============================================================ the shell and the fake PC
  function shell() {
    const out = document.getElementById("out");
    const fails = [];
    let passes = 0, over = false;
    const ok = (cond, what) => { if (cond) passes++; else fails.push(what); };
    const origin = location.origin, dir = "/web/v/test/";
    const reqs = new Map();   // id -> {kind, p, m, h, n, recv, granted, at}
    const order = [], opens = [], stores = [], cancels = [];
    let loads = 0, pageResult = null, bodyRule = true, idRule = true, lastId = 0;

    const csp = [`default-src 'none'`, `script-src ${origin}/web/shim.js ${origin}/tests/shim-test.js`,
      `style-src ${origin}${dir} 'unsafe-inline'`, `img-src ${origin}${dir} blob: data:`, `media-src blob:`, `font-src data:`,
      `connect-src 'none'`, `frame-src 'none'`, `form-action 'none'`, `base-uri ${origin}${dir}`].join("; ");
    const attr = s => s.replace(/&/g, "&amp;").replace(/"/g, "&quot;").replace(/</g, "&lt;").replace(/>/g, "&gt;");
    const seed = JSON.stringify({ store: SEED, client: "remote", person: "Tester", owner: true, version: "0.0.0",
      polls: { jobs_busy: 150, jobs_idle: 600, status: 600, feed: 100, ask: 250 } });
    const frame = document.createElement("iframe");
    frame.setAttribute("sandbox", "allow-scripts allow-forms allow-downloads");
    frame.srcdoc = `<!doctype html><html><head><meta charset="utf-8">` +
      `<meta http-equiv="Content-Security-Policy" content="${attr(csp)}">` +
      `<base href="${dir}">` +
      `<meta name="uc-seed" content="${attr(seed)}">` +
      `<script src="/web/shim.js"></script>` +
      `<script src="/tests/shim-test.js"></script>` +
      `<link rel="stylesheet" id="uc-theme-css">` +
      `</head><body><p id="top">top</p><div style="height:3000px"></div><p id="sec">section</p></body></html>`;

    const ch = new MessageChannel(), pc = ch.port1;
    const stray = new MessageChannel();
    let strayGot = 0;
    stray.port1.onmessage = () => { strayGot++; };
    frame.addEventListener("load", () => {
      loads++;
      if (loads !== 1) return;
      frame.contentWindow.postMessage({ t: "uc-port" }, "*", [ch.port2]);
      pc.postMessage({ t: "hello", client: "remote", person: "Tester", owner: true, store: { "uc-theme": "WRONG" }, version: "0.0.0" });
      pushState();
      setTimeout(() => frame.contentWindow.postMessage({ t: "uc-port" }, "*", [stray.port2]), 50);   // a second handover must be ignored
    });
    document.body.appendChild(frame);
    const pushState = () => { if (!over) pc.postMessage({ t: "state", status: { client: "remote", pushed: true }, jobs: [{ id: "j1" }] }); };
    let clearAt = 0, statusN = 0, jobsN = 0, jobFails = 0, failJobs = 0, dropJobs = 0, jobDrops = 0;

    window.addEventListener("message", e => {
      if (e.source !== frame.contentWindow || !e.data) return;
      if (e.data.t === "clear-state") { clearAt = Date.now(); pc.postMessage({ t: "state", fresh: 0 }); return; }   // no pushed state: the polls go by their rules
      if (e.data.t === "fail-jobs") { failJobs = 1; return; }   // the next /api/jobs answers 503
      if (e.data.t === "drop-jobs") { dropJobs = 1; return; }   // the next /api/jobs never arrives (the tunnel fails)
      if (e.data.t === "push") { pc.postMessage(Object.assign({ t: "state" }, e.data.state)); return; }   // as the shell passes on a STATE
      if (e.data.t !== "page-done") return;
      pageResult = e.data;
      setTimeout(judge, 700);   // past the storage debounce
    });
    const deadline = setTimeout(() => { fails.push(`timeout: the page never finished (the frame loaded ${loads} times)`); end(); }, 15000);

    // ---------------------------------------------------- the fake PC's answers
    const te = new TextEncoder();
    const json = v => te.encode(JSON.stringify(v));
    const send = (id, s, h, chunks, opt) => {
      opt = opt || {};
      pc.postMessage({ t: "res", id, s, h });
      let delay = 0;
      for (const c of chunks) {
        const buf = c.slice().buffer;
        if (opt.gap) { delay += opt.gap; setTimeout(() => pc.postMessage({ t: "body", id, b: buf }, [buf]), delay); }
        else pc.postMessage({ t: "body", id, b: buf }, [buf]);
      }
      if (opt.open) return;
      if (opt.gap) setTimeout(() => pc.postMessage({ t: "end", id }), delay + opt.gap); else pc.postMessage({ t: "end", id });
    };
    const wav = (() => {
      const n = 800, b = new Uint8Array(44 + n), v = new DataView(b.buffer);
      const str = (at, s) => { for (let i = 0; i < s.length; i++) b[at + i] = s.charCodeAt(i); };
      str(0, "RIFF"); v.setUint32(4, 36 + n, true); str(8, "WAVE"); str(12, "fmt "); v.setUint32(16, 16, true);
      v.setUint16(20, 1, true); v.setUint16(22, 1, true); v.setUint32(24, 8000, true); v.setUint32(28, 8000, true);
      v.setUint16(32, 1, true); v.setUint16(34, 8, true); str(36, "data"); v.setUint32(40, n, true); b.fill(128, 44);
      return b;
    })();
    const png = Uint8Array.from(atob("iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR42mP8z8BQDwAEhQGAhKmMIQAAAABJRU5ErkJggg=="), c => c.charCodeAt(0));
    let esCount = 0;

    function answer(id, r) {
      const p = r.p;
      if (r.kind === "static") {
        if (p === dir + "app.css") return send(id, 200, { "content-type": "text/css" }, [te.encode("body{}")]);
        if (p === dir + "whatsnew.json") return send(id, 200, { "content-type": "application/json" }, [json({ entries: [1] })]);
        return send(id, 404, {}, []);
      }
      switch (p) {
        case "/api/hello-json": return send(id, 200, { "content-type": "application/json", "x-extra": "yes" }, [json({ hi: "there" })]);
        case "/api/stream": return send(id, 200, { "content-type": "text/plain" }, ["one ", "two ", "three ", "four"].map(s => te.encode(s)), { gap: 15 });
        case "/api/missing": return send(id, 404, { "content-type": "application/json" }, [json({ error: "no" })]);
        case "/api/broken": return pc.postMessage({ t: "err", id, msg: "tunnel down" });
        case "/api/status": return send(id, 200, { "content-type": "application/json" }, [json({ n: ++statusN })]);
        case "/api/jobs": if (dropJobs) { dropJobs--; jobDrops++; return pc.postMessage({ t: "err", id, msg: "tunnel down" }); } if (failJobs) { failJobs--; jobFails++; return send(id, 503, { "content-type": "application/json" }, [json({ error: "busy" })]); } jobsN++; return send(id, 200, { "content-type": "application/json" }, [json([{ id: "j1", state: jobsN === 1 ? "running" : "done", n: jobsN }])]);
        case "/api/jobs/j1/cancel": return send(id, 200, { "content-type": "application/json" }, [json({ ok: true })]);
        case "/api/status?x=1": return send(id, 200, { "content-type": "application/json" }, [json({ from: "pc" })]);
        case "/api/slow": return send(id, 200, { "content-type": "text/plain" }, [te.encode("first")], { open: true });
        case "/api/hang": return;
        case "/files/tone.wav": case "/files/tone2.wav": return send(id, 200, { "content-type": "audio/wav" }, [wav]);
        case "/api/pic.png": case "/api/pic2.png": return send(id, 200, { "content-type": "image/png" }, [png]);
        case "/files/song.flac?download": return send(id, 200, { "content-type": "audio/flac", "content-disposition": "attachment; filename=\"Song.flac\"" }, [te.encode("flac")]);
        case "/api/doctor/bundle.zip": return send(id, 200, { "content-type": "application/zip" }, [te.encode("zip")]);
        case "/api/themes/t1/theme.css": return send(id, 200, { "content-type": "text/css" }, [te.encode(":root{--t1:7}")]);
        case "/api/jobs/7/events":
          esCount++;
          if (esCount === 1) {
            return send(id, 200, { "content-type": "text/event-stream" }, ["retry: 150\n\n: a comment\nevent: st", "age\ndata: {\"a\":1}\r", "\n\r\ndata: line1\ndata: line2\nid: 5\n\n"].map(s => te.encode(s)), { gap: 10 });
          }
          return send(id, 200, { "content-type": "text/event-stream" }, [te.encode("event: done\ndata: bye\n\n")], { open: true });
        case "/api/jobs/8/events":   // a feed that asks for no wait and ends at once, every time
          return send(id, 200, { "content-type": "text/event-stream" }, [te.encode("retry: 0\n\n")]);
        case "/api/upload": return;   // answered at its end
        default: return send(id, 404, {}, []);
      }
    }

    pc.onmessage = e => {
      const d = e.data;
      if (!d || typeof d !== "object") return fails.push("a non-object message");
      if (d.t === "open") return opens.push(d.url);
      if (d.t === "store") return stores.push(d.data);
      if (d.t === "req" || d.t === "static") {
        if (!(d.id > lastId)) idRule = false;
        if (lastId === 0 && d.id !== 1) idRule = false;
        lastId = d.id;
        const r = { id: d.id, kind: d.t, p: d.p, m: d.m, h: d.h, n: d.n, recv: 0, granted: 0, at: Date.now(), ended: false };
        reqs.set(d.id, r); order.push(r);
        return answer(d.id, r);
      }
      const r = reqs.get(d.id);
      if (!r) return fails.push("a message for an unknown id: " + d.t);
      if (d.t === "cancel") { cancels.push(r.p); return; }
      if (d.t === "credit") { r.credit = (r.credit || 0) + d.n; return; }
      if (d.t === "body") {
        const u = new Uint8Array(d.b);
        if (u.byteLength > 65536) bodyRule = false;
        if (r.p === "/api/upload") {
          for (let i = 0; i < u.length; i++) if (u[i] !== byteAt(r.recv + i)) { r.bad = true; break; }
        }
        r.recv += u.byteLength;
        if (r.recv > FIRST + r.granted) r.over = true;
        if (r.p === "/api/upload") {   // the PC accepts 256 KB at a time, slowly
          while (r.recv - r.granted - (r.pending || 0) >= GRANT || (r.recv === r.n && r.granted + (r.pending || 0) < r.n)) {
            const n = Math.min(GRANT, r.n - r.granted - (r.pending || 0));
            r.pending = (r.pending || 0) + n;
            setTimeout(() => { r.pending -= n; r.granted += n; (r.grants = r.grants || []).push(r.granted); pc.postMessage({ t: "credit", id: d.id, n }); }, 25);
          }
        }
        return;
      }
      if (d.t === "end") {
        r.ended = true;
        if (r.p === "/api/upload") {
          const wait = () => {
            if (r.granted < r.n) return setTimeout(wait, 10);
            send(d.id, 200, { "content-type": "application/json" }, [json({ id: "s1", got: r.recv, grants: r.grants })]);
          };
          wait();
        }
        return;
      }
      fails.push("an unknown message: " + d.t);
    };

    // ---------------------------------------------------- the verdict
    function judge() {
      if (over) return;
      const pr = pageResult;
      ok(pr.fails.length === 0, "page: " + pr.fails.join("; "));
      passes += pr.passes;
      ok(loads === 1, `the frame loaded ${loads} times (it navigated)`);
      ok(idRule, "request ids don't count up from 1");
      ok(bodyRule, "a body message over 64 KB");
      ok(strayGot === 0, "the shim answered on a second handover's port");
      const by = p => order.filter(r => r.p === p);
      const polled = by("/api/status").concat(by("/api/jobs"));
      ok(clearAt && polled.every(r => r.at >= clearAt), "a status or jobs poll went to the PC despite a fresh pushed state");
      ok(statusN === 4 && jobsN === 9 && jobFails === 1 && jobDrops === 1, `polls that reached the PC: status ${statusN} (want 4: the last one in the same tick as the jobs), jobs ${jobsN} (want 9), failed ${jobFails} (want 1), dropped ${jobDrops} (want 1)`);
      const s1 = by("/api/status")[0], j1 = by("/api/jobs")[0];
      ok(s1 && j1 && Math.abs(s1.id - j1.id) === 1 && Math.abs(s1.at - j1.at) < 20, "the two due polls didn't go in the same tick");
      ok(by("/api/status?x=1").length === 1, "a status poll with a query didn't go to the PC");
      const up = by("/api/upload")[0];
      ok(up && up.m === "POST" && up.n === UPLOAD && up.recv === UPLOAD && up.ended && !up.bad, "the upload's bytes: " + JSON.stringify(up && { n: up.n, recv: up.recv, bad: up.bad }));
      ok(up && !up.over, "the shim sent more upload than it was granted");
      ok(up && up.h["x-filename"] === "a%20song.mp3" && up.h["content-type"] === "audio/mpeg" && !("x-evil" in up.h), "the upload's headers: " + JSON.stringify(up && up.h));
      const st = by("/api/stream")[0];
      ok(st && st.credit === 18, "the stream's credit: " + (st && st.credit));
      const es = by("/api/jobs/7/events");
      ok(es.length === 2 && es[0].h.accept === "text/event-stream", "the event stream connected " + es.length + " times");
      ok(cancels.includes("/api/jobs/7/events"), "EventSource.close() sent no cancel");
      ok(by("/api/jobs/8/events").length === 5, "a quick-ending feed connected " + by("/api/jobs/8/events").length + " times (want 5)");
      ok(cancels.includes("/api/slow") && cancels.includes("/api/hang"), "an abort sent no cancel: " + cancels.join(","));
      ok(by("/files/tone.wav").length === 1, "new Audio(url) didn't fetch through the tunnel");
      const t2 = by("/files/tone2.wav")[0];
      ok(t2 && pr.playAt && t2.at >= pr.playAt, "preload=none fetched before play()");
      ok(by("/api/pic.png").length === 1 && by("/api/pic2.png").length === 1, "the images didn't go through the tunnel");
      const statics = order.filter(r => r.kind === "static").map(r => r.p).sort();
      ok(JSON.stringify(statics) === JSON.stringify([dir + "app.css", dir + "whatsnew.json"]), "static requests: " + statics.join(","));
      ok(!order.some(r => /example\.invalid|evil/.test(r.p)), "a request for another origin went out");
      ok(JSON.stringify(opens.slice().sort()) === JSON.stringify(["https://example.invalid/w", "https://example.invalid/x"]), "open messages: " + JSON.stringify(opens));
      ok(stores.length === 1 && JSON.stringify(stores[0]) === JSON.stringify({ "uc-theme": "dark", "uc-odd": SEED["uc-odd"], b: "2" }), "store messages: " + JSON.stringify(stores));
      ok(by("/files/song.flac?download").length === 1 && by("/api/doctor/bundle.zip").length === 1, "the downloads didn't go through the tunnel");
      end();
    }

    function end() {
      if (over) return;
      over = true;
      clearTimeout(deadline);
      document.title = fails.length ? "FAIL " + fails.join(" | ") : "PASS " + passes;
      out.textContent = document.title;
      fetch("/done").catch(() => {});
    }
  }

  // ============================================================ the page, inside the sealed frame
  function page() {
    const fails = [];
    let passes = 0;
    const ok = (cond, what) => { if (cond) passes++; else fails.push(what); };
    // in the head, before anything: the seed is there already
    ok(localStorage.getItem("uc-theme") === "dark", "the seeded value isn't there synchronously: " + localStorage.getItem("uc-theme"));
    ok(localStorage.getItem("uc-odd") === SEED["uc-odd"] && localStorage.getItem("uc-num") === null, "the seed's escaping or its strings-only rule");
    ok(!document.querySelector('meta[name="uc-seed"]'), "the seed meta is still in the page");
    ok(!("serviceWorker" in navigator), "navigator.serviceWorker is still there");
    // storage first: the debounced store message must carry this
    localStorage.setItem("a", "1"); localStorage.setItem("b", 2); localStorage.removeItem("a");
    sessionStorage.setItem("s", "x");
    ok(localStorage.length === 3 && sessionStorage.getItem("s") === "x" && localStorage.getItem("b") === "2", "the storage objects");
    let quota = false;
    try { localStorage.setItem("big", "x".repeat(300 * 1024)); } catch (e) { quota = e.name === "QuotaExceededError"; }
    ok(quota && localStorage.getItem("big") === null, "a 300 KB value fit in the 256 KB store");
    quota = false;   // the shim counts bytes as the shell's store does (two to a character): 140K characters don't fit
    try { localStorage.setItem("half", "x".repeat(140 * 1024)); } catch (e) { quota = e.name === "QuotaExceededError"; }
    ok(quota && localStorage.getItem("half") === null, "140K characters fit, but the shell would drop them");

    const sleep = ms => new Promise(r => setTimeout(r, ms));
    const until = async (f, ms) => { const t = Date.now() + (ms || 3000); while (!f()) { if (Date.now() > t) return false; await sleep(20); } return true; };
    const report = () => window.parent.postMessage({ t: "page-done", fails, passes, playAt }, "*");
    let playAt = 0;

    // downloads end in a click on a blob: link: keep a record and stop the real download
    const saved = [];
    window.addEventListener("click", e => {
      const a = e.target.closest && e.target.closest("a");
      if (a && a.href.startsWith("blob:") && a.hasAttribute("download")) { saved.push(a.download); e.preventDefault(); }
    }, true);

    async function run() {
      // fetch: JSON, headers, a 404, a network error, refusals
      const r = await fetch("/api/hello-json");
      ok(r.status === 200 && r.ok && r.statusText === "" && r.headers.get("x-extra") === "yes" && (await r.json()).hi === "there", "fetch JSON");
      const r404 = await fetch(new Request("/api/missing"));
      ok(r404.status === 404 && !r404.ok && (await r404.json()).error === "no", "a 404");
      ok(await fetch("/api/broken").then(() => false, e => e instanceof TypeError), "an err message didn't reject with a TypeError");
      ok(await fetch("https://example.invalid/evil").then(() => false, e => e instanceof TypeError), "another origin wasn't refused");
      const fd = new FormData();
      ok(await fetch("/api/x", { method: "POST", body: fd }).then(() => false, e => e instanceof TypeError), "FormData wasn't refused");

      // a streamed body, read chunk by chunk
      const rs = await fetch("/api/stream");
      const reader = rs.body.getReader(), parts = [];
      for (;;) { const { done, value } = await reader.read(); if (done) break; parts.push(new TextDecoder().decode(value)); }
      ok(parts.length >= 2 && parts.join("") === "one two three four", "the streamed body: " + JSON.stringify(parts));

      // static files: the version folder by a relative URL, and /static/ mapped into it
      ok((await (await fetch("app.css")).text()) === "body{}", "a static fetch");
      ok((await (await fetch("/static/whatsnew.json")).json()).entries[0] === 1, "a /static/ fetch");

      // pushed state: /api/status and /api/jobs answered locally; with a query it goes to the PC
      await sleep(50);
      ok((await (await fetch("/api/status")).json()).pushed === true, "/api/status from the pushed state");
      const xj = new XMLHttpRequest();
      xj.open("GET", "/api/jobs"); xj.responseType = "json";
      await new Promise(res => { xj.onload = res; xj.onerror = res; xj.send(); });
      ok(xj.status === 200 && Array.isArray(xj.response) && xj.response[0].id === "j1", "/api/jobs (XHR) from the pushed state");
      ok((await (await fetch("/api/status?x=1")).json()).from === "pc", "a status with a query");

      // polls without a pushed state: kept, throttled (seeded: jobs 150 ms busy / 600 ms idle, status 600 ms), hidden, cleared by a write
      window.parent.postMessage({ t: "clear-state" }, "*");
      await sleep(100);
      const getj = async p => (await fetch(p)).json();
      const xjobs = () => new Promise(res => {
        const x = new XMLHttpRequest();
        x.open("GET", "/api/jobs"); x.responseType = "json";
        x.onload = () => res(x.response && x.response[0]); x.onerror = () => res(null); x.send();
      });
      // a part that never arrived: tried again once the floor (seeded 250 ms) since the last try is up, one fetch for all (CI-115)
      window.parent.postMessage({ t: "drop-jobs" }, "*");
      await sleep(30);
      const lost = await fetch("/api/jobs").then(() => "came", e => e.name), d0 = Date.now();
      const back = await Promise.all([getj("/api/jobs"), getj("/api/jobs")]), waited = Date.now() - d0;
      ok(lost === "TypeError" && back[0][0].n === 1 && back[1][0].n === 1 && waited >= 200, `a part that never came: ${lost}, then one fetch after ${waited} ms (${back[0][0].n}, ${back[1][0].n})`);
      let st1 = await getj("/api/status"), st2 = await getj("/api/status"), jb = await xjobs();
      ok(st1.n === 1 && st2.n === 1 && jb && jb.n === 1 && jb.state === "running", `a second poll within the interval: status ${st1.n},${st2.n}, jobs ${jb && jb.n}`);
      await sleep(200);   // past the busy interval
      const jb2 = (await getj("/api/jobs"))[0], jb3 = await xjobs();
      ok(jb2.n === 2 && jb3.n === 2 && (await getj("/api/status")).n === 1, `busy jobs polled again, then kept: ${jb2.n},${jb3.n}`);
      await sleep(200);   // inside the idle interval now
      ok((await getj("/api/jobs"))[0].n === 2, "idle jobs polled too soon");
      const cr = await fetch("/api/jobs/j1/cancel", { method: "POST" });
      ok(cr.ok && (await getj("/api/jobs"))[0].n === 3 && (await getj("/api/status")).n === 2 && (await getj("/api/jobs"))[0].n === 3, "a POST didn't let the next polls through");
      let hid = true;
      Object.defineProperty(document, "hidden", { configurable: true, get: () => hid });
      await sleep(700);   // past every interval
      ok((await getj("/api/jobs"))[0].n === 3 && (await getj("/api/status")).n === 2, "a hidden page polled the PC");
      hid = false;
      ok((await getj("/api/status")).n === 3 && (await getj("/api/jobs"))[0].n === 4, "a visible page didn't poll again when due");

      // pushed, with the jobs too large to push: they reach the PC once per ask (at most once per floor, seeded 250 ms,
      // an ask sooner put off, never dropped), never on a timer or after a write; two at once share one; when the push
      // goes stale, the polls take over again
      ok(typeof RTCPeerConnection === "undefined" && !("webkitRTCPeerConnection" in window), "WebRTC is gone from the frame (CI-107)");
      const push = state => window.parent.postMessage({ t: "push", state }, "*");
      push({ status: { pushed: 2 }, fresh: 3000, ask: ["jobs"] });
      await sleep(450);   // past the floor since the last fetch
      ok((await getj("/api/status")).pushed === 2 && (await getj("/api/jobs"))[0].n === 5, "an asked part reaches the PC");
      await sleep(700);   // past every poll interval
      ok((await fetch("/api/jobs/j1/cancel", { method: "POST" })).ok && (await getj("/api/jobs"))[0].n === 5 && (await getj("/api/status")).pushed === 2,
         "while pushed, a timer or a write polled the PC");
      push({ status: { pushed: 3 }, fresh: 3000, ask: ["jobs"] });
      await sleep(50);
      const both = await Promise.all([getj("/api/jobs"), getj("/api/jobs")]);
      ok(both[0][0].n === 6 && both[1][0].n === 6 && (await getj("/api/status")).pushed === 3, `asked again: one poll for two GETs (${both[0][0].n}, ${both[1][0].n})`);
      const soon = [];
      for (let i = 0; i < 3; i++) { push({ fresh: 3000, ask: ["jobs"] }); await sleep(30); soon.push((await getj("/api/jobs"))[0].n); }
      await sleep(500);   // the floor is up: the one put-off fetch has gone by itself
      const after = (await getj("/api/jobs"))[0].n;
      ok(soon.join() === "6,6,6" && after === 7, `asks inside the floor: the last answer meanwhile (${soon}), then one fetch (${after})`);
      window.parent.postMessage({ t: "fail-jobs" }, "*");
      await sleep(450);
      push({ status: { pushed: 3 }, fresh: 3000, ask: ["jobs"] });
      await sleep(30);
      const f1 = await fetch("/api/jobs"), f2 = (await getj("/api/jobs"))[0].n;
      await sleep(450);
      const f3 = (await getj("/api/jobs"))[0].n;
      ok(f1.status === 503 && f2 === 7 && f3 === 8, `a failed asked part: ${f1.status}, the good answer kept (${f2}), asked again after the floor (${f3})`);
      push({ status: { pushed: 3 }, fresh: 400 });
      await sleep(700);   // the push is stale now, and the idle interval has passed
      ok((await getj("/api/jobs"))[0].n === 9, "a stale push still held the polls back");
      push({ status: { pushed: 4 }, jobs: [{ id: "j1", pushed: true }], fresh: 0 });
      await sleep(50);
      ok((await getj("/api/jobs"))[0].n === 9, "a push with fresh 0 was used");

      // cancel: during the body, and before the answer
      const ctl = new AbortController();
      const slow = await fetch("/api/slow", { signal: ctl.signal });
      const sr = slow.body.getReader();
      const first = await sr.read();
      ctl.abort();
      ok(new TextDecoder().decode(first.value) === "first" && await sr.read().then(() => false, e => e.name === "AbortError"), "aborting a stream");
      const ctl2 = new AbortController();
      const hang = fetch("/api/hang", { signal: ctl2.signal });
      setTimeout(() => ctl2.abort(), 30);
      ok(await hang.then(() => false, e => e.name === "AbortError"), "aborting before the answer");

      // the upload, as app.js does it: progress from the PC's credit
      const data = new Uint8Array(UPLOAD);
      for (let i = 0; i < UPLOAD; i++) data[i] = byteAt(i);
      const file = new File([data], "a song.mp3", { type: "audio/mpeg" });
      const seen = [], events = [];
      const xhr = new XMLHttpRequest();
      xhr.open("POST", "/api/upload");
      xhr.setRequestHeader("X-Filename", encodeURIComponent(file.name));
      xhr.setRequestHeader("X-Evil", "1");
      xhr.upload.onprogress = e => { if (e.lengthComputable) seen.push(e.loaded); };
      xhr.upload.addEventListener("load", () => events.push("upload-load"));
      xhr.addEventListener("loadend", () => events.push("loadend"));
      await new Promise(res => { xhr.onload = () => { events.push("load"); res(); }; xhr.onerror = () => { events.push("error"); res(); }; xhr.send(file); });
      let body = {};
      try { body = JSON.parse(xhr.responseText); } catch (e) { /* stays empty */ }
      ok(xhr.status === 200 && xhr.readyState === 4 && body.got === UPLOAD && xhr.getResponseHeader("Content-Type") === "application/json", "the upload's answer: " + xhr.status);
      const grants = body.grants || [];
      const rising = seen.every((v, i) => i === 0 || v > seen[i - 1]);
      ok(seen.length >= 5 && rising && seen[seen.length - 1] === UPLOAD && seen.slice(0, -1).every(v => grants.includes(v)), "upload progress: " + seen.join(","));
      ok(events.join() === "upload-load,load,loadend", "XHR events: " + events.join());

      // EventSource: named events, multi-line data, an id, comments, a retry and a reconnect, then close()
      const es = new EventSource("/api/jobs/7/events"), got = [];
      let opened = 0, errors = 0, reconnecting = false;
      es.onopen = () => opened++;
      es.onerror = () => { errors++; if (es.readyState === EventSource.CONNECTING) reconnecting = true; };
      es.addEventListener("stage", e => got.push("stage:" + e.data));
      es.onmessage = e => got.push("message:" + e.data + "#" + e.lastEventId);
      es.addEventListener("done", e => { got.push("done:" + e.data); es.close(); });
      await until(() => got.length >= 3, 4000);
      ok(JSON.stringify(got) === JSON.stringify(["stage:{\"a\":1}", "message:line1\nline2#5", "done:bye"]), "EventSource events: " + JSON.stringify(got));
      ok(opened === 2 && errors === 1 && reconnecting && es.readyState === 2, `EventSource states: open ${opened}, error ${errors}`);

      // a feed that keeps ending at once: it waits longer each time and stops after 5 (each costs the relay's day)
      const qs = new EventSource("/api/jobs/8/events"), t0 = Date.now();
      let qErrors = 0;
      qs.onerror = () => qErrors++;
      await until(() => qs.readyState === 2, 8000);
      const took = Date.now() - t0;
      await new Promise(r => setTimeout(r, 400));
      ok(qErrors === 6 && took >= 2900, `a quick-ending feed: ${qErrors} errors, closed after ${took} ms`);

      // audio: new Audio(url) plays from a blob: URL; the getter still says the page's URL
      const a = new Audio("/files/tone.wav");
      ok(await until(() => (a.getAttribute("src") || "").startsWith("blob:")), "new Audio(url) never got its blob");
      ok(/^https?:\/\/[^/]+\/files\/tone\.wav$/.test(a.src) && a instanceof Audio, "the src getter: " + a.src);
      const box = document.createElement("div");
      box.innerHTML = '<audio preload="none" src="/files/tone2.wav"></audio><img src="/api/pic2.png" alt="">';
      document.body.appendChild(box);
      const a2 = box.querySelector("audio"), img2 = box.querySelector("img");
      await sleep(150);
      ok(!a2.getAttribute("src"), "preload=none: the markup src stayed");
      playAt = Date.now();
      await a2.play().catch(() => {});
      ok((a2.getAttribute("src") || "").startsWith("blob:") && a2.src.endsWith("/files/tone2.wav"), "play() on preload=none");
      a2.pause();
      const img = new Image();
      img.src = "/api/pic.png";
      document.body.appendChild(img);
      ok(await until(() => (img.getAttribute("src") || "").startsWith("blob:") && img.complete && img.naturalWidth === 1), "an image through the tunnel");
      ok(await until(() => (img2.getAttribute("src") || "").startsWith("blob:") && img2.naturalWidth === 1), "an image from markup");

      // a theme sheet: /api/themes/... arrives as a <style>; /static/ goes to the version folder
      const link = document.getElementById("uc-theme-css");
      link.href = "/api/themes/t1/theme.css";
      ok(await until(() => getComputedStyle(document.documentElement).getPropertyValue("--t1").trim() === "7"), "the theme sheet through the tunnel");
      ok(link.href.endsWith("/api/themes/t1/theme.css") && link.nextElementSibling && link.nextElementSibling.tagName === "STYLE", "the theme <style> and the href getter");
      link.href = "/static/themes/casefile/theme.css";
      ok(link.getAttribute("href").endsWith("/web/v/test/themes/casefile/theme.css") && !(link.nextElementSibling && link.nextElementSibling.tagName === "STYLE"), "a /static/ sheet: " + link.getAttribute("href"));

      // downloads: ?download and a download attribute, fetched then saved from a blob
      const d1 = document.createElement("a"); d1.href = "/files/song.flac?download"; d1.textContent = "dl";
      const d2 = document.createElement("a"); d2.href = "/api/doctor/bundle.zip"; d2.setAttribute("download", "x.txt");
      document.body.append(d1, d2);
      d1.click(); d2.click();
      ok(await until(() => saved.length === 2), "the downloads never saved");
      ok(saved.includes("Song.flac") && saved.includes("x.txt"), "download names: " + saved.join(","));

      // leaving: an outside link and window.open become open messages; a link the page handles doesn't
      const ext = document.createElement("a"); ext.href = "https://example.invalid/x"; ext.target = "_blank";
      const mine = document.createElement("a"); mine.href = "https://example.invalid/prevented";
      mine.addEventListener("click", e => e.preventDefault());
      document.body.append(ext, mine);
      ext.click(); mine.click();
      ok(window.open("https://example.invalid/w") === null, "window.open didn't return null");
      // in-page links and history: about:srcdoc#name, never the <base>'s folder
      let changed = 0;
      window.addEventListener("hashchange", () => changed++);
      const hl = document.createElement("a"); hl.href = "#sec";
      const bare = document.createElement("a"); bare.href = "#";
      document.body.append(hl, bare);
      hl.click(); bare.click();
      ok(await until(() => location.hash === "#sec" && changed === 1), "a #name link: " + location.href);
      let threw = null;
      try { history.replaceState(null, "", "#frontman"); history.pushState({ k: 1 }, "", "/elsewhere"); } catch (e) { threw = e; }
      ok(!threw && location.hash === "#frontman" && location.href.startsWith("about:srcdoc") && history.state && history.state.k === 1, "history: " + (threw || location.href));
      const form = document.createElement("form");
      form.action = "https://example.invalid/f"; form.method = "post";
      document.body.appendChild(form);
      form.requestSubmit(); form.submit();
      // XHR to another origin: an error event, nothing sent
      const xo = new XMLHttpRequest();
      xo.open("GET", "https://example.invalid/evil");
      ok(await new Promise(res => { xo.onload = () => res(false); xo.onerror = () => res(xo.status === 0); xo.send(); }), "an XHR to another origin");
      await sleep(300);   // the frame would have left by now
    }

    document.addEventListener("DOMContentLoaded", () => {
      run().catch(e => fails.push("threw: " + (e && e.stack || e))).then(report);
    });
  }
})();

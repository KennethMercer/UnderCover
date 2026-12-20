"use strict";
// UnderCover's landing page. Two jobs, both optional: the page works without them.
// 1. The download button points at the latest release's installer, with its version, size and SHA-256 when GitHub gives them
//    (api.github.com, the only address the page may reach). Anything unexpected and the button keeps its plain link to the
//    release page. Everything from the API is checked and only ever set as text or as a URL that matches the release's own.
// 2. On a phone or a Mac, say that UnderCover is for a Windows PC.

const REPO = "KennethMercer/UnderCover";
const RELEASES = `https://github.com/${REPO}/releases/`;
const SETUP = /^UnderCover-Setup-\d+\.\d+\.\d+\.exe$/;

function size(bytes) {
  return bytes >= 1e9 ? `${(bytes / 1e9).toFixed(1)} GB` : `${Math.max(1, Math.round(bytes / 1e6))} MB`;
}

async function latest() {
  const ctl = new AbortController();
  const timer = setTimeout(() => ctl.abort(), 8000);
  try {
    const r = await fetch(`https://api.github.com/repos/${REPO}/releases/latest`,
      { headers: { Accept: "application/vnd.github+json" }, signal: ctl.signal, credentials: "omit", referrerPolicy: "no-referrer" });
    if (!r.ok) return;   // (rate-limited or down: the plain link stays)
    const rel = await r.json();
    const tag = String(rel?.tag_name || "");
    const version = /^v?(\d+\.\d+\.\d+)$/.exec(tag)?.[1];
    const asset = (Array.isArray(rel?.assets) ? rel.assets : []).find(a => SETUP.test(String(a?.name || "")));
    if (!version || !asset) return;
    const url = String(asset.browser_download_url || "");
    if (url !== `${RELEASES}download/${tag}/${asset.name}`) return;   // only the release's own file, by its own name
    const digest = /^sha256:([0-9a-f]{64})$/.exec(String(asset.digest || ""))?.[1];

    const dl = document.getElementById("dl");
    dl.href = url;
    dl.textContent = `Download UnderCover ${version}`;
    document.getElementById("dl-say").textContent =
      `${asset.name}${Number.isFinite(asset.size) && asset.size > 0 ? `, ${size(asset.size)}` : ""}. For Windows\u00a010\u00a0or\u00a011.`;
    document.getElementById("exe-name").textContent = asset.name;
    document.getElementById("hash-cmd").textContent = `Get-FileHash .\\${asset.name}`;
    const say = document.getElementById("hash-say");
    if (digest) {
      say.textContent = "It should print this SHA-256, the same one the release page on GitHub shows.";   // (the release page: a second place to compare, CI 43)
      const h = document.createElement("p");
      h.className = "hash";
      h.textContent = digest.toUpperCase();   // (Get-FileHash prints capitals)
      say.after(h);
    }
  } catch (e) {
    // no answer in time, or not JSON: the plain link stays
  } finally {
    clearTimeout(timer);
  }
}

function notWindows() {
  const p = (navigator.userAgentData?.platform || navigator.platform || navigator.userAgent || "").toLowerCase();
  const windows = /win/.test(p) && !/darwin|mac/.test(p);
  const phone = /android|iphone|ipad|mobile/.test((navigator.userAgent || "").toLowerCase());
  document.getElementById("not-windows").hidden = windows && !phone;
}

notWindows();
latest();

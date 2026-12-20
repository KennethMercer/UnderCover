// Signing in with Discord through catcave's Supabase project (the relay accepts its logins and nobody else's). The
// shell speaks Supabase Auth's PKCE flow itself, a few requests, so no library runs on this page:
//   1. a random verifier is kept in sessionStorage; the browser goes to /authorize with its SHA-256 (the challenge);
//   2. Discord, then Supabase, send the browser back here with ?code=…;
//   3. the code and the verifier are exchanged for the session (POST /token?grant_type=pkce), and the code leaves the
//      address bar at once.
// The session (an access token for an hour and a refresh token) is kept in localStorage on this site. No cookies.
// Tokens travel only in POST bodies and the Authorization header, never in a URL.

import { SITE, onSite } from "./store.js";

export const SUPABASE = "https://trufuzbpuagdbhcnuqnr.supabase.co";
const KEY = "sb_publishable_mlwGGqoYMZn6GXfsYxL_bw_BnbAXGNA";   // catcave's publishable key: public by design
const STORE = "uc-remote-login", VERIFIER = "uc-remote-pkce", BACK = "uc-remote-back";
const SKEW = 60;   // refresh this many seconds before the token ends

const b64u = bytes => btoa(String.fromCharCode(...bytes)).replace(/\+/g, "-").replace(/\//g, "_").replace(/=+$/, "");

function guard() { if (!onSite()) throw new Error("UnderCover Remote runs only at " + SITE); }

async function post(path, body, token) {
  const r = await fetch(SUPABASE + path, {
    method: "POST", credentials: "omit", cache: "no-store", referrerPolicy: "no-referrer",
    headers: Object.assign({ "Content-Type": "application/json", apikey: KEY }, token ? { Authorization: "Bearer " + token } : {}),
    body: JSON.stringify(body || {}),
  });
  const text = (await r.text()).slice(0, 65536);
  let data = null;
  try { data = text ? JSON.parse(text) : null; } catch { data = null; }
  if (!r.ok) { const e = new Error("The sign-in service said no."); e.status = r.status; throw e; }
  return data;
}

function keep(s) {
  if (!s || typeof s.access_token !== "string" || typeof s.refresh_token !== "string") throw new Error("The sign-in service sent something unexpected.");
  const now = Math.floor(Date.now() / 1000);
  const exp = Number.isFinite(s.expires_at) ? s.expires_at : now + (Number.isFinite(s.expires_in) ? s.expires_in : 3600);
  const u = s.user && typeof s.user === "object" ? s.user : {};
  const meta = u.user_metadata && typeof u.user_metadata === "object" ? u.user_metadata : {};
  const name = [meta.full_name, meta.name, meta.preferred_username, meta.user_name].find(x => typeof x === "string" && x) || "";
  const kept = { access: s.access_token, refresh: s.refresh_token, exp, sub: typeof u.id === "string" ? u.id : "", name: name.slice(0, 60) };
  localStorage.setItem(STORE, JSON.stringify(kept));
  return kept;
}

function stored() {
  try {
    const s = JSON.parse(localStorage.getItem(STORE) || "null");
    return s && typeof s.access === "string" && typeof s.refresh === "string" ? s : null;
  } catch { return null; }
}

// Who is signed in here: {sub, name} or null. Cheap: no request.
export function who() { const s = stored(); return s ? { sub: s.sub, name: s.name } : null; }

// Off to Discord. back: where to land afterwards on this site (a path and fragment, e.g. "/link#…"), kept in this tab.
export async function signIn(back = "/") {
  guard();
  const verifier = b64u(crypto.getRandomValues(new Uint8Array(48)));
  const challenge = b64u(new Uint8Array(await crypto.subtle.digest("SHA-256", new TextEncoder().encode(verifier))));
  sessionStorage.setItem(VERIFIER, verifier);
  if (typeof back === "string" && back.startsWith("/") && !back.startsWith("//")) sessionStorage.setItem(BACK, back.slice(0, 4096));
  const q = new URLSearchParams({ provider: "discord", redirect_to: SITE + "/", code_challenge: challenge, code_challenge_method: "s256" });
  location.assign(`${SUPABASE}/auth/v1/authorize?${q}`);
}

// On every load: finish a sign-in that just came back (?code=…), or say why it failed (?error=…). Returns the place to
// go back to ("/link#…") when there was one, else null. The address bar is cleaned either way.
export async function finish() {
  guard();
  const q = new URLSearchParams(location.search);
  const code = q.get("code"), err = q.get("error_description") || q.get("error");
  if (!code && !err) return null;
  history.replaceState(null, "", location.pathname + location.hash);
  const verifier = sessionStorage.getItem(VERIFIER);
  const back = sessionStorage.getItem(BACK);
  sessionStorage.removeItem(VERIFIER);
  sessionStorage.removeItem(BACK);
  if (err) throw new Error("Discord sign-in didn't finish: " + String(err).slice(0, 120));
  if (!verifier) throw new Error("That sign-in started in another tab. Sign in again here.");
  keep(await post("/auth/v1/token?grant_type=pkce", { auth_code: code, code_verifier: verifier }));
  return back || "/";   // (never null after a sign-in: null means none happened)
}

let refreshing = null;
// A current access token (refreshed when near its end), or null when signed out.
export async function token() {
  guard();
  const s = stored();
  if (!s) return null;
  if (s.exp - SKEW > Date.now() / 1000) return s.access;
  if (!refreshing) refreshing = post("/auth/v1/token?grant_type=refresh_token", { refresh_token: s.refresh })
    .then(keep, e => { if (e.status >= 400 && e.status < 500) localStorage.removeItem(STORE); throw e; })
    .finally(() => { refreshing = null; });
  return (await refreshing).access;
}

export async function signOut() {
  guard();
  const s = stored();
  localStorage.removeItem(STORE);
  if (s) { try { await post("/auth/v1/logout?scope=local", {}, s.access); } catch { /* signed out here either way */ } }
}

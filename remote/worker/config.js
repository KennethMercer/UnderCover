// UnderCover Remote's relay: the fixed facts and the limits, in one place. Nothing here is secret.

// The page that may use the relay (the shell), and the Supabase project whose Discord logins it accepts. The project
// is pinned: a token is never asked where it came from.
export const ORIGIN = "https://undercover.catcave.gg";
export const SUPABASE = "https://trufuzbpuagdbhcnuqnr.supabase.co";
export const ISSUER = SUPABASE + "/auth/v1";
export const JWKS_URL = ISSUER + "/.well-known/jwks.json";

// The account's Durable Object requests are shared with catcave's own Workers (100,000 a day on Workers Free).
// The relay keeps itself to DAY of them, and to these shares.
export const DAY = 25000;          // everything the relay may use in a day (UTC)
export const PER_PC = 8000;        // one account's PCs, together
export const PER_SUB = 8000;       // one Discord account
export const PRE_DAY = 2000;       // connections that never got as far as a PC vouching for them
export const ANON_DAY = 500;       // wrong tries at a PC's secret (the one thing here that needs no login)
export const BLOCK = 250;          // what a Relay asks the Ledger for at a time (never one call per message)
export const PCS_PER_SUB = 3;

// What a connection costs before a PC has vouched for it, charged as it connects: the Ledger's call, the connection,
// at most PRE_MSGS messages from the browser and PRE_PC_MSGS from the PC about it.
export const PRE_MSGS = 4;
export const PRE_PC_MSGS = 2;
export const PRE_BYTES = 4096;
export const PRE_SECONDS = 10;
export const CLIENT_COST = 2 + PRE_MSGS + PRE_PC_MSGS;
export const PC_COST = 2;          // a PC's connection: the Ledger's call and the connection
export const PRE_PER_IP = 2;       // connections waiting for a PC's word, from one address, at one PC
export const PRE_PER_PC = 4;
export const SESSIONS = 8;         // vouched-for sessions at one PC

export const TICKET_SECONDS = 60;
export const PASS_DAYS = 30;       // a PC's pass: how long it reconnects without showing its secret again
export const ASSERT_SECONDS = 300;
export const MAX_RELAY = 1 << 20;  // one relay message (remote/web/wire.js)
export const MAX_BODY = 8192;      // a POST to the relay
export const MAX_NOTE = 256;       // one of the relay's own JSON notes

// Before anything is checked: requests from one address (an IPv6 address counts as its /64), in one Worker isolate.
// Best effort; the Ledger's daily ceilings are the real bound.
export const IP_BURST = 20;
export const IP_WINDOW_MS = 10000;

// WebSocket close codes the two ends understand.
export const CLOSE = {
  replaced: 4000,   // another connection for the same PC took over
  offline: 4001,    // the PC went away
  preauth: 4002,    // too much, or too long, before the PC vouched for the session
  dropped: 4003,    // the PC ended the session
  unknown: 4004,    // this PC isn't registered (any more)
  full: 4008,       // the PC's places are taken
  busy: 4009,       // too many are waiting for this PC's word
  resting: 4290,    // the day's budget is used up: back at 00:00 UTC
  pcShare: 4291,    // this PC's account has used its PCs' share of the day
  subShare: 4292,   // this account has used its share of the day
};

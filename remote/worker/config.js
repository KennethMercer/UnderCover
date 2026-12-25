// UnderCover Remote's relay: the fixed facts and the limits, in one place. Nothing here is secret.

// The page that may use the relay (the shell), and the Supabase project whose Discord logins it accepts. The project
// is pinned: a token is never asked where it came from.
// The sites whose pages may use this relay, in the host's order (the first is where a PC's invite links point). The
// relay publishes this list signed (GET /relay/sites). Raise SITES_V by hand with EVERY change to SITES, once the list
// has been published: a PC refuses a lower v than the list it kept, and a different list under the same v. Each site
// is an https origin only (no path, no last slash), at most 100 characters, 1 to 8 of them, none twice.
export const SITES = ["https://goundercover.app"];
export const SITES_V = 1;
export const ORIGIN = SITES[0];
export const SUPABASE = "https://raydsuowrphalwtaiaog.supabase.co";
export const ISSUER = SUPABASE + "/auth/v1";
export const JWKS_URL = ISSUER + "/.well-known/jwks.json";

// The account's requests (100,000 a day on Workers Free) are shared with the site's own Worker at goundercover.app.
// The relay keeps itself to DAY of them, and to these shares.
export const DAY = 25000;          // everything the relay may use in a day (UTC)
export const PER_PC = 8000;        // one account's PCs, together
export const PER_SUB = 8000;       // one Discord account
// What one PC's strangers (accounts it hasn't let in within KNOWN_DAYS) may cost in a day before it vouches for them.
// Per PC, never one pool for the whole relay: strangers at one PC can't keep anyone out of another, and the PC's
// owner and the accounts it knows never draw on it (the maintainers' notes, prepool).
export const PRE_PC_DAY = 400;
export const KNOWN_PER_PC = 32;   // accounts a PC has let in that the Ledger remembers for it (the latest)
export const KNOWN_DAYS = 30;     // ...for this long after the PC last let them in
export const ANON_DAY = 1500;      // tries at a PC's secret that opened nothing (the one thing here that needs no login)
export const WAIT_PER_SUB = 30;    // one account's connections that reached a PC and weren't vouched for (yet), a day
// ...and an owner's at their own PCs, counted apart, per address (an IPv6 /48): a login alone can learn its PCs' pcids
// (/relay/pcs), so someone signed in to the owner's Discord could otherwise spend the PCs' whole share on connections
// each PC refuses. Per address, so that from one place they shut out that place only, never the owner's own devices
// elsewhere (the relay can't tell them apart before the PC vouches). A vouch gives its connection back.
export const OWN_WAIT_PER_SUB = 30;
export const LOOKS_PER_HOUR = 30;  // one account's lists of its own PCs (/relay/pcs), an hour
export const REPORT_AFTER = 4;     // a Relay tells the Ledger its PC's vouches once this many are untold (and as the PC goes)
// Tries at a PC's secret from one address (an IPv6 address counts as its /48 here): a wrong secret at a registered PC, and a
// PC nobody has registered yet (a PC waiting for its owner to link it asks every few seconds, for up to ten minutes).
export const WRONG_PER_IP_HOUR = 3;
export const EARLY_PER_IP_HOUR = 60;
export const EARLY_PER_IP_DAY = 150;
export const BLOCK = 250;          // what a Relay asks the Ledger for at a time (never one call per message)
export const PCS_PER_SUB = 3;
export const UNLINK_IDLE_DAYS = 30;   // a PC offline and unseen this long may be unlinked by its owner's login alone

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
  waits: 4293,      // this account has had too many connections today that no PC let in
};

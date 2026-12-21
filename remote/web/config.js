// The shell's fixed facts, in one place. Nothing here is secret. The page's policy (index.html's meta and _headers)
// names the same hosts; smoke builds the expected policy from this file and compares (the maintainers' notes, Remote).

export const SITE = "https://undercover.catcave.gg";
export const RELAY_HTTP = SITE + "/relay";
export const RELAY_WS = "wss://undercover.catcave.gg/relay";
// catcave's Supabase project, whose Discord logins the relay accepts (remote/worker/config.js pins the same one)
export const SUPABASE = "https://trufuzbpuagdbhcnuqnr.supabase.co";
export const SUPABASE_KEY = "sb_publishable_mlwGGqoYMZn6GXfsYxL_bw_BnbAXGNA";   // its publishable key: public by design

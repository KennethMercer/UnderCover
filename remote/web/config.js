// The shell's fixed facts, in one place. Nothing here is secret. The page's policy (index.html's meta and _headers)
// names the same hosts; smoke builds the expected policy from this file and compares (the maintainers' notes, Remote).

export const SITE = "https://goundercover.app";
export const RELAY_HTTP = SITE + "/relay";
export const RELAY_WS = "wss://goundercover.app/relay";
// UnderCover's own Supabase project, whose Discord logins the relay accepts (remote/worker/config.js pins the same one)
export const SUPABASE = "https://raydsuowrphalwtaiaog.supabase.co";
export const SUPABASE_KEY = "sb_publishable_S3mqK8Ge_h_s4bT476yUgw_P-m-RBZ8";   // its publishable key: public by design

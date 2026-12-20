// UnderCover Remote's JS checks under Node (20 or newer): node remote/tests/node.mjs
// Exit code 0 when every check passes. The same checks run in a browser from index.html.
import { readFile } from "node:fs/promises";
import { run } from "./tests.js";

const load = async name => JSON.parse(await readFile(new URL("../../tests/" + name, import.meta.url), "utf8"));
const res = await run(load);
for (const r of res) console.log(`${r.ok ? "PASS" : "FAIL"}  ${r.name}: ${r.note} (${r.ms} ms)`);
const bad = res.filter(r => !r.ok).length;
console.log(bad ? `${bad} of ${res.length} failed` : `all ${res.length} passed`);
process.exit(bad ? 1 : 0);

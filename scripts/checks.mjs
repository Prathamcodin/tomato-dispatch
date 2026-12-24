// The checks of the start page from a terminal, against any server in test mode:
//
//   node --experimental-eventsource scripts/checks.mjs [http://localhost:8000]        (Node 22.7 or newer)
//
// The very same files the browser loads, so this also notices when one of them is broken.

const base = process.argv[2] ?? "http://localhost:8000";
const { fetch, EventSource } = globalThis;
if (!EventSource) {
  console.error("Start it with: node --experimental-eventsource scripts/checks.mjs");
  process.exit(2);
}
globalThis.fetch = (path, options) => fetch(new URL(path, base), options);
globalThis.EventSource = class extends EventSource {
  constructor(path) { super(new URL(path, base)); }
};

const { AREAS, run } = await import("../app/pages/js/checks.js");
const checks = AREAS.flatMap((area) => area.checks.map((check) => ({ area: area.name, check })));
const started = performance.now();
const results = await Promise.all(checks.map(async ({ area, check }) => ({ area, name: check.name, ...(await run(check)) })));

for (const [i, { area, name, passed, seconds, lines }] of results.entries()) {
  if (results[i - 1]?.area !== area) console.log(`\n${area}`);
  console.log(`  ${passed ? "✓" : "✗"} ${name} (${seconds.toFixed(1)} s)`);
  for (const { good, text, evidence } of lines) console.log(`      ${good ? "·" : "✗"} ${text}${evidence ? `\n          ${evidence}` : ""}`);
}
const passed = results.filter((result) => result.passed).length;
console.log(`\n${passed} of ${results.length} passed in ${Math.round((performance.now() - started) / 1000)} seconds, ${base}`);
process.exit(passed === results.length ? 0 : 1);

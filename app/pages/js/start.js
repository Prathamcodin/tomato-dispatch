// The start page. It has no way in of its own: everything it does is a request to the public API, as the apps would send it.
// Names and answers from the server are only ever put on the page as text.

import { World, call } from "./api.js";
import { AREAS, run } from "./checks.js";
import * as stories from "./stories.js";

const $ = (id) => document.getElementById(id);
const make = (kind, name, text) => {
  const element = document.createElement(kind);
  if (name) element.className = name;
  if (text) element.textContent = text;
  return element;
};

// ---------- stories: one at a time, they share the map

for (const button of document.querySelectorAll("[data-story]")) {
  button.onclick = async () => {
    const buttons = document.querySelectorAll("[data-story]");
    buttons.forEach((b) => { b.disabled = true; b.classList.toggle("on", b === button); });
    $("story").hidden = false;
    $("steps").replaceChildren();
    $("phones").replaceChildren();
    $("map").replaceChildren();
    $("story").scrollIntoView({ behavior: "smooth" });
    try {
      await stories[button.dataset.story]();
    } catch (error) {
      stories.line(false, `It stopped here. ${error.message}`, "Try again in a moment, or look at /health");
    }
    await stories.curtain();
    buttons.forEach((b) => { b.disabled = false; });
  };
}

// ---------- checks

const AT_ONCE = 4; // a browser opens six connections to one server, unless it speaks HTTP/2
const rows = [];

function rowFor(check) {
  const row = make("details");
  const summary = row.appendChild(make("summary"));
  summary.append(make("span", "", check.name));
  const button = summary.appendChild(make("button", "quiet", "Check"));
  const proof = row.appendChild(make("ul", "proof"));

  const look = async () => {
    row.className = "going";
    button.disabled = true;
    const result = await run(check);
    proof.replaceChildren(...result.lines.map(({ good, text, evidence }) => {
      const item = make("li", good ? "" : "bad", text);
      if (evidence) item.append(make("small", "", evidence));
      return item;
    }));
    row.className = result.passed ? "passed" : "failed";
    row.open ||= !result.passed;
    summary.querySelector("time")?.remove();
    button.before(make("time", "", `${result.seconds.toFixed(1)} s`));
    button.remove();
    return result.passed;
  };
  button.onclick = async (event) => {
    event.preventDefault(); // do not fold the row in or out
    if (await look()) row.open = true;
  };
  return { row, look };
}

for (const area of AREAS) {
  const box = $("areas").appendChild(make("div", "area"));
  const title = box.appendChild(make("div"));
  title.append(make("h3", "", area.name), make("p", "", area.asks));
  const list = box.appendChild(make("div"));
  for (const check of area.checks) {
    rows.push(rowFor(check));
    list.append(rows.at(-1).row);
  }
}

$("all").onclick = async () => {
  $("all").disabled = true;
  $("progress").hidden = false;
  const started = performance.now();
  const waiting = [...rows].sort((a, b) => /30 seconds/.test(b.row.textContent) - /30 seconds/.test(a.row.textContent)); // the longest first
  let [passed, done] = [0, 0];
  await Promise.all(Array.from({ length: AT_ONCE }, async () => {
    for (let next = waiting.shift(); next; next = waiting.shift()) {
      const good = await next.look(); // not `passed += await`: that would add to what it was before the check
      passed += good;
      done += 1;
      $("progress").value = done / rows.length;
      $("sum").textContent = `${passed} of ${rows.length} passed${done > passed ? `, ${done - passed} failed` : ""}`;
    }
  }));
  $("sum").textContent += `, in ${Math.round((performance.now() - started) / 1000)} seconds`;
  $("progress").hidden = true;
  $("all").disabled = false;
  $("all").textContent = "Check everything again";
};

// ---------- test logins

$("make").onclick = async () => {
  const cells = (kind, ...content) => {
    const row = make("tr");
    for (const cell of content) row.appendChild(make(kind)).append(cell);
    return row;
  };
  const token = (role, value) => {
    const field = Object.assign(make("input"), { readOnly: true, value, onclick: () => field.select() });
    field.setAttribute("aria-label", `Token of the ${role}`);
    return field;
  };
  try {
    const world = await World.create();
    const people = Object.entries({ customer: world.customer, restaurant: world.kitchen, rider: world.riders[0] });
    $("logins").replaceChildren(cells("th", "Role", "id", "Token (click, then copy)"), ...people.map(([role, who]) => cells("td", role, who.id, token(role, who.token))));
  } catch (error) {
    $("logins").replaceChildren(cells("td", error.message));
  }
};

// ---------- how it stands right now

async function facts() {
  const { ok, data } = await call("GET", "/api/live/map");
  if (!ok) return;
  $("twice").textContent = data.numbers.invariants.orders_with_two_accepted_offers;
  $("orders").textContent = Object.values(data.numbers.orders_by_status).reduce((sum, n) => sum + n, 0).toLocaleString("en-IN");
  $("over").textContent = data.numbers.invariants.riders_over_capacity;
  $("first-offer").textContent = data.numbers.first_offer_ms == null ? "–" : `${Math.round(data.numbers.first_offer_ms)} ms`;
  $("facts").hidden = false;
}

// Nearly all of it needs the test hook, which only exists in test mode. For programs this same address says in JSON whether it is on.
const { data: server } = await call("GET", "/", { headers: { Accept: "application/json" } });
for (const id of ["try", "live", "people"]) $(id).hidden = !server.live_map;
if (server.live_map) {
  await facts();
  setInterval(facts, 10_000);
}

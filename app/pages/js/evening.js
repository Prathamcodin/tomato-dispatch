// Plays the same rush evening twice, side by side. Recorded with `python scripts/lab.py --replay app/pages/evening.json`:
// metres from the middle of town, and seconds. Nothing is asked from the server here but that one file.

const $ = (id) => document.getElementById(id);
const BEGINS = 18.5 * 3600; // the clock on the wall when the recording starts
const VIEW_KM = 4.6; // from the middle of the picture to its upper edge
const TRAIL_SECONDS = 600;
const [START_AT, LABEL_AT] = [50 * 60, 145 * 60]; // 19:20, when it begins to get busy, and 20:55

// ---------- the recording

function read(side) {
  // Each rider: when, x, y, how many meals they have from there on, and so forth.
  const riders = side.riders.map((flat) => {
    const track = [];
    for (let i = 0; i < flat.length; i += 4) track.push({ at: flat[i], x: flat[i + 1], y: flat[i + 2], meals: flat[i + 3] });
    return track;
  });
  const orders = side.orders.map(([ready, assigned, , delivered, x, y, , , unavoidable]) => ({ ready, assigned, delivered, x, y, extra: delivered - ready - unavoidable }));
  const done = [...orders].sort((a, b) => a.delivered - b.delivered);
  let sum = 0;
  for (const order of done) order.sumOfExtra = sum += order.extra;
  return { riders, orders, done, report: side.report };
}

/** The last entry of a sorted list that is not after `at`, by halving. */
function lastBefore(list, at, key) {
  let [low, high] = [0, list.length];
  while (low < high) {
    const middle = (low + high) >> 1;
    if (list[middle][key] <= at) low = middle + 1;
    else high = middle;
  }
  return low - 1;
}

function whereIs(track, i, at) {
  if (i < 0) return null;
  const [from, to] = [track[i], track[i + 1]];
  if (!to) return from;
  const share = to.at > from.at ? (at - from.at) / (to.at - from.at) : 1;
  return { x: from.x + (to.x - from.x) * share, y: from.y + (to.y - from.y) * share, meals: from.meals };
}

// ---------- the pictures

/** A canvas that is sharp on every screen, with its size in the page's own pixels. */
function sharp(canvas) {
  const { width, height } = canvas.getBoundingClientRect();
  const scale = window.devicePixelRatio || 1;
  if (canvas.width !== Math.round(width * scale)) {
    canvas.width = Math.round(width * scale);
    canvas.height = Math.round(height * scale);
  }
  const pen = canvas.getContext("2d");
  pen.setTransform(scale, 0, 0, scale, 0, 0);
  pen.clearRect(0, 0, width, height);
  return { pen, width, height };
}

const [FOOD, EMPTY] = ["95, 214, 162", "255, 106, 77"];

/** From yellow to red in a quarter of an hour. */
function heat(minutes) {
  const share = Math.min(1, minutes / 15);
  return `rgb(255, ${Math.round(207 - 140 * share)}, ${Math.round(92 - 40 * share)})`;
}

function drawCity(canvas, side, kitchens, at) {
  const { pen, width, height } = sharp(canvas);
  const scale = height / (2 * VIEW_KM * 1000);
  const middle = [0, 1].map((axis) => kitchens.reduce((sum, kitchen) => sum + kitchen[axis], 0) / kitchens.length);
  const place = (x, y) => [width / 2 + (x - middle[0]) * scale, height / 2 - (y - middle[1]) * scale];
  pen.lineCap = "round";

  pen.fillStyle = "#574f47";
  for (const [x, y] of kitchens) {
    const [left, top] = place(x, y);
    pen.fillRect(left - 2.5, top - 2.5, 5, 5);
  }

  for (const track of side.riders) {
    const last = lastBefore(track, at, "at");
    const here = whereIs(track, last, at);
    if (!here) continue;
    // Where they came from, fading.
    let to = here;
    for (let i = last; i >= 0 && at - track[i].at < TRAIL_SECONDS; i--) {
      const fade = 1 - (at - track[i].at) / TRAIL_SECONDS;
      if (track[i].x !== to.x || track[i].y !== to.y) {
        pen.strokeStyle = `rgba(${track[i].meals ? FOOD : EMPTY}, ${0.12 + 0.5 * fade})`;
        pen.lineWidth = 1.6;
        pen.beginPath();
        pen.moveTo(...place(track[i].x, track[i].y));
        pen.lineTo(...place(to.x, to.y));
        pen.stroke();
      }
      to = track[i];
    }
    const next = track[last + 1];
    const moving = next && (next.x !== track[last].x || next.y !== track[last].y);
    pen.fillStyle = here.meals ? `rgb(${FOOD})` : moving ? `rgb(${EMPTY})` : "#cfc6bb";
    pen.beginPath();
    pen.arc(...place(here.x, here.y), 3.4, 0, 7);
    pen.fill();
  }

  const spots = new Map(); // meals waiting in the same kitchen are one spot
  let [waiting, oldest] = [0, 0];
  for (const order of side.orders) {
    if (order.ready > at || order.assigned <= at) continue;
    waiting += 1;
    oldest = Math.max(oldest, at - order.ready);
    const spot = spots.get(order.x * 1e6 + order.y) || { ...order, meals: 0, since: at };
    spot.meals += 1;
    spot.since = Math.min(spot.since, order.ready);
    spots.set(order.x * 1e6 + order.y, spot);
  }
  for (const spot of spots.values()) {
    pen.fillStyle = heat((at - spot.since) / 60);
    pen.globalAlpha = 0.9;
    pen.beginPath();
    pen.arc(...place(spot.x, spot.y), 3.5 + 2.6 * Math.sqrt(spot.meals), 0, 7);
    pen.fill();
    pen.globalAlpha = 1;
    if (spot.meals > 1) {
      pen.fillStyle = "#171310";
      pen.font = "600 10px system-ui, sans-serif";
      pen.textAlign = "center";
      pen.textBaseline = "middle";
      pen.fillText(spot.meals, ...place(spot.x, spot.y));
    }
  }
  return { waiting, oldest };
}

function drawChart(canvas, sides, at, until) {
  const { pen, width, height } = sharp(canvas);
  const most = Math.max(...sides.flatMap((side) => side.curve));
  const place = (i, value) => [(i * 60 * width) / until, height - 20 - (value * (height - 34)) / most];
  pen.font = "12px system-ui, sans-serif";
  pen.fillStyle = "#6f675f";
  pen.textAlign = "left";
  pen.fillText("meals waiting for a rider", 0, 10);
  for (let hour = Math.ceil(BEGINS / 3600); hour * 3600 - BEGINS < until; hour++) {
    const left = ((hour * 3600 - BEGINS) * width) / until;
    pen.fillRect(left, height - 20, 1, 5);
    if (left + 36 < width) pen.fillText(`${hour % 24}:00`, left + 4, height - 6);
  }
  for (const [side, color] of [[sides[0], "#d8341c"], [sides[1], "#177a4c"]]) {
    for (const [strength, end] of [[0.25, side.curve.length], [1, Math.floor(at / 60) + 1]]) {
      pen.globalAlpha = strength;
      pen.strokeStyle = color;
      pen.lineWidth = 2;
      pen.beginPath();
      side.curve.slice(0, end).forEach((value, i) => pen.lineTo(...place(i, value)));
      pen.stroke();
    }
    const later = LABEL_AT / 60; // where the two are well apart
    const [left, top] = place(later, side.curve[later]);
    pen.fillStyle = color;
    pen.fillText(side.name, left, top + (side.name === "now" ? 18 : -10));
  }
  pen.globalAlpha = 0.5;
  pen.fillStyle = "#1d1a17";
  pen.fillRect((at * width) / until, 14, 1, height - 34);
  pen.globalAlpha = 1;
}

// ---------- playing

const minutes = (seconds) => `${Math.round(seconds / 60)} min`;
const clock = (at) => {
  const wall = Math.floor((BEGINS + at) / 60);
  return `${Math.floor(wall / 60) % 24}:${String(wall % 60).padStart(2, "0")}`;
};

function show(section, side, kitchens, at) {
  const say = (what, text) => { section.querySelector(`[data-is=${what}]`).textContent = text; };
  const { waiting, oldest } = drawCity(section.querySelector("canvas"), side, kitchens, at);
  const delivered = lastBefore(side.done, at, "delivered") + 1;
  say("waiting", waiting);
  say("oldest", minutes(oldest));
  say("delivered", delivered);
  say("extra", delivered ? minutes(side.done[delivered - 1].sumOfExtra / delivered) : "–");
}

function fillTable(rush) {
  const [before, now] = [rush["before: 10 seconds = 1 km"], rush["now: 5 minutes = 1 km"]];
  const rows = [
    ["Extra wait, average", "extra_wait", " min"], ["Extra wait, the slowest 5%", "extra_wait_p95", " min"], ["Extra wait, the longest", "extra_wait_longest", " min"],
    ["Extra wait at the edge of town", "extra_wait_at_the_edge", " min"], ["Kilometres per order", "km_per_order", " km"],
  ];
  $("table").replaceChildren(...rows.map(([name, key, unit]) => {
    const row = document.createElement("tr");
    const digits = unit === " km" ? 1 : 0;
    for (const text of [name, before[key].toFixed(digits) + unit, now[key].toFixed(digits) + unit, `−${Math.round(100 - (100 * now[key]) / before[key])}%`]) row.insertCell().textContent = text;
    return row;
  }));
}

const recording = await (await fetch("/pages/evening.json")).json();
const sides = recording.sides.map(read);
const until = Math.max(...sides.flatMap((side) => side.orders.map((order) => order.delivered)));
sides.forEach((side, i) => {
  side.name = i ? "now" : "before";
  side.curve = Array.from({ length: Math.ceil(until / 60) }, (_, m) => side.orders.filter((o) => o.ready <= m * 60 && o.assigned > m * 60).length);
});
fillTable(recording.averages);

let [at, playing, before] = [START_AT, !matchMedia("(prefers-reduced-motion: reduce)").matches, null];
$("when").max = until;

function draw() {
  show($("before"), sides[0], recording.kitchens, at);
  show($("now"), sides[1], recording.kitchens, at);
  drawChart($("chart"), sides, at, until);
  $("when").value = at;
  $("clock").textContent = clock(at);
}

function step(time) {
  if (playing) {
    at = Math.min(until, at + ((time - (before ?? time)) / 1000) * Number($("speed").value));
    if (at >= until) playing = false;
    draw();
  }
  before = time;
  $("play").textContent = playing ? "Pause" : at >= until ? "Again" : "Play";
  requestAnimationFrame(step);
}

$("play").onclick = () => {
  if (at >= until) at = 0;
  playing = !playing;
};
$("when").oninput = () => {
  at = Number($("when").value);
  draw();
};
addEventListener("resize", draw);
draw();
requestAnimationFrame(step);

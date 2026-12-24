// The start page. It has no way in of its own: everything it does is a request to the public API, as the apps would send it.
// Names and answers from the server are only ever put on the page as text.

const $ = (id) => document.getElementById(id);
const wait = (ms) => new Promise((done) => setTimeout(done, ms));
const late = async (what) => { await wait(10_000); throw new Error(`${what} within 10 seconds`); };
const BENGALURU = { lat: 12.9716, lng: 77.5946 };

async function call(method, path, { token, body, headers } = {}) {
  const started = performance.now();
  const answer = await fetch(path, {
    method,
    headers: {
      ...(body && { "Content-Type": "application/json" }),
      ...(token && { Authorization: `Bearer ${token}` }),
      ...headers,
    },
    body: body && JSON.stringify(body),
  });
  const data = await answer.json().catch(() => ({}));
  return { status: answer.status, ok: answer.ok, data, ms: Math.round(performance.now() - started) };
}

async function newPeople(riders) {
  const made = await call("POST", "/api/eval/actors", { body: { riders, restaurants: 1, customers: 1, near: BENGALURU } });
  if (!made.ok) throw new Error(made.data.error?.message || `The server answered ${made.status}`);
  return made;
}

// ---------- live connections ----------

const streams = new Set();

/** An app that stays connected: `hears` gets whatever the server pushes to it. */
function connect(path, who, hears) {
  const stream = new EventSource(`${path}?token=${encodeURIComponent(who.token)}`);
  stream.onmessage = (event) => hears(JSON.parse(event.data));
  streams.add(stream);
  return stream;
}

function hangUp(...which) {
  for (const stream of which) {
    stream.close();
    streams.delete(stream);
  }
}

/** The customer's app. */
const WORDS = { PLACED: "Waiting for the payment", ACCEPTED: "The kitchen is cooking", READY: "The food is ready", PICKED_UP: "On the way", DELIVERED: "Delivered" };
function follow(order, customer) {
  const seen = { updates: 0, status: "" };
  connect(`/api/orders/${order.id}/track`, customer, (news) => {
    if (news.type === "closed" || !news.status) return;
    seen.updates += 1;
    seen.status = news.status;
    $("status").textContent = WORDS[news.status] || news.status;
    const eta = news.status === "DELIVERED" || news.eta_minutes == null ? "" : `about ${news.eta_minutes} min, `;
    $("eta").textContent = `${eta}${seen.updates} live updates`;
  });
  return seen;
}

/** The riders' apps. Returns once all are connected, with a promise of the first offer that any of them gets. */
async function phones(riders) {
  let rings;
  const firstOffer = new Promise((done) => { rings = done; });
  const apps = [];
  const connected = riders.map((rider) => new Promise((done) => {
    apps.push(connect(`/api/riders/${rider.id}/stream`, rider, (news) => {
      if (news.type === "connected") done();
      if (news.type === "offer") rings({ rider, offer: news, at: performance.now() });
    }));
  }));
  await Promise.race([Promise.all(connected), late("The riders' apps did not connect")]);
  // Without HTTP/2 a browser keeps no more than six connections to one server, so they hang up when they are not needed.
  return { firstOffer: firstOffer.finally(() => hangUp(...apps)) };
}

// ---------- what is shown ----------

function line(good, text, request) {
  const item = $("steps").appendChild(document.createElement("li"));
  item.className = good ? "" : "bad";
  item.append(text);
  item.appendChild(document.createElement("small")).textContent = request;
  item.scrollIntoView({ block: "nearest" });
}

const km = (a, b) => Math.hypot(a.lat - b.lat, (a.lng - b.lng) * Math.cos((a.lat * Math.PI) / 180)) * 111.2;

/** Draws everybody on a square that is just big enough. */
function drawMap(kitchen, home, riders) {
  const all = [kitchen, home, ...riders];
  const middle = (key) => (Math.min(...all.map((p) => p[key])) + Math.max(...all.map((p) => p[key]))) / 2;
  const center = { lat: middle("lat"), lng: middle("lng") };
  const scale = 43 / Math.max(...all.map((p) => km(center, p)));
  const place = (dot, { lat, lng }) => {
    const [right, up] = [km(center, { ...center, lng }) * Math.sign(lng - center.lng), km(center, { ...center, lat }) * Math.sign(lat - center.lat)];
    dot.style.setProperty("cx", `${50 + right * scale}px`);
    dot.style.setProperty("cy", `${50 - up * scale}px`);
  };
  const draw = (kind, at) => {
    const dot = $("map").appendChild(document.createElementNS("http://www.w3.org/2000/svg", "circle"));
    dot.setAttribute("class", kind);
    dot.setAttribute("r", "3");
    place(dot, at);
    return dot;
  };
  $("map").replaceChildren();
  draw("kitchen", kitchen);
  draw("home", home);
  const dots = new Map(riders.map((rider) => [rider.id, draw("rider", rider)]));
  return { choose: (rider) => dots.get(rider.id).classList.add("chosen"), move: (rider, at) => place(dots.get(rider.id), at) };
}

// ---------- one order from beginning to end ----------

async function ride(rider, from, to, map) {
  for (let i = 1; i <= 10; i++) {
    const at = { lat: from.lat + ((to.lat - from.lat) * i) / 10, lng: from.lng + ((to.lng - from.lng) * i) / 10 };
    await call("POST", `/api/riders/${rider.id}/location`, { token: rider.token, body: at });
    map.move(rider, at);
    await wait(400);
  }
}

async function followOneOrder() {
  $("steps").replaceChildren();
  const world = await newPeople(3);
  const { riders, restaurants: [kitchen], customers: [customer] } = world.data;
  const map = drawMap(kitchen, customer, riders);
  line(true, "A restaurant, a customer and three riders appear in Bengaluru", `POST /api/eval/actors → ${world.status}, ${world.ms} ms`);

  const headers = { "Idempotency-Key": `start-page-${crypto.getRandomValues(new Uint32Array(3)).join("-")}` };
  const body = { restaurant_id: kitchen.id, items: [{ name: "Masala dosa", price: 120, quantity: 2 }] };
  const [one, two] = await Promise.all([1, 2].map(() => call("POST", "/api/orders", { token: customer.token, body, headers })));
  if (!one.ok) throw new Error(one.data.error?.message);
  const order = one.data;
  line(order.id === two.data.id, "The customer orders two dosas. Their phone sends it twice at the same moment, and it is still one order",
    `2 × POST /api/orders with one Idempotency-Key → ${one.status} and ${two.status}, the same id`);
  const seen = follow(order, customer);
  const say = (status, who) => call("POST", `/api/orders/${order.id}/status`, { token: who.token, body: { status } });

  const forged = await call("POST", "/api/payments/webhook", {
    body: { id: "evt_forged", type: "payment.succeeded", data: { order_id: order.id, amount: order.total } },
    headers: { "X-Signature": `t=${Math.floor(Date.now() / 1000)},v1=${"0".repeat(64)}` },
  });
  line(forged.status === 400, "Somebody sends a forged payment. It is refused", `POST /api/payments/webhook → ${forged.status} ${forged.data.error?.code}`);

  const paid = await call("POST", "/api/payments/mock/pay", { token: customer.token, body: { order_id: order.id } });
  line(paid.ok, "The real payment arrives, and the kitchen starts", `POST /api/payments/mock/pay → ${paid.status}, an event signed like the provider's`);
  const { firstOffer } = await phones(riders);
  await wait(1000);

  const pressed = performance.now();
  const ready = await say("READY", kitchen);
  const { rider, offer, at } = await Promise.race([firstOffer, late("Nobody was asked")]);
  map.choose(rider);
  const [near, ...others] = riders.map((r) => km(r, kitchen)).sort((a, b) => a - b);
  line(ready.ok && km(rider, kitchen) === near,
    `The food is ready. ${Math.round(at - pressed)} ms later the phone of the nearest rider rings: ${near.toFixed(1)} km away, the others ${others.map((d) => d.toFixed(1)).join(" and ")}`,
    `POST /api/orders/{id}/status READY → ${ready.status}, and the offer comes through GET /api/riders/{id}/stream`);

  const accept = (who) => call("POST", `/api/riders/${who.id}/offers/${offer.offer_id}/accept`, { token: who.token });
  const answers = await Promise.all([...Array(20).fill(rider), riders.find((r) => r !== rider)].map(accept));
  const stranger = answers.pop();
  const [yes, no] = [200, 409].map((status) => answers.filter((a) => a.status === status).length);
  const load = (await call("GET", `/api/riders/${rider.id}`, { token: rider.token })).data.active_orders;
  line(yes === 1 && no === 19 && !stranger.ok && load === 1,
    `They accept it 20 times at once. ${yes} counts, ${no} are refused, and they carry ${load} order. Another rider tries the same offer and gets nothing`,
    `20 × POST /api/riders/{id}/offers/{offerId}/accept → ${yes} × 200, ${no} × 409. The other rider: ${stranger.status}`);

  await ride(rider, rider, kitchen, map);
  const pickedUp = await say("PICKED_UP", rider);
  line(pickedUp.ok, "The rider collects the food. The customer sees every step", `10 × POST /api/riders/{id}/location, then PICKED_UP → ${pickedUp.status}`);

  const riding = ride(rider, kitchen, customer, map);
  await wait(1200);
  const question = "mera order kahan hai, kab aayega?";
  const reply = await call("POST", "/api/support/ask", { token: customer.token, body: { order_id: order.id, question } });
  const author = reply.data.source === "claude" ? "written by Claude, every fact checked against the database" : "written by plain code from the database, no AI asked";
  line(reply.ok, `The customer asks: “${question}” The answer: “${reply.data.answer}”`, `POST /api/support/ask → ${reply.status}, ${reply.ms} ms, ${author}`);

  await riding;
  const delivered = await say("DELIVERED", rider);
  for (let i = 0; i < 30 && seen.status !== "DELIVERED"; i++) await wait(100);
  line(delivered.ok && seen.status === "DELIVERED", `Delivered. The customer got ${seen.updates} live updates`,
    "GET /api/orders/{id}/track, one connection from the order to the door");
}

$("run").onclick = async () => {
  $("run").disabled = true;
  try {
    await followOneOrder();
  } catch (error) {
    line(false, `It stopped here. ${error.message}`, "Try again in a moment, or look at /healthz");
  }
  hangUp(...streams);
  $("run").disabled = false;
};

// ---------- test logins ----------

$("make").onclick = async () => {
  const row = (kind, ...cells) => {
    const tr = document.createElement("tr");
    for (const cell of cells) tr.appendChild(document.createElement(kind)).append(cell);
    return tr;
  };
  const tokenField = (role, token) => {
    const field = Object.assign(document.createElement("input"), { readOnly: true, value: token, onclick: () => field.select() });
    field.setAttribute("aria-label", `Token of the ${role}`);
    return field;
  };
  try {
    const { customers, restaurants, riders } = (await newPeople(1)).data;
    const people = Object.entries({ customer: customers[0], restaurant: restaurants[0], rider: riders[0] });
    $("logins").replaceChildren(row("th", "Role", "id", "Token (click, then copy)"),
      ...people.map(([role, { id, token }]) => row("td", role, id, tokenField(role, token))));
  } catch (error) {
    $("logins").replaceChildren(row("td", error.message));
  }
};

// Both need the test hook, which only exists in test mode. For programs this same address says in JSON whether it is on.
call("GET", "/", { headers: { Accept: "application/json" } }).then(({ data }) => {
  $("try").hidden = $("live").hidden = !data.live_map;
});

// Three stories, told while they happen. Each line is written when the server has answered, never before.

import { World, call, connect, hangUp, km, newKey, offset, until, wait } from "./api.js";
import { Stage } from "./stage.js";

const $ = (id) => document.getElementById(id);

export function line(good, text, request) {
  const item = $("steps").appendChild(document.createElement("li"));
  item.className = good ? "" : "bad";
  item.append(text);
  if (request) item.appendChild(document.createElement("small")).textContent = request;
  item.scrollIntoView({ block: "nearest", behavior: "smooth" });
}

// ---------- what the customer sees

const WORDS = { PLACED: "Waiting for the payment", ACCEPTED: "The kitchen is cooking", READY: "The food is ready", PICKED_UP: "On the way", DELIVERED: "Delivered" };

function phone(name) {
  const box = $("phones").appendChild(document.createElement("div"));
  const [who, status, eta] = ["who", "status", "eta"].map((part) => {
    const text = box.appendChild(document.createElement("div"));
    text.className = part;
    return text;
  });
  who.textContent = name;
  return { status, eta };
}

/** The customer's app: one connection from the order to the door. */
function follow(order, customer, name = "The customer's phone") {
  const seen = { updates: 0, status: "", etas: [] };
  const screen = phone(name);
  seen.stream = connect(`/api/orders/${order.id}/track`, customer, (news) => {
    if (news.type === "closed" || !news.status) return;
    seen.updates += 1;
    seen.status = news.status;
    seen.etas.push(news.eta_minutes);
    screen.status.textContent = news.status === "READY" && news.rider_id ? "The rider is on the way to the restaurant" : WORDS[news.status] || news.status;
    const eta = news.status === "DELIVERED" || news.eta_minutes == null ? "" : `about ${news.eta_minutes} min · `;
    screen.eta.textContent = `${eta}${seen.updates} live updates`;
  });
  return seen;
}

/** The riders' apps. Returns once all are connected, with a promise of the next offer that any of them gets. */
async function phones(riders) {
  let rings;
  const nextOffer = new Promise((done) => { rings = done; });
  const apps = [];
  await Promise.all(riders.map((rider) => new Promise((done) => {
    apps.push(connect(`/api/riders/${rider.id}/stream`, rider, (news) => {
      if (news.type === "connected") done();
      if (news.type === "offer") rings({ rider, offer: news, at: performance.now() });
    }));
  })));
  // Without HTTP/2 a browser keeps no more than six connections to one server, so they hang up when they are not needed.
  return { nextOffer: nextOffer.finally(() => hangUp(...apps)) };
}

const soon = (what, seconds = 10) => wait(seconds * 1000).then(() => { throw new Error(`${what} within ${seconds} seconds`); });

/** A rider rides there in a few steps, and sends their position each time as a phone does. */
async function ride(world, stage, rider, to, steps = 8) {
  const start = { lat: rider.lat, lng: rider.lng };
  for (let i = 1; i <= steps; i++) {
    Object.assign(rider, { lat: start.lat + ((to.lat - start.lat) * i) / steps, lng: start.lng + ((to.lng - start.lng) * i) / steps });
    await call("POST", `/api/riders/${rider.id}/location`, { who: rider, body: { lat: rider.lat, lng: rider.lng } });
    stage.move(rider, rider);
    await wait(330);
  }
}

const worlds = [];

async function cast(people) {
  worlds.push(await World.create(people));
  return worlds.at(-1);
}

/** After a story, however it ended: nobody is connected any more, and no order waits for a rider who will never come. */
export async function curtain() {
  hangUp();
  await Promise.allSettled(worlds.splice(0).map((world) => world.cleanUp()));
}

// ---------- one order from beginning to end

export async function oneOrder() {
  const world = await cast({ riders: 3 });
  const { riders, kitchen, customer } = world;
  await Promise.all(riders.map((rider, i) => world.put(rider, [0.5, -0.9, 0.3][i], [0.4, 0.8, -1.7][i])));
  Object.assign(customer, offset(kitchen, -1.1, -0.9));
  const stage = new Stage($("map"), kitchen, [customer, ...riders]);
  stage.home(customer);
  riders.forEach((rider) => stage.rider(rider));
  line(true, "A restaurant, a customer and three riders appear in Bengaluru.", "POST /api/eval/actors → 200");

  const headers = newKey();
  const [one, two] = await Promise.all([1, 2].map(() => world.order(customer, customer, headers)));
  if (!one.ok) throw new Error(one.data.error?.message);
  const order = one.data;
  line(order.id === two.data.id, "The customer orders two dosas. Their phone sends it twice at the same moment, and it is still one order.",
    `2 × POST /api/orders with one Idempotency-Key → ${one.status} and ${two.status}, the same id`);
  const seen = follow(order, customer);

  const forged = await call("POST", "/api/payments/webhook", {
    body: { id: "evt_forged", type: "payment.succeeded", data: { order_id: order.id, amount: order.total } },
    headers: { "X-Signature": `t=${Math.floor(Date.now() / 1000)},v1=${"0".repeat(64)}` },
  });
  line(forged.status === 401, "Somebody sends a forged payment. It is refused.", forged.shown);
  await world.pay(order);
  line(true, "The real payment arrives, and the kitchen starts.", "POST /api/payments/mock/pay → 200, an event signed like the provider's");

  const { nextOffer } = await phones(riders);
  await wait(700);
  const pressed = performance.now();
  const ready = await world.say(kitchen, order, "READY");
  const { rider, offer, at } = await Promise.race([nextOffer, soon("Nobody was asked")]);
  const [why] = await world.why(order);
  stage.name(...riders);
  stage.mark(rider, "asked");
  line(km(rider, kitchen) === Math.min(...riders.map((r) => km(r, kitchen))), `The food is ready. ${Math.round(at - pressed)} ms later a phone rings. ${why}`,
    `${ready.shown}. The offer comes through GET /api/riders/{id}/stream, and the reason from GET /api/orders/{id}/dispatch`);

  const answers = await Promise.all([...Array(20).fill(rider), riders.find((r) => r !== rider)].map((who) => world.accept(who, offer)));
  const stranger = answers.pop();
  const [yes, no] = [200, 409].map((status) => answers.filter((a) => a.status === status).length);
  const { data: them } = await call("GET", `/api/riders/${rider.id}`, { who: rider });
  line(yes === 1 && no === 19 && !stranger.ok && them.active_orders === 1,
    `They accept it 20 times at once. ${yes} counts, ${no} are refused, and they carry ${them.active_orders} order. Another rider tries the same offer and gets nothing.`,
    `20 × POST /api/riders/{id}/offers/{offerId}/accept → ${yes} × 200, ${no} × 409. The other rider: ${stranger.status}`);

  stage.route(rider, kitchen, customer);
  await ride(world, stage, rider, kitchen);
  const pickedUp = await world.say(rider, order, "PICKED_UP");
  line(pickedUp.ok, "The rider collects the food. The customer sees every step.", `8 × POST /api/riders/{id}/location, then ${pickedUp.shown}`);

  const riding = ride(world, stage, rider, customer, 10);
  await wait(900);
  const question = "mera order kahan hai, kab aayega?";
  const reply = await call("POST", "/api/support/ask", { who: customer, body: { order_id: order.id, question } });
  const author = reply.data.source !== "fallback" ? `written by ${reply.data.model}, every fact checked against the database` : "written by plain code from the database";
  line(reply.ok, `The customer asks: “${question}” The answer: “${reply.data.answer}”`, `${reply.shown}, ${reply.ms} ms, ${author}`);

  await riding;
  const delivered = await world.say(rider, order, "DELIVERED");
  await until("The customer did not hear of the delivery", () => seen.status === "DELIVERED", 5);
  stage.route();
  line(delivered.ok, `Delivered. The customer got ${seen.updates} live updates, and the ETA went from ${Math.max(...seen.etas)} minutes to 0.`,
    "GET /api/orders/{id}/track, one connection from the order to the door");
}

// ---------- bonus: two orders on one route

export async function oneTrip() {
  const world = await cast({ riders: 2, customers: 3 });
  const { riders: [near, far], kitchen, customers: [first, south, second] } = world;
  await world.put(near, 0);
  await world.put(far, 0.6, 1.3);
  Object.assign(first, offset(kitchen, 2.6, -0.2));
  Object.assign(second, offset(kitchen, 3.1, 0.3));
  Object.assign(south, offset(kitchen, -2.7, -0.4));
  const stage = new Stage($("map"), kitchen, [first, second, south, far]);
  [[first, "1"], [south, "2"], [second, "3"]].forEach(([who, number]) => stage.home(who, number));
  [near, far].forEach((rider) => stage.rider(rider));

  const tell = async (order, rider, text, good) => {
    const reasons = (await world.why(order)).filter((reason) => reason.startsWith("Asked"));
    stage.name(near, far);
    line(good, `${text} ${reasons.at(-1)}`, "GET /api/orders/{id}/dispatch: why this rider?");
    return rider;
  };

  const one = await world.ready(first);
  let who = await world.give(one);
  await tell(one, who, "Order 1 goes north.", who === near);
  stage.mark(near, "asked");
  stage.route(near, kitchen, first);

  const two = await world.ready(south);
  who = await world.give(two);
  await tell(two, who, "Order 2 goes south, the other way.", who === far);

  const three = await world.ready(second);
  who = await world.give(three);
  await tell(three, who, "Order 3 goes north again.", who === near);
  const { data: { route } } = await call("GET", `/api/riders/${near.id}`, { who: near });
  stage.route(near, ...route);
  line(route.map((stop) => stop.type).join() === "pickup,pickup,drop,drop", `Rider ${near.letter} has one plan for both: ${route.map((stop) => (stop.type === "pickup" ? "collect" : "deliver")).join(", ")}.`,
    "GET /api/riders/{id}: the route in the rider's app, and what both ETAs are worked out from");

  const [seenOne, seenThree] = [follow(one, first, "Customer 1"), follow(three, second, "Customer 3")];
  await Promise.all([one, three].map((order) => world.say(near, order, "PICKED_UP")));
  await ride(world, stage, near, first, 7);
  const etas = await Promise.all([one, three].map(async (order, i) => (await world.read(order, [first, second][i])).eta_minutes));
  line(etas[0] < etas[1], `At the door of customer 1. Customer 3 knows that somebody comes first: their ETA is ${etas[1]} minutes, and not less.`, "GET /api/orders/{id}: the ETA counts every stop before your own door");
  await world.say(near, one, "DELIVERED");
  await ride(world, stage, near, second, 4);
  await world.say(near, three, "DELIVERED");
  await until("The customers did not hear of it", () => seenOne.status === "DELIVERED" && seenThree.status === "DELIVERED", 5);
  stage.route();
  const [together, apart] = [km(kitchen, first) + km(first, second), 2 * km(kitchen, first) + km(kitchen, second)];
  line(true, `Both delivered on one trip of ${together.toFixed(1)} km. One after the other, it would have been ${apart.toFixed(1)} km.`);
}

// ---------- bonus: more orders than riders

export async function surge() {
  const world = await cast({ riders: 1, customers: 4 });
  const { riders: [rider], kitchen, customers } = world;
  await world.put(rider, 5.5, 8.2);
  customers.forEach((customer, i) => Object.assign(customer, offset(kitchen, [-1.5, 1.6, -0.4, -2.6][i], [-1.2, -1.3, -2.6, 0.6][i])));
  const stage = new Stage($("map"), kitchen, [...customers, rider], [8, 12]);
  customers.forEach((customer, i) => stage.home(customer, `${i + 1}`));
  stage.rider(rider);

  const first = await world.ready(customers[0]);
  await wait(3500);
  const quiet = !(await world.offers(rider)).length;
  line(quiet, `One order, and the only rider is ${km(rider, kitchen).toFixed(1)} km away. ${(await world.why(first))[0]}`, "GET /api/riders/{id}/offers → no offers");

  const all = [first, ...(await Promise.all(customers.slice(1).map((customer) => world.ready(customer))))];
  const asked = await until("Nobody was asked", async () => (await world.offers(rider))[0], 15);
  const order = all.find((o) => o.id === asked.order_id);
  const why = (await world.why(order)).filter((reason) => reason.startsWith("Asked"));
  stage.name(rider);
  stage.mark(rider, "asked");
  line(asked.distance_km > 8, `Three more orders. ${why.at(-1)}`, "GET /api/orders/{id}/dispatch: why this rider?");

  await world.accept(rider, asked);
  const next = await until("No second offer", async () => (await world.offers(rider))[0], 15);
  await world.accept(rider, next);
  await wait(1500);
  const { data: them } = await call("GET", `/api/riders/${rider.id}`, { who: rider });
  line(them.active_orders === 2 && !(await world.offers(rider)).length, "They take two, which is all they can carry. The other two orders wait, and nobody is asked to do the impossible.", "GET /api/riders/{id} → active_orders 2 of 2, no offers");

  stage.route(rider, ...them.route);
  await ride(world, stage, rider, kitchen, 9);
  const mine = all.filter((o) => [asked.order_id, next.order_id].includes(o.id));
  await Promise.all(mine.map((o) => world.say(rider, o, "PICKED_UP")));
  const stops = (await call("GET", `/api/riders/${rider.id}`, { who: rider })).data.route;
  await ride(world, stage, rider, stops[0], 4);
  const freed = performance.now();
  await world.say(rider, { id: stops[0].order_id }, "DELIVERED");
  const last = await until("The other orders were forgotten", async () => (await world.offers(rider))[0], 5);
  line(!mine.some((o) => o.id === last.order_id), `One is delivered, and ${Math.round(performance.now() - freed)} ms later the next order has its offer: a free place is used at once.`,
    "POST /api/orders/{id}/status DELIVERED, then GET /api/riders/{id}/offers");
  await world.accept(rider, last);
  await world.say(rider, { id: stops[1].order_id }, "DELIVERED");
  stage.route();
}

// What the apps of the customer, the restaurant and the riders would send. The pages have no other way in.

export const wait = (ms) => new Promise((done) => setTimeout(done, ms));
export const BENGALURU = { lat: 12.9716, lng: 77.5946 };
const WEBHOOK_SECRET = "whsec_aiopen_r2_test"; // the brief's own, for test servers: this page also plays the payment provider

export const km = (a, b) => Math.hypot(a.lat - b.lat, (a.lng - b.lng) * Math.cos((a.lat * Math.PI) / 180)) * 111.195;

/** So many kilometres north and east of there. */
export const offset = (at, north, east = 0) => ({ lat: at.lat + north / 111.195, lng: at.lng + east / (111.195 * Math.cos((at.lat * Math.PI) / 180)) });

export async function call(method, path, { who, body, raw, headers } = {}) {
  const started = performance.now();
  const answer = await fetch(path, {
    method,
    headers: {
      ...((body || raw) && { "Content-Type": "application/json" }),
      ...(who && { Authorization: `Bearer ${who.token}` }),
      ...headers,
    },
    body: raw ?? (body && JSON.stringify(body)),
  });
  const data = await answer.json().catch(() => ({}));
  const code = data.error?.code ? ` ${data.error.code}` : "";
  const shown = `${method} ${path.split("?")[0].replace(/[0-9a-f]{8}-[0-9a-f-]{27}/g, "{id}")} → ${answer.status}${code}`;
  return { status: answer.status, ok: answer.ok, data, headers: answer.headers, ms: Math.round(performance.now() - started), shown };
}

/** The same, for what has to work before anything else can. */
async function must(...request) {
  const answer = await call(...request);
  if (!answer.ok) throw new Error(`${answer.shown}: ${answer.data.error?.message || "no answer"}`);
  return answer.data;
}

export const newKey = () => ({ "Idempotency-Key": `page-${crypto.getRandomValues(new Uint32Array(3)).join("-")}` });

/** What a payment provider sends with an event: when, and the proof that it was them. */
export async function sign(raw, { ago = 0, secret = WEBHOOK_SECRET } = {}) {
  const seconds = Math.floor(Date.now() / 1000) - ago;
  const text = new TextEncoder();
  const key = await crypto.subtle.importKey("raw", text.encode(secret), { name: "HMAC", hash: "SHA-256" }, false, ["sign"]);
  const digest = new Uint8Array(await crypto.subtle.sign("HMAC", key, text.encode(`${seconds}.${raw}`)));
  return { "X-Signature": `t=${seconds},v1=${[...digest].map((byte) => byte.toString(16).padStart(2, "0")).join("")}` };
}

/** Ask again until there is an answer, or it takes too long. */
export async function until(what, question, seconds = 10) {
  const end = performance.now() + seconds * 1000;
  for (;;) {
    const answer = await question();
    if (answer) return answer;
    if (performance.now() > end) throw new Error(`${what}: nothing within ${seconds} seconds`);
    await wait(120);
  }
}

/** A restaurant with customers and riders of its own. Nobody else's test can get in its way. */
export class World {
  static async create({ riders = 1, customers = 1, capacity = 2 } = {}) {
    const body = { riders, customers, restaurants: 1, near: BENGALURU, rider_capacity: capacity, details: true };
    return Object.assign(new World(), await must("POST", "/api/eval/actors", { body }));
  }

  get kitchen() { return this.restaurants[0]; }
  get customer() { return this.customers[0]; }

  /** A rider rides there: so many kilometres north and east of the restaurant. */
  async put(rider, north, east = 0) {
    Object.assign(rider, offset(this.kitchen, north, east));
    await must("POST", `/api/riders/${rider.id}/location`, { who: rider, body: { lat: rider.lat, lng: rider.lng } });
    return rider;
  }

  order(customer = this.customer, to = customer, headers = newKey()) {
    const body = { restaurant_id: this.kitchen.id, items: [{ name: "Masala dosa", price: 120, quantity: 2 }], delivery: { lat: to.lat, lng: to.lng } };
    return call("POST", "/api/orders", { who: customer, body, headers });
  }

  pay(order, customer = this.customer) { return must("POST", "/api/payments/mock/pay", { who: customer, body: { order_id: order.id } }); }
  say(who, order, status) { return call("POST", `/api/orders/${order.id}/status`, { who, body: { status } }); }

  /** Ordered and paid for: the kitchen is at work. */
  async cooking(customer = this.customer, to = customer) {
    const { data: order } = await this.order(customer, to);
    await this.pay(order, customer);
    return order;
  }

  async ready(customer = this.customer, to = customer) {
    const order = await this.cooking(customer, to);
    await this.say(this.kitchen, order, "READY");
    return order;
  }

  async offers(rider) { return (await must("GET", `/api/riders/${rider.id}/offers`, { who: rider })).offers; }
  accept(rider, offer) { return call("POST", `/api/riders/${rider.id}/offers/${offer.offer_id}/accept`, { who: rider }); }

  /** Who is asked about this order? */
  async asked(order, seconds = 10) {
    return until("Nobody was asked", async () => {
      for (const rider of this.riders) {
        const offer = (await this.offers(rider)).find((o) => o.order_id === order.id);
        if (offer) return { rider, offer };
      }
      return null;
    }, seconds);
  }

  async give(order) {
    const { rider, offer } = await this.asked(order);
    await this.accept(rider, offer);
    return rider;
  }

  async read(order, who = this.customer) { return must("GET", `/api/orders/${order.id}`, { who }); }

  /** Why this rider? In the server's own words, but for the letters: it has a new A for every order, and we have one for all. */
  async why(order) {
    const { riders, steps } = await must("GET", `/api/orders/${order.id}/dispatch`, { who: this.kitchen });
    const ours = (letter) => {
      const rider = this.riders.find((r) => r.id === riders[letter]);
      rider.letter ??= "ABCDEFGH"[this.riders.filter((r) => r.letter).length];
      return rider.letter;
    };
    return steps.map((step) => step.text.replace(/\b([Rr]ider) ([A-Z])\b/g, (_, word, letter) => `${word} ${ours(letter)}`));
  }

  /** Nobody is going to bring the rest: so they do not wait for riders for ever. */
  async cleanUp() {
    const { orders } = await must("GET", "/api/orders?limit=200", { who: this.kitchen });
    await Promise.all(orders.filter((o) => !["DELIVERED", "CANCELLED"].includes(o.status)).map((o) => this.say(this.kitchen, o, "CANCELLED")));
  }
}

// ---------- live connections

const open = new Set();

/** An app that stays connected: `hears` gets whatever the server pushes to it. */
export function connect(path, who, hears) {
  const stream = new EventSource(`${path}?token=${encodeURIComponent(who.token)}`);
  stream.onmessage = (event) => hears(JSON.parse(event.data));
  open.add(stream);
  return stream;
}

export function hangUp(...which) {
  for (const stream of which.length ? which : [...open]) {
    stream.close();
    open.delete(stream);
  }
}

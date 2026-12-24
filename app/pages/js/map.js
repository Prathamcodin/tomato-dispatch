// The live dispatch map. Everything shown here comes from the API and some of it was typed by strangers (riders
// choose their own names), and this page holds an admin's token. So data is only ever put on the page as text:
// no innerHTML, and tooltips are elements, never strings (the map library would read a string as HTML).
//
// /live is the same page for everybody: no login, only test riders and orders, no names (app/ops/live.py).

const $ = (id) => document.getElementById(id);

function label(...lines) {
  const box = document.createElement("div");
  for (const line of lines) box.appendChild(document.createElement("div")).textContent = line;
  return box;
}

// ---------- signing in ----------

const isPublic = location.pathname.startsWith("/live");
if (isPublic) $("sub").textContent = "Refreshes every 2 seconds. Test riders and orders only.";
let token = isPublic ? "" : sessionStorage.getItem("tomato_ops_token") || "";
const loginForm = $("login");
const showError = (text) => { $("err").textContent = text; };

function signedIn(newToken) {
  token = newToken;
  if (!isPublic) sessionStorage.setItem("tomato_ops_token", token);
  loginForm.style.display = token || isPublic ? "none" : "block";
}
signedIn(token);

loginForm.onsubmit = async (event) => {
  event.preventDefault();
  const body = JSON.stringify({ email: $("email").value, password: $("password").value });
  const r = await fetch("/api/auth/login", { method: "POST", headers: { "Content-Type": "application/json" }, body });
  const answer = await r.json();
  if (!r.ok) return showError(answer.error?.message || "Login failed");
  if (answer.role !== "admin") return showError("This account is not an admin.");
  signedIn(answer.access_token);
  tick();
};

async function api(path) {
  const r = await fetch(path, isPublic ? {} : { headers: { Authorization: "Bearer " + token } });
  if (r.status === 401) signedIn("");
  if (!r.ok) throw new Error((await r.json()).error?.message || r.statusText);
  return r.json();
}

// ---------- the map ----------

const map = L.map("map").setView([12.9716, 77.5946], 13);
L.tileLayer("https://{s}.tile.openstreetmap.org/{z}/{x}/{y}.png", { maxZoom: 19, attribution: "&copy; OpenStreetMap" }).addTo(map);
const riderLayer = L.layerGroup().addTo(map);
const orderLayer = L.layerGroup().addTo(map);
const STATUSES = ["PLACED", "ACCEPTED", "READY", "PICKED_UP", "DELIVERED", "CANCELLED"];
let centered = false;

function setSafety(id, value) {
  const el = $(id);
  el.textContent = value;
  el.className = value === 0 ? "good" : "badv";
}

function showNumbers(ov) {
  setSafety("dbl", ov.invariants.orders_with_two_accepted_offers);
  setSafety("over", ov.invariants.riders_over_capacity);
  $("online").textContent = ov.riders_online;
  $("offers").textContent = ov.open_offers;
  $("assign").textContent = ov.avg_seconds_ready_to_assigned ?? "–";
  $("queue").textContent = `${ov.dispatch_queue.pending_jobs} / ${ov.dispatch_queue.delayed_retries}`;
  $("statuses").replaceChildren(...STATUSES.map((status) => {
    const row = document.createElement("tr");
    for (const text of [status, ov.orders_by_status[status] || 0]) row.insertCell().textContent = text;
    return row;
  }));
}

function showRiders(riders) {
  riderLayer.clearLayers();
  for (const r of riders) {
    const color = r.active_orders === 0 ? "#3ecf8e" : r.active_orders < r.capacity ? "#f5a524" : "#f2555a";
    L.circleMarker([r.lat, r.lng], { radius: 6, color, fillColor: color, fillOpacity: 0.9, weight: 1 })
      .bindTooltip(label(r.name, `${r.active_orders}/${r.capacity} orders, ${r.speed_kmh} km/h`)).addTo(riderLayer);
  }
}

function showOrders(orders, riders) {
  const byId = new Map(riders.map((r) => [r.id, r]));
  orderLayer.clearLayers();
  for (const o of orders) {
    const onTheWay = o.status === "PICKED_UP";
    const color = onTheWay ? "#c084fc" : "#7aa2ff";
    if (o.status === "READY" && !o.rider_id) {
      L.circleMarker([o.pickup.lat, o.pickup.lng], { radius: 4, color, fillOpacity: 0.6, weight: 1 })
        .bindTooltip(label(o.has_open_offer ? "offered to a rider" : "waiting for a rider")).addTo(orderLayer);
    }
    const rider = byId.get(o.rider_id);
    if (rider) {
      const target = onTheWay ? o.dropoff : o.pickup;
      const style = { color, weight: 1.5, opacity: 0.6, dashArray: onTheWay ? null : "4 4" };
      L.polyline([[rider.lat, rider.lng], [target.lat, target.lng]], style).addTo(orderLayer);
    }
  }
}

async function load() {
  if (isPublic) return api("/api/live/map");
  const [numbers, { riders }, { orders }] = await Promise.all([api("/api/ops/overview"), api("/api/ops/riders"), api("/api/ops/orders")]);
  return { numbers, riders, orders };
}

async function tick() {
  if (!token && !isPublic) return;
  try {
    const { numbers, riders, orders } = await load();
    showError(isPublic && !riders.length ? "Nobody is riding right now. Start a story on the first page, or run scripts/simulate.py." : "");
    showNumbers(numbers);
    showRiders(riders);
    showOrders(orders, riders);
    if (!centered && riders.length) {
      map.fitBounds(L.latLngBounds(riders.map((r) => [r.lat, r.lng])).pad(0.2));
      centered = true;
    }
  } catch (e) {
    showError(e.message);
  }
}
tick();
setInterval(tick, 2000);

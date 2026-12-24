// The map beside a story: a restaurant, doors, riders, and rings that say how far away things are.

import { km } from "./api.js";

const SVG = "http://www.w3.org/2000/svg";

export class Stage {
  /** Just big enough for everybody in `all`, with the restaurant where it is. */
  constructor(svg, kitchen, all, rings = [1, 3, 8]) {
    this.svg = svg;
    this.riders = new Map();
    const spots = [kitchen, ...all];
    const middle = (key) => (Math.min(...spots.map((p) => p[key])) + Math.max(...spots.map((p) => p[key]))) / 2;
    this.center = { lat: middle("lat"), lng: middle("lng") };
    this.scale = 41 / Math.max(0.4, ...spots.map((p) => km(this.center, p)));
    svg.replaceChildren();
    const [x, y] = this.at(kitchen);
    for (const radius of rings.map((r) => r * this.scale).filter((r) => r > 6 && r < 90)) {
      this.draw("circle", "ring", { cx: x, cy: y, r: radius });
      const around = Array.from({ length: 12 }, (_, i) => [x + radius * Math.cos((i * Math.PI) / 6), y + radius * Math.sin((i * Math.PI) / 6)]);
      const inside = around.filter((spot) => spot.every((n) => n > 5 && n < 95));
      const room = (spot) => Math.min(...spots.map((p) => Math.hypot(this.at(p)[0] - spot[0], this.at(p)[1] - spot[1])));
      if (inside.length) this.label(`${Math.round(radius / this.scale)} km`, ...inside.sort((a, b) => room(b) - room(a))[0], "ring-name");
    }
    this.routes = this.draw("g", "routes");
    this.dot("kitchen", kitchen, "restaurant");
  }

  at({ lat, lng }) {
    const [right, up] = [km(this.center, { ...this.center, lng }) * Math.sign(lng - this.center.lng), km(this.center, { ...this.center, lat }) * Math.sign(lat - this.center.lat)];
    return [50 + right * this.scale, 50 - up * this.scale];
  }

  draw(kind, name, attributes = {}, inside = this.svg) {
    const shape = inside.appendChild(document.createElementNS(SVG, kind));
    shape.setAttribute("class", name);
    for (const [key, value] of Object.entries(attributes)) shape.setAttribute(key, value);
    return shape;
  }

  label(text, x, y, name = "name") {
    const label = this.draw("text", name, { x, y });
    label.textContent = text;
    return label;
  }

  dot(name, where, text) {
    const [x, y] = this.at(where);
    const group = this.draw("g", `dot ${name}`);
    group.style.transform = `translate(${x}px, ${y}px)`;
    this.draw("circle", "", { r: name === "rider" ? 3 : 2.6 }, group);
    if (text) this.draw("text", "name", { y: -4.6 }, group).textContent = text;
    return group;
  }

  home(where, text = "customer") { return this.dot("home", where, text); }

  rider(rider) {
    const dot = this.dot("rider", rider);
    this.draw("text", "letter", { y: 0.2 }, dot);
    this.riders.set(rider.id, dot);
    return dot;
  }

  /** Riders get their letters when the server has used them, so that its sentences and the map agree. */
  name(...riders) {
    for (const rider of riders) if (rider.letter) this.riders.get(rider.id).querySelector(".letter").textContent = rider.letter;
  }

  mark(rider, how, yes = true) { this.riders.get(rider.id).classList.toggle(how, yes); }

  move(rider, where) {
    const [x, y] = this.at(where);
    this.riders.get(rider.id).style.transform = `translate(${x}px, ${y}px)`;
  }

  /** The way through these places, as a dashed line. */
  route(...places) {
    this.routes.replaceChildren();
    if (places.length > 1) this.draw("polyline", "route", { points: places.map((p) => this.at(p).join(",")).join(" ") }, this.routes);
  }
}

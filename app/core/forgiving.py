"""Understanding requests that say the right thing with other words.

The brief does not define the body of an order, so whoever calls us may write dropoff_location, dropLocation or
"Delivery Address". Names are therefore compared without case, spaces, dashes and underscores, against a list of
words that mean the same, and a latitude with a longitude is found however it is wrapped. Values are not forgiven:
they are validated as strictly as ever.

Above all, a place to deliver to is never ignored without a word: the food would go somewhere else. And nothing else is
ever taken for one: two numbers are a place only under a name that says so. {"delivery_window": [12, 14]} is a time, and
{"metadata": {"range": [12.98, 77.62]}} could be anything.
"""

import re
from typing import Any

LAT, LNG = ("lat", "latitude", "y"), ("lng", "lon", "long", "longitude", "x")
# Inside an object that is a place, these hold its coordinates: {"address": "...", "location": {"lat", "lng"}}.
POINT_KEYS = ("location", "coords", "coordinates", "coordinate", "point", "position", "geo", "geometry", "latlng", "gps", "loc")


def plain(name: object) -> str:
    return re.sub(r"[^a-z0-9]", "", str(name).lower())


def rename(data: Any, words: dict[str, tuple[str, ...]]) -> Any:
    """Give every field we know its own name. When several words for one field are present, the first in the list counts;
    a field that already has its proper name is never replaced."""
    if not isinstance(data, dict):
        return data
    given = {}
    for key in data:
        given.setdefault(plain(key), key)
    result, used = {}, set()
    for field, synonyms in words.items():
        for word in (plain(field), *synonyms):
            if word in given:
                result[field] = data[given[word]]
                used.add(given[word])
                break
    return {**{key: value for key, value in data.items() if key not in used and key not in result}, **result}


def _is_number(value: object) -> bool:
    if isinstance(value, bool):
        return False
    try:
        float(value)  # type: ignore[arg-type]
    except (TypeError, ValueError):
        return False
    return True


def find_point(value: Any, depth: int = 3) -> dict[str, Any] | None:
    """{"lat", "lng"} from a value that is a place: {"latitude", "longitude"}, {"address", "location": {...}}, [lat, lng],
    "12.97, 77.59", GeoJSON (which has the longitude first). None if there is no such pair.

    Only the value itself, and what it holds under POINT_KEYS, is looked at: never any other field inside it."""
    if isinstance(value, str):
        parts = value.split(",")
        return find_point(parts, 0) if len(parts) == 2 and all(_is_number(p) for p in parts) else None
    if isinstance(value, (list, tuple)):
        if len(value) != 2 or not all(_is_number(v) for v in value):
            return None
        lat, lng = value
        return {"lat": lng, "lng": lat} if abs(float(lat)) > 90 >= abs(float(lng)) else {"lat": lat, "lng": lng}
    if not isinstance(value, dict):
        return None
    fields = {plain(key): item for key, item in value.items()}
    if fields.get("type") == "Point" and isinstance(fields.get("coordinates"), list) and len(fields["coordinates"]) >= 2:
        return {"lat": fields["coordinates"][1], "lng": fields["coordinates"][0]}
    lat = next((fields[word] for word in LAT if word in fields), None)
    lng = next((fields[word] for word in LNG if word in fields), None)
    if lat is not None and lng is not None:
        return {"lat": lat, "lng": lng}
    if depth:
        for key, item in fields.items():
            if key in POINT_KEYS and (point := find_point(item, depth - 1)):
                return point
    return None


def find_text(value: Any) -> str | None:
    """The words of an address: a plain string, or the lines of an object."""
    if isinstance(value, str):
        return value.strip() or None
    if isinstance(value, dict):
        told = [item for key, item in value.items() if isinstance(item, str) and plain(key) not in ("type", *POINT_KEYS)]
        lines = [item.strip() for item in told if item.strip() and not _is_number(item) and find_point(item) is None]
        return ", ".join(lines) or None
    return None

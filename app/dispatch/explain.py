"""Why this rider? The search for a rider in plain sentences, from what the engine noted down when it decided.

Nothing is worked out again here: by now the riders are somewhere else. The numbers are in every offer_created event of the
order's history, and this only puts them into words."""

from collections.abc import Callable, Sequence

from app.core.config import settings
from app.models import OrderEvent

NOT_THEM = {
    "full": "has no room for another order",
    "let_it_go": "was asked about this order a moment ago and let it go",
    "slower": "has other stops first and would bring it later",
    "taken": "was given another order at that very moment",
}


def _names(letters: dict[str, str]) -> Callable[[str | None], str]:
    """Riders get a letter in the order in which they come up: nobody can tell two ids apart."""

    def name(rider_id: str | None) -> str:
        if rider_id is None:
            return "the rider"
        if rider_id not in letters:
            number = len(letters)
            letters[rider_id] = chr(ord("A") + number) if number < 26 else str(number + 1)
        return f"rider {letters[rider_id]}"

    return name


def _km(distance: float) -> str:
    return "right there" if distance < 0.03 else f"{distance * 1000:.0f} m" if distance < 0.95 else f"{distance:.1f} km"


def _sentence(text: str) -> str:
    return text[:1].upper() + text[1:]


def _asked(data: dict, name: Callable[[str | None], str]) -> str:
    who, why, surge = name(data.get("rider_id")), data.get("why") or {}, data.get("surge") or {}
    text = f"Asked {who}, {_km(data.get('distance_km') or 0.0)}"
    if "handed_over_by" in why:
        return f"{text}. They were found for another order, but this one has waited longer and needs them more."
    free, nearer = why.get("free", 0), why.get("nearer") or []
    if data.get("batched"):
        text += ". They have an order that goes the same way: one trip for both."
    elif (data.get("score") or 0) > (data.get("distance_km") or 0) + 0.01:
        text += ". They have another stop first, and still nobody could bring it sooner."
    elif nearer:
        text += ": the nearest one who can take it."
    else:
        text += f": the nearest of {free} free riders." if free > 1 else ": the only free rider in range."
    for rider in nearer:
        text += f" {_sentence(name(rider['rider_id']))} is nearer ({_km(rider['distance_km'])}), but {NOT_THEM.get(rider['why'], 'could not')}."
    if following := why.get("next"):
        text += f" Next would be {name(following[0]['rider_id'])} ({_km(following[0]['distance_km'])})."
    if surge.get("level") in ("busy", "surge") and surge.get("demand"):
        reach = f", so we look up to {settings.dispatch_radius_km * 1.5:g} km away" if surge["level"] == "surge" else ""
        text += f" It is busy here: {surge['demand']} orders waiting, {surge['supply'] or 'no'} free riders nearby{reach}."
    return text


def _nobody(data: dict) -> str:
    surge = data.get("surge") or {}
    reach = settings.dispatch_radius_km * (1.5 if surge.get("level") == "surge" else 1)
    return f"Nobody within {reach:g} km has room for another order. We keep looking, and whoever gets a free place is asked at once."


def explain(events: Sequence[OrderEvent]) -> dict:
    """One entry for each step of the search, the oldest first, and who is who."""
    letters: dict[str, str] = {}
    name, steps = _names(letters), []
    for event in events:
        data = event.data or {}
        rider_id = data.get("rider_id") or (str(event.actor_id) if event.actor_role == "rider" and event.actor_id else None)
        if event.type == "offer_created":
            text = _asked(data, name)
        elif event.type == "offer_expired":
            silent = data.get("reason") == "rider_offline"
            text = f"{_sentence(name(rider_id))} {'went offline' if silent else 'did not answer in time'}, so the next one is asked."
        elif event.type == "offer_declined":
            text = f"{_sentence(name(rider_id))} declined, so the next one is asked."
        elif event.type == "no_rider_available":
            text = _nobody(data)
        elif event.type == "rider_assigned":
            text = f"{_sentence(name(rider_id))} accepted, and carries {data.get('rider_load')} of at most {data.get('capacity')} orders now."
        elif event.type == "rider_released":
            text = f"The order was taken back from {name(rider_id)}, and somebody else is looked for."
        else:
            continue
        steps.append({"at": event.created_at, "what": event.type, "rider_id": rider_id, "text": text, "numbers": data})
    return {"riders": {letter: rider_id for rider_id, letter in letters.items()}, "steps": steps}

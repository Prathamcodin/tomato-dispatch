"""How a rider is chosen for an order, and which order a rider is given when several want them.

Score = how many km later the food arrives than if a free rider already stood at the restaurant.
  An idle rider: simply their distance to the restaurant, so the nearest one wins.
  A busy rider with a free slot: the detour through the stops they already have (see route.py).

Batching: two orders that travel in the bag together on nearly the same route. Under pressure they get a
bonus, because one rider then serves two customers.

Surge compares demand (READY orders near the restaurant that nobody has or is being asked about) with supply
(riders with a free slot there, open offers counted as taken):
  normal  demand <= supply        the nearest rider wins
  busy    demand up to 2x supply  batching gets a bonus
  surge   demand > 2x supply      a bigger bonus, and the search radius grows by half

Fairness: waiting counts as distance. Every 5 minutes an order has waited make it 1 km "closer", so new orders next to
the rider cannot keep jumping ahead of one that has been waiting.

It was 10 seconds once. That sounds fairer, and everybody waited longer: after a minute or two the oldest order won from
anywhere, so in a rush riders crossed the city past food that was going cold beside them, and fewer orders were brought
in an hour. (In ride hailing this is known as the wild goose chase.) In the test city of scripts/lab.py the 5 minutes
took 29% off the waiting on a rush evening, and the orders that waited longest gained as well.
"""

from dataclasses import dataclass

from app.dispatch.route import Point, drop_of, km, pickup_of, trip_for

SURGE_AREA_KM = 3.0
SURGE_RADIUS_FACTOR = 1.5
STOP_KM = 0.4  # a stop for another order takes about 90 s, roughly 0.4 km of riding
BATCH_EXTRA_KM = 3.0
BATCH_BONUS_KM = {"normal": 0.0, "busy": 1.0, "surge": 2.0}
WAITING_SECONDS_PER_KM = 300


@dataclass
class Surge:
    level: str
    demand: int
    supply: int

    @property
    def ratio(self) -> float:
        return round(self.demand / max(self.supply, 1), 2)

    def as_dict(self) -> dict:
        return {"level": self.level, "demand": self.demand, "supply": self.supply, "ratio": self.ratio}


def surge_level(demand: int, supply: int) -> Surge:
    ratio = demand / max(supply, 1)
    level = "normal" if ratio <= 1 else "busy" if ratio <= 2 else "surge"
    return Surge(level, demand, supply)


@dataclass
class Candidate:
    rider_id: str
    distance_km: float
    score: float
    batch_with: str | None = None

    @property
    def batched(self) -> bool:
        return self.batch_with is not None


def score_candidate(
    rider_id: str, here: Point, distance_km: float, carried: list[dict], order: dict, surge: Surge
) -> Candidate:
    """carried: the orders this rider has, plus any they are being offered right now."""
    if not carried:
        return Candidate(rider_id, distance_km, distance_km)
    trip = trip_for(here, carried, order)
    direct = km(pickup_of(order), drop_of(order))
    score = trip.km_to_drop - direct + STOP_KM * trip.stops_before
    if trip.shares_bag_with and score - distance_km <= BATCH_EXTRA_KM:
        return Candidate(rider_id, distance_km, score - BATCH_BONUS_KM[surge.level], batch_with=trip.shares_bag_with)
    return Candidate(rider_id, distance_km, score)


def rank(score: float, waited_seconds: float) -> float:
    """Which of several orders gets a rider: the lowest rank."""
    return score - max(0.0, waited_seconds) / WAITING_SECONDS_PER_KM

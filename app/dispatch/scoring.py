"""How a rider is chosen for an order: nearest first, adjusted for batching and surge.

Surge-aware assignment: we compare demand (READY orders waiting for a rider near the pickup)
with supply (online riders with a free slot near the pickup).
  normal  demand <= supply       nearest idle rider first
  busy    demand up to 2x supply  batching gets a bigger bonus (one rider, two orders)
  surge   demand > 2x supply      batching bonus is largest and the search radius grows 50%

Any rider with a free slot can be chosen. One already busy with an unrelated order is ranked
as if they were a few km further away, so an idle rider nearby wins, but an order never waits
while somebody could carry it. That handicap shrinks as demand grows.

Batching: a rider already carrying one order is offered a second one only when the two
pickups are close (<= 1 km) and the extra distance for the second order is small.
"""

from dataclasses import dataclass, field

from app.core.geo import haversine_km

SURGE_AREA_KM = 3.0
BATCH_PICKUP_GAP_KM = 1.0
BATCH_DROP_GAP_KM = 3.0
BUSY_UNRELATED_PENALTY_KM = {"normal": 4.0, "busy": 2.0, "surge": 1.0}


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
class BatchFit:
    ok: bool
    detour_km: float = 0.0
    with_order: str | None = None


def batch_fit(order: dict, carried: list[dict]) -> BatchFit:
    """order / carried: dicts with id, status, pickup_lat/lng, dropoff_lat/lng."""
    if len(carried) != 1:
        return BatchFit(False)
    other = carried[0]
    if other["status"] != "READY":  # rider is still on the way to the first pickup
        return BatchFit(False)
    p_new = (order["pickup_lat"], order["pickup_lng"])
    d_new = (order["dropoff_lat"], order["dropoff_lng"])
    p_old = (other["pickup_lat"], other["pickup_lng"])
    d_old = (other["dropoff_lat"], other["dropoff_lng"])
    pickup_gap = haversine_km(*p_old, *p_new)
    drop_gap = haversine_km(*d_old, *d_new)
    if pickup_gap > BATCH_PICKUP_GAP_KM or drop_gap > BATCH_DROP_GAP_KM:
        return BatchFit(False)
    alone = haversine_km(*p_old, *d_old)
    together = pickup_gap + min(
        haversine_km(*p_new, *d_old) + haversine_km(*d_old, *d_new),
        haversine_km(*p_new, *d_new) + haversine_km(*d_new, *d_old),
    )
    detour = together - alone
    direct_new = haversine_km(*p_new, *d_new)
    return BatchFit(detour <= direct_new + 1.0, round(detour, 3), other["id"])


@dataclass
class Candidate:
    rider_id: str
    distance_km: float
    score: float
    batched: bool = False
    batch_with: str | None = None
    notes: list[str] = field(default_factory=list)


def score_candidate(
    rider_id: str,
    distance_km: float,
    carried: list[dict],
    pending_offers: int,
    order: dict,
    surge: Surge,
) -> Candidate:
    if not carried and not pending_offers:
        return Candidate(rider_id, distance_km, distance_km)
    if carried:
        fit = batch_fit(order, carried)
        if fit.ok:
            bonus = {"normal": 0.5, "busy": 1.5, "surge": 2.5}[surge.level]
            return Candidate(
                rider_id,
                distance_km,
                distance_km + fit.detour_km * 0.5 - bonus,
                batched=True,
                batch_with=fit.with_order,
                notes=[f"batch detour {fit.detour_km} km"],
            )
    penalty = BUSY_UNRELATED_PENALTY_KM[surge.level]
    return Candidate(rider_id, distance_km, distance_km + penalty, notes=["busy with an unrelated order"])

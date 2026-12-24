"""Matching orders and riders: find the rider who can bring a READY order soonest, and offer it for 30 s.

Safe with many workers running at once:
1. The order row is locked (SELECT ... FOR NO KEY UPDATE SKIP LOCKED). Two workers can never dispatch the
   same order at the same moment; the second simply skips it.
2. A partial unique index allows only one PENDING offer per order, enforced by Postgres.
3. Before offering, the chosen rider's row is locked and their load re-checked: active orders + open offers
   must stay below capacity, so a rider is never offered more than they can carry.

No deadlocks: locks are taken order first, then rider, never two riders at once, and a second order is only
ever taken with SKIP LOCKED, which never waits. NO KEY UPDATE locks still exclude each other, but let other
transactions insert rows that merely refer to the order (its history), so an accept and the expiry sweeper
working on the same offer cannot block each other in a circle.

No free rider is overlooked: everyone within 3 km is considered first, and everyone in range whenever
somebody further out could still be the better choice.

No order is starved: before a new order takes a rider, an order that already went without one is considered
for the same rider, and waiting counts in its favour (scoring.rank).

No order is searched for twice without a reason: a new one has a job of its own, so free riders leave it alone
(_left_waiting), and a job looks at the order before it looks for riders (_find_a_rider).

The rider's accept (app/riders/offers.py) does the final, atomic assignment.
"""

import logging
import math
import time
import uuid
from dataclasses import dataclass, field
from datetime import timedelta

from sqlalchemy import ColumnElement, and_, exists, func, insert, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import settings
from app.core.db import any_of, worker_read_session_factory, worker_session_factory
from app.core.geo import haversine_km
from app.core.redis import get_redis
from app.core.time import iso, to_epoch, utcnow
from app.dispatch import scoring, timing
from app.dispatch.fleets import fits
from app.dispatch.route import ACTIVE
from app.dispatch.timing import Stopwatch
from app.models import TAKEN_BACK, Offer, Order, OrderEvent, Rider
from app.riders.locations import NearbyRider, nearby_online_riders
from app.tracking.state import get_rider_location, load_order_state, order_state, publish_order_event, publish_rider_event

log = logging.getLogger("tomato.dispatch")

STEP_BACK_SECONDS = 0.25
SLOW_FIRST_OFFER_MS = 1000
MAX_ORDERS_PER_WAKE = 10
LOOK_AT_ORDERS = 100
NEAREST = 3  # so many of the nearest riders we can explain ourselves to


@dataclass
class DispatchResult:
    outcome: str  # offered | no_rider | gave_way | not_needed | already_offered | locked | missing
    offer_id: uuid.UUID | None = None
    rider_id: uuid.UUID | None = None
    order_id: uuid.UUID | None = None  # who got the offer: another order when the outcome is gave_way
    retry_in: float | None = None
    surge: dict | None = None
    attempt: int = 0
    offer: dict = field(default_factory=dict)
    state: dict | None = None  # the order's, for the people who follow it
    ready_at: float | None = None
    first_offer: bool = False  # the order's very first offer, however many searches came before it
    searched: bool = False  # we really looked for riders; without it, one look at the order was enough


def _state(order: Order) -> dict:
    """What the route planner needs to know about an order."""
    return {
        "id": str(order.id),
        "status": order.status,
        "pickup_lat": order.pickup_lat,
        "pickup_lng": order.pickup_lng,
        "dropoff_lat": order.dropoff_lat,
        "dropoff_lng": order.dropoff_lng,
        "assigned_at": to_epoch(order.assigned_at),
    }


def _waiting_near(lat: float, lng: float, km: float, fleet: str | None) -> tuple:
    """READY orders without a rider in a box around a point (the exact distance is checked afterwards)."""
    dlat = km / 111.0
    dlng = km / (111.0 * max(math.cos(math.radians(lat)), 0.01))
    return (
        Order.status == "READY",
        Order.rider_id.is_(None),
        Order.pickup_lat.between(lat - dlat, lat + dlat),
        Order.pickup_lng.between(lng - dlng, lng + dlng),
        fits(Order.fleet, fleet),
    )


def reach_km(surge_level: str) -> float:
    """How far from the restaurant a rider may be for an order: 8 km, and half as much again in a surge."""
    return settings.dispatch_radius_km * (scoring.SURGE_RADIUS_FACTOR if surge_level == "surge" else 1.0)


def in_reach(order: Order, distance_km: float) -> bool:
    """May this waiting order have a rider who is that far away? By the same radius as its own last search."""
    return distance_km <= (order.reach_km or reach_km("normal"))


def _has_open_offer():
    return exists().where(Offer.order_id == Order.id, Offer.status == "PENDING")


def _left_waiting() -> tuple:
    """Orders we have looked for a rider for already, and that nobody has or is being asked about. The others have a job
    of their own on the queue, which will see every rider there is by then. When a hundred riders came online together,
    each of them once searched for those too: 145 searches for ten new orders."""
    return Order.dispatch_attempts > 0, ~_has_open_offer()


def _neediest_first(lat: float, lng: float) -> ColumnElement[float]:
    """scoring.rank for a rider standing here, near enough and in SQL. When more orders wait than we can look at, the ones
    we leave out have to be the ones that would not get this rider anyway. (By age alone, riders would be sent across the
    city again: see scoring.py.)"""
    north, east = (Order.pickup_lat - lat) * 111.2, (Order.pickup_lng - lng) * 111.2 * math.cos(math.radians(lat))
    waited = func.extract("epoch", func.now() - Order.ready_at)
    return func.sqrt(north * north + east * east) - waited / scoring.WAITING_SECONDS_PER_KM


def _let_go() -> ColumnElement[bool]:
    """Offers that rule their rider out for that order: let go recently, or taken back by ops at any time.
    Losing an offer by going offline does not count."""
    since = utcnow() - timedelta(seconds=settings.rider_reoffer_cooldown_seconds)
    return or_(
        and_(Offer.created_at > since, Offer.close_reason.is_distinct_from("rider_offline")),
        Offer.close_reason == TAKEN_BACK,
    )


def _asked_lately(rider_id: uuid.UUID):
    return exists().where(Offer.order_id == Order.id, Offer.rider_id == rider_id, _let_go())


def _waited(order: Order, now: float) -> float:
    return now - (to_epoch(order.ready_at) or now)


def retry_delay(attempt: int | None, waited: float) -> float:
    """When to look again for an order that nobody could take: after 2 s, 3 s, ... then every 10 s. Without the number of
    attempts, by the time it has waited, which comes to the same steps.

    Retries only have to catch riders who ride into range. Everything else (coming online, delivering, letting an
    offer go) wakes the waiting orders at once. So after five minutes an order is looked at less and less often, down
    to every two minutes: one that never finds a rider must not keep the worker busy for ever."""
    steps = settings.dispatch_retry_seconds + waited / 2 if attempt is None else settings.dispatch_retry_seconds * 1.5 ** min(attempt - 1, 6)
    delay = min(settings.dispatch_retry_max_seconds, steps)
    return max(delay, min(waited / 30, 120.0)) if waited > 300 else delay


# ---------- choosing a rider for an order ----------


@dataclass(frozen=True)
class Room:
    slots: int  # how many more orders the rider can take
    busy: bool  # has orders or open offers already
    fleet: str | None


async def orders_waiting_near(session: AsyncSession, lat: float, lng: float, km: float, fleet: str | None) -> int:
    """READY orders around here that nobody has and nobody is being asked about. An order with an open offer is not
    waiting for a rider: it has one who is thinking, and who does not count as free either (free_riders)."""
    return len(await fleets_waiting_near(session, lat, lng, km, fleet))


async def fleets_waiting_near(session: AsyncSession, lat: float, lng: float, km: float, fleet: str | None) -> list[str | None]:
    """The same orders, each by its fleet."""
    rows = await session.execute(
        select(Order.pickup_lat, Order.pickup_lng, Order.fleet).where(*_waiting_near(lat, lng, km, fleet), ~_has_open_offer())
    )
    return [its_fleet for pickup_lat, pickup_lng, its_fleet in rows if haversine_km(lat, lng, pickup_lat, pickup_lng) <= km]


async def free_riders(
    session: AsyncSession, rider_ids: list[uuid.UUID], fleet: str | None, *, full_ones_too: list[uuid.UUID] | None = None
) -> dict[uuid.UUID, Room]:
    """The riders among these who may serve this fleet, with room for one more order (and some we want to know about anyway)."""
    pending = func.count(Offer.id)
    rows = await session.execute(
        select(Rider.id, Rider.active_orders + pending, Rider.capacity, Rider.fleet)
        .outerjoin(Offer, and_(Offer.rider_id == Rider.id, Offer.status == "PENDING"))
        .where(Rider.id == any_of(rider_ids), fits(Rider.fleet, fleet))
        .group_by(Rider.id)
        .having(or_(Rider.active_orders + pending < Rider.capacity, Rider.id == any_of(full_ones_too or [])))
    )
    return {rider_id: Room(capacity - load, load > 0, its_fleet) for rider_id, load, capacity, its_fleet in rows}


async def _carried(session: AsyncSession, rider_ids: list[uuid.UUID]) -> dict[uuid.UUID, list[dict]]:
    """What these riders already have, counting open offers as if accepted."""
    carried: dict[uuid.UUID, list[dict]] = {}
    if not rider_ids:
        return carried
    wanted = any_of(rider_ids)
    for order in await session.scalars(select(Order).where(Order.rider_id == wanted, Order.status.in_(ACTIVE))):
        carried.setdefault(order.rider_id, []).append(_state(order))
    offered = select(Order, Offer.rider_id).join(Offer, Offer.order_id == Order.id)
    for order, rider_id in await session.execute(offered.where(Offer.rider_id == wanted, Offer.status == "PENDING")):
        carried.setdefault(rider_id, []).append(_state(order))
    return carried


async def _lock_if_free(session: AsyncSession, rider_id: uuid.UUID) -> bool:
    """Lock the rider and re-check their load now that nobody else can change it. The savepoint gives the
    lock back if they turn out to be full: holding one rider while waiting for the next is how competing
    dispatchers would deadlock."""
    savepoint = await session.begin_nested()
    load = (
        await session.execute(
            select(Rider.active_orders, Rider.capacity).where(Rider.id == rider_id).with_for_update(key_share=True)
        )
    ).one()
    open_offers = await session.scalar(
        select(func.count()).select_from(Offer).where(Offer.rider_id == rider_id, Offer.status == "PENDING")
    )
    if load.active_orders + (open_offers or 0) < load.capacity:
        await savepoint.commit()  # the lock stays until the offer is saved
        return True
    await savepoint.rollback()  # releases the lock
    return False


@dataclass
class Choice:
    candidate: scoring.Candidate | None
    rider: NearbyRider | None
    carried: list[dict]
    surge: scoring.Surge
    fleet: str | None = None  # the rider's
    why: dict = field(default_factory=dict)  # them and not somebody else (_why)


def _why(
    chosen: NearbyRider, ranked: list[tuple[scoring.Candidate, NearbyRider]], nearby: list[NearbyRider], rooms: dict[uuid.UUID, Room],
    asked: set[uuid.UUID],
) -> dict:  # fmt: skip
    """For whoever asks later (app/dispatch/explain.py): who would have been next, and who stood nearer and why not them."""

    def reason(rider: NearbyRider) -> str:
        if rooms[rider.id].slots <= 0:
            return "full"
        return "let_it_go" if rider.id in asked else "slower" if rooms[rider.id].busy else "taken"

    nearer = [r for r in nearby[:NEAREST] if r.id in rooms and r.id != chosen.id and r.distance_km < chosen.distance_km]
    others = [(candidate, rider) for candidate, rider in ranked if rider.id != chosen.id][:2]
    return {
        "free": sum(room.slots > 0 for room in rooms.values()),
        "next": [{"rider_id": str(r.id), "distance_km": round(r.distance_km, 3), "score": round(c.score, 3)} for c, r in others],
        "nearer": [{"rider_id": str(r.id), "distance_km": round(r.distance_km, 3), "why": reason(r)} for r in nearer],
    }


async def _choose_rider(
    session: AsyncSession, order: Order, nearby: list[NearbyRider], searched_km: float, everyone: bool, watch: Stopwatch
) -> Choice | None:
    """The best rider among `nearby`, locked. None means: look further out before deciding."""
    nearest = [r.id for r in nearby[:NEAREST]]
    rooms = await free_riders(session, [r.id for r in nearby], order.fleet, full_ones_too=nearest) if nearby else {}
    free = {rider_id: room for rider_id, room in rooms.items() if room.slots > 0}
    demand = await orders_waiting_near(session, order.pickup_lat, order.pickup_lng, scoring.SURGE_AREA_KM, order.fleet)
    supply = sum(r.id in free and r.distance_km <= scoring.SURGE_AREA_KM for r in nearby)
    surge = scoring.surge_level(demand, supply)
    order.reach_km = reach_km(surge.level)

    asked = set(await session.scalars(select(Offer.rider_id).where(Offer.order_id == order.id, _let_go())))
    usable = [r for r in nearby if r.id in free and r.id not in asked and in_reach(order, r.distance_km)]
    carried = await _carried(session, [r.id for r in usable if free[r.id].busy])
    view = _state(order)
    ranked = sorted(
        (
            (scoring.score_candidate(str(r.id), (r.lat, r.lng), r.distance_km, carried.get(r.id, []), view, surge), r)
            for r in usable
        ),
        key=lambda pair: (pair[1].at_start, pair[0].score),  # test riders who never pinged only if nobody else can
    )
    watch.lap("scoring")
    # A rider we have not looked at is at least `searched_km` away, so cannot score below this.
    horizon = math.inf if everyone else searched_km - scoring.BATCH_BONUS_KM[surge.level]
    for candidate, rider in ranked:
        if candidate.score > horizon or (rider.at_start and not everyone):
            return None
        if await _lock_if_free(session, rider.id):
            watch.lap("reservation")
            return Choice(candidate, rider, carried.get(rider.id, []), surge, free[rider.id].fleet, _why(rider, ranked, nearby, rooms, asked))
    return Choice(None, None, [], surge) if everyone else None


# ---------- choosing an order for a rider ----------


async def _needier_order(session: AsyncSession, order: Order, choice: Choice) -> tuple[bool, Order | None, scoring.Candidate | None]:
    """An order that already went without a rider and needs this one more than `order` does.

    Returns (somebody is needier, that order locked, its score). The order is None if another worker is busy
    with it at this very moment; we then step back briefly instead of taking its rider. Only ever for an older
    order, so two orders cannot keep stepping back for each other: the oldest one always goes ahead."""
    assert choice.candidate is not None and choice.rider is not None
    rider, now = choice.rider, time.time()
    rows = await session.scalars(
        select(Order)
        .where(*_waiting_near(rider.lat, rider.lng, reach_km("surge"), choice.fleet), Order.id != order.id)
        .where(*_left_waiting(), ~_asked_lately(rider.id))
        .order_by(_neediest_first(rider.lat, rider.lng))
        .limit(LOOK_AT_ORDERS)
    )
    best: tuple[float, Order, scoring.Candidate] | None = None
    for other in rows:
        distance = haversine_km(rider.lat, rider.lng, other.pickup_lat, other.pickup_lng)
        if not in_reach(other, distance):
            continue
        candidate = scoring.score_candidate(
            str(rider.id), (rider.lat, rider.lng), distance, choice.carried, _state(other), choice.surge
        )
        place = scoring.rank(candidate.score, _waited(other, now))
        if best is None or place < best[0]:
            best = (place, other, candidate)
    if best is None or best[0] >= scoring.rank(choice.candidate.score, _waited(order, now)):
        return False, None, None
    locked = await session.scalar(
        select(Order)
        .where(Order.id == best[1].id, Order.status == "READY", Order.rider_id.is_(None), ~_has_open_offer())
        .with_for_update(skip_locked=True, key_share=True)
        .execution_options(populate_existing=True)
    )
    if locked is None and (best[1].ready_at, best[1].id) > (order.ready_at, order.id):
        return False, None, None
    if locked is not None and await session.scalar(
        select(Offer.id).where(Offer.order_id == locked.id, Offer.status == "PENDING").limit(1)
    ):
        # Asked again now that we hold the lock, in a statement of its own. The check inside the locking statement sees
        # the database as it was when that statement began: an offer another worker saved a moment later, just before
        # letting go of the order, was invisible to it. That order has somebody to ask now, and this one keeps its rider.
        # (Before, the unique index refused the second offer: safe, but the dispatch failed with an error.)
        return False, None, None
    return True, locked, best[2]


async def anybody_left_waiting() -> bool:
    """Is there any order at all that a free rider could help? The one question worth asking before looking at each rider."""
    async with worker_read_session_factory()() as session:
        return await session.scalar(select(Order.id).where(Order.status == "READY", Order.rider_id.is_(None), *_left_waiting()).limit(1)) is not None


async def work_for(rider_id: uuid.UUID) -> tuple[int, list[uuid.UUID]]:
    """How many more orders this rider can take, and the orders waiting for somebody like them, neediest first."""
    location = await get_rider_location(get_redis(), rider_id)
    if location is None or not location["online"]:
        return 0, []
    lat, lng, now = location["lat"], location["lng"], time.time()
    async with worker_session_factory()() as session:
        fleet = await session.scalar(select(Rider.fleet).where(Rider.id == rider_id))
        waiting = await session.scalars(
            select(Order)
            .where(*_waiting_near(lat, lng, reach_km("surge"), fleet), *_left_waiting(), ~_asked_lately(rider_id))
            .order_by(_neediest_first(lat, lng))
            .limit(LOOK_AT_ORDERS)
        )
        distances = {o: haversine_km(lat, lng, o.pickup_lat, o.pickup_lng) for o in waiting}
        reachable = [o for o, distance in distances.items() if in_reach(o, distance)]
        if not reachable:  # nearly always
            return 0, []
        free = await free_riders(session, [rider_id], fleet)
    reachable.sort(key=lambda o: scoring.rank(distances[o], _waited(o, now)))
    slots = free[rider_id].slots if rider_id in free else 0
    return slots, [o.id for o in reachable[:MAX_ORDERS_PER_WAKE]]


# ---------- is it worth looking again? ----------

Nobody = set[tuple]  # (place, fleet) where nobody is free


@dataclass(frozen=True)
class Glance:
    waiting: bool  # still READY, and without a rider
    somebody: bool = False  # a full search might find somebody
    retry_in: float = 0.0


async def glance(order_id: uuid.UUID | str, nobody_at: Nobody) -> Glance:
    """A quick look before searching again for an order that went without a rider last time: is it still waiting, and is
    anybody of its fleet free within the widest radius? A full search locks the order and writes to the database even
    when it finds nobody. With hundreds of orders waiting, that kept a small server too busy to serve new ones. This
    needs two questions to Redis, and one light read when riders are around at all. When in doubt, it says: search.

    nobody_at: what this round of the slow lane has found out so far, for the other orders of the same restaurant. A
    round is over in a moment, so the answer is always newer than the order's own last search."""
    redis = get_redis()
    state = await load_order_state(redis, order_id)
    if state is None or "fleet" not in state:  # not cached, or by an older version
        return Glance(waiting=True, somebody=True)
    if state["status"] != "READY" or state["rider_id"] is not None:
        return Glance(waiting=False)
    now = time.time()
    lat, lng, fleet = state["pickup_lat"], state["pickup_lng"], state["fleet"]
    nobody = Glance(waiting=True, retry_in=retry_delay(None, max(0.0, now - (state["ready_at"] or now))))
    here = (round(lat, 4), round(lng, 4), fleet)
    if here in nobody_at:
        return nobody
    nearby = await nearby_online_riders(redis, lat, lng, reach_km("surge"))
    if nearby:
        async with worker_read_session_factory()() as session:
            if await free_riders(session, [r.id for r in nearby], fleet):
                return Glance(waiting=True, somebody=True)
    nobody_at.add(here)
    return nobody


# ---------- one dispatch ----------


async def dispatch_order(order_id: uuid.UUID, watch: Stopwatch | None = None) -> DispatchResult:
    watch = watch or Stopwatch()
    result = await _find_a_rider(order_id, watch)
    await _announce(result, order_id, watch)
    return result


async def _find_a_rider(order_id: uuid.UUID, watch: Stopwatch) -> DispatchResult:
    # One light look first. If somebody else was quicker, there is nothing to search for. (Without a lock this is only a
    # hint: _decide checks again when it has one.)
    async with worker_read_session_factory()() as session:
        seen = select(Order.pickup_lat, Order.pickup_lng, Order.status, Order.rider_id, _has_open_offer().label("asked"))
        order = (await session.execute(seen.where(Order.id == order_id))).one_or_none()
    watch.lap("order_lookup")
    if order is None:
        return DispatchResult("missing")
    if order.status != "READY" or order.rider_id is not None:
        return DispatchResult("not_needed")
    if order.asked:
        return DispatchResult("already_offered")

    # Redis is asked before any lock is taken: no network call happens while rows are locked.
    redis = get_redis()
    widest = reach_km("surge")
    result: DispatchResult | None = None
    for radius in sorted({min(scoring.SURGE_AREA_KM, widest), widest}):
        nearby = await nearby_online_riders(redis, order.pickup_lat, order.pickup_lng, radius)
        watch.lap("riders_nearby")
        result = await _decide(order_id, nearby, radius, everyone=radius == widest, watch=watch)
        watch.lap("commit")
        if result is not None:
            break
    assert result is not None
    result.searched = True
    return result


async def _decide(
    order_id: uuid.UUID, nearby: list[NearbyRider], searched_km: float, *, everyone: bool, watch: Stopwatch
) -> DispatchResult | None:
    """One transaction: lock the order, choose, save the offer. None means: look further out."""
    async with worker_session_factory()() as session, session.begin():
        await session.connection()
        watch.lap("db_connection")
        order = await session.scalar(
            select(Order).where(Order.id == order_id).with_for_update(skip_locked=True, key_share=True)
        )
        if order is None:
            # Locked by someone else (another worker, an accept, a status change): look again shortly.
            return DispatchResult("locked", retry_in=STEP_BACK_SECONDS)
        if order.status != "READY" or order.rider_id is not None:
            return DispatchResult("not_needed")
        if await session.scalar(select(Offer.id).where(Offer.order_id == order.id, Offer.status == "PENDING").limit(1)):
            return DispatchResult("already_offered")

        choice = await _choose_rider(session, order, nearby, searched_km, everyone, watch)
        if choice is None:
            return None
        surge = choice.surge.as_dict()
        attempt = order.dispatch_attempts + 1
        order.dispatch_attempts, order.last_dispatch_at = attempt, utcnow()  # from here on, free riders look at it too

        if choice.candidate is None or choice.rider is None:
            delay = retry_delay(attempt, _waited(order, time.time()))
            if attempt & (attempt - 1) == 0:  # searches 1, 2, 4, 8, ...: enough history without flooding the table
                session.add(OrderEvent(order_id=order.id, type="no_rider_available", data={"attempt": attempt, "surge": surge}))
            return DispatchResult("no_rider", retry_in=delay, surge=surge, attempt=attempt, state=order_state(order))

        target, candidate = order, choice.candidate
        needier, other, other_candidate = await _needier_order(session, order, choice)
        if needier and (other is None or other_candidate is None):
            return DispatchResult("gave_way", retry_in=STEP_BACK_SECONDS, surge=surge, attempt=attempt)
        if other is not None and other_candidate is not None:
            target, candidate = other, other_candidate
            if (other.reach_km or 0) > reach_km("normal"):  # it waits in an area of its own, and there it is a surge
                surge = {"level": "surge"}
            target.dispatch_attempts += 1
            target.last_dispatch_at = utcnow()

        first_offer = not await session.scalar(select(Offer.id).where(Offer.order_id == target.id).limit(1))
        row = (
            await session.execute(
                insert(Offer)
                .values(
                    id=uuid.uuid4(),
                    order_id=target.id,
                    rider_id=choice.rider.id,
                    status="PENDING",
                    expires_at=func.clock_timestamp() + timedelta(seconds=settings.offer_timeout_seconds),
                    distance_km=round(candidate.distance_km, 3),
                    score=round(candidate.score, 3),
                    batched=candidate.batched,
                    surge_level=surge["level"],
                    attempt=target.dispatch_attempts,
                )
                .returning(Offer.id, Offer.expires_at)
            )
        ).one()
        session.add(
            OrderEvent(
                order_id=target.id,
                type="offer_created",
                data={
                    "offer_id": str(row.id),
                    "rider_id": candidate.rider_id,
                    "distance_km": round(candidate.distance_km, 3),
                    "batched": candidate.batched,
                    "batch_with": candidate.batch_with,
                    "score": round(candidate.score, 3),
                    "surge": surge,
                    "attempt": target.dispatch_attempts,
                    "why": {"handed_over_by": str(order.id)} if needier else choice.why,
                },
            )
        )
        return DispatchResult(
            "gave_way" if needier else "offered",
            offer_id=row.id,
            rider_id=choice.rider.id,
            order_id=target.id,
            retry_in=0.0 if needier else None,
            surge=surge,
            attempt=target.dispatch_attempts,
            state=order_state(target),
            ready_at=to_epoch(target.ready_at),
            first_offer=first_offer,
            offer={
                "type": "offer",
                "offer_id": str(row.id),
                "order_id": str(target.id),
                "expires_at": iso(row.expires_at),
                "expires_in_seconds": settings.offer_timeout_seconds,
                "pickup": {"lat": target.pickup_lat, "lng": target.pickup_lng},
                "dropoff": {"lat": target.dropoff_lat, "lng": target.dropoff_lng},
                "distance_km": round(candidate.distance_km, 3),
                "batched": candidate.batched,
            },
        )


async def _announce(result: DispatchResult, order_id: uuid.UUID, watch: Stopwatch) -> None:
    """After commit: tell the rider and the customer, and note how long it took. Best effort, the state is already saved."""
    redis = get_redis()
    try:
        if result.offer_id is not None and result.rider_id is not None:
            # The order that got the rider: this one, or a needier one this search handed the rider over to.
            first = result.outcome in ("offered", "gave_way") and result.first_offer and result.ready_at is not None
            if first and result.outcome == "gave_way":
                watch.trigger = "handoff"
            total_ms = watch.since_ready(result.ready_at) if first else 0.0
            await publish_rider_event(redis, result.rider_id, result.offer)
            if first:
                await publish_order_event(redis, result.order_id, "dispatch", state=result.state, extra={"dispatch": "offered_to_rider"})
                await timing.keep(redis, watch, total_ms)
                ours = total_ms - watch.ms.get("waited", 0.0)  # waiting for a rider to free up is not slowness
                if ours > SLOW_FIRST_OFFER_MS:
                    slow = {"order_id": str(order_id), "total_ms": round(total_ms), "trigger": watch.trigger, "stages_ms": watch.rounded()}
                    log.warning("slow first offer", extra={"data": slow})
        elif result.outcome == "no_rider" and result.attempt in (1, 4, 16):
            await publish_order_event(redis, order_id, "dispatch", state=result.state, extra={"dispatch": "waiting_for_rider"})
        await timing.count(redis, **{result.outcome: 1, "searches": int(result.searched)})
    except Exception:
        log.warning("dispatch notification failed", exc_info=True)
    if result.outcome in ("offered", "no_rider", "gave_way"):
        log.info(
            "dispatch",
            extra={
                "data": {
                    "order_id": str(result.order_id or order_id),
                    "outcome": result.outcome,
                    "rider_id": str(result.rider_id) if result.rider_id else None,
                    "attempt": result.attempt,
                    "trigger": watch.trigger,
                    "ms": watch.rounded(),
                }
            },
        )

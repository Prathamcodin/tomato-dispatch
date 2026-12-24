"""Test runs are small worlds of their own, in the same city.

Everybody who signs up works in the real city and has no fleet. Only the test hook makes fleets (app/eval/router.py):

  1766512345123-3fa9c1d2   a world: riders and restaurants made in one call. They only find each other, so a test never
                           inherits riders or unfinished orders from the test before it, or from somebody trying things out.
  1766512346001+           helpers: only riders, or only restaurants, so they must be meant to work with somebody else.
                           They join in everywhere, except in worlds that are younger than they are.

A name begins with the time it was made, so comparing two names tells which is older.
"""

import time
import uuid

from sqlalchemy import ColumnElement, and_, or_, true

EVERYBODY = "*"  # for ops, who want to see all of them


def new_fleet(*, riders: int, restaurants: int) -> str | None:
    if not riders and not restaurants:
        return None
    made = f"{time.time_ns() // 1_000_000:013d}"
    return f"{made}-{uuid.uuid4().hex[:8]}" if riders and restaurants else f"{made}+"


def fits(column: ColumnElement, fleet: str | None) -> ColumnElement[bool]:
    """May those with the fleet in `column` work with `fleet`? One question for both sides: riders for an order, and orders
    for a rider."""
    if fleet == EVERYBODY:
        return true()
    helpers = column.endswith("+")
    if fleet is None:
        return or_(column.is_(None), helpers)
    if fleet.endswith("+"):
        return or_(column.is_(None), helpers, column.collate("C") < fleet)
    return or_(column == fleet, and_(helpers, column.collate("C") > fleet))


def works_with(mine: str | None, fleet: str | None) -> bool:
    """The same question as `fits`, for two fleets we have in hand."""
    helper = mine is not None and mine.endswith("+")
    if fleet is None:
        return mine is None or helper
    if fleet.endswith("+"):
        return mine is None or helper or mine < fleet
    return mine == fleet or (helper and mine > fleet)

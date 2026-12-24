"""The order state machine: which moves are legal, and who may make each one.

    PLACED -> ACCEPTED -> READY -> PICKED_UP -> DELIVERED
       |          |          |          |
       +----------+----------+----------+--> CANCELLED

Cancellation rules:
  PLACED, ACCEPTED  customer, restaurant or admin (before the food is ready)
  PLACED            also the system, when nobody pays for 30 minutes (service.cancel_unpaid)
  READY             restaurant or admin (food is made; the customer can no longer cancel)
                    also the system, when no rider takes it for two hours (service.cancel_undeliverable)
  PICKED_UP         admin only (food is on the road)
  Any of these      the system, for an order of a test run that nobody has touched for three hours (service.cancel_left_tests)
  DELIVERED, CANCELLED are final.

Guards:
  PLACED -> ACCEPTED needs a successful payment.
  READY -> PICKED_UP needs an assigned rider.
Repeating the current status is a harmless no-op (safe client retries), as long as the
caller is allowed to make that move.
"""

from app.core.errors import Conflict, Forbidden
from app.core.security import Principal
from app.models import Order

TERMINAL = frozenset({"DELIVERED", "CANCELLED"})

ALLOWED: dict[str, frozenset[str]] = {
    "PLACED": frozenset({"ACCEPTED", "CANCELLED"}),
    "ACCEPTED": frozenset({"READY", "CANCELLED"}),
    "READY": frozenset({"PICKED_UP", "CANCELLED"}),
    "PICKED_UP": frozenset({"DELIVERED", "CANCELLED"}),
    "DELIVERED": frozenset(),
    "CANCELLED": frozenset(),
}

ACTORS: dict[tuple[str, str], frozenset[str]] = {
    ("PLACED", "ACCEPTED"): frozenset({"restaurant", "admin"}),
    ("ACCEPTED", "READY"): frozenset({"restaurant", "admin"}),
    ("READY", "PICKED_UP"): frozenset({"rider", "restaurant", "admin"}),
    ("PICKED_UP", "DELIVERED"): frozenset({"rider", "admin"}),
    ("PLACED", "CANCELLED"): frozenset({"customer", "restaurant", "admin"}),
    ("ACCEPTED", "CANCELLED"): frozenset({"customer", "restaurant", "admin"}),
    ("READY", "CANCELLED"): frozenset({"restaurant", "admin"}),
    ("PICKED_UP", "CANCELLED"): frozenset({"admin"}),
}


def is_party(principal: Principal, order: Order) -> bool:
    """Is this caller one of the order's own parties (or an admin)?"""
    if principal.is_admin:
        return True
    if principal.role == "customer":
        return order.customer_id == principal.id
    if principal.role == "restaurant":
        return order.restaurant_id == principal.id
    if principal.role == "rider":
        return order.rider_id == principal.id
    return False


def check_actor(principal: Principal, order: Order, current: str, target: str) -> None:
    roles = ACTORS.get((current, target), frozenset())
    if principal.role not in roles:
        raise Forbidden(
            f"A {principal.role} cannot move an order from {current} to {target}",
            code="FORBIDDEN_TRANSITION",
            details={"from": current, "to": target, "allowed_roles": sorted(roles)},
        )
    if principal.role == "rider" and order.rider_id != principal.id:
        raise Forbidden("Only the rider assigned to this order can do that", code="NOT_ASSIGNED_RIDER")
    if not is_party(principal, order):
        raise Forbidden("This order does not belong to you", code="NOT_YOUR_ORDER")


def entering_moves(target: str) -> list[tuple[str, str]]:
    return [move for move in ACTORS if move[1] == target]


def validate(principal: Principal, order: Order, target: str) -> bool:
    """Raise if the move is not allowed. Returns False when it is a no-op (already in that status)."""
    current = order.status
    if target == current:
        moves = entering_moves(target)
        if not moves:  # PLACED: nobody "moves into" it
            raise Conflict("The order is already PLACED", code="INVALID_TRANSITION",
                           details={"from": current, "to": target, "allowed": sorted(ALLOWED[current])})
        last_error: Exception | None = None
        for src, _ in moves:
            try:
                check_actor(principal, order, src, target)
                return False
            except Forbidden as exc:
                last_error = exc
        assert last_error is not None
        raise last_error

    if target not in ALLOWED[current]:
        raise Conflict(
            f"Cannot move an order from {current} to {target}",
            code="INVALID_TRANSITION",
            details={"from": current, "to": target, "allowed": sorted(ALLOWED[current])},
        )
    check_actor(principal, order, current, target)
    if current == "PLACED" and target == "ACCEPTED" and order.payment_status != "PAID":
        raise Conflict(
            "The order cannot be accepted until its payment has succeeded",
            code="PAYMENT_REQUIRED",
            details={"payment_status": order.payment_status},
        )
    if current == "READY" and target == "PICKED_UP" and order.rider_id is None:
        raise Conflict("No rider has been assigned to this order yet", code="NO_RIDER_ASSIGNED")
    return True

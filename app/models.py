"""Database tables.

Safety rules live in the schema itself, so even buggy code cannot break them:
- an order has a single rider_id column, so it can never hold two riders;
- a CHECK keeps every rider's active_orders between 0 and their capacity;
- partial unique indexes allow at most one PENDING and one ACCEPTED offer per order.
"""

import uuid
from datetime import datetime
from decimal import Decimal
from typing import Any

from sqlalchemy import (
    BigInteger,
    Boolean,
    CheckConstraint,
    ColumnElement,
    DateTime,
    Float,
    ForeignKey,
    Index,
    Integer,
    Numeric,
    String,
    Text,
    and_,
    case,
    func,
    or_,
    text,
)
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.ext.hybrid import hybrid_property
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column

from app.core.time import utcnow

ROLES = ("customer", "restaurant", "rider", "admin")
ORDER_STATUSES = ("PLACED", "ACCEPTED", "READY", "PICKED_UP", "DELIVERED", "CANCELLED")
OFFER_STATUSES = ("PENDING", "ACCEPTED", "EXPIRED", "DECLINED", "CANCELLED")
PAYMENT_STATUSES = ("PENDING", "PAID", "FAILED", "UNDERPAID", "REFUND_DUE")
TAKEN_BACK = "taken_back_by_ops"  # why an accepted offer was closed; that rider is not asked again for the order
# The orders whose refund_due is above zero, written so that the partial index ix_orders_refund_due can find them.
OWES_REFUND = "amount_paid > total OR (status = 'CANCELLED' AND amount_paid > 0)"


def _one_of(column: str, values: tuple[str, ...]) -> str:
    return f"{column} IN ({', '.join(repr(v) for v in values)})"


class Base(DeclarativeBase):
    pass


class User(Base):
    __tablename__ = "users"

    id: Mapped[uuid.UUID] = mapped_column(primary_key=True, default=uuid.uuid4)
    role: Mapped[str] = mapped_column(String(16), index=True)
    name: Mapped[str] = mapped_column(String(120))
    email: Mapped[str | None] = mapped_column(String(255), unique=True)
    password_hash: Mapped[str | None] = mapped_column(String(255))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow, server_default=func.now())

    __table_args__ = (CheckConstraint(_one_of("role", ROLES), name="ck_users_role"),)


class RefreshToken(Base):
    """One per login and renewal. Only the hash: see app/auth/sessions.py."""

    __tablename__ = "refresh_tokens"

    token_hash: Mapped[str] = mapped_column(String(64), primary_key=True)
    family: Mapped[uuid.UUID] = mapped_column(index=True)
    user_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("users.id", ondelete="CASCADE"), index=True)
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), index=True)
    used_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))


class Restaurant(Base):
    __tablename__ = "restaurants"

    id: Mapped[uuid.UUID] = mapped_column(ForeignKey("users.id", ondelete="CASCADE"), primary_key=True)
    name: Mapped[str] = mapped_column(String(120))
    lat: Mapped[float] = mapped_column(Float)
    lng: Mapped[float] = mapped_column(Float)
    prep_minutes: Mapped[int] = mapped_column(Integer, default=15, server_default="15")
    # When on, a paid order is confirmed at once; otherwise the restaurant accepts it by hand.
    auto_accept: Mapped[bool] = mapped_column(Boolean, default=False, server_default=text("false"))
    # [{"id", "name", "price"}]. With a menu, prices come from here and nowhere else.
    menu: Mapped[list[dict[str, Any]] | None] = mapped_column(JSONB)
    fleet: Mapped[str | None] = mapped_column(String(32))  # see Rider.fleet


class Customer(Base):
    __tablename__ = "customers"

    id: Mapped[uuid.UUID] = mapped_column(ForeignKey("users.id", ondelete="CASCADE"), primary_key=True)
    name: Mapped[str] = mapped_column(String(120))
    lat: Mapped[float | None] = mapped_column(Float)
    lng: Mapped[float | None] = mapped_column(Float)


class Rider(Base):
    __tablename__ = "riders"

    id: Mapped[uuid.UUID] = mapped_column(ForeignKey("users.id", ondelete="CASCADE"), primary_key=True)
    name: Mapped[str] = mapped_column(String(120))
    capacity: Mapped[int] = mapped_column(Integer, default=2, server_default="2")
    active_orders: Mapped[int] = mapped_column(Integer, default=0, server_default="0")
    # Only for people made by the test hook, so that test runs in the same place keep out of each other's way: dispatch/fleets.py.
    fleet: Mapped[str | None] = mapped_column(String(32))

    __table_args__ = (
        CheckConstraint("capacity BETWEEN 1 AND 10", name="ck_riders_capacity"),
        CheckConstraint("active_orders >= 0 AND active_orders <= capacity", name="ck_riders_load_within_capacity"),
    )


class Order(Base):
    __tablename__ = "orders"

    id: Mapped[uuid.UUID] = mapped_column(primary_key=True, default=uuid.uuid4)
    customer_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("customers.id"))
    restaurant_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("restaurants.id"))
    rider_id: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("riders.id"), index=True)
    status: Mapped[str] = mapped_column(String(16), default="PLACED", server_default="PLACED")
    payment_status: Mapped[str] = mapped_column(String(16), default="PENDING", server_default="PENDING")
    items: Mapped[list[dict[str, Any]]] = mapped_column(JSONB, default=list)
    total: Mapped[Decimal] = mapped_column(Numeric(12, 2))
    amount_paid: Mapped[Decimal] = mapped_column(Numeric(14, 2), default=Decimal(0), server_default="0")  # all payments together
    currency: Mapped[str] = mapped_column(String(3), default="INR", server_default="INR")
    pickup_lat: Mapped[float] = mapped_column(Float)
    pickup_lng: Mapped[float] = mapped_column(Float)
    dropoff_lat: Mapped[float] = mapped_column(Float)
    dropoff_lng: Mapped[float] = mapped_column(Float)
    prep_minutes: Mapped[int] = mapped_column(Integer, default=15)
    # What deliveries from around there took on top of the ride, when this one was placed or became ready: tracking/usual.py.
    usual_extra_seconds: Mapped[int | None] = mapped_column(Integer)
    notes: Mapped[str | None] = mapped_column(Text)
    fleet: Mapped[str | None] = mapped_column(String(32))  # the restaurant's, see Rider.fleet
    version: Mapped[int] = mapped_column(Integer, default=1, server_default="1")

    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow, server_default=func.now())
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=utcnow, server_default=func.now(), onupdate=utcnow
    )
    promised_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    paid_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    accepted_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    ready_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    assigned_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    picked_up_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    delivered_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    cancelled_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    cancel_reason: Mapped[str | None] = mapped_column(String(255))
    cancelled_by: Mapped[str | None] = mapped_column(String(16))

    dispatch_attempts: Mapped[int] = mapped_column(Integer, default=0, server_default="0")
    last_dispatch_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    # How far from the restaurant the last search for a rider went (further in a surge). Everybody who matches riders
    # and waiting orders goes by this, so they cannot disagree about who is in range (engine.in_reach).
    reach_km: Mapped[float | None] = mapped_column(Float)

    @hybrid_property
    def refund_due(self) -> Decimal:
        """What we owe the customer: everything they paid if the order was cancelled, otherwise what was too much."""
        return max(self.amount_paid - (Decimal(0) if self.status == "CANCELLED" else self.total), Decimal(0))

    @refund_due.inplace.expression
    @classmethod
    def _refund_due_in_sql(cls) -> ColumnElement[Decimal]:
        return func.greatest(cls.amount_paid - case((cls.status == "CANCELLED", 0), else_=cls.total), 0)

    __table_args__ = (
        CheckConstraint(_one_of("status", ORDER_STATUSES), name="ck_orders_status"),
        CheckConstraint(_one_of("payment_status", PAYMENT_STATUSES), name="ck_orders_payment_status"),
        CheckConstraint("total >= 0", name="ck_orders_total_non_negative"),
        Index("ix_orders_customer_created", "customer_id", "created_at"),
        Index("ix_orders_restaurant_created", "restaurant_id", "created_at"),
        Index(
            "ix_orders_ready_unassigned",
            "ready_at",
            postgresql_where=text("status = 'READY' AND rider_id IS NULL"),
        ),
        Index("ix_orders_active", "status", postgresql_where=text("status NOT IN ('DELIVERED', 'CANCELLED')")),
        Index("ix_orders_created", "created_at"),
        Index("ix_orders_updated", "updated_at"),  # the reconcile loop: what changed since last time
        Index("ix_orders_refund_due", "created_at", postgresql_where=text(OWES_REFUND)),
    )


class Offer(Base):
    __tablename__ = "offers"

    id: Mapped[uuid.UUID] = mapped_column(primary_key=True, default=uuid.uuid4)
    order_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("orders.id", ondelete="CASCADE"))
    rider_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("riders.id", ondelete="CASCADE"))
    status: Mapped[str] = mapped_column(String(16), default="PENDING", server_default="PENDING")
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow, server_default=func.now())
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    responded_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    distance_km: Mapped[float] = mapped_column(Float, default=0.0)
    score: Mapped[float] = mapped_column(Float, default=0.0)
    batched: Mapped[bool] = mapped_column(Boolean, default=False, server_default=text("false"))
    surge_level: Mapped[str] = mapped_column(String(16), default="normal", server_default="normal")
    attempt: Mapped[int] = mapped_column(Integer, default=1)
    close_reason: Mapped[str | None] = mapped_column(String(64))

    __table_args__ = (
        CheckConstraint(_one_of("status", OFFER_STATUSES), name="ck_offers_status"),
        Index(
            "uq_offers_one_pending_per_order", "order_id", unique=True, postgresql_where=text("status = 'PENDING'")
        ),
        Index(
            "uq_offers_one_accepted_per_order", "order_id", unique=True, postgresql_where=text("status = 'ACCEPTED'")
        ),
        Index("ix_offers_rider_pending", "rider_id", postgresql_where=text("status = 'PENDING'")),
        Index("ix_offers_pending_expiry", "expires_at", postgresql_where=text("status = 'PENDING'")),
        Index("ix_offers_order_created", "order_id", "created_at"),
        Index("ix_offers_created", "created_at"),
    )


class OrderEvent(Base):
    """Append-only timeline of everything that happened to an order (status changes, offers, payments)."""

    __tablename__ = "order_events"

    id: Mapped[int] = mapped_column(BigInteger, primary_key=True, autoincrement=True)
    order_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("orders.id", ondelete="CASCADE"))
    type: Mapped[str] = mapped_column(String(32))
    from_status: Mapped[str | None] = mapped_column(String(16))
    to_status: Mapped[str | None] = mapped_column(String(16))
    actor_role: Mapped[str | None] = mapped_column(String(16))
    actor_id: Mapped[uuid.UUID | None] = mapped_column()
    data: Mapped[dict[str, Any]] = mapped_column(JSONB, default=dict)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow, server_default=func.now())

    __table_args__ = (Index("ix_order_events_order_created", "order_id", "created_at"),)


class IdempotencyKey(Base):
    __tablename__ = "idempotency_keys"

    user_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("users.id", ondelete="CASCADE"), primary_key=True)
    key: Mapped[str] = mapped_column(String(255), primary_key=True)
    request_hash: Mapped[str] = mapped_column(String(64))
    order_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("orders.id", ondelete="CASCADE"))
    response_status: Mapped[int] = mapped_column(Integer, default=201)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow, server_default=func.now())


class PaymentEvent(Base):
    """Every payment webhook we processed, keyed by the provider's event id (this is the idempotency record)."""

    __tablename__ = "payment_events"

    id: Mapped[str] = mapped_column(String(255), primary_key=True)
    type: Mapped[str] = mapped_column(String(64))
    order_id: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("orders.id", ondelete="SET NULL"))
    amount: Mapped[Decimal | None] = mapped_column(Numeric(12, 2))
    signature: Mapped[str] = mapped_column(String(512))
    signed_at: Mapped[int] = mapped_column(BigInteger)
    outcome: Mapped[str] = mapped_column(String(32), default="received")
    received_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow, server_default=func.now())


def owes_refund() -> ColumnElement[bool]:
    """Orders with money to give back (refund_due > 0), in the form the index ix_orders_refund_due is made for."""
    return or_(Order.amount_paid > Order.total, and_(Order.status == "CANCELLED", Order.amount_paid > 0))


def still_open() -> ColumnElement[bool]:
    """An offer a rider can still answer: PENDING and inside its 30 s by the database's clock. Every reader and every
    answer goes by this, so a rider never sees an offer as open in one place and as gone in another. (Dispatch itself
    counts a PENDING offer as taken until the sweeper has closed it, which errs on the safe side for capacity.)"""
    return and_(Offer.status == "PENDING", Offer.expires_at > func.clock_timestamp())

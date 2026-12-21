"""orders: a partial index on the orders that owe a customer money, so every outstanding refund is found quickly however old

Revision ID: c3e8a1f0d9b2
Revises: b91d6f0c3a47
Create Date: 2026-12-22 04:40:00
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "c3e8a1f0d9b2"
down_revision: str | None = "b91d6f0c3a47"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.create_index(
        "ix_orders_refund_due",
        "orders",
        ["created_at"],
        postgresql_where=sa.text("amount_paid > total OR (status = 'CANCELLED' AND amount_paid > 0)"),
    )


def downgrade() -> None:
    op.drop_index("ix_orders_refund_due", table_name="orders")

"""orders.amount_paid: everything a customer paid, so extra money can be given back

Revision ID: e4b7c2d81f05
Revises: 7c1f0a9be3d2
Create Date: 2026-12-21 23:05:00
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = 'e4b7c2d81f05'
down_revision: str | None = '7c1f0a9be3d2'
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column('orders', sa.Column('amount_paid', sa.Numeric(14, 2), server_default='0', nullable=False))
    # Orders that were paid before this column existed: add up the payments we have on record.
    op.execute(
        """
        UPDATE orders SET amount_paid = paid.amount
        FROM (
            SELECT order_id, sum(amount) AS amount FROM payment_events
            WHERE type = 'payment.succeeded' AND order_id IS NOT NULL AND amount IS NOT NULL
            GROUP BY order_id
        ) AS paid
        WHERE paid.order_id = orders.id
        """
    )


def downgrade() -> None:
    op.drop_column('orders', 'amount_paid')

"""index on orders.updated_at, for the reconcile loop

Revision ID: 7c1f0a9be3d2
Revises: d057dbeb044d
Create Date: 2026-12-21 21:40:00
"""

from collections.abc import Sequence

from alembic import op

revision: str = '7c1f0a9be3d2'
down_revision: str | None = 'd057dbeb044d'
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.create_index('ix_orders_updated', 'orders', ['updated_at'], unique=False)


def downgrade() -> None:
    op.drop_index('ix_orders_updated', table_name='orders')

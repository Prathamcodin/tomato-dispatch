"""orders.reach_km: how far out the last search for a rider went, for everybody who matches riders and waiting orders

Revision ID: b91d6f0c3a47
Revises: e4b7c2d81f05
Create Date: 2026-12-22 01:10:00
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = 'b91d6f0c3a47'
down_revision: str | None = 'e4b7c2d81f05'
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column('orders', sa.Column('reach_km', sa.Float(), nullable=True))
    op.drop_column('orders', 'batched_with')  # was never used: offers carry whether they are batched


def downgrade() -> None:
    op.add_column('orders', sa.Column('batched_with', sa.Uuid(), nullable=True))
    op.drop_column('orders', 'reach_km')

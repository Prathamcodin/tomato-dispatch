"""what deliveries usually take on top of the ride, as it was when the order was placed or became ready: for an honest ETA

Revision ID: a4d2e9c61b38
Revises: f1a6d3b97c20
Create Date: 2026-12-23 23:10:00
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "a4d2e9c61b38"
down_revision: str | None = "f1a6d3b97c20"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column("orders", sa.Column("usual_extra_seconds", sa.Integer()))


def downgrade() -> None:
    op.drop_column("orders", "usual_extra_seconds")

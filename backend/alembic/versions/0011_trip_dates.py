"""optional travel dates on trips

Revision ID: 0011
Revises: 0010
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0011"
down_revision: str | None = "0010"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column("trips", sa.Column("start_date", sa.Date(), nullable=True))
    op.add_column("trips", sa.Column("end_date", sa.Date(), nullable=True))
    op.create_check_constraint(
        "ck_trips_dates_ordered",
        "trips",
        "start_date IS NULL OR end_date IS NULL OR end_date >= start_date",
    )


def downgrade() -> None:
    op.drop_constraint("ck_trips_dates_ordered", "trips", type_="check")
    op.drop_column("trips", "end_date")
    op.drop_column("trips", "start_date")

"""guest owners, trip ownership, loaded areas and suggested questions

- owners: one row per guest browser (only a hash of its cookie token).
  existing trips move to a "local" owner, which has no token.
- trips.owner_id: every trip belongs to an owner; deleting the owner deletes
  its trips, destinations and saved places.
- osm_areas: boxes whose places are loaded, backfilled from synced
  destinations.
- destinations.suggested_questions: chips for ask pina, set by the demo trip.

Revision ID: 0009
Revises: 0008
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects.postgresql import JSONB

revision: str = "0009"
down_revision: str | None = "0008"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.create_table(
        "owners",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("token_hash", sa.String(), nullable=True),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            nullable=False,
            server_default=sa.text("now()"),
        ),
        sa.Column(
            "last_seen_at",
            sa.DateTime(timezone=True),
            nullable=False,
            server_default=sa.text("now()"),
        ),
    )
    op.create_index("ix_owners_token_hash", "owners", ["token_hash"], unique=True)
    op.create_index("ix_owners_last_seen_at", "owners", ["last_seen_at"])

    # nullable first, so existing trips can be assigned before it's required.
    op.add_column("trips", sa.Column("owner_id", sa.Integer(), nullable=True))
    op.execute(
        """
        WITH local AS (
            INSERT INTO owners (token_hash)
            SELECT NULL WHERE EXISTS (SELECT 1 FROM trips)
            RETURNING id
        )
        UPDATE trips SET owner_id = (SELECT id FROM local)
        """
    )
    op.alter_column("trips", "owner_id", nullable=False)
    op.create_foreign_key(
        "fk_trips_owner_id_owners",
        "trips",
        "owners",
        ["owner_id"],
        ["id"],
        ondelete="CASCADE",
    )
    op.create_index("ix_trips_owner_id", "trips", ["owner_id"])

    op.add_column(
        "destinations",
        sa.Column("suggested_questions", JSONB(), nullable=True),
    )

    op.create_table(
        "osm_areas",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("label", sa.String(), nullable=False),
        sa.Column("south", sa.Float(), nullable=False),
        sa.Column("west", sa.Float(), nullable=False),
        sa.Column("north", sa.Float(), nullable=False),
        sa.Column("east", sa.Float(), nullable=False),
        sa.Column(
            "fetched_at",
            sa.DateTime(timezone=True),
            nullable=False,
            server_default=sa.text("now()"),
        ),
        sa.CheckConstraint(
            "north > south AND east > west", name="ck_osm_areas_bbox_ordered"
        ),
    )
    # one row per distinct synced box; two trips with lisbon share a box.
    op.execute(
        """
        INSERT INTO osm_areas (label, south, west, north, east, fetched_at)
        SELECT min(name), south, west, north, east, max(coalesce(synced_at, now()))
        FROM destinations
        WHERE sync_state = 'ready'
        GROUP BY south, west, north, east
        """
    )


def downgrade() -> None:
    op.drop_table("osm_areas")
    op.drop_column("destinations", "suggested_questions")
    op.drop_index("ix_trips_owner_id", table_name="trips")
    op.drop_constraint("fk_trips_owner_id_owners", "trips", type_="foreignkey")
    op.drop_column("trips", "owner_id")
    op.drop_index("ix_owners_last_seen_at", table_name="owners")
    op.drop_index("ix_owners_token_hash", table_name="owners")
    op.drop_table("owners")

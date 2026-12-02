"""rate limit events, the intent cache, and cache hits in the usage log

Revision ID: 0010
Revises: 0009
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects.postgresql import JSONB

revision: str = "0010"
down_revision: str | None = "0009"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.create_table(
        "rate_events",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("bucket", sa.String(), nullable=False),
        sa.Column("subject", sa.String(), nullable=False),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            nullable=False,
            server_default=sa.text("now()"),
        ),
    )
    op.create_index(
        "ix_rate_events_lookup", "rate_events", ["bucket", "subject", "created_at"]
    )
    op.create_index("ix_rate_events_created_at", "rate_events", ["created_at"])

    op.create_table(
        "intent_cache",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("key", sa.String(), nullable=False),
        sa.Column("intent", JSONB(), nullable=False),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            nullable=False,
            server_default=sa.text("now()"),
        ),
        sa.UniqueConstraint("key", name="uq_intent_cache_key"),
    )

    op.drop_constraint("ck_llm_calls_outcome", "llm_calls", type_="check")
    op.create_check_constraint(
        "ck_llm_calls_outcome",
        "llm_calls",
        "outcome IN ('success', 'timeout', 'error', 'cache_hit')",
    )


def downgrade() -> None:
    # cache hits can't exist under the old constraint.
    op.execute("DELETE FROM llm_calls WHERE outcome = 'cache_hit'")
    op.drop_constraint("ck_llm_calls_outcome", "llm_calls", type_="check")
    op.create_check_constraint(
        "ck_llm_calls_outcome",
        "llm_calls",
        "outcome IN ('success', 'timeout', 'error')",
    )
    op.drop_table("intent_cache")
    op.drop_index("ix_rate_events_created_at", table_name="rate_events")
    op.drop_index("ix_rate_events_lookup", table_name="rate_events")
    op.drop_table("rate_events")

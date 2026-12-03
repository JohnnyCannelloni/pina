"""one cache for model answers, replacing intent_cache and rank_cache

the two tables did the same job with the same columns. they hold only
disposable cached answers, so nothing is copied over: the new table starts
empty and refills as questions are asked.

Revision ID: 0013
Revises: 0012
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects.postgresql import JSONB

revision: str = "0013"
down_revision: str | None = "0012"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def _created_at() -> sa.Column:
    return sa.Column(
        "created_at",
        sa.DateTime(timezone=True),
        nullable=False,
        server_default=sa.text("now()"),
    )


def upgrade() -> None:
    op.create_table(
        "model_cache",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("kind", sa.String(), nullable=False),
        sa.Column("key", sa.String(), nullable=False),
        sa.Column("value", JSONB(), nullable=False),
        _created_at(),
        sa.UniqueConstraint("kind", "key", name="uq_model_cache_kind_key"),
    )
    op.create_index("ix_model_cache_created_at", "model_cache", ["created_at"])
    op.drop_table("intent_cache")
    op.drop_table("rank_cache")


def downgrade() -> None:
    # the old tables come back empty, as 0010 and 0012 created them.
    op.create_table(
        "rank_cache",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("key", sa.String(), nullable=False),
        sa.Column("ranking", JSONB(), nullable=False),
        _created_at(),
        sa.UniqueConstraint("key", name="uq_rank_cache_key"),
    )
    op.create_table(
        "intent_cache",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("key", sa.String(), nullable=False),
        sa.Column("intent", JSONB(), nullable=False),
        _created_at(),
        sa.UniqueConstraint("key", name="uq_intent_cache_key"),
    )
    op.drop_index("ix_model_cache_created_at", table_name="model_cache")
    op.drop_table("model_cache")

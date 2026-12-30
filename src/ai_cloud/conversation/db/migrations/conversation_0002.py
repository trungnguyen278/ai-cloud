# SPDX-License-Identifier: MIT
"""What the conversations of each day took of their models, which the daily budget is counted by
(docs/decisions/0034-metering-and-the-daily-budget.md).

Revision: conversation_0002, after conversation_0001
"""

import sqlalchemy as sa
from alembic import op

revision = "conversation_0002"
down_revision = "conversation_0001"
branch_labels = None
depends_on = None

SCHEMA = "conversation"


def upgrade() -> None:
    op.create_table(
        "model_use",
        sa.Column("day", sa.Date(), nullable=False),
        sa.Column("provider", sa.Text(), nullable=False),
        sa.Column("model", sa.Text(), nullable=False),
        sa.Column("kind", sa.Text(), nullable=False),
        sa.Column("estimated", sa.Boolean(), nullable=False),
        sa.Column("units", sa.BigInteger(), nullable=False),
        sa.Column("cost", sa.Numeric(), nullable=False),
        sa.PrimaryKeyConstraint(
            "day", "provider", "model", "kind", "estimated", name="pk_model_use"
        ),
        schema=SCHEMA,
    )


def downgrade() -> None:
    op.drop_table("model_use", schema=SCHEMA)

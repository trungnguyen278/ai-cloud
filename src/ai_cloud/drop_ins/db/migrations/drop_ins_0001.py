# SPDX-License-Identifier: MIT
"""The service's switch of Drop In, which starts off (ai-platform's ADR-0027, decision 6;
docs/decisions/0020-drop-in.md).

Revision: drop_ins_0001, the first of Drop In's branch
"""

import sqlalchemy as sa
from alembic import op

revision = "drop_ins_0001"
down_revision = None
branch_labels = ("drop_ins",)
depends_on = None

SCHEMA = "drop_ins"


def upgrade() -> None:
    op.create_table(
        "switch",
        sa.Column("id", sa.SmallInteger(), autoincrement=False, nullable=False),
        sa.Column("allowed", sa.Boolean(), nullable=False),
        sa.Column("update_time", sa.DateTime(timezone=True), nullable=False),
        sa.CheckConstraint("id = 1", name="ck_switch_one_row"),
        sa.PrimaryKeyConstraint("id", name="pk_switch"),
        schema=SCHEMA,
    )


def downgrade() -> None:
    op.drop_table("switch", schema=SCHEMA)

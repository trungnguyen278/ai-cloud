# SPDX-License-Identifier: MIT
"""The lowest versions that the cloud allows: of the cloud link, for each major, and of the
software, for each kind and model of device (the cloud link 3.8, Update required;
docs/decisions/0014-updates.md).

Revision: updates_0001, the first of the updates' branch
"""

import sqlalchemy as sa
from alembic import op

revision = "updates_0001"
down_revision = None
branch_labels = ("updates",)
depends_on = None

SCHEMA = "updates"


def upgrade() -> None:
    op.create_table(
        "link_lowests",
        sa.Column("major", sa.SmallInteger(), autoincrement=False, nullable=False),
        sa.Column("minor", sa.SmallInteger(), nullable=False),
        sa.Column("update_time", sa.DateTime(timezone=True), nullable=False),
        sa.PrimaryKeyConstraint("major", name="pk_link_lowests"),
        schema=SCHEMA,
    )
    op.create_table(
        "software_lowests",
        sa.Column("kind", sa.Text(), nullable=False),
        sa.Column("model", sa.Text(), nullable=False),
        sa.Column("version", sa.Text(), nullable=False),
        sa.Column("update_time", sa.DateTime(timezone=True), nullable=False),
        sa.PrimaryKeyConstraint("kind", "model", name="pk_software_lowests"),
        schema=SCHEMA,
    )


def downgrade() -> None:
    op.drop_table("software_lowests", schema=SCHEMA)
    op.drop_table("link_lowests", schema=SCHEMA)

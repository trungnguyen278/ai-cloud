# SPDX-License-Identifier: MIT
"""The devices' outbox, for the removal of each device, which the other modules read to forget
what they keep of it (the cloud link, leave; docs/decisions/0009-domain-events.md,
docs/decisions/0031-conversations.md).

Revision: devices_0013, after devices_0012
"""

import sqlalchemy as sa
from alembic import op

revision = "devices_0013"
down_revision = "devices_0012"
branch_labels = None
depends_on = None

SCHEMA = "devices"


def upgrade() -> None:
    op.create_table(
        "outbox",
        sa.Column("seq", sa.BigInteger(), sa.Identity(always=True), nullable=False),
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("type", sa.Text(), nullable=False),
        sa.Column("subject", sa.Text(), nullable=False),
        sa.Column("create_time", sa.DateTime(timezone=True), nullable=False),
        sa.Column("data", sa.JSON(), nullable=False),
        sa.Column("position", sa.BigInteger(), nullable=True),
        sa.PrimaryKeyConstraint("seq", name="pk_outbox"),
        sa.UniqueConstraint("position", name="uq_outbox_position"),
        schema=SCHEMA,
    )
    op.create_index(
        "ix_outbox_unnumbered",
        "outbox",
        ["seq"],
        schema=SCHEMA,
        postgresql_where=sa.text("position IS NULL"),
    )
    op.execute(sa.schema.CreateSequence(sa.Sequence("outbox_position", schema=SCHEMA)))


def downgrade() -> None:
    op.execute(sa.schema.DropSequence(sa.Sequence("outbox_position", schema=SCHEMA)))
    op.drop_table("outbox", schema=SCHEMA)

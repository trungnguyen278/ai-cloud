# SPDX-License-Identifier: MIT
"""The Drop Ins and their records, and Drop In's outbox (the app API 1.17, Dropping in;
docs/decisions/0021-livekit-rooms.md, docs/decisions/0009-domain-events.md).

Revision: drop_ins_0002, after drop_ins_0001
"""

import sqlalchemy as sa
from alembic import op

revision = "drop_ins_0002"
down_revision = "drop_ins_0001"
branch_labels = None
depends_on = None

SCHEMA = "drop_ins"


def upgrade() -> None:
    op.create_table(
        "drop_ins",
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("home_id", sa.Uuid(), nullable=False),
        sa.Column("device_id", sa.Uuid(), nullable=False),
        sa.Column("device_name", sa.Text(), nullable=True),
        sa.Column("member_id", sa.Uuid(), nullable=False),
        sa.Column("display_name", sa.Text(), nullable=False),
        sa.Column("account_id", sa.Uuid(), nullable=False),
        sa.Column("session_id", sa.Uuid(), nullable=False),
        sa.Column("idempotency_key", sa.Uuid(), nullable=False),
        sa.Column("fingerprint", sa.LargeBinary(), nullable=False),
        sa.Column("create_time", sa.DateTime(timezone=True), nullable=False),
        sa.Column("start_time", sa.DateTime(timezone=True), nullable=True),
        sa.Column("end_time", sa.DateTime(timezone=True), nullable=True),
        sa.Column("end_reason", sa.Text(), nullable=True),
        sa.CheckConstraint(
            "(end_time IS NULL) = (end_reason IS NULL)", name="ck_drop_ins_ended_with_reason"
        ),
        sa.PrimaryKeyConstraint("id", name="pk_drop_ins"),
        schema=SCHEMA,
    )
    op.create_index(
        "ix_drop_ins_current",
        "drop_ins",
        ["device_id"],
        unique=True,
        schema=SCHEMA,
        postgresql_where=sa.text("end_time IS NULL"),
    )
    op.create_index("ix_drop_ins_key", "drop_ins", ["account_id", "idempotency_key"], schema=SCHEMA)
    op.create_index("ix_drop_ins_home", "drop_ins", ["home_id", "id"], schema=SCHEMA)
    op.create_index(
        "ix_drop_ins_unstarted",
        "drop_ins",
        ["end_time"],
        schema=SCHEMA,
        postgresql_where=sa.text("start_time IS NULL AND end_time IS NOT NULL"),
    )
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
    op.drop_table("drop_ins", schema=SCHEMA)

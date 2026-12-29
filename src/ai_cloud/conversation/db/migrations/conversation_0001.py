# SPDX-License-Identifier: MIT
"""The conversations that the devices ask for, and their outbox (the cloud link,
Conversations; docs/decisions/0031-conversations.md, docs/decisions/0009-domain-events.md).

Revision: conversation_0001, the first of the conversation module's branch
"""

import sqlalchemy as sa
from alembic import op

revision = "conversation_0001"
down_revision = None
branch_labels = ("conversation",)
depends_on = None

SCHEMA = "conversation"


def upgrade() -> None:
    op.create_table(
        "conversations",
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("home_id", sa.Uuid(), nullable=False),
        sa.Column("device_id", sa.Uuid(), nullable=False),
        sa.Column("registered", sa.DateTime(timezone=True), nullable=False),
        sa.Column("trigger", sa.Text(), nullable=False),
        sa.Column("battery", sa.Double(), nullable=True),
        sa.Column("charging", sa.Boolean(), nullable=True),
        sa.Column("time_zone", sa.Text(), nullable=False),
        sa.Column("languages", sa.ARRAY(sa.Text()), nullable=False),
        sa.Column("create_time", sa.DateTime(timezone=True), nullable=False),
        sa.Column("end_time", sa.DateTime(timezone=True), nullable=True),
        sa.Column("end_reason", sa.Text(), nullable=True),
        # Named whole: a name inside create_table goes through the naming convention, which
        # would put the table's prefix before it a second time.
        sa.CheckConstraint(
            "(end_time IS NULL) = (end_reason IS NULL)",
            name=op.f("ck_conversations_ended_with_reason"),
        ),
        sa.PrimaryKeyConstraint("id", name="pk_conversations"),
        schema=SCHEMA,
    )
    op.create_index(
        "ix_conversations_current",
        "conversations",
        ["device_id"],
        unique=True,
        schema=SCHEMA,
        postgresql_where=sa.text("end_time IS NULL"),
    )
    op.create_index("ix_conversations_home", "conversations", ["home_id", "id"], schema=SCHEMA)
    op.create_index(
        "ix_conversations_registration",
        "conversations",
        ["device_id", "registered", "id"],
        schema=SCHEMA,
    )
    op.create_index(
        "ix_conversations_ended",
        "conversations",
        ["end_time"],
        schema=SCHEMA,
        postgresql_where=sa.text("end_time IS NOT NULL"),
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
    op.drop_table("conversations", schema=SCHEMA)

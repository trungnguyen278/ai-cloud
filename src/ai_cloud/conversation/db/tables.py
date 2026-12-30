# SPDX-License-Identifier: MIT
"""The conversations' tables, in the ``conversation`` schema, and their outbox. Its migrations
are in ``migrations/``, beside it."""

from pathlib import Path

from sqlalchemy import (
    ARRAY,
    BigInteger,
    Boolean,
    CheckConstraint,
    Column,
    Date,
    DateTime,
    Double,
    Index,
    Numeric,
    Table,
    Text,
    Uuid,
    text,
)

from ai_cloud.shared.database import Migrations, metadata
from ai_cloud.shared.events import Outbox

SCHEMA = "conversation"

tables = metadata(SCHEMA)

# The conversations that the devices asked for (the cloud link, Conversations, Opening one):
# under way from their opening until they end, then kept ended_retention, for the device's
# session to read why one ended; or until their device leaves its home, or their home goes
# (docs/decisions/0031-conversations.md, decision 1).
conversations = Table(
    "conversations",
    tables,
    # The device's identifier for it, which names its room.
    Column("id", Uuid, primary_key=True),
    Column("home_id", Uuid, nullable=False),
    Column("device_id", Uuid, nullable=False),
    # The registration that bound the device into its home as it asked, which the device's
    # removal names: the conversation goes with it, and not with a registration that came since.
    Column("registered", DateTime(timezone=True), nullable=False),
    # What its conversation.request said: what opened it, a code; and the device's snapshot
    # (IO-4), its battery, in percent, and whether it charges, each NULL when unknown.
    Column("trigger", Text, nullable=False),
    Column("battery", Double),
    Column("charging", Boolean),
    # The device's time zone, and its languages in its owner's order, as it asked.
    Column("time_zone", Text, nullable=False),
    Column("languages", ARRAY(Text), nullable=False),
    Column("create_time", DateTime(timezone=True), nullable=False),
    # When and why it ended: a reason of the cloud link's conversation.end.
    Column("end_time", DateTime(timezone=True)),
    Column("end_reason", Text),
    CheckConstraint("(end_time IS NULL) = (end_reason IS NULL)", name="ended_with_reason"),
    # A device holds one conversation at a time (the cloud link, SES-8).
    Index(
        "ix_conversations_current",
        "device_id",
        unique=True,
        postgresql_where=text("end_time IS NULL"),
    ),
    # A home's conversations, in the order that its deletion holds them; a registration's, in
    # the order that its device's removal holds them.
    Index("ix_conversations_home", "home_id", "id"),
    Index("ix_conversations_registration", "device_id", "registered", "id"),
    # Those that ended, for their sweep past ended_retention.
    Index("ix_conversations_ended", "end_time", postgresql_where=text("end_time IS NOT NULL")),
)

# What the conversations of each day took of their models, for the whole cloud: it names no
# conversation, home nor device, and stays when they go (PRIV-4;
# docs/decisions/0034-metering-and-the-daily-budget.md, decision 2). Some 28 rows a day at most,
# kept for good.
model_use = Table(
    "model_use",
    tables,
    # The budget's day, which begins in [conversation.budget] zone.
    Column("day", Date, primary_key=True),
    Column("provider", Text, primary_key=True),
    Column("model", Text, primary_key=True),
    # What its provider counts: a Kind (domain/budget.py).
    Column("kind", Text, primary_key=True),
    # Whether the cloud reckoned it, as its provider never counted it: apart, so that the rest can
    # be held against the provider's own figures.
    Column("estimated", Boolean, primary_key=True),
    Column("units", BigInteger, nullable=False),
    # In US dollars, at the prices as they were.
    Column("cost", Numeric, nullable=False),
)

# What happened to them, for the worker (docs/decisions/0009-domain-events.md).
OUTBOX = Outbox(tables)

MIGRATIONS = Migrations(
    schema=SCHEMA, metadata=tables, directory=Path(__file__).parent / "migrations"
)

# SPDX-License-Identifier: MIT
"""Drop In's tables, in the ``drop_ins`` schema, and its outbox. Their migrations are in
``migrations/``, beside them."""

from pathlib import Path

from sqlalchemy import (
    Boolean,
    CheckConstraint,
    Column,
    DateTime,
    Index,
    LargeBinary,
    SmallInteger,
    Table,
    Text,
    Uuid,
    text,
)

from ai_cloud.shared.database import Migrations, metadata
from ai_cloud.shared.events import Outbox

SCHEMA = "drop_ins"
# The one row of the switch.
SWITCH = 1

tables = metadata(SCHEMA)

# The service's switch of Drop In, one row at most, which every replica reads at each decision
# that it holds (ai-platform's ADR-0027, decision 6). None until an operator first turns it,
# and the switch is then off.
switch = Table(
    "switch",
    tables,
    Column("id", SmallInteger, primary_key=True, autoincrement=False),
    Column("allowed", Boolean, nullable=False),
    # When an operator turned it last.
    Column("update_time", DateTime(timezone=True), nullable=False),
    CheckConstraint(f"id = {SWITCH}", name="one_row"),
)

# The Drop Ins, pending, under way, and their records (the app API 1.17, Dropping in): pending
# until the device joins, then under way until they end. A record goes drop_in_retention after
# it ended, or with its home, or when the home's owner deletes it. One that ended before the
# device joined is no record, nor is one deleted, and goes after unstarted_retention
# (drop_ins/domain/model.py).
drop_ins = Table(
    "drop_ins",
    tables,
    # The conversation's identifier, which names its room.
    Column("id", Uuid, primary_key=True),
    Column("home_id", Uuid, nullable=False),
    Column("device_id", Uuid, nullable=False),
    # The device's name then, if it had one, and the person's in the home.
    Column("device_name", Text),
    Column("member_id", Uuid, nullable=False),
    Column("display_name", Text, nullable=False),
    # Who asked: the account, the session of their app, and their Idempotency-Key, with the
    # SHA-256 of what the request said, for their retries.
    Column("account_id", Uuid, nullable=False),
    Column("session_id", Uuid, nullable=False),
    Column("idempotency_key", Uuid, nullable=False),
    Column("fingerprint", LargeBinary, nullable=False),
    Column("create_time", DateTime(timezone=True), nullable=False),
    # When the device joined, and when and why it ended: a reason of the cloud link's
    # conversation.end.
    Column("start_time", DateTime(timezone=True)),
    Column("end_time", DateTime(timezone=True)),
    Column("end_reason", Text),
    CheckConstraint("(end_time IS NULL) = (end_reason IS NULL)", name="ended_with_reason"),
    # A device holds one conversation at a time (the cloud link, SES-8): device_busy.
    Index(
        "ix_drop_ins_current", "device_id", unique=True, postgresql_where=text("end_time IS NULL")
    ),
    # A retry's Drop In.
    Index("ix_drop_ins_key", "account_id", "idempotency_key"),
    # A home's Drop Ins, in the order that its deletion holds them, and its records, newest
    # first; and a person's in it.
    Index("ix_drop_ins_home", "home_id", "id"),
    Index("ix_drop_ins_member", "home_id", "member_id", "id"),
    # The Drop Ins of a session of an app, whose end ends them.
    Index("ix_drop_ins_session", "session_id", postgresql_where=text("end_time IS NULL")),
    # The records, for their sweep past drop_in_retention.
    Index(
        "ix_drop_ins_records",
        "end_time",
        postgresql_where=text("start_time IS NOT NULL AND end_time IS NOT NULL"),
    ),
    # Those that ended before their device joined, for their sweep.
    Index(
        "ix_drop_ins_unstarted",
        "end_time",
        postgresql_where=text("start_time IS NULL AND end_time IS NOT NULL"),
    ),
)

# What happened to them, for the worker (docs/decisions/0009-domain-events.md).
OUTBOX = Outbox(tables)

MIGRATIONS = Migrations(
    schema=SCHEMA, metadata=tables, directory=Path(__file__).parent / "migrations"
)

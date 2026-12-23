# SPDX-License-Identifier: MIT
"""Drop In's tables, in the ``drop_ins`` schema. Their migrations are in ``migrations/``,
beside them."""

from pathlib import Path

from sqlalchemy import Boolean, CheckConstraint, Column, DateTime, SmallInteger, Table

from ai_cloud.shared.database import Migrations, metadata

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

MIGRATIONS = Migrations(
    schema=SCHEMA, metadata=tables, directory=Path(__file__).parent / "migrations"
)

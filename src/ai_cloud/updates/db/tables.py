# SPDX-License-Identifier: MIT
"""The updates' tables, in the ``updates`` schema. Their migrations are in ``migrations/``,
beside them."""

from pathlib import Path

from sqlalchemy import Column, DateTime, SmallInteger, Table, Text

from ai_cloud.shared.database import Migrations, metadata

SCHEMA = "updates"

tables = metadata(SCHEMA)

# The lowest minor of each major of the cloud link that the cloud allows. A major without one
# allows all its minors.
link_lowests = Table(
    "link_lowests",
    tables,
    # $defs/version: up to three digits.
    Column("major", SmallInteger, primary_key=True, autoincrement=False),
    Column("minor", SmallInteger, nullable=False),
    # When an operator set it last.
    Column("update_time", DateTime(timezone=True), nullable=False),
)

# The lowest software of each kind and model of device that the cloud allows, as SemVer
# writes it, without build metadata. A kind and model without one are held to none.
software_lowests = Table(
    "software_lowests",
    tables,
    Column("kind", Text, primary_key=True),
    Column("model", Text, primary_key=True),
    Column("version", Text, nullable=False),
    Column("update_time", DateTime(timezone=True), nullable=False),
)

MIGRATIONS = Migrations(
    schema=SCHEMA, metadata=tables, directory=Path(__file__).parent / "migrations"
)

# SPDX-License-Identifier: MIT
"""What each device's latest hello said of the cloud link's version that it speaks, and its
updates, as it reports them (the cloud link 3.8, Updates and Update required; ai-platform
ADR-0016).

A device described before has neither until its next hello: the cloud judges whether it
must update by its software alone meanwhile.

Revision: devices_0004, after devices_0003
"""

import sqlalchemy as sa
from alembic import op

revision = "devices_0004"
down_revision = "devices_0003"
branch_labels = None
depends_on = None

SCHEMA = "devices"


def upgrade() -> None:
    op.add_column(
        "devices", sa.Column("link_major", sa.SmallInteger(), nullable=True), schema=SCHEMA
    )
    op.add_column(
        "devices", sa.Column("link_minor", sa.SmallInteger(), nullable=True), schema=SCHEMA
    )
    op.add_column("devices", sa.Column("update_report", sa.JSON(), nullable=True), schema=SCHEMA)


def downgrade() -> None:
    op.drop_column("devices", "update_report", schema=SCHEMA)
    op.drop_column("devices", "link_minor", schema=SCHEMA)
    op.drop_column("devices", "link_major", schema=SCHEMA)

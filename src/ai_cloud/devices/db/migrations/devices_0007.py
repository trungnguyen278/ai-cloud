# SPDX-License-Identifier: MIT
"""Each device's owner's choices of its updates, apart from what the device reports (the cloud link
3.12, A device that lost its data; ai-platform's ADR-0023).

The reports kept before are counted as naming no default, as a session's below 3.12 do: so is
one that a hello of 3.12 named to a cloud of 3.11, which kept it whole, and one that a cloud of 3.12
kept before it went back. Each choice that one holds is the owner's, as ADR-0023 accepts, and is
kept as one. A device that reported none keeps none.

Revision: devices_0007, after devices_0006
"""

import sqlalchemy as sa
from alembic import op

from ai_cloud.shared.database import each_row

revision = "devices_0007"
down_revision = "devices_0006"
branch_labels = None
depends_on = None

SCHEMA = "devices"

devices = sa.table(
    "devices",
    sa.column("id"),
    sa.column("update_report", sa.JSON),
    sa.column("chosen_channel", sa.Text),
    sa.column("chosen_automatic", sa.Boolean),
    schema=SCHEMA,
)


def upgrade() -> None:
    op.add_column("devices", sa.Column("chosen_channel", sa.Text(), nullable=True), schema=SCHEMA)
    op.add_column(
        "devices", sa.Column("chosen_automatic", sa.Boolean(), nullable=True), schema=SCHEMA
    )
    connection = op.get_bind()
    reported = sa.select(devices.c.id, devices.c.update_report).where(
        devices.c.update_report.is_not(None)
    )
    for device in each_row(connection, reported, devices.c.id):
        connection.execute(
            sa.update(devices)
            .where(devices.c.id == device.id)
            .values(
                chosen_channel=device.update_report.get("channel"),
                chosen_automatic=device.update_report.get("automatic"),
            )
        )


def downgrade() -> None:
    op.drop_column("devices", "chosen_automatic", schema=SCHEMA)
    op.drop_column("devices", "chosen_channel", schema=SCHEMA)

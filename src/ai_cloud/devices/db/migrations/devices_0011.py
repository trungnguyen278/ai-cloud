# SPDX-License-Identifier: MIT
"""The version of each device's latest session, by which the app API gives what it reports and
what it can be asked; and no Drop In setting kept to give back (the app API 1.23, Reading a
home's devices; the cloud link 3.18, Drop In; ai-platform's ADR-0035, decisions 2 and 4).

The cloud did not keep a session's version before, so each device that has said a hello is
counted as in a session of that hello's version, at most the cloud's own then, 3.16, as the
app API read it before 1.23. A device whose latest hello resumed a session of an older version,
or was refused, has its count corrected at its next session, which each connected device opens
or resumes as the deploy's reconnect asks. The answers do not change, so no device gets a new
version.

The owner's Drop In settings that the cloud kept are dropped: a downgrade adds their column back
empty, so that a cloud of before gives none back until a device reports one again.

Revision: devices_0011, after devices_0010
"""

import sqlalchemy as sa
from alembic import op

from ai_cloud.shared.database import each_row

revision = "devices_0011"
down_revision = "devices_0010"
branch_labels = None
depends_on = None

SCHEMA = "devices"
# The cloud link's minor that the cloud spoke when this was written: a session is of the lower
# of its first hello's and the cloud's (the cloud link, hello: protocol).
CLOUD_MINOR = 16

devices = sa.table(
    "devices",
    sa.column("id"),
    sa.column("link_major", sa.SmallInteger),
    sa.column("link_minor", sa.SmallInteger),
    sa.column("session_major", sa.SmallInteger),
    sa.column("session_minor", sa.SmallInteger),
    schema=SCHEMA,
)


def upgrade() -> None:
    for name in ("session_major", "session_minor"):
        op.add_column("devices", sa.Column(name, sa.SmallInteger(), nullable=True), schema=SCHEMA)
    op.drop_column("devices", "chosen_drop_in", schema=SCHEMA)
    connection = op.get_bind()
    spoken = sa.select(devices.c.id, devices.c.link_major, devices.c.link_minor).where(
        devices.c.link_major.is_not(None), devices.c.link_minor.is_not(None)
    )
    for device in each_row(connection, spoken, devices.c.id):
        connection.execute(
            sa.update(devices)
            .where(devices.c.id == device.id)
            .values(
                session_major=device.link_major,
                session_minor=min(device.link_minor, CLOUD_MINOR),
            )
        )


def downgrade() -> None:
    op.add_column(
        "devices", sa.Column("chosen_drop_in", sa.Boolean(), nullable=True), schema=SCHEMA
    )
    op.drop_column("devices", "session_minor", schema=SCHEMA)
    op.drop_column("devices", "session_major", schema=SCHEMA)

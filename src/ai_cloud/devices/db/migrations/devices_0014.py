# SPDX-License-Identifier: MIT
"""What each device offers: its catalogue, as the cloud last read it
(docs/decisions/0035-the-assistant-acts-on-its-device.md).

Revision: devices_0014, after devices_0013
"""

import sqlalchemy as sa
from alembic import op

revision = "devices_0014"
down_revision = "devices_0013"
branch_labels = None
depends_on = None

SCHEMA = "devices"


def upgrade() -> None:
    op.create_table(
        "capabilities",
        sa.Column("device_id", sa.Uuid(), nullable=False),
        sa.Column("definitions", sa.JSON(), nullable=False),
        sa.Column("update_time", sa.DateTime(timezone=True), nullable=False),
        sa.ForeignKeyConstraint(
            ["device_id"],
            [f"{SCHEMA}.devices.id"],
            name="fk_capabilities_device_id_devices",
            ondelete="CASCADE",
        ),
        sa.PrimaryKeyConstraint("device_id", name="pk_capabilities"),
        schema=SCHEMA,
    )


def downgrade() -> None:
    op.drop_table("capabilities", schema=SCHEMA)

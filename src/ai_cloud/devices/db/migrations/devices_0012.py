# SPDX-License-Identifier: MIT
"""What the cloud keeps of the registration that bound each device into its home, and whether it
holds the device for its home (the cloud link 3.17, Held for its home; the app API 1.21,
Confirming a held device; ai-platform's ADR-0032).

The cloud kept no registration's jti before, so each device that it holds now has none recorded:
such a binding is never held, as the cloud link has it, and gains the protection with the
device's next set-up by a person of its home. No device is held, nor has named its registration.

Revision: devices_0012, after devices_0011
"""

import sqlalchemy as sa
from alembic import op

revision = "devices_0012"
down_revision = "devices_0011"
branch_labels = None
depends_on = None

SCHEMA = "devices"

# The tables' own names for them: op.f keeps the naming convention from adding its prefix again.
HELD_BOUND = "ck_devices_held_bound"
HELD_NAMES = "ck_devices_held_names"


def upgrade() -> None:
    op.add_column(
        "devices", sa.Column("registration_hash", sa.LargeBinary(), nullable=True), schema=SCHEMA
    )
    for name in ("registration_named", "held"):
        op.add_column(
            "devices",
            sa.Column(name, sa.Boolean(), nullable=False, server_default=sa.false()),
            schema=SCHEMA,
        )
    op.add_column(
        "devices",
        sa.Column("held_registration_hash", sa.LargeBinary(), nullable=True),
        schema=SCHEMA,
    )
    op.create_check_constraint(
        op.f(HELD_BOUND),
        "devices",
        "registration_hash IS NOT NULL OR NOT (held OR registration_named)",
        schema=SCHEMA,
    )
    op.create_check_constraint(
        op.f(HELD_NAMES), "devices", "held OR held_registration_hash IS NULL", schema=SCHEMA
    )


def downgrade() -> None:
    op.drop_constraint(op.f(HELD_NAMES), "devices", type_="check", schema=SCHEMA)
    op.drop_constraint(op.f(HELD_BOUND), "devices", type_="check", schema=SCHEMA)
    for name in ("held_registration_hash", "held", "registration_named", "registration_hash"):
        op.drop_column("devices", name, schema=SCHEMA)

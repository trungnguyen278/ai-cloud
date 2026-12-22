# SPDX-License-Identifier: MIT
"""The indexes by which the worker's sweeps find what is past its time
(docs/decisions/0016-sweeps.md): the challenges past their time, and the first answers older than
their retention.

Revision: devices_0008, after devices_0007
"""

from alembic import op

revision = "devices_0008"
down_revision = "devices_0007"
branch_labels = None
depends_on = None

SCHEMA = "devices"

INDEXES = (
    ("ix_devices_challenges_expire_time", "challenges", "expire_time"),
    ("ix_devices_idempotency_keys_create_time", "idempotency_keys", "create_time"),
)


def upgrade() -> None:
    for name, table, column in INDEXES:
        op.create_index(name, table, [column], schema=SCHEMA)


def downgrade() -> None:
    for name, table, _column in reversed(INDEXES):
        op.drop_index(name, table_name=table, schema=SCHEMA)

# SPDX-License-Identifier: MIT
"""Each device's allowed safety classes and Drop In setting, as it reports them, and its owner's
Drop In setting, which it gets back when it lost its data (the cloud link 3.15, Drop In;
ai-platform's ADR-0027, decision 2).

No device reported a Drop In setting before, so none is kept. The allowed classes come with each
device's next hello: until then the app sees no Drop In of it, which only a hello of 3.15 brings.

Revision: devices_0009, after devices_0008
"""

import sqlalchemy as sa
from alembic import op

revision = "devices_0009"
down_revision = "devices_0008"
branch_labels = None
depends_on = None

SCHEMA = "devices"
COLUMNS = (
    ("allowed_classes", sa.JSON(none_as_null=True)),
    ("drop_in", sa.Boolean()),
    ("chosen_drop_in", sa.Boolean()),
)


def upgrade() -> None:
    for name, kind in COLUMNS:
        op.add_column("devices", sa.Column(name, kind, nullable=True), schema=SCHEMA)


def downgrade() -> None:
    for name, _kind in reversed(COLUMNS):
        op.drop_column("devices", name, schema=SCHEMA)

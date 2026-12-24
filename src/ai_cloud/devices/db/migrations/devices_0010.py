# SPDX-License-Identifier: MIT
"""Whether set-up is open on each device, as it reports it (the cloud link 3.16, Opening set-up;
ai-platform's ADR-0029).

No device reported it before, so none is kept: it comes with each device's next hello, which
only a hello of 3.16 brings, and until then the app sees no ``setup`` of it.

Revision: devices_0010, after devices_0009
"""

import sqlalchemy as sa
from alembic import op

revision = "devices_0010"
down_revision = "devices_0009"
branch_labels = None
depends_on = None

SCHEMA = "devices"


def upgrade() -> None:
    op.add_column("devices", sa.Column("setup_open", sa.Boolean(), nullable=True), schema=SCHEMA)


def downgrade() -> None:
    op.drop_column("devices", "setup_open", schema=SCHEMA)

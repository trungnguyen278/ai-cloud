# SPDX-License-Identifier: MIT
"""The devices' names kept before the app API 1.15, trimmed once, as the cloud now keeps every name
(ai-platform's ADR-0021, decision 2, revised on 2026-12-18; the app API's Names): those that
requests set under 1.14, which met its rules with white space at their ends, in the devices and in
the first answers kept for retries. What it cleans, and how, is ``devices.db.names``'.

Revision: devices_0006, after devices_0005
"""

from alembic import op

from ai_cloud.devices.db.names import clean_kept_names

revision = "devices_0006"
down_revision = "devices_0005"
branch_labels = None
depends_on = None


def upgrade() -> None:
    clean_kept_names(op.get_bind())


def downgrade() -> None:
    """Nothing: the white space that a trim removed is not written back."""

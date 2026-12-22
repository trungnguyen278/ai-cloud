# SPDX-License-Identifier: MIT
"""The indexes by which the worker's sweeps find what is past its time
(docs/decisions/0016-sweeps.md): the sessions left unused, the invitations past their time, and
the first answers older than their retention.

Revision: accounts_0007, after accounts_0006
"""

from alembic import op

revision = "accounts_0007"
down_revision = "accounts_0006"
branch_labels = None
depends_on = None

SCHEMA = "accounts"

INDEXES = (
    ("ix_accounts_sessions_last_use_time", "sessions", "last_use_time"),
    ("ix_accounts_invitations_expire_time", "invitations", "expire_time"),
    ("ix_accounts_idempotency_keys_create_time", "idempotency_keys", "create_time"),
)


def upgrade() -> None:
    for name, table, column in INDEXES:
        op.create_index(name, table, [column], schema=SCHEMA)


def downgrade() -> None:
    for name, table, _column in reversed(INDEXES):
        op.drop_index(name, table_name=table, schema=SCHEMA)

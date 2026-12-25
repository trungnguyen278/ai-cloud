# SPDX-License-Identifier: MIT
"""The name that the tables declare for the CHECK of a person's role and account:
accounts_0002 gave the full name, to which the naming convention added its prefix again
(the review of #80).

A rename changes the catalog alone: "There is no effect on the stored data" (PostgreSQL 18,
ALTER TABLE, RENAME), so no row is read again, as dropping the CHECK and adding it would.
The statement names each constraint whole, which no naming convention reads.

Revision: accounts_0009, after accounts_0008
"""

from alembic import op

revision = "accounts_0009"
down_revision = "accounts_0008"
branch_labels = None
depends_on = None

SCHEMA = "accounts"

# The table, the name that accounts_0002 made, and the tables' own.
RENAMES = [("members", "ck_members_ck_members_role_with_account", "ck_members_role_with_account")]


def upgrade() -> None:
    for table, made, declared in RENAMES:
        op.execute(f"ALTER TABLE {SCHEMA}.{table} RENAME CONSTRAINT {made} TO {declared}")


def downgrade() -> None:
    for table, made, declared in RENAMES:
        op.execute(f"ALTER TABLE {SCHEMA}.{table} RENAME CONSTRAINT {declared} TO {made}")

# SPDX-License-Identifier: MIT
"""The names that the tables declare for the CHECKs of the switch's one row and of a Drop In's
end with its reason: drop_ins_0001 and drop_ins_0002 gave the full names, to which the naming
convention added its prefix again (the review of #80).

A rename changes the catalog alone: "There is no effect on the stored data" (PostgreSQL 18,
ALTER TABLE, RENAME), so no row is read again, as dropping each CHECK and adding it would.
The statements name each constraint whole, which no naming convention reads.

Revision: drop_ins_0004, after drop_ins_0003
"""

from alembic import op

revision = "drop_ins_0004"
down_revision = "drop_ins_0003"
branch_labels = None
depends_on = None

SCHEMA = "drop_ins"

# Each table, the name that its migration made, and the tables' own.
RENAMES = [
    ("switch", "ck_switch_ck_switch_one_row", "ck_switch_one_row"),
    ("drop_ins", "ck_drop_ins_ck_drop_ins_ended_with_reason", "ck_drop_ins_ended_with_reason"),
]


def upgrade() -> None:
    for table, made, declared in RENAMES:
        op.execute(f"ALTER TABLE {SCHEMA}.{table} RENAME CONSTRAINT {made} TO {declared}")


def downgrade() -> None:
    for table, made, declared in RENAMES:
        op.execute(f"ALTER TABLE {SCHEMA}.{table} RENAME CONSTRAINT {declared} TO {made}")

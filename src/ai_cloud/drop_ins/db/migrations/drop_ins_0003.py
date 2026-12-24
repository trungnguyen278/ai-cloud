# SPDX-License-Identifier: MIT
"""The indexes of the Drop Ins' ends from the accounts, of their records' reading, and of the
records' sweep (the app API 1.17, Dropping in; docs/decisions/0022-drop-in-records.md, decisions
1 to 3).

Revision: drop_ins_0003, after drop_ins_0002
"""

import sqlalchemy as sa
from alembic import op

revision = "drop_ins_0003"
down_revision = "drop_ins_0002"
branch_labels = None
depends_on = None

SCHEMA = "drop_ins"


def upgrade() -> None:
    op.create_index("ix_drop_ins_member", "drop_ins", ["home_id", "member_id", "id"], schema=SCHEMA)
    op.create_index(
        "ix_drop_ins_session",
        "drop_ins",
        ["session_id"],
        schema=SCHEMA,
        postgresql_where=sa.text("end_time IS NULL"),
    )
    op.create_index(
        "ix_drop_ins_records",
        "drop_ins",
        ["end_time"],
        schema=SCHEMA,
        postgresql_where=sa.text("start_time IS NOT NULL AND end_time IS NOT NULL"),
    )


def downgrade() -> None:
    op.drop_index("ix_drop_ins_records", table_name="drop_ins", schema=SCHEMA)
    op.drop_index("ix_drop_ins_session", table_name="drop_ins", schema=SCHEMA)
    op.drop_index("ix_drop_ins_member", table_name="drop_ins", schema=SCHEMA)

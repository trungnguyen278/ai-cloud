# SPDX-License-Identifier: MIT
"""A home without admins (ai-platform ADR-0028, the app API 1.18): each admin becomes a member,
and the invitations that they made and nobody used go, as demoting an admin did; a person's
role is then the owner's or a member's.

Its downgrade keeps the members: nothing tells who was an admin.

Revision: accounts_0008, after accounts_0007
"""

import sqlalchemy as sa
from alembic import op

from ai_cloud.shared.database import each_row

revision = "accounts_0008"
down_revision = "accounts_0007"
branch_labels = None
depends_on = None

SCHEMA = "accounts"

# The tables' own name for it: op.f keeps the naming convention from adding its prefix again.
ROLE_KNOWN = "ck_members_role_known"

members = sa.table(
    "members", sa.column("id"), sa.column("role"), sa.column("version"), schema=SCHEMA
)
invitations = sa.table("invitations", sa.column("invited_by"), sa.column("used_by"), schema=SCHEMA)


def upgrade() -> None:
    connection = op.get_bind()
    admins = sa.select(members.c.id).where(members.c.role == "admin")
    for admin in each_row(connection, admins, members.c.id):
        connection.execute(
            sa.delete(invitations).where(
                invitations.c.invited_by == admin.id, invitations.c.used_by.is_(None)
            )
        )
        connection.execute(
            sa.update(members)
            .where(members.c.id == admin.id)
            .values(role="member", version=members.c.version + 1)
        )
    op.create_check_constraint(
        op.f(ROLE_KNOWN), "members", "role IN ('owner', 'member')", schema=SCHEMA
    )


def downgrade() -> None:
    op.drop_constraint(op.f(ROLE_KNOWN), "members", type_="check", schema=SCHEMA)

# SPDX-License-Identifier: MIT
"""The names and labels kept before the app API 1.14, cleaned once, so that every answer meets its
rules (ai-platform's ADR-0021, decision 2; the app API's Names): the accounts', the homes', the
people's in them, the sessions' labels, and those of the first answers kept for retries. What it
cleans, and how, is ``accounts.db.names``'.

Revision: accounts_0005, after accounts_0004
"""

from alembic import op

from ai_cloud.accounts.db.names import clean_kept_names

revision = "accounts_0005"
down_revision = "accounts_0004"
branch_labels = None
depends_on = None


def upgrade() -> None:
    clean_kept_names(op.get_bind())


def downgrade() -> None:
    """Nothing: a name that breaks the rules is not written back."""

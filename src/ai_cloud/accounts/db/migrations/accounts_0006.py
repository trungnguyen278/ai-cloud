# SPDX-License-Identifier: MIT
"""The names and labels kept before the app API 1.15, trimmed once, as the cloud now keeps every
name and label (ai-platform's ADR-0021, decision 2, revised on 2026-12-18; the app API's Names):
those that requests set under 1.14, which met its rules with white space at their ends, in the
records and in the first answers kept for retries. What it cleans, and how, is
``accounts.db.names``'.

Revision: accounts_0006, after accounts_0005
"""

from alembic import op

from ai_cloud.accounts.db.names import clean_kept_names

revision = "accounts_0006"
down_revision = "accounts_0005"
branch_labels = None
depends_on = None


def upgrade() -> None:
    clean_kept_names(op.get_bind())


def downgrade() -> None:
    """Nothing: the white space that a trim removed is not written back."""

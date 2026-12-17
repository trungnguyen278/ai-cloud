# SPDX-License-Identifier: MIT
"""The names and labels kept before the app API 1.14, cleaned once, so that every answer meets its
rules (ai-platform's ADR-0021, decision 2; the app API's Names): the accounts', the homes', the
people's in them, the sessions' labels, and those of the first answers kept for retries.

A name that then shows nothing takes what a missing name of its kind takes: an account's, its email
before the @, or else the cloud's word for a person; a person's in a home, their account's; a
profile's and a home's, the cloud's word for a person or a home, in the first of the home's or the
account's languages that the catalogs have. A label takes none. A row whose name changes gets a new
version, and so a new ETag.

Revision: accounts_0005, after accounts_0004
"""

from collections.abc import Sequence
from functools import cache
from typing import Any
from uuid import UUID

import sqlalchemy as sa
from alembic import op

from ai_cloud.accounts.domain.model import account_name
from ai_cloud.shared.catalog import Catalog, Catalogs, read_catalogs
from ai_cloud.shared.database import each_row
from ai_cloud.shared.names import cleaned

revision = "accounts_0005"
down_revision = "accounts_0004"
branch_labels = None
depends_on = None

SCHEMA = "accounts"

# The catalogs' words for what has no name of its own.
HOME = "accounts.unnamed.home"
PERSON = "accounts.unnamed.person"

accounts = sa.table(
    "accounts",
    sa.column("id"),
    sa.column("display_name"),
    sa.column("email"),
    sa.column("languages"),
    sa.column("version"),
    schema=SCHEMA,
)
homes = sa.table(
    "homes",
    sa.column("id"),
    sa.column("name"),
    sa.column("languages"),
    sa.column("version"),
    schema=SCHEMA,
)
members = sa.table(
    "members",
    sa.column("id"),
    sa.column("home_id"),
    sa.column("account_id"),
    sa.column("display_name"),
    sa.column("version"),
    schema=SCHEMA,
)
sessions = sa.table("sessions", sa.column("id"), sa.column("label"), schema=SCHEMA)
idempotency_keys = sa.table(
    "idempotency_keys",
    sa.column("account_id"),
    sa.column("key"),
    sa.column("answer", sa.JSON),
    schema=SCHEMA,
)


def upgrade() -> None:
    connection = op.get_bind()
    for account in each_row(connection, accounts.select(), accounts.c.id):
        name = account_name(account.display_name, account.email) or _word(PERSON, account.languages)
        _rename(connection, accounts, account.id, display_name=name, was=account.display_name)
    for home in each_row(connection, homes.select(), homes.c.id):
        name = cleaned(home.name) or _word(HOME, home.languages)
        _rename(connection, homes, home.id, name=name, was=home.name)
    # Each person's account is cleaned by now.
    people = (
        sa.select(
            members.c.id,
            members.c.display_name,
            accounts.c.display_name.label("account_name"),
            homes.c.languages,
        )
        .join_from(members, homes, homes.c.id == members.c.home_id)
        .outerjoin(accounts, accounts.c.id == members.c.account_id)
    )
    for member in each_row(connection, people, members.c.id):
        name = (
            cleaned(member.display_name) or member.account_name or _word(PERSON, member.languages)
        )
        _rename(connection, members, member.id, display_name=name, was=member.display_name)
    for session in each_row(connection, sessions.select(), sessions.c.id):
        if session.label is not None and cleaned(session.label) != session.label:
            connection.execute(
                sa.update(sessions)
                .where(sessions.c.id == session.id)
                .values(label=cleaned(session.label))
            )
    keys = (idempotency_keys.c.account_id, idempotency_keys.c.key)
    for kept in each_row(connection, idempotency_keys.select(), *keys):
        answer = _answer(connection, kept.answer)
        if answer != kept.answer:
            connection.execute(
                sa.update(idempotency_keys)
                .where(sa.tuple_(*keys) == sa.tuple_(kept.account_id, kept.key))
                .values(answer=answer)
            )


def downgrade() -> None:
    """Nothing: a name that breaks the rules is not written back."""


def _rename(
    connection: sa.Connection, table: sa.TableClause, row_id: Any, *, was: str, **name: str
) -> None:
    """Give the row ``row_id`` of ``table`` its cleaned name, with a new version, if it changed."""
    [new] = name.values()
    if new != was:
        connection.execute(
            sa.update(table).where(table.c.id == row_id).values(**name, version=table.c.version + 1)
        )


def _answer(connection: sa.Connection, answer: dict[str, Any]) -> dict[str, Any]:
    """A first answer, a home or a person, with its name cleaned. One that then shows nothing is
    the home's or the person's own, cleaned above, which is there: a kept answer goes with the
    person that it made, or who made its home (``idempotency_keys.member_id``)."""
    for field, table, column in (
        ("name", homes, homes.c.name),
        ("display_name", members, members.c.display_name),
    ):
        if isinstance(answer.get(field), str):
            name = cleaned(answer[field])
            if name is None:
                name = connection.execute(
                    sa.select(column).where(table.c.id == UUID(answer["id"]))
                ).scalar_one()
            return {**answer, field: name}
    return answer


@cache
def _catalogs() -> Catalogs:
    """The catalogs, read when a word is first needed."""
    return read_catalogs()


def _word(message_id: str, languages: Sequence[str]) -> str:
    """The cloud's word ``message_id``, in the first of ``languages`` that the catalogs have, or
    else in English."""
    return Catalog(_catalogs(), languages).plain_text(message_id)

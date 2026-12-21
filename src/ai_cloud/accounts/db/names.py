# SPDX-License-Identifier: MIT
"""The names and labels that the accounts module kept before a version of the app API's rules of
names, cleaned as its Names say (ai-platform's ADR-0021, decision 2), so that every answer meets
them: the accounts', the homes', the people's in them, the sessions' labels, and those of the first
answers kept for retries.

The migration that a version's rules need runs it: accounts_0005 for those of 1.14, accounts_0006
for the trim of 1.15. It cleans by the rules of the code that runs it, so a database that takes
both at once is cleaned by the first, and the second finds nothing to change.

A name that then shows nothing takes what a missing name of its kind takes: an account's, its email
before the @, or else the cloud's word for a person; a person's in a home, their account's; a
profile's and a home's, the cloud's word for a person or a home, in the first of the home's or the
account's languages that the catalogs have. A first answer's name takes its kind's, as its record
does. A label takes none. A row whose name changes gets a new version, and so a new ETag; a first
answer keeps the version that it gave.
"""

from collections.abc import Sequence
from functools import cache
from typing import Any

import sqlalchemy as sa

from ai_cloud.accounts.domain.model import UNNAMED_HOME, UNNAMED_PERSON, account_name
from ai_cloud.shared.catalog import Catalog, Catalogs, read_catalogs
from ai_cloud.shared.database import each_row
from ai_cloud.shared.names import cleaned

SCHEMA = "accounts"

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
    sa.column("member_id"),
    sa.column("answer", sa.JSON),
    schema=SCHEMA,
)


def clean_kept_names(connection: sa.Connection) -> None:
    """Clean every name and label that the accounts module keeps, in batches."""
    for account in each_row(connection, accounts.select(), accounts.c.id):
        name = account_name(account.display_name, account.email) or _word(
            UNNAMED_PERSON, account.languages
        )
        _rename(connection, accounts, account.id, display_name=name, was=account.display_name)
    for home in each_row(connection, homes.select(), homes.c.id):
        name = cleaned(home.name) or _word(UNNAMED_HOME, home.languages)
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
            cleaned(member.display_name)
            or member.account_name
            or _word(UNNAMED_PERSON, member.languages)
        )
        _rename(connection, members, member.id, display_name=name, was=member.display_name)
    for session in each_row(connection, sessions.select(), sessions.c.id):
        if session.label is not None and cleaned(session.label) != session.label:
            connection.execute(
                sa.update(sessions)
                .where(sessions.c.id == session.id)
                .values(label=cleaned(session.label))
            )
    # Each answer with the languages of its home: the home that it made, or the profile's.
    answers = (
        sa.select(idempotency_keys.c.account_id, idempotency_keys.c.key, idempotency_keys.c.answer)
        .add_columns(homes.c.languages)
        .join_from(idempotency_keys, members, members.c.id == idempotency_keys.c.member_id)
        .join(homes, homes.c.id == members.c.home_id)
    )
    keys = (idempotency_keys.c.account_id, idempotency_keys.c.key)
    for kept in each_row(connection, answers, *keys):
        answer = _answer(kept.answer, kept.languages)
        if answer != kept.answer:
            connection.execute(
                sa.update(idempotency_keys)
                .where(sa.tuple_(*keys) == sa.tuple_(kept.account_id, kept.key))
                .values(answer=answer)
            )


def _rename(
    connection: sa.Connection, table: sa.TableClause, row_id: Any, *, was: str, **name: str
) -> None:
    """Give the row ``row_id`` of ``table`` its cleaned name, with a new version, if it changed."""
    [new] = name.values()
    if new != was:
        connection.execute(
            sa.update(table).where(table.c.id == row_id).values(**name, version=table.c.version + 1)
        )


def _answer(answer: dict[str, Any], languages: Sequence[str]) -> dict[str, Any]:
    """A first answer with its name cleaned: a home's, or a profile's, which are those kept. One
    that then shows nothing takes the word for a home or a person, in its home's ``languages``,
    as the home or the profile does."""
    for field, word in (("name", UNNAMED_HOME), ("display_name", UNNAMED_PERSON)):
        if isinstance(answer.get(field), str):
            return {**answer, field: cleaned(answer[field]) or _word(word, languages)}
    return answer


@cache
def _catalogs() -> Catalogs:
    """The catalogs, read when a word is first needed."""
    return read_catalogs()


def _word(message_id: str, languages: Sequence[str]) -> str:
    """The cloud's word ``message_id``, in the first of ``languages`` that the catalogs have, or
    else in English."""
    return Catalog(_catalogs(), languages).plain_text(message_id)

# SPDX-License-Identifier: MIT
"""The devices' names kept before a version of the app API's rules of names, cleaned as its Names
say (ai-platform's ADR-0021, decision 2), so that every answer meets them: the devices', and those
of the first answers kept for retries.

The migration that a version's rules need runs it: devices_0005 for those of 1.14, devices_0006 for
the trim of 1.15. It cleans by the rules of the code that runs it, so a database that takes both at
once is cleaned by the first, and the second finds nothing to change.

A name that then shows nothing is no name: the device has none, as one registered without, and so
has a first answer. A device whose name changes gets a new version, and so a new ETag; a first
answer keeps the version that it gave.
"""

from typing import Any

import sqlalchemy as sa

from ai_cloud.shared.database import each_row
from ai_cloud.shared.names import cleaned

SCHEMA = "devices"

devices = sa.table(
    "devices", sa.column("id"), sa.column("name"), sa.column("version"), schema=SCHEMA
)
idempotency_keys = sa.table(
    "idempotency_keys",
    sa.column("account_id"),
    sa.column("key"),
    sa.column("answer", sa.JSON),
    schema=SCHEMA,
)


def clean_kept_names(connection: sa.Connection) -> None:
    """Clean every name that the devices module keeps, in batches."""
    for device in each_row(connection, devices.select(), devices.c.id):
        if device.name is not None and cleaned(device.name) != device.name:
            connection.execute(
                sa.update(devices)
                .where(devices.c.id == device.id)
                .values(name=cleaned(device.name), version=devices.c.version + 1)
            )
    keys = (idempotency_keys.c.account_id, idempotency_keys.c.key)
    for kept in each_row(connection, idempotency_keys.select(), *keys):
        answer = _answer(kept.answer)
        if answer != kept.answer:
            connection.execute(
                sa.update(idempotency_keys)
                .where(sa.tuple_(*keys) == sa.tuple_(kept.account_id, kept.key))
                .values(answer=answer)
            )


def _answer(answer: dict[str, Any]) -> dict[str, Any]:
    """A first answer with its device's name cleaned: without one, if it then shows nothing. A
    refusal's problem holds none."""
    if not isinstance(answer.get("name"), str):
        return answer
    name = cleaned(answer["name"])
    if name is None:
        return {field: value for field, value in answer.items() if field != "name"}
    return {**answer, "name": name}

# SPDX-License-Identifier: MIT
"""The devices' names kept before the app API 1.14, cleaned once, so that every answer meets its
rules (ai-platform's ADR-0021, decision 2; the app API's Names): the devices', and those of the
first answers kept for retries.

A name that then shows nothing is no name: the device has none, as one registered without. A
device whose name changes gets a new version, and so a new ETag.

Revision: devices_0005, after devices_0004
"""

from typing import Any

import sqlalchemy as sa
from alembic import op

from ai_cloud.shared.database import each_row
from ai_cloud.shared.names import cleaned

revision = "devices_0005"
down_revision = "devices_0004"
branch_labels = None
depends_on = None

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


def upgrade() -> None:
    connection = op.get_bind()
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


def downgrade() -> None:
    """Nothing: a name that breaks the rules is not written back."""


def _answer(answer: dict[str, Any]) -> dict[str, Any]:
    """A first answer with its device's name cleaned: without one, if it then shows nothing. A
    refusal's problem holds none."""
    if not isinstance(answer.get("name"), str):
        return answer
    name = cleaned(answer["name"])
    if name is None:
        return {field: value for field, value in answer.items() if field != "name"}
    return {**answer, "name": name}

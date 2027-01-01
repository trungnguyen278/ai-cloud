# SPDX-License-Identifier: MIT
"""The devices' tables, in the ``devices`` schema. Their migrations are in ``migrations/``,
beside them.

Homes and accounts are the accounts' own: these tables name them by identifier only, and
forget what they hold of them when the accounts' events say they are gone.
"""

from pathlib import Path

from sqlalchemy import (
    JSON,
    BigInteger,
    Boolean,
    CheckConstraint,
    Column,
    DateTime,
    ForeignKey,
    Index,
    LargeBinary,
    SmallInteger,
    Table,
    Text,
    Uuid,
    false,
)

from ai_cloud.shared.database import Migrations, metadata
from ai_cloud.shared.events import Outbox

SCHEMA = "devices"

tables = metadata(SCHEMA)

# The registry: each device, in its home.
devices = Table(
    "devices",
    tables,
    # The identifier the device made itself: a device is in one home at most.
    Column("id", Uuid, primary_key=True),
    Column("home_id", Uuid, nullable=False),
    Column("create_time", DateTime(timezone=True), nullable=False),
    # What the device's latest hello on the cloud link said it is: its kind, its model and
    # the version of its software, all three or none until its first.
    Column("kind", Text),
    Column("model", Text),
    Column("software", Text),
    # The version of the cloud link that it spoke, major and minor: none until its first hello,
    # and for one kept before the cloud link 3.8, until its next.
    Column("link_major", SmallInteger),
    Column("link_minor", SmallInteger),
    # The version of its latest session, major and minor, which a resume keeps, and by which
    # the app API gives what it reports and what it can be asked (the app API 1.23, Reading a
    # home's devices): none until its first session.
    Column("session_major", SmallInteger),
    Column("session_minor", SmallInteger),
    # Its updates, as its latest hello or device.changed reported them, with the fields that
    # the cloud knows only (the cloud link 3.8, Updates): none while it reports none.
    Column("update_report", JSON(none_as_null=True)),  # SQL NULL, not JSON null
    # Its owner's choices of its updates, each as the last report that did not name it in
    # defaults gave it (the cloud link 3.12, A device that lost its data): none until one did,
    # and none in a session of before 3.8, which cannot report them (since 3.18). They are for
    # the device alone, which gets them back when it lost its data.
    Column("chosen_channel", Text),
    Column("chosen_automatic", Boolean),
    # The safety classes that its owner allows, as its latest hello or device.changed reported
    # them (the cloud link, The session, hello): none for one kept before devices_0009, until
    # its next hello.
    Column("allowed_classes", JSON(none_as_null=True)),
    # Its Drop In setting, as its latest hello or device.changed reported it: none while it
    # reports none, as a device that takes no Drop In does (the cloud link 3.15, Drop In).
    Column("drop_in", Boolean),
    # Whether set-up is open on it, as its latest hello or device.changed reported it: none
    # while it reports none, as a device that does not open set-up on request does (the cloud
    # link 3.16, Opening set-up).
    Column("setup_open", Boolean),
    # Its name in the home: none for a device that an app of the app API 1.4 registered,
    # until someone names it.
    Column("name", Text),
    # Its version, which its name alone changes: its ETag's.
    Column("version", BigInteger, nullable=False),
    # The SHA-256 of the jti of the registration that bound it into its home, with a 200 or a
    # 201 to a person of that home: none for a binding made before the cloud link 3.17, or by a
    # registration without one, which is never held (the cloud link 3.17, Held for its home).
    Column("registration_hash", LargeBinary),
    # Whether the device has named that registration in an assertion that the cloud accepted.
    Column("registration_named", Boolean, nullable=False, server_default=false()),
    # Whether the cloud holds it for its home, and gives it no token, until a person of that
    # home sets it up again or confirms it (the app API 1.21, Confirming a held device).
    Column("held", Boolean, nullable=False, server_default=false()),
    # The SHA-256 of the registration that its latest held assertion named: none if it named
    # none, and while it is not held.
    Column("held_registration_hash", LargeBinary),
    # A device bound without a registration recorded is never held, nor has it named one.
    CheckConstraint(
        "registration_hash IS NOT NULL OR NOT (held OR registration_named)",
        name="held_bound",
    ),
    CheckConstraint("held OR held_registration_hash IS NULL", name="held_names"),
    # A home's devices, in the order its lists show them.
    Index("ix_devices_home_id_id", "home_id", "id"),
)

# Each device's key, by its thumbprint, which its assertions name as their kid: a key is one
# device's at most. A device has one now; the cloud link lets it hold two while it changes
# them.
keys = Table(
    "keys",
    tables,
    Column("thumbprint", Text, primary_key=True),
    Column(
        "device_id",
        Uuid,
        ForeignKey(devices.c.id, ondelete="CASCADE"),
        nullable=False,
        index=True,
    ),
    # The public key, as a JWK: kty, crv, x and y.
    Column("jwk", JSON, nullable=False),
    Column("create_time", DateTime(timezone=True), nullable=False),
)

# What each device offers, as its latest catalogue that the cloud could read said
# (docs/decisions/0035-the-assistant-acts-on-its-device.md): none until its first. It goes with
# the device, and its registration.
capabilities = Table(
    "capabilities",
    tables,
    Column("device_id", Uuid, ForeignKey(devices.c.id, ondelete="CASCADE"), primary_key=True),
    # The definitions that the cloud took of it, in its order, each as the device gave it: JSON
    # keeps the order of their keys, which JSONB does not.
    Column("definitions", JSON, nullable=False),
    # When the cloud kept it: a catalogue that says the same again changes nothing.
    Column("update_time", DateTime(timezone=True), nullable=False),
)

# The challenges to register a device, until they are used. One that expired unused stays
# until the worker sweeps it, with the home or the account it was issued for.
challenges = Table(
    "challenges",
    tables,
    # The challenge's SHA-256: the challenge itself is never kept.
    Column("hash", LargeBinary, primary_key=True),
    Column("home_id", Uuid, nullable=False, index=True),
    Column("account_id", Uuid, nullable=False, index=True),
    Column("create_time", DateTime(timezone=True), nullable=False),
    # The worker's sweep forgets those past their time, by this index.
    Column("expire_time", DateTime(timezone=True), nullable=False, index=True),
)

# The first answers to registrations, by the account and the Idempotency-Key that sent them.
# A retry gets one for as long as the configuration's idempotency_retention says; sweeping
# older ones is the worker's job.
idempotency_keys = Table(
    "idempotency_keys",
    tables,
    Column("account_id", Uuid, primary_key=True),
    Column("key", Uuid, primary_key=True),
    # The SHA-256 of what the request asked: its method, its path and its body.
    Column("fingerprint", LargeBinary, nullable=False),
    # The home the request was about: the answer goes with it.
    Column("home_id", Uuid, nullable=False, index=True),
    # The device the answer shows, if it shows one: it goes with it too.
    Column("device_id", Uuid, ForeignKey(devices.c.id, ondelete="CASCADE"), index=True),
    Column("status", SmallInteger, nullable=False),
    Column("answer", JSON, nullable=False),
    # The worker's sweep forgets those older than idempotency_retention, by this index.
    Column("create_time", DateTime(timezone=True), nullable=False, index=True),
)

# What happened to them, for the worker (docs/decisions/0009-domain-events.md).
OUTBOX = Outbox(tables)

MIGRATIONS = Migrations(
    schema=SCHEMA, metadata=tables, directory=Path(__file__).parent / "migrations"
)

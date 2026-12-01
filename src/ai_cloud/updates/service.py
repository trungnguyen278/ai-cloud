# SPDX-License-Identifier: MIT
"""The updates' use cases: the lowests that the cloud allows, which the devices read at each
hello, at each check of their sessions and for the app, and which an operator changes while
the cloud runs (docs/decisions/0014-updates.md)."""

from collections.abc import Collection
from datetime import UTC, datetime

from ai_cloud.shared.protocols import protocol_schema
from ai_cloud.updates.domain.errors import Refused
from ai_cloud.updates.domain.lowests import (
    Lowests,
    link_major,
    link_version,
    software_version,
)
from ai_cloud.updates.ports import Store

# The cloud link's schema: a hello's device names its kind and its model by these.
LINK_PROTOCOL = "cloud"


class LowestsService:
    def __init__(self, store: Store, *, link: tuple[int, int]) -> None:
        """``link`` is the version of the cloud link that the cloud speaks: its major, and
        its newest minor."""
        self._store = store
        self._link = link
        self._kind = protocol_schema(LINK_PROTOCOL, "code")
        self._model = protocol_schema(LINK_PROTOCOL, "name")

    async def allowed(self, models: Collection[tuple[str, str]]) -> Lowests:
        """The lowests that apply to devices of ``models``, a kind and a model each."""
        return await self._store.lowests(models)

    async def lowests(self) -> Lowests:
        """Every lowest."""
        return await self._store.lowests(None)

    async def set_link(self, version: str) -> None:
        """Make ``version``, ``major.minor``, the lowest of its major. ``Refused`` for a major
        that the cloud does not speak, or a minor above the newest it speaks, which would
        refuse every device."""
        major, minor = link_version(version)
        spoken, newest = self._link
        if major != spoken:
            raise Refused("the cloud speaks no other major version of the cloud link")
        if minor > newest:
            raise Refused("the cloud speaks no minor version of the cloud link above its own")
        await self._store.set_link(major, minor, datetime.now(UTC))

    async def clear_link(self, major: str) -> bool:
        """Allow every minor of ``major``, written as the cloud link writes it, whichever
        major the cloud speaks now; whether it had a lowest. ``Refused`` if it is no major."""
        return await self._store.clear_link(link_major(major))

    async def set_software(self, kind: str, model: str, version: str) -> None:
        """Make ``version`` the lowest software of ``kind`` and ``model``, as a hello names
        them. ``Refused`` if SemVer cannot read it, or if no hello can name them."""
        read = software_version(version)
        self._check_model(kind, model)
        await self._store.set_software(kind, model, str(read), datetime.now(UTC))

    async def clear_software(self, kind: str, model: str) -> bool:
        """Hold ``kind`` and ``model`` to no lowest; whether they had one."""
        self._check_model(kind, model)
        return await self._store.clear_software(kind, model)

    def _check_model(self, kind: str, model: str) -> None:
        if self._kind.problem(kind) is not None:
            raise Refused("a kind is a code of the cloud link, such as robot")
        if self._model.problem(model) is not None:
            raise Refused("a model is a name of the cloud link")

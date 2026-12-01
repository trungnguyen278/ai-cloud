# SPDX-License-Identifier: MIT
"""The lowest versions that the cloud allows, as the devices' ``Lowests`` port gives them, for
tests that reach no database: none, until a test sets some."""

from collections.abc import Collection

from ai_cloud.updates.domain.lowests import Lowests as Kept
from ai_cloud.updates.domain.versions import read_version


class Lowests:
    """The lowests: ``link`` for each major, and ``software`` for each kind and model. Each
    ask's models are in ``asked``."""

    def __init__(self) -> None:
        self.link: dict[int, int] = {}
        self.software: dict[tuple[str, str], str] = {}
        self.asked: list[set[tuple[str, str]]] = []

    async def allowed(self, models: Collection[tuple[str, str]]) -> Kept:
        self.asked.append(set(models))
        software = {}
        for model, version in self.software.items():
            read = read_version(version)
            assert read is not None, version
            software[model] = read
        return Kept(link=dict(self.link), software=software)

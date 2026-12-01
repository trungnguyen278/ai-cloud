# SPDX-License-Identifier: MIT
"""``ai-cloud lowest``: show or change the lowest versions that the cloud allows, while it runs
(docs/decisions/0014-updates.md). Each api replica applies a change to the hellos that come
after it, and to every session that it holds within ``check_interval``: those it would no
longer open end with ``bye`` ``update_required``. What the operator gives is read as text and
checked before anything uses it, so that no error names it.
"""

import argparse
from typing import Any

from ai_cloud.devices.api import LINK_VERSION
from ai_cloud.shared.database import DatabaseSettings, create_engine
from ai_cloud.updates.api import Lowests, Updates, UpdatesError

APPLICATION_NAME = "ai-cloud lowest"  # how its connection appears in PostgreSQL


class NoLowest(UpdatesError):
    """There was no lowest to clear."""


def add_commands(parser: argparse.ArgumentParser) -> None:
    """Add the commands of ``ai-cloud lowest`` to ``parser``."""
    actions = parser.add_subparsers(dest="action", required=True, metavar="action")
    actions.add_parser("show", help="print every lowest, as JSON")
    link = actions.add_parser(
        "set-link", help="refuse every hello of the cloud link below VERSION, of its major"
    )
    link.add_argument("version", metavar="VERSION", help="major.minor, such as 3.8")
    cleared = actions.add_parser("clear-link", help="allow every minor of MAJOR")
    cleared.add_argument("major", metavar="MAJOR", help="such as 3")
    software = actions.add_parser(
        "set-software",
        help="refuse every hello of KIND and MODEL whose software is below VERSION",
    )
    software.add_argument("kind", metavar="KIND", help="as a hello's device names it")
    software.add_argument("model", metavar="MODEL", help="as a hello's device names it")
    software.add_argument("version", metavar="VERSION", help="SemVer 2.0.0, such as 1.4.0")
    cleared = actions.add_parser("clear-software", help="hold KIND and MODEL to no lowest")
    cleared.add_argument("kind", metavar="KIND")
    cleared.add_argument("model", metavar="MODEL")


async def run(url: str, settings: DatabaseSettings, args: argparse.Namespace) -> dict[str, Any]:
    """Do what ``args`` asks, and give every lowest after it. ``Refused`` for a version, a
    kind or a model that the cloud cannot hold devices to; ``NoLowest`` for a lowest to clear
    that there was not."""
    engine = create_engine(url, settings, APPLICATION_NAME)
    try:
        updates = Updates(engine, link=LINK_VERSION)
        match args.action:
            case "set-link":
                await updates.set_link(args.version)
            case "clear-link":
                if not await updates.clear_link(args.major):
                    raise NoLowest("that major of the cloud link had no lowest")
            case "set-software":
                await updates.set_software(args.kind, args.model, args.version)
            case "clear-software":
                if not await updates.clear_software(args.kind, args.model):
                    raise NoLowest("that kind and model had no lowest")
        return shown(await updates.lowests())
    finally:
        await engine.dispose()


def shown(lowests: Lowests) -> dict[str, Any]:
    """``lowests`` as JSON, in order."""
    return {
        "link": [f"{major}.{minor}" for major, minor in sorted(lowests.link.items())],
        "software": [
            {"kind": kind, "model": model, "version": str(version)}
            for (kind, model), version in sorted(lowests.software.items())
        ],
    }

# SPDX-License-Identifier: MIT
"""``ai-cloud drop-in``: show the service's switch of Drop In, or turn it on or off, while the
cloud runs, as Mastodon's ``tootctl settings registrations open`` and ``close`` open and close
its registrations (ai-platform's ADR-0027, decision 6; docs/decisions/0020-drop-in.md). Every
api replica reads it at each decision that it holds. The admin page's control turns it through
the same function.
"""

import argparse
from typing import Any

from ai_cloud.drop_ins.api import DropIns
from ai_cloud.shared.database import DatabaseSettings, create_engine

APPLICATION_NAME = "ai-cloud drop-in"  # how its connection appears in PostgreSQL
# What each action makes of the switch.
TURNS = {"on": True, "off": False}


def add_commands(parser: argparse.ArgumentParser) -> None:
    """Add the commands of ``ai-cloud drop-in`` to ``parser``."""
    actions = parser.add_subparsers(dest="action", required=True, metavar="action")
    actions.add_parser("show", help="print whether the service allows Drop In, as JSON")
    actions.add_parser("on", help="allow Drop In, on every device whose setting allows it")
    actions.add_parser("off", help="allow no Drop In, and show the app none")


async def run(url: str, settings: DatabaseSettings, args: argparse.Namespace) -> dict[str, Any]:
    """Do what ``args`` asks, and give the switch after it."""
    engine = create_engine(url, settings, APPLICATION_NAME)
    try:
        drop_ins = DropIns(engine)
        if args.action in TURNS:
            await drop_ins.turn(TURNS[args.action])
        return {"on": await drop_ins.allowed()}
    finally:
        await engine.dispose()

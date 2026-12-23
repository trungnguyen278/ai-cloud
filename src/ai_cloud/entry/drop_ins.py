# SPDX-License-Identifier: MIT
"""``ai-cloud drop-in``: show the service's switch of Drop In, or turn it on or off, while the
cloud runs, as Mastodon's ``tootctl settings registrations open`` and ``close`` open and close
its registrations (ai-platform's ADR-0027, decision 6; docs/decisions/0020-drop-in.md). Every
api replica reads it at each decision that it holds. The admin page's control turns it through
the same function.
"""

import argparse
import logging
from typing import Any

from ai_cloud.drop_ins.api import DropIns
from ai_cloud.entry.settings import CloudSettings
from ai_cloud.shared.database import create_engine

APPLICATION_NAME = "ai-cloud drop-in"  # how its connection appears in PostgreSQL
# What each action makes of the switch.
TURNS = {"on": True, "off": False}

log = logging.getLogger(__name__)


def add_commands(parser: argparse.ArgumentParser) -> None:
    """Add the commands of ``ai-cloud drop-in`` to ``parser``."""
    actions = parser.add_subparsers(dest="action", required=True, metavar="action")
    actions.add_parser("show", help="print the service's switch of Drop In, as JSON")
    actions.add_parser("on", help="allow Drop In, on every device whose setting allows it")
    actions.add_parser("off", help="allow no Drop In, and show the app none")


async def run(url: str, settings: CloudSettings, args: argparse.Namespace) -> dict[str, Any]:
    """Do what ``args`` asks, and give the switch after it."""
    engine = create_engine(url, settings.database, APPLICATION_NAME)
    try:
        # The command opens no room: it reads the switch, and turning it off ends each Drop In,
        # whose events the worker closes the rooms of.
        drop_ins = DropIns(engine, rooms=None)
        if args.action in TURNS:
            await drop_ins.turn(TURNS[args.action])
        on = await drop_ins.on()
        if on and not settings.livekit.named:
            log.warning("the switch is on, but no LiveKit server is named: no Drop In is offered")
        return {"on": on}
    finally:
        await engine.dispose()

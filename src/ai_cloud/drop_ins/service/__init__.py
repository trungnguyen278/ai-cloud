# SPDX-License-Identifier: MIT
"""Drop In's use cases: the service's switch (docs/decisions/0020-drop-in.md), dropping in, the
Drop Ins as the devices' sessions see them, and what the worker does for them, and for the
accounts' deletions, removals and sessions' ends (docs/decisions/0021-livekit-rooms.md,
docs/decisions/0022-drop-in-records.md)."""

from ai_cloud.drop_ins.service.conversations import HeldDropIns
from ai_cloud.drop_ins.service.drop_ins import DropInsService
from ai_cloud.drop_ins.service.endings import Endings
from ai_cloud.drop_ins.service.forgetting import Forgetting
from ai_cloud.drop_ins.service.sweeps import Closings, Sweeps
from ai_cloud.drop_ins.service.switch import SwitchService

__all__ = [
    "Closings",
    "DropInsService",
    "Endings",
    "Forgetting",
    "HeldDropIns",
    "Sweeps",
    "SwitchService",
]

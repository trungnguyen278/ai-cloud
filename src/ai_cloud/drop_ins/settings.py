# SPDX-License-Identifier: MIT
"""Drop In's table of the configuration, ``[drop_ins]`` (config/base.toml;
docs/decisions/0021-livekit-rooms.md)."""

from typing import Annotated

from pydantic import Field

from ai_cloud.shared.config import Settings


class DropInsSweeps(Settings):
    # Seconds between two of each of the worker's sweeps (docs/decisions/0016-sweeps.md).
    #
    # Of the Drop Ins that no request waits for any more, whose device neither joined nor
    # refused: the request's replica stopped.
    abandoned: Annotated[float, Field(gt=0)]
    # Of the Drop Ins that ended before their device joined, once past unstarted_retention.
    unstarted: Annotated[float, Field(gt=0)]
    # Of the Drop Ins under way on a device that its home no longer holds.
    orphans: Annotated[float, Field(gt=0)]
    # Of the records, once past drop_in_retention.
    records: Annotated[float, Field(gt=0)]


class DropInsSettings(Settings):
    # Seconds between two looks at whether the device joined the room of a Drop In that a
    # request waits for, within the devices' device_answer_timeout.
    join_poll_interval: Annotated[float, Field(gt=0)]
    # Seconds after which a Drop In that its device neither joined nor refused ends, error: a
    # request waits device_answer_timeout at most, and this is for a replica that stopped.
    abandoned_after: Annotated[float, Field(gt=0)]
    # Seconds the cloud keeps a Drop In that ended before its device joined, which is no
    # record: for the device's session to read why it ended, until it resumes.
    unstarted_retention: Annotated[float, Field(gt=0)]
    # Seconds the cloud keeps a Drop In's record once it ended: the app API's
    # drop_in_retention.
    drop_in_retention: Annotated[float, Field(gt=0)]
    sweeps: DropInsSweeps

# SPDX-License-Identifier: MIT
"""The updates' table of the configuration, ``[updates]`` (platform/protocols/updates/
README.md, Settings; docs/decisions/0015-update-notices-and-requests.md)."""

from typing import Annotated

from pydantic import Field, field_validator

from ai_cloud.shared.config import Settings
from ai_cloud.shared.protocols import protocol_schema

# The update channels' protocol, whose schema names a channel and an address.
_PROTOCOL = "updates"


class UpdatesSettings(Settings):
    # Seconds between two reads of each channel's file (channel_check).
    channel_check: Annotated[float, Field(gt=0)]
    # Seconds that one read may take, its redirects included.
    channel_timeout: Annotated[float, Field(gt=0)]
    # The file of each channel that the cloud announces from, by its code, such as stable:
    # an https address, of the files' major version, such as …/v1/stable.json.
    channels: dict[str, str]

    @field_validator("channels")
    @classmethod
    def _protocol_s(cls, channels: dict[str, str]) -> dict[str, str]:
        code = protocol_schema(_PROTOCOL, "code")
        address = protocol_schema(_PROTOCOL, "address")
        for channel, where in channels.items():
            # The messages say which rule fails, never the value.
            if code.problem(channel) is not None:
                raise ValueError("a channel's name is not one that the protocol allows")
            if address.problem(where) is not None:
                raise ValueError("a channel's address is not an https address in printable ASCII")
        return channels

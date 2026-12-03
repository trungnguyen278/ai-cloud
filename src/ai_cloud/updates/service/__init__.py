# SPDX-License-Identifier: MIT
"""The updates' use cases: the lowests that the cloud allows, and the channels' files, whose
releases the cloud announces (docs/decisions/0014-updates.md and
docs/decisions/0015-update-notices-and-requests.md)."""

from ai_cloud.updates.service.channels import ChannelsService
from ai_cloud.updates.service.lowests import LowestsService

__all__ = ["ChannelsService", "LowestsService"]

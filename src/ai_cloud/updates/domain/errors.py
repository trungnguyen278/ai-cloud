# SPDX-License-Identifier: MIT
"""The updates' errors. Their messages name no value: an operator's command prints them."""


class UpdatesError(Exception):
    """An error of the updates module."""


class Refused(UpdatesError):
    """A lowest that the cloud cannot take: not a version it reads, or above what it speaks."""


class FileUnreadable(UpdatesError):
    """A channel's file that its reader could not get, or does not take: the message says
    why, without the address or anything that the file holds."""

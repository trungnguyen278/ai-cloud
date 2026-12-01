# SPDX-License-Identifier: MIT
"""The updates' errors. Their messages name no value: an operator's command prints them."""


class UpdatesError(Exception):
    """An error of the updates module."""


class Refused(UpdatesError):
    """A lowest that the cloud cannot take: not a version it reads, or above what it speaks."""

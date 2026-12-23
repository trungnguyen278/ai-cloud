# SPDX-License-Identifier: MIT
"""The service's switch of Drop In, without I/O (ai-platform's ADR-0027, decision 6)."""

# Until an operator first turns it, the switch is off: "the service's switch ... starts off"
# (the app API 1.17, Dropping in), so that a cloud that deploys Drop In offers none until its
# operator chooses to.
STARTS_ON = False

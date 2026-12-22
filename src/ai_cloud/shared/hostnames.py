# SPDX-License-Identifier: MIT
"""How the cloud reads a host's name, alike in the addresses that its configuration names and
in the ``Host`` of a request (ai-platform's ADR-0022, decision 2), so that a name configured is
one that a request can match."""

import re

# A host as Django reads one (django/http/request.py, host_validation_re, read on 2026-12-22):
# a name or an IPv6 address in brackets, then perhaps a port.
_HOST = re.compile(r"([a-z0-9.-]+|\[[a-f0-9]*:[a-f0-9.:]+\])(?::[0-9]+)?")


def hostname(host: str) -> str | None:
    """The name in ``host``, a ``Host`` header or an address's host and port: in lower case,
    without its port, its brackets or a final dot, as Django's ``split_domain_port`` and
    Starlette's ``TrustedHostMiddleware`` compare one. ``None`` if it is no host."""
    match = _HOST.fullmatch(host.lower())
    if match is None:
        return None
    name = match[1]
    return name[1:-1] if name.startswith("[") else name.removesuffix(".")

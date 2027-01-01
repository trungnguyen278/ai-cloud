# SPDX-License-Identifier: MIT
"""What a device can do, as its MCP server says it (the cloud link, Capabilities: MCP;
docs/decisions/0035-the-assistant-acts-on-its-device.md): what the cloud asks of it over the
control channel, and what the cloud takes of its catalogue."""

import json
import re
from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any

# The revision of MCP that the cloud link pins.
REVISION = "2026-07-28"
# The subscription to the catalogue's changes, by its request's identifier. Each other request
# is known by the number of the message that carries it.
SUBSCRIPTION = "capabilities"
# A capability's safety class, in its definition's _meta (the cloud link, Capabilities: MCP).
SAFETY = "ai-platform/safety"

_CHANGED = "notifications/tools/list_changed"
# What MCP allows in a tool's name, and its length (its specification, Tool Names).
_NAME = re.compile(r"[A-Za-z0-9_.-]{1,128}")


@dataclass(frozen=True)
class Capability:
    """One that a device offers: its definition as the device gave it, which a model gets
    unchanged (EXT-10)."""

    definition: Mapping[str, Any]

    @property
    def name(self) -> str:
        return self.definition["name"]

    @property
    def safety(self) -> str:
        return self.definition["_meta"][SAFETY]


@dataclass(frozen=True)
class Catalogue:
    """The definitions that the cloud takes of a device's catalogue, in its order, and how many
    it leaves out."""

    definitions: tuple[dict[str, Any], ...]
    left_out: int


def listen() -> dict[str, Any]:
    """Ask the device to say when its catalogue changes, until the session ends (EXT-4)."""
    asked = _params() | {"notifications": {"toolsListChanged": True}}
    return _mcp({"id": SUBSCRIPTION, "method": "subscriptions/listen", "params": asked})


def stop_listening() -> dict[str, Any]:
    """End the subscription that ``listen`` asked for, if the device holds it."""
    cancelled = {"requestId": SUBSCRIPTION}
    return _mcp({"method": "notifications/cancelled", "params": cancelled})


def ask_catalogue(seq: int) -> dict[str, Any]:
    """Ask for the catalogue, in the message ``seq``."""
    return _mcp({"id": seq, "method": "tools/list", "params": _params()})


def tells_change(payload: Mapping[str, Any]) -> bool:
    """Whether the device's MCP message ``payload`` says that its catalogue changed."""
    return payload.get("method") == _CHANGED


def read_catalogue(payload: Mapping[str, Any], most: int, text_most: int) -> Catalogue | None:
    """What the cloud takes of the catalogue that the device's MCP message ``payload`` answers
    with: its first ``most`` definitions, each within ``text_most`` characters, that have what
    a model and a call need: a name of MCP's, that no definition before it has, a description,
    the schema of an object and a safety class. None if it answers with no catalogue, as an
    error does."""
    result = payload.get("result")
    listed = result.get("tools") if isinstance(result, dict) else None
    if not isinstance(listed, list):
        return None
    taken: dict[str, dict[str, Any]] = {}
    for definition in listed:
        if len(taken) == most:
            break
        if _whole(definition, text_most) and definition["name"] not in taken:
            taken[definition["name"]] = definition
    return Catalogue(tuple(taken.values()), len(listed) - len(taken))


def _whole(definition: Any, text_most: int) -> bool:
    """Whether ``definition`` has what a model and a call need, within ``text_most`` characters
    of compact JSON."""
    if not isinstance(definition, dict):
        return False
    name, schema, meta = (definition.get(key) for key in ("name", "inputSchema", "_meta"))
    return (
        isinstance(name, str)
        and _NAME.fullmatch(name) is not None
        and isinstance(definition.get("description"), str)
        and isinstance(schema, dict)
        and schema.get("type") == "object"
        and isinstance(meta, dict)
        and isinstance(meta.get(SAFETY), str)
        and len(json.dumps(definition, ensure_ascii=False, separators=(",", ":"))) <= text_most
    )


def _params() -> dict[str, Any]:
    """What every request carries (the cloud link, Request metadata)."""
    return {
        "_meta": {
            "io.modelcontextprotocol/protocolVersion": REVISION,
            "io.modelcontextprotocol/clientCapabilities": {},
        }
    }


def _mcp(payload: dict[str, Any]) -> dict[str, Any]:
    return {"type": "mcp", "payload": {"jsonrpc": "2.0", **payload}}

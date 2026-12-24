# SPDX-License-Identifier: MIT
"""What the accounts tell the other modules: who left a home, which home and which account
went, and which session of an app ended (ai-platform ADR-0009, decision 7;
docs/decisions/0009-domain-events.md, decision 8, as docs/decisions/0022-drop-in-records.md
amends it).

Each is written in the transaction of its change. Its data holds identifiers only: the
names, emails and languages of a person who left are no one else's to keep. A consumer does
with what it holds of them what its own module's rules say: Drop In ends the Drop Ins of a
person who leaves, and keeps their records, which are the home's (the app API 1.17, Dropping
in).
"""

from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any, ClassVar, Self
from uuid import UUID


@dataclass(frozen=True)
class MemberRemoved:
    """A person is no longer in a home: they left, someone removed them, or their account
    was deleted. What is theirs in that home goes; their account and their other homes
    stay. A profile, who has no account, is removed the same way."""

    TYPE: ClassVar[str] = "accounts.member.removed.v1"

    home_id: UUID
    member_id: UUID
    # None for a profile.
    account_id: UUID | None

    @property
    def subject(self) -> str:
        return str(self.member_id)

    def data(self) -> dict[str, Any]:
        return {
            "home_id": str(self.home_id),
            "member_id": str(self.member_id),
            "account_id": None if self.account_id is None else str(self.account_id),
        }

    @classmethod
    def from_data(cls, data: Mapping[str, Any]) -> Self:
        """The event that ``data``, as ``data()`` wrote it, holds."""
        account_id = data["account_id"]
        return cls(
            home_id=UUID(data["home_id"]),
            member_id=UUID(data["member_id"]),
            account_id=None if account_id is None else UUID(account_id),
        )


@dataclass(frozen=True)
class HomeDeleted:
    """A home is gone, and everything it held with it: its people, profiles included, and
    its invitations. No event comes for each of those people."""

    TYPE: ClassVar[str] = "accounts.home.deleted.v1"

    home_id: UUID

    @property
    def subject(self) -> str:
        return str(self.home_id)

    def data(self) -> dict[str, Any]:
        return {"home_id": str(self.home_id)}

    @classmethod
    def from_data(cls, data: Mapping[str, Any]) -> Self:
        """The event that ``data``, as ``data()`` wrote it, holds."""
        return cls(home_id=UUID(data["home_id"]))


@dataclass(frozen=True)
class AccountDeleted:
    """An account is gone, with everything that was the person's (PRIV-4). The events for
    the homes it left, and those it took along, come first, in the same transaction."""

    TYPE: ClassVar[str] = "accounts.account.deleted.v1"

    account_id: UUID

    @property
    def subject(self) -> str:
        return str(self.account_id)

    def data(self) -> dict[str, Any]:
        return {"account_id": str(self.account_id)}

    @classmethod
    def from_data(cls, data: Mapping[str, Any]) -> Self:
        """The event that ``data``, as ``data()`` wrote it, holds."""
        return cls(account_id=UUID(data["account_id"]))


@dataclass(frozen=True)
class SessionEnded:
    """A session of an app ended: its person signed out of it, ended it from another, or
    left it unused past its time, or its refresh token was used twice. What that session
    alone allowed ends with it. A session that goes with its account has no event: the
    events of the account's deletion say what went."""

    TYPE: ClassVar[str] = "accounts.session.ended.v1"

    session_id: UUID
    account_id: UUID

    @property
    def subject(self) -> str:
        return str(self.session_id)

    def data(self) -> dict[str, Any]:
        return {"session_id": str(self.session_id), "account_id": str(self.account_id)}

    @classmethod
    def from_data(cls, data: Mapping[str, Any]) -> Self:
        """The event that ``data``, as ``data()`` wrote it, holds."""
        return cls(session_id=UUID(data["session_id"]), account_id=UUID(data["account_id"]))


type AccountsEvent = MemberRemoved | HomeDeleted | AccountDeleted | SessionEnded

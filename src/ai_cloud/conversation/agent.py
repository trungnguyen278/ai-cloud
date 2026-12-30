# SPDX-License-Identifier: MIT
"""What the ``agent`` process uses of the conversation module: the agent that holds one
conversation, in its room (docs/decisions/0032-the-agent-process.md). It is apart from
``api.py`` for LiveKit's real-time library, whose native code the api and the worker load
nothing of.
"""

from collections.abc import Awaitable, Callable

from livekit import rtc
from sqlalchemy.ext.asyncio import AsyncEngine

from ai_cloud.conversation.adapters.echo import EchoEngine
from ai_cloud.conversation.adapters.gemini import GeminiEngine
from ai_cloud.conversation.adapters.livekit_room import LiveKitStage
from ai_cloud.conversation.adapters.postgres import BriefStore
from ai_cloud.conversation.domain.model import Conversation
from ai_cloud.conversation.ports import Engine, Engines, Rooms, Used
from ai_cloud.conversation.service import Agent
from ai_cloud.conversation.settings import ConversationSettings

__all__ = ["hold", "prepare"]


def prepare() -> None:
    """Get this process ready for a conversation, before one comes."""
    Agent.prepare()


async def hold(
    settings: ConversationSettings,
    database: AsyncEngine,
    rooms: Rooms,
    room: rtc.Room,
    *,
    name: str,
    connect: Callable[[], Awaitable[None]],
    model_key: str | None,
) -> None:
    """Hold the conversation that the room ``name`` is for, until it ends, in ``room``, which
    ``connect`` joins; or close that room, if its conversation is no more. Without a
    ``model_key``, the echo engine holds it."""
    agent = Agent(settings, BriefStore(database), rooms, _engines(settings, model_key))
    await agent.attend(name, LiveKitStage(room, connect, settings.room))


def _engines(settings: ConversationSettings, model_key: str | None) -> Engines:
    def engine(conversation: Conversation, used: Used) -> Engine:
        if model_key is None:
            # No model, whose use it could tell.
            return EchoEngine(settings.echo, conversation)
        return GeminiEngine(settings.gemini, model_key, conversation, used)

    return engine

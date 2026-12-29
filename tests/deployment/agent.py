# SPDX-License-Identifier: MIT
"""Holds a conversation with the deployment's agent, as a device does, over its LiveKit server
and its own networks: the agent answers what it hears, and the worker closes the room once the
device ended the conversation. A room with no conversation, the agent closes itself.

CI's Deployment job runs it in a container of the worker's service, which has what the api
would open the conversation with: the database, and LiveKit's keys."""

import asyncio
import os
import sys
import uuid
from datetime import UTC, datetime

from robot import SOON, Robot, joined, loud, silence, tone

from ai_cloud.conversation.adapters.postgres import PostgresStore
from ai_cloud.conversation.domain.model import Conversation
from ai_cloud.devices.api import device_identity
from ai_cloud.entry.settings import CloudSettings
from ai_cloud.shared.config import load_config
from ai_cloud.shared.database import DATABASE_URL_ENV, create_engine
from ai_cloud.shared.livekit import LiveKit, LiveKitKeys
from ai_cloud.shared.secrets import read_secret

ANSWERED = ["turn.start", "turn.speech_end", "response.start", "response.end"]


async def closed(livekit: LiveKit, room: str) -> None:
    """Return once ``room`` is closed, sooner than LiveKit closes one that everyone left."""
    async with asyncio.timeout(SOON):
        while await livekit.open_rooms([room]):
            await asyncio.sleep(0.1)


async def converse(store: PostgresStore, livekit: LiveKit, agent: str) -> None:
    now = datetime.now(UTC)
    conversation = Conversation(
        id=uuid.uuid7(),
        home_id=uuid.uuid7(),
        device_id=uuid.uuid7(),
        registered=now,
        trigger="wake_word",
        battery=82.0,
        charging=False,
        time_zone="Asia/Ho_Chi_Minh",
        languages=("vi", "en"),
        create_time=now,
    )
    async with store.transaction() as transaction:
        assert await transaction.add(conversation)
    room = str(conversation.id)
    await livekit.open_room(room, agent=agent)
    token = livekit.token(room, device_identity(conversation.device_id), data=True)
    async with joined(Robot(silence(1)), livekit.url, token) as robot:
        await robot.hear(tone(1) + silence(1))
        told = [(await robot.told())["type"] for _ in ANSWERED]
        assert told == ANSWERED, told
        await asyncio.sleep(0.5)
        heard = loud(bytes(robot.played))
        assert heard > 0.5, heard
        print(f"the agent answered with {heard:.1f} s of sound")
        async with store.transaction() as transaction:
            assert await transaction.end(conversation.id, "idle_timeout", datetime.now(UTC))
    await closed(livekit, room)
    print("the worker closed the room")


async def main() -> None:
    settings = CloudSettings.from_config(load_config(os.environ["AI_CLOUD_ENVIRONMENT"]))
    keys = LiveKitKeys.read(settings.livekit)
    assert keys, "the deployment names no LiveKit server"
    livekit = LiveKit(settings.livekit, keys)
    engine = create_engine(read_secret(DATABASE_URL_ENV), settings.database, "ai-cloud tests")
    agent = settings.conversation.agent_name
    try:
        await converse(PostgresStore(engine), livekit, agent)
        room = str(uuid.uuid7())
        await livekit.open_room(room, agent=agent)
        await closed(livekit, room)
        print("the agent closed a room with no conversation")
    finally:
        await livekit.aclose()
        await engine.dispose()


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))

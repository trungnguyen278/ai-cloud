# SPDX-License-Identifier: MIT
"""A robot in a conversation's room, as ai-robot joins it (software/src/ai_robot/adapters/
websocket/room.py, 2547d25): only the agents may take its microphone; what it heard before one
took it goes to them once, as pre-connect audio; it reads the messages on the conversation's
topic, and plays the agents' voice."""

import asyncio
import contextlib
import json
import math
from array import array
from collections.abc import AsyncIterator
from typing import Any

from livekit import rtc

TOPIC = "conversation"
PRE_CONNECT_TOPIC = "lk.agent.pre-connect-audio-buffer"
AGENT = rtc.ParticipantKind.PARTICIPANT_KIND_AGENT
# The robot's own rate, of what it hears and of what it plays here.
RATE = 16_000
SOON = 10.0
# Seconds until it says once more who may hear it (its config's room.permissions_again): LiveKit's
# library may send two changes close together in either order.
AGAIN = 0.5


def tone(seconds: float, rate: int = RATE, *, channels: int = 1, hertz: float = 440) -> bytes:
    """A sound as loud as speech, for ``seconds``: the same in each of ``channels``."""
    samples = array("h")
    for at in range(round(seconds * rate)):
        sample = round(9_000 * math.sin(2 * math.pi * hertz * at / rate))
        samples.extend([sample] * channels)
    return samples.tobytes()


def silence(seconds: float) -> bytes:
    return bytes(round(seconds * RATE) * 2)


def loud(pcm: bytes, rate: int = RATE) -> float:
    """The seconds of ``pcm``, one channel, that hold a sound, in pieces of 10 ms."""
    samples, piece = array("h", pcm[: len(pcm) - len(pcm) % 2]), rate // 100
    pieces = [samples[at : at + piece] for at in range(0, len(samples), piece)]
    return sum(max(map(abs, each)) > 2_000 for each in pieces) / 100


class Robot:
    """``kept`` is what it heard before the agent came, which it sends whole. A test may have
    it say that it keeps nothing, or hear no agent until it ``listens``."""

    def __init__(self, kept: bytes = b"", **attributes: str) -> None:
        self.room = rtc.Room()
        self.messages: asyncio.Queue[dict[str, Any]] = asyncio.Queue()
        # What it played, since it was cleared.
        self.played = bytearray()
        self.source = rtc.AudioSource(RATE, 1)
        self.listened = asyncio.Event()
        self.gone = asyncio.Event()
        self.keeps = True
        self.deaf = False
        self._kept = bytearray(kept)
        self._attributes = {"sampleRate": str(RATE), "channels": "1"} | attributes
        self._agents: set[str] = set()
        self._tasks: set[asyncio.Task[None]] = set()
        self._leaving = False
        # Read one after another, in the order that they were sent.
        self._texts: asyncio.Queue[rtc.TextStreamReader] = asyncio.Queue()
        room = self.room
        room.register_text_stream_handler(TOPIC, lambda reader, _: self._texts.put_nowait(reader))
        room.on("participant_connected", self._joined)
        room.on("participant_disconnected", self._left)
        room.on("track_published", self._published)
        room.on("track_subscribed", self._plays)
        room.on("local_track_subscribed", self._listened)
        room.on("disconnected", lambda _reason: self.gone.set())

    async def join(self, url: str, token: str) -> None:
        await self.room.connect(url, token, rtc.RoomOptions(auto_subscribe=False))
        self._spawn(self._read())
        self._allow()
        self.microphone = await self.publish(rtc.TrackSource.SOURCE_MICROPHONE)
        for participant in list(self.room.remote_participants.values()):
            self._joined(participant)

    async def publish(self, source: Any) -> rtc.LocalTrackPublication:
        """A track of what it hears, as of ``source``."""
        return await self.room.local_participant.publish_track(
            rtc.LocalAudioTrack.create_audio_track("microphone", self.source),
            rtc.TrackPublishOptions(source=source, preconnect_buffer=self.keeps),
        )

    async def listen(self) -> None:
        """Hear the agents from now on."""
        self.deaf = False
        for participant in list(self.room.remote_participants.values()):
            self._joined(participant)

    async def leave(self) -> None:
        self._leaving = True
        for task in self._tasks:
            task.cancel()
        if self._tasks:
            await asyncio.wait(self._tasks)
        await self.source.aclose()
        await self.room.disconnect()

    async def hear(self, pcm: bytes) -> None:
        """What its microphone takes, in frames of 20 ms at the pace of speech: kept until an
        agent listens, then sent as it comes."""
        size = RATE // 50 * 2
        for at in range(0, len(pcm), size):
            piece = pcm[at : at + size]
            if self.listened.is_set():
                await self.source.capture_frame(rtc.AudioFrame(piece, RATE, 1, len(piece) // 2))
            else:
                self._kept += piece
                await asyncio.sleep(0.02)

    async def told(self) -> dict[str, Any]:
        """The next message to it."""
        return await asyncio.wait_for(self.messages.get(), SOON)

    async def say(self, text: str, topic: str = TOPIC) -> None:
        await self.room.local_participant.send_text(
            text, topic=topic, destination_identities=sorted(self._agents)
        )

    def _spawn(self, coroutine: Any) -> None:
        if self._leaving:
            # Such as a voice that it came to hear as it left: its room is closing.
            coroutine.close()
            return
        task = asyncio.create_task(coroutine)
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)

    async def _read(self) -> None:
        while True:
            reader = await self._texts.get()
            self.messages.put_nowait(json.loads(await reader.read_all()))

    def _joined(self, participant: rtc.RemoteParticipant) -> None:
        if participant.kind != AGENT:
            return
        self._agents.add(participant.identity)
        self._allow()
        for publication in participant.track_publications.values():
            self._published(publication, participant)

    def _left(self, participant: rtc.RemoteParticipant) -> None:
        if participant.identity in self._agents:
            self._agents.discard(participant.identity)
            self._allow()

    def _published(
        self, publication: rtc.RemoteTrackPublication, participant: rtc.RemoteParticipant
    ) -> None:
        if participant.identity in self._agents and not self.deaf:
            publication.set_subscribed(True)

    def _allow(self) -> None:
        self._permit()
        self._spawn(self._permit_again())

    async def _permit_again(self) -> None:
        await asyncio.sleep(AGAIN)
        self._permit()

    def _permit(self) -> None:
        self.room.local_participant.set_track_subscription_permissions(
            allow_all_participants=False,
            participant_permissions=[
                rtc.ParticipantTrackPermission(participant_identity=agent, allow_all=True)
                for agent in sorted(self._agents)
            ],
        )

    def _plays(self, track: rtc.Track, *_: Any) -> None:
        self._spawn(self._play(track))

    async def _play(self, track: rtc.Track) -> None:
        stream = rtc.AudioStream(track, sample_rate=RATE, num_channels=1)
        try:
            async for event in stream:
                self.played += bytes(event.frame.data)
        finally:
            await stream.aclose()

    def _listened(self, track: rtc.LocalTrack) -> None:
        if self.listened.is_set():
            return
        self.listened.set()
        if self._kept:
            self._spawn(self.send_kept(track.sid))

    async def send_kept(self, track: str) -> None:
        """Send the agents what it kept, as what ``track`` held before."""
        writer = await self.room.local_participant.stream_bytes(
            "preconnect-buffer",
            topic=PRE_CONNECT_TOPIC,
            destination_identities=sorted(self._agents),
            attributes={"trackId": track} | self._attributes,
        )
        await writer.write(bytes(self._kept))
        await writer.aclose()


@contextlib.asynccontextmanager
async def joined(robot: Robot, url: str, token: str) -> AsyncIterator[Robot]:
    """``robot`` in the room that ``token`` lets it into, until the block ends."""
    await robot.join(url, token)
    try:
        yield robot
    finally:
        await robot.leave()

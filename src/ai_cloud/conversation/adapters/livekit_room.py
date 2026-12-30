# SPDX-License-Identifier: MIT
"""The agent's side of a conversation's room, on LiveKit (the cloud link, The room, and Turns
and responses): the only module that uses ``livekit.rtc``, whose native library only the
agent's process loads (docs/decisions/0032-the-agent-process.md, decision 1).

It hears the device's microphone, and takes the messages, and what the device heard before,
from the device alone, whoever else is in the room; and it speaks to it alone."""

import array
import asyncio
import json
import logging
from collections.abc import AsyncGenerator, Awaitable, Callable, Mapping
from typing import Any

from livekit import rtc

# LiveKit Agents reads it there too (voice/room_io/_input.py, 1.9.7): livekit.rtc exports a
# track's features, and not their names.
from livekit.rtc._proto.track_pb2 import AudioTrackFeature

from ai_cloud.conversation.settings import RoomSettings

# The topic of the messages of both sides (the cloud link, Turns and responses: Shape).
TOPIC = "conversation"
# The topic of what the device heard before the agent came (the cloud link, The room).
PRE_CONNECT_TOPIC = "lk.agent.pre-connect-audio-buffer"
# The most bytes that one message holds (the cloud link, Turns and responses: Shape).
_MESSAGE_MAX = 1024 * 1024
# Milliseconds of what the device hears in one piece, as LiveKit Agents takes it (RoomIO's
# audio input, 1.9.7).
_HEARD_FRAME_MS = 50
# Bytes in a sample.
_SAMPLE = 2
# The rates and the channels of speech that a track can carry: Opus's, from narrowband to
# fullband, in mono or stereo (RFC 6716, 2).
_RATES = range(8_000, 48_001)
_CHANNELS = range(1, 3)

log = logging.getLogger(__name__)


class LiveKitStage:
    """``Stage`` in ``room``, which ``connect`` joins, subscribing to nothing: what the agent
    hears it chooses."""

    def __init__(
        self, room: rtc.Room, connect: Callable[[], Awaitable[None]], settings: RoomSettings
    ) -> None:
        self._room = room
        self._connect = connect
        self._settings = settings
        self._device = ""
        self._hearing_rate = 0
        self._out = asyncio.Event()
        # The device's microphone, each time that the agent subscribed to it: once, unless
        # its connection was made anew.
        self._microphones: asyncio.Queue[tuple[rtc.AudioStream, rtc.RemoteTrackPublication]] = (
            asyncio.Queue()
        )
        # The latest of them, and those before it as they close.
        self._microphone: rtc.AudioStream | None = None
        self._closing: set[asyncio.Task[None]] = set()
        self._texts: asyncio.Queue[rtc.TextStreamReader] = asyncio.Queue()
        # What the device heard before the agent came: the last that it sent.
        self._kept: rtc.ByteStreamReader | None = None
        self._kept_came = asyncio.Event()

    async def join(self, device: str, *, hearing_rate: int, voice_rate: int) -> None:
        self._device, self._hearing_rate = device, hearing_rate
        room = self._room
        room.on("disconnected", self._disconnected)
        room.on("track_published", self._published)
        room.on("track_subscribed", self._subscribed)
        # Before it connects: LiveKit drops a stream whose topic nobody handles.
        room.register_text_stream_handler(TOPIC, self._told)
        room.register_byte_stream_handler(PRE_CONNECT_TOPIC, self._sent_kept)
        await self._connect()
        for participant in list(room.remote_participants.values()):
            for publication in list(participant.track_publications.values()):
                self._published(publication, participant)
        # Whoever else is let into the room does not hear what is said to the device.
        room.local_participant.set_track_subscription_permissions(
            allow_all_participants=False,
            participant_permissions=[
                rtc.ParticipantTrackPermission(participant_identity=device, allow_all=True)
            ],
        )
        self._voice_rate = voice_rate
        self._voice = rtc.AudioSource(
            voice_rate, 1, queue_size_ms=round(self._settings.voice_buffer * 1000)
        )
        track = rtc.LocalAudioTrack.create_audio_track("agent", self._voice)
        self._publication = await room.local_participant.publish_track(
            track, rtc.TrackPublishOptions(source=rtc.TrackSource.SOURCE_MICROPHONE)
        )

    async def heard(self) -> AsyncGenerator[bytes]:
        first = True
        while True:
            stream, publication = await self._microphones.get()
            # The device sends it once, to the first subscription (the cloud link, The room):
            # the audio that comes meanwhile waits in the stream.
            if first and AudioTrackFeature.TF_PRECONNECT_BUFFER in publication.audio_features:
                kept = await self._before(publication.sid)
                # In pieces as long as the microphone's: an engine may weigh each as one.
                size = self._hearing_rate * _HEARD_FRAME_MS // 1000 * _SAMPLE
                for at in range(0, len(kept), size):
                    yield kept[at : at + size]
            first = False
            # Until ``_subscribed`` closes it for the next: the last goes with the process.
            async for event in stream:
                yield bytes(event.frame.data)

    async def messages(self) -> AsyncGenerator[str]:
        while True:
            reader = await self._texts.get()
            if (text := await self._read(reader)) is not None:
                yield text

    async def send(self, message: Mapping[str, Any]) -> None:
        text = json.dumps(message, ensure_ascii=False, separators=(",", ":"))
        try:
            await self._room.local_participant.send_text(
                text, topic=TOPIC, destination_identities=[self._device]
            )
        except rtc.StreamError as error:
            log.warning(
                "a message to the device in its room was not sent",
                extra={"type": message["type"], "error": error.description},
            )

    async def play(self, pcm: bytes) -> None:
        # The device hears nothing of what comes before it subscribed.
        await self._publication.wait_for_subscription()
        frame = rtc.AudioFrame(pcm, self._voice_rate, 1, len(pcm) // _SAMPLE)
        await self._voice.capture_frame(frame)

    async def played(self) -> None:
        await self._voice.wait_for_playout()

    def hush(self) -> float:
        left = self._voice.queued_duration
        self._voice.clear_queue()
        return left

    async def closed(self) -> None:
        await self._out.wait()

    def _disconnected(self, _reason: object) -> None:
        self._out.set()

    def _published(
        self, publication: rtc.RemoteTrackPublication, participant: rtc.RemoteParticipant
    ) -> None:
        if self._is_microphone(publication, participant):
            publication.set_subscribed(True)

    def _subscribed(
        self,
        track: rtc.Track,
        publication: rtc.RemoteTrackPublication,
        participant: rtc.RemoteParticipant,
    ) -> None:
        if self._is_microphone(publication, participant):
            if self._microphone is not None:
                # LiveKit's library ends no stream whose track is gone: ``heard`` would wait on
                # it, and hear nothing of this one.
                closing = asyncio.create_task(self._microphone.aclose())
                self._closing.add(closing)
                closing.add_done_callback(self._closing.discard)
            # Made at once, for it keeps nothing of what came before it.
            self._microphone = rtc.AudioStream(
                track,
                sample_rate=self._hearing_rate,
                num_channels=1,
                frame_size_ms=_HEARD_FRAME_MS,
            )
            self._microphones.put_nowait((self._microphone, publication))

    def _is_microphone(
        self, publication: rtc.RemoteTrackPublication, participant: rtc.RemoteParticipant
    ) -> bool:
        return (
            participant.identity == self._device
            and publication.source == rtc.TrackSource.SOURCE_MICROPHONE
        )

    def _told(self, reader: rtc.TextStreamReader, identity: str) -> None:
        if identity == self._device:
            self._texts.put_nowait(reader)
        else:
            reader.close()

    def _sent_kept(self, reader: rtc.ByteStreamReader, identity: str) -> None:
        if identity != self._device:
            reader.close()
            return
        self._kept = reader
        self._kept_came.set()

    async def _read(self, reader: rtc.TextStreamReader) -> str | None:
        """The message in ``reader``, or None when it is too long, or did not come whole."""
        pieces, size = [], 0
        try:
            async for piece in reader:
                pieces.append(piece)
                size += len(piece.encode())
                if size > _MESSAGE_MAX:
                    log.warning("a device's message in its room is too long")
                    return None
        except rtc.StreamError as error:
            log.warning(
                "a device's message in its room did not come whole",
                extra={"error": error.description},
            )
            return None
        finally:
            reader.close()
        return "".join(pieces)

    async def _before(self, track: str) -> bytes:
        """What the device heard before the agent subscribed to its microphone, ``track``, at
        the rate at which the agent hears."""
        try:
            async with asyncio.timeout(self._settings.pre_connect_timeout):
                return await self._read_kept(track)
        except TimeoutError:
            log.warning("what the device heard before the agent did not come in time")
        except (rtc.StreamError, ValueError) as error:
            log.warning(
                "what the device heard before the agent cannot be read",
                extra={"error": str(error)},
            )
        return b""

    async def _read_kept(self, track: str) -> bytes:
        while (reader := self._kept) is None or _attribute(reader, "trackId") != track:
            self._kept_came.clear()
            await self._kept_came.wait()
        try:
            rate = _number(_attribute(reader, "sampleRate"), _RATES)
            channels = _number(_attribute(reader, "channels"), _CHANNELS)
            pcm = bytearray()
            async for piece in reader:
                pcm += piece
        finally:
            reader.close()
        # Whole samples of every channel.
        del pcm[len(pcm) - len(pcm) % (_SAMPLE * channels) :]
        return _converted(pcm, rate, channels, self._hearing_rate)


def _attribute(reader: rtc.ByteStreamReader, name: str) -> str | None:
    return (reader.info.attributes or {}).get(name)


def _number(value: str | None, among: range) -> int:
    """``value``, one of ``among``; ``ValueError``, which does not say it, otherwise."""
    for number in among:
        if value == str(number):
            return number
    raise ValueError("its sampleRate or its channels is not one that a track has")


def _converted(pcm: bytearray, rate: int, channels: int, to: int) -> bytes:
    """``pcm``, 16-bit samples of ``channels`` channels at ``rate``, as one channel at
    ``to``."""
    if channels > 1:
        samples = memoryview(pcm).cast("h")
        one = array.array(
            "h",
            (
                sum(samples[at : at + channels]) // channels
                for at in range(0, len(samples), channels)
            ),
        )
        pcm = bytearray(one.tobytes())
    if rate == to:
        return bytes(pcm)
    resampler = rtc.AudioResampler(rate, to)
    frames = [*resampler.push(pcm), *resampler.flush()]
    return b"".join(bytes(frame.data) for frame in frames)

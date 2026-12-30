# SPDX-License-Identifier: MIT
"""The agent's side of a conversation's room, against a LiveKit server on this machine, with a
robot in the room as ai-robot joins it (tests/robot.py)."""

import asyncio
import contextlib
import struct
import uuid
from collections.abc import AsyncIterator, Iterator
from dataclasses import dataclass
from functools import partial

import pytest
from livekit import api, rtc
from robot import AGENT, RATE, SOON, Robot, joined, loud, silence, tone
from rooms import KEY, KEYS, SECRET, Server, livekit_server

from ai_cloud.conversation.adapters.livekit_room import LiveKitStage, _converted, _number
from ai_cloud.conversation.settings import RoomSettings
from ai_cloud.shared.livekit import LiveKit, LiveKitSettings

pytestmark = pytest.mark.anyio

DEVICE = "device-1"
SETTINGS = RoomSettings(pre_connect_timeout=2, voice_buffer=0.2)
# Another than the robot's, which hears it at its own.
VOICE_RATE = 24_000
FRAME = VOICE_RATE // 20 * 2


@pytest.fixture(scope="module")
def server(tmp_path_factory: pytest.TempPathFactory) -> Iterator[Server]:
    with livekit_server(tmp_path_factory.mktemp("livekit") / "livekit.log") as running:
        yield running


@dataclass
class Meeting:
    """``stage`` and a robot in one room of ``livekit``'s."""

    stage: LiveKitStage
    livekit: LiveKit
    name: str
    # The agent's own room.
    room: rtc.Room
    server: Server


def agent_token(room: str) -> str:
    """What LiveKit gives the agent that it sends to ``room``: a token of an agent's kind."""
    return _token(room, "agent-1").with_kind("agent").to_jwt()


def _token(room: str, identity: str) -> api.AccessToken:
    """One that lets ``identity`` do in ``room`` whatever a participant can."""
    grants = api.VideoGrants(room_join=True, room=room)
    return api.AccessToken(KEY, SECRET).with_identity(identity).with_grants(grants)


@contextlib.asynccontextmanager
async def meeting(
    server: Server,
    robot: Robot,
    settings: RoomSettings = SETTINGS,
    *,
    any_source: bool = False,
) -> AsyncIterator[Meeting]:
    """``robot`` in a room that the agent joins after it, and where it hears it. Its token lets
    it publish its microphone only, as the cloud's does, unless ``any_source``."""
    livekit = LiveKit(
        LiveKitSettings(url=server.url, api_url=server.api_url, token_lifetime=600, timeout=5),
        KEYS,
    )
    name, room = str(uuid.uuid7()), rtc.Room()
    options = rtc.RoomOptions(auto_subscribe=False)
    stage = LiveKitStage(
        room, partial(room.connect, server.url, agent_token(name), options), settings
    )
    try:
        await livekit.open_room(name)
        token = livekit.token(name, DEVICE, data=True)
        if any_source:
            token = _token(name, DEVICE).to_jwt()
        async with joined(robot, server.url, token):
            await asyncio.wait_for(
                stage.join(DEVICE, hearing_rate=RATE, voice_rate=VOICE_RATE), SOON
            )
            await asyncio.wait_for(robot.listened.wait(), SOON)
            yield Meeting(stage, livekit, name, room, server)
    finally:
        await room.disconnect()
        await livekit.aclose()


@contextlib.asynccontextmanager
async def another(met: Meeting, robot: Robot) -> AsyncIterator[Robot]:
    """``robot`` in the room too, as someone who is not its device."""
    token = met.livekit.token(met.name, "person-1", data=True)
    async with joined(robot, met.server.url, token):
        yield robot


async def play(stage: LiveKitStage, pcm: bytes) -> None:
    for at in range(0, len(pcm), FRAME):
        await stage.play(pcm[at : at + FRAME])


async def plays(robot: Robot, seconds: float) -> None:
    """Wait until ``robot`` played ``seconds`` of sound."""
    async with asyncio.timeout(SOON):
        while loud(bytes(robot.played)) < seconds:
            await asyncio.sleep(0.02)


async def heard_loud(stage: LiveKitStage, seconds: float) -> bytes:
    """What the agent hears until it heard ``seconds`` of sound, and a little more."""
    pcm = bytearray()
    async with asyncio.timeout(SOON), contextlib.aclosing(stage.heard()) as heard:
        async for piece in heard:
            pcm += piece
            if loud(bytes(pcm)) >= seconds:
                break
        with contextlib.suppress(TimeoutError):
            async with asyncio.timeout(0.5):
                async for piece in heard:
                    pcm += piece
    return bytes(pcm)


async def next_message(stage: LiveKitStage) -> str:
    async with contextlib.aclosing(stage.messages()) as messages:
        return await asyncio.wait_for(anext(messages), SOON)


async def test_it_hears_what_the_device_heard_before_it_then_its_microphone(
    server: Server,
) -> None:
    kept = tone(1)
    # Whole samples of it are heard.
    robot = Robot(kept + b"\x01")
    async with meeting(server, robot) as met:
        # Speaking on while what it kept is on its way.
        speaking = asyncio.create_task(robot.hear(tone(0.5) + silence(1)))
        async with contextlib.aclosing(met.stage.heard()) as heard:
            before = bytearray()
            async with asyncio.timeout(SOON):
                while len(before) < len(kept):
                    piece = await anext(heard)
                    # As long as the microphone's: 50 ms.
                    assert len(piece) == RATE // 20 * 2
                    before += piece
            assert before == kept
            pcm = bytearray()
            async with asyncio.timeout(SOON):
                while loud(bytes(pcm)) < 0.4:
                    pcm += await anext(heard)
        await speaking


async def test_a_device_that_kept_nothing_is_heard_at_once(
    server: Server, caplog: pytest.LogCaptureFixture
) -> None:
    robot = Robot()
    robot.keeps = False
    async with meeting(server, robot) as met:
        speaking = asyncio.create_task(robot.hear(tone(0.5) + silence(1)))
        assert loud(await heard_loud(met.stage, 0.4)) == pytest.approx(0.5, abs=0.1)
        await speaking
    assert LOGGER not in {each.name for each in caplog.records}


@pytest.mark.parametrize("who", ["device", "agent"])
async def test_it_hears_and_speaks_on_once_one_of_them_connected_again(
    server: Server, caplog: pytest.LogCaptureFixture, who: str
) -> None:
    """LiveKit's library then publishes its track anew, and each side subscribes to the other's
    again. What the device kept came with the first, and is not waited for."""
    robot = Robot(tone(0.2))
    async with (
        meeting(server, robot) as met,
        contextlib.aclosing(met.stage.heard()) as heard,
    ):
        pcm = bytearray()
        async with asyncio.timeout(SOON):
            while len(pcm) < 0.2 * RATE * 2:
                pcm += await anext(heard)
        assert loud(bytes(pcm)) == pytest.approx(0.2, abs=0.05)
        await play(met.stage, tone(0.3, VOICE_RATE))
        await plays(robot, 0.2)
        again = [asyncio.Event(), asyncio.Event()]
        for each, subscribed in zip((robot.room, met.room), again, strict=True):
            each.on("track_subscribed", lambda *_, subscribed=subscribed: subscribed.set())
        room = robot.room if who == "device" else met.room
        await room.simulate_scenario(rtc.SimulateScenarioKind.SIMULATE_FULL_RECONNECT)
        # LiveKit's server has a track published anew once it carries something.
        speaking = asyncio.create_task(robot.hear(tone(2 * SOON)))
        answering = asyncio.create_task(play(met.stage, tone(2 * SOON, VOICE_RATE)))
        async with asyncio.timeout(SOON):
            for subscribed in again:
                await subscribed.wait()
        pcm.clear()
        robot.played.clear()
        async with asyncio.timeout(SOON):
            while loud(bytes(pcm)) < 1:
                pcm += await anext(heard)
        await plays(robot, 1)
        speaking.cancel()
        answering.cancel()
    assert LOGGER not in {each.name for each in caplog.records}


async def test_what_the_device_kept_is_heard_at_the_agent_s_rate(server: Server) -> None:
    kept = tone(1, 48_000, channels=2)
    robot = Robot(kept, sampleRate="48000", channels="2")
    async with meeting(server, robot) as met:
        pcm = await heard_loud(met.stage, 0.9)
    assert loud(pcm) == pytest.approx(1, abs=0.05)


@pytest.mark.parametrize(
    ("kept", "attributes", "logged"),
    [
        pytest.param(tone(1), {"sampleRate": "16e3"}, "cannot be read", id="rate"),
        pytest.param(tone(1), {"channels": "3"}, "cannot be read", id="channels"),
        pytest.param(tone(1), {"trackId": "TR_hunter2"}, "did not come in time", id="track"),
        pytest.param(b"", {}, "did not come in time", id="none"),
    ],
)
async def test_without_what_the_device_kept_it_hears_its_microphone(
    server: Server,
    caplog: pytest.LogCaptureFixture,
    kept: bytes,
    attributes: dict[str, str],
    logged: str,
) -> None:
    robot = Robot(kept, **attributes)
    settings = RoomSettings(pre_connect_timeout=0.5, voice_buffer=0.2)
    async with meeting(server, robot, settings) as met:
        speaking = asyncio.create_task(robot.hear(tone(0.5) + silence(1)))
        # Nothing of the microphone is lost while it waits, and nothing kept is heard.
        assert loud(await heard_loud(met.stage, 0.4)) == pytest.approx(0.5, abs=0.1)
        await speaking
    [warned] = [each.getMessage() for each in caplog.records if each.name == LOGGER]
    assert warned == f"what the device heard before the agent {logged}"
    assert "hunter2" not in caplog.text


async def test_it_hears_and_reads_the_device_alone(server: Server) -> None:
    robot, person = Robot(tone(0.2)), Robot(tone(1))
    async with meeting(server, robot, any_source=True) as met, another(met, person):
        # Not its microphone, which is all that the cloud's token would let it publish.
        await robot.publish(rtc.TrackSource.SOURCE_SCREENSHARE_AUDIO)
        async with asyncio.timeout(SOON):
            while len(_subscribed(met)) < 3:
                await asyncio.sleep(0.05)
        speaking = asyncio.create_task(person.hear(tone(2)))
        # Though it says that it is the device's.
        await person.send_kept(robot.microphone.sid)
        await person.say("the person's")
        await robot.say("another topic's", topic="elsewhere")
        await robot.say("the device's")
        async with contextlib.aclosing(met.stage.messages()) as messages:
            assert await asyncio.wait_for(anext(messages), SOON) == "the device's"
            with pytest.raises(TimeoutError):
                await asyncio.wait_for(anext(messages), 0.3)
        # What the device kept, and nothing of the person's speech.
        assert loud(await heard_loud(met.stage, 0.2)) == pytest.approx(0.2, abs=0.05)
        assert _subscribed(met) == {
            (DEVICE, rtc.TrackSource.SOURCE_MICROPHONE): True,
            (DEVICE, rtc.TrackSource.SOURCE_SCREENSHARE_AUDIO): False,
            ("person-1", rtc.TrackSource.SOURCE_MICROPHONE): False,
        }
        speaking.cancel()
        # Nor does the person hear the agent, though they ask to.
        [voice] = next(
            each.track_publications.values()
            for each in person.room.remote_participants.values()
            if each.kind == AGENT
        )
        voice.set_subscribed(True)
        await play(met.stage, tone(0.5, VOICE_RATE))
        await met.stage.played()
        await plays(robot, 0.4)
        assert loud(bytes(person.played)) == 0
        # Nor do they get its messages.
        await met.stage.send({"type": "turn.start", "turn": "1"})
        assert await robot.told() == {"type": "turn.start", "turn": "1"}
        await asyncio.sleep(0.2)
        assert person.messages.empty()


def _subscribed(met: Meeting) -> dict[tuple[str, int], bool]:
    """The tracks that others publish in the room: whether the agent hears each."""
    return {
        (participant.identity, publication.source): publication.subscribed
        for participant in list(met.room.remote_participants.values())
        for publication in list(participant.track_publications.values())
    }


async def test_a_message_longer_than_a_message_may_be_is_not_read(
    server: Server, caplog: pytest.LogCaptureFixture
) -> None:
    """The cloud link, Turns and responses: 1 MiB at most, in bytes, not in letters."""
    robot = Robot()
    async with meeting(server, robot) as met:
        longest = "ố" * ((1024 * 1024) // len("ố".encode()))
        await robot.say(longest)
        await robot.say(longest + "ố")
        await robot.say("the next")
        assert await next_message(met.stage) == longest
        assert await next_message(met.stage) == "the next"
    warned = [each.getMessage() for each in caplog.records if each.name == LOGGER]
    assert warned == ["a device's message in its room is too long"]


async def test_its_voice_is_played_whole(server: Server) -> None:
    robot = Robot()
    async with meeting(server, robot) as met:
        loop = asyncio.get_running_loop()
        started = loop.time()
        await play(met.stage, tone(1, VOICE_RATE))
        await met.stage.played()
        # Once it was played, and not once it was taken.
        assert loop.time() - started >= 0.95
        await asyncio.sleep(0.5)
        assert loud(bytes(robot.played)) == pytest.approx(1, abs=0.1)
        # An answer with no voice was played at once.
        await asyncio.wait_for(met.stage.played(), 1)


async def test_it_speaks_once_its_device_hears_it(server: Server) -> None:
    robot = Robot()
    robot.deaf = True
    async with meeting(server, robot) as met:
        playing = asyncio.create_task(play(met.stage, tone(1, VOICE_RATE)))
        await asyncio.sleep(0.5)
        await robot.listen()
        await asyncio.wait_for(playing, SOON)
        await met.stage.played()
        await asyncio.sleep(0.5)
        assert loud(bytes(robot.played)) == pytest.approx(1, abs=0.1)


async def test_hushed_it_says_no_more(server: Server) -> None:
    robot = Robot()
    async with meeting(server, robot) as met:
        playing = asyncio.create_task(play(met.stage, tone(5, VOICE_RATE)))
        await plays(robot, 0.3)
        playing.cancel()
        await asyncio.wait([playing])
        # The room held voice_buffer of it, and no more than a piece past it.
        assert 0 < met.stage.hush() <= 0.3
        assert met.stage.hush() == 0
        said = loud(bytes(robot.played))
        await asyncio.sleep(0.5)
        # What was on its way comes, and nothing after.
        assert loud(bytes(robot.played)) <= said + 0.25
        robot.played.clear()
        await play(met.stage, tone(0.5, VOICE_RATE))
        await met.stage.played()
        await asyncio.sleep(0.5)
        assert loud(bytes(robot.played)) == pytest.approx(0.5, abs=0.1)


async def test_it_is_told_once_its_room_closes(
    server: Server, caplog: pytest.LogCaptureFixture
) -> None:
    robot = Robot()
    async with meeting(server, robot) as met:
        closed = asyncio.create_task(met.stage.closed())
        done, _ = await asyncio.wait([closed], timeout=0.2)
        assert not done
        await met.livekit.close_room(met.name)
        await asyncio.wait_for(closed, SOON)
        # A message that crosses it is lost, as on the network.
        await asyncio.wait_for(met.stage.send({"type": "turn.start", "turn": "1"}), SOON)
    [warned] = [each for each in caplog.records if each.name == LOGGER]
    assert warned.getMessage() == "a message to the device in its room was not sent"
    assert warned.type == "turn.start"


LOGGER = "ai_cloud.conversation.adapters.livekit_room"


@pytest.mark.parametrize(
    ("value", "number"), [("8000", 8000), ("48000", 48000), ("16000", 16000), ("44100", 44100)]
)
def test_a_rate_is_one_that_a_track_has(value: str, number: int) -> None:
    assert _number(value, range(8_000, 48_001)) == number


@pytest.mark.parametrize(
    "value", [None, "", "7999", "48001", "16_000", " 16000", "٤٨٠٠٠", "9" * 9999]
)
def test_any_other_rate_is_refused_and_not_said(value: str | None) -> None:
    with pytest.raises(ValueError, match="is not one that a track has") as caught:
        _number(value, range(8_000, 48_001))
    assert not value or value not in str(caught.value)


def test_two_channels_are_heard_as_one() -> None:
    pcm = _converted(bytearray(struct.pack("=4h", 100, 300, -5, -8)), RATE, 2, RATE)
    assert struct.unpack("=2h", pcm) == (200, -7)


def test_audio_at_another_rate_keeps_its_length() -> None:
    pcm = _converted(bytearray(tone(1, 48_000)), 48_000, 1, RATE)
    assert len(pcm) == pytest.approx(RATE * 2, rel=0.01)
    assert loud(pcm) == pytest.approx(1, abs=0.02)

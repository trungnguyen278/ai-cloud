# 0016 — Turns and channels: the voice module ends a turn with Smart Turn, and every channel reaches the conversation as text events

- **Status:** Proposed
- **Date:** 2026-12-11
- **Would amend:** [ADR-0003](0003-conversation-pipeline.md), decision 1 (the end of speech, in phase 2 below) and decision 2 (the cascaded engine's end of speech)

## Context

- The research of 2026-12-11, [the voice assistant's processing flow](../research/2026-12-11-voice-pipeline.md), surveys turns, addressee detection, routing, tools and memory for the cloud. This ADR records what it proposes for turns and inputs.
- The cloud decides when the user has finished speaking; the robot only bounds the conversation (ai-robot ADR-0012, ADR-0018). After the text, the cloud drops a turn that was not meant for the device with `turn.cancel` ([architecture](../architecture.md#the-conversation-pipeline), step 3).
- Gemini Live answers before the cloud sees text, so addressee detection and the router can only stop an answer once it plays, unless the cloud ends the turn itself: Gemini Live's automatic activity detection can be disabled, and the client then sends `activityStart` and `activityEnd` (Gemini Live API, capabilities, updated 2026-10-29, read 2026-12-11).
- LiveKit's turn detector has no Vietnamese ([ADR-0002](0002-stack.md)). Smart Turn v3.2 (Pipecat) covers 23 languages, Vietnamese among them: an audio model of about 8M parameters, an 8 MB ONNX file, BSD-2, run on CPU beside Silero VAD; 12.6 ms on a c7a.2xlarge, 94.8 ms on a t3.medium (github.com/pipecat-ai/smart-turn and Daily's blog on Smart Turn v3, read 2026-12-11). Cloudflare Workers AI hosts only Smart Turn v2, which has no Vietnamese.
- The robot's Raspberry Pi 5 (8 GB) runs its wake word at 1.0% of a core and Silero VAD at 2.8% (ai-robot ADR-0013, measured 2026-10-28), beside ROS 2 and its other work. Smart Turn has not been measured on it.
- The owner wants the app's text chat served by the same conversation, with only the input module changed (2026-12-11). LiveKit Agents takes text on the `lk.chat` topic and runs text-only sessions with `audio_input=False`, `audio_output=False` (LiveKit, Text and transcriptions, read 2026-12-11).

## Decision

1. **Smart Turn ends a voice turn, in the cloud's voice module.** It runs on CPU in the agent's process, beside Silero VAD, and serves every voice channel: the robot, and voice in the app if built. The robot keeps its wake word, its VAD and barge-in; the cloud link does not change. The owner chose this on 2026-12-11.
2. **One turn controller for both engines.** The voice module decides the end of a turn for the cascaded engine and, once phase 2 comes, for Gemini Live, with automatic activity detection disabled and `activityStart` and `activityEnd` sent by the controller. Before `activityEnd`, it waits for addressee detection up to a threshold (300 ms proposed, tuned by measurement); past it, the model answers and the cloud keeps the right to cancel.
3. **Phases:**
   - phase 1: Gemini Live's own detection ends the turn, as ADR-0003 has it; addressee detection only labels turns, for measurement;
   - phase 2: the turn controller ends it, once phase 1's measurements of false ends and extra answers call for it.
4. **Every channel reaches the conversation as text events.** The `conversation` module is the core: turns, routing, models, tools, memory and history. Each channel is an adapter behind one port, and the core never knows whether it is a microphone or a keyboard.

   | Event | Direction | Holds |
   |---|---|---|
   | `session.start` | in | The channel, the device or user, whether it can speak, the device's tools |
   | `user.partial` | in | Interim text, where the channel has it |
   | `user.turn` | in | Final text, language, confidence, and whether it was meant for the assistant |
   | `user.interrupt` | in | How far the answer was played or shown |
   | `assistant.delta`, `assistant.end` | out | The answer's text, piece by piece |
   | `action` | out | Expressions and the device's commands; a channel without a device ignores them or shows them |

   - **Voice:** Smart Turn and addressee detection come before `user.turn`; the robot's `response.interrupted` becomes `user.interrupt`.
   - **Text chat:** each message is a `user.turn`, always meant for the assistant; a message during an answer is also a `user.interrupt`.
5. **Gemini Live's audio is a fast lane, not a second core.** For voice, audio goes from the module to Gemini Live directly. The end and the cancelling of a turn still pass through `user.turn`, both sides' transcripts enter the core's history, and tools and memory stay the core's. For text, the responder is a text model over an API with the same prompt, tools and memory.
6. **What a text channel speaks to the cloud** (the app API, or LiveKit's text) is ai-platform's to specify, before the channel is built.

## Alternatives considered

| Alternative | Why not |
|---|---|
| Smart Turn on the robot's Pi 5 | Needs new messages on the cloud link (an ai-platform ADR) and a robot update for every change; saves only one hop, about 30–80 ms (*estimate*), since the audio goes to the cloud anyway; serves no other voice channel; takes CPU the robot keeps for seeing and moving. Kept as a fallback if the cloud's load ever calls for it |
| APIs only: Gemini Live's detection for good, tuning `silenceDurationMs` | The end rests on silence alone, so thinking pauses get cut, and an answer not meant for the device can only be cancelled once it plays. Phase 1 is this, until measured |
| Smart Turn v2, hosted on Cloudflare Workers AI | No Vietnamese |
| LiveKit's turn detector | No Vietnamese |
| Soniox's endpoint detection | Serves the cascaded path only, from one paid provider; Gemini Live's path would stay without control |
| A separate agent per channel, each with its own routing, tools and memory | The same rules written twice, which drift apart; LiveKit already carries text, so the cost is in the core's boundary, not the framework |

## Consequences

- Positive:
  - one place decides turns for both engines and every voice channel, and addressee detection and the router can act before Gemini Live answers;
  - the robot and its protocol do not change;
  - a new channel is an adapter; the core is tested with text alone.
- Negative / accepted trade-offs:
  - a model outside an API runs in the agent's process, as Silero already does: an 8 MB file, no GPU;
  - phase 2 adds 20–100 ms for Smart Turn, and up to the threshold for addressee detection when it is late;
  - Gemini Live's fast lane means the core sees voice turns as text only once their transcript arrives.
- Follow-up:
  - measure Smart Turn on Vietnamese recorded through the robot's XVF3800, and false ends and extra answers in phase 1 ([research, Measuring](../research/2026-12-11-voice-pipeline.md#measuring));
  - ADRs, proposed when they are designed: addressee detection, the router's paths, and memory's tiers;
  - ADR-0003's decisions 1 and 2 marked amended, once this is accepted;
  - ai-platform: the text channel's messages.

## References

- [The voice assistant's processing flow](../research/2026-12-11-voice-pipeline.md), research of 2026-12-11, with every source
- Gemini Live API, capabilities (updated 2026-10-29), read 2026-12-11: https://ai.google.dev/gemini-api/docs/live-api/capabilities
- Pipecat, Smart Turn, read 2026-12-11: https://github.com/pipecat-ai/smart-turn
- Daily, Smart Turn v3, read 2026-12-11: https://www.daily.co/blog/announcing-smart-turn-v3-with-cpu-inference-in-just-12ms/
- Cloudflare Workers AI, smart-turn-v2, read 2026-12-11: https://developers.cloudflare.com/workers-ai/models/smart-turn-v2/
- LiveKit, Text and transcriptions, read 2026-12-11: https://docs.livekit.io/agents/build/text/
- ai-robot ADR-0012, ADR-0013, ADR-0018

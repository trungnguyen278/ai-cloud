# 0033 — The cloud's own engine over Gemini Live, in place of LiveKit's plugin

- **Status:** Proposed. Technical decisions delegated to the assistant by the coordinator's brief on Gemini Live (2026-12-30), within [ADR-0003](0003-conversation-pipeline.md), [ADR-0017](0017-voice-models.md) and [ADR-0032](0032-the-agent-process.md), and ai-platform's [ADR-0026](https://github.com/trungnguyen278/ai-platform/blob/main/docs/decisions/0026-voice-conversations-across-the-sides.md) and [ADR-0036](https://github.com/trungnguyen278/ai-platform/blob/main/docs/decisions/0036-a-turn-that-waits-and-a-room-that-closes.md) (Proposed; the cloud link 3.19).
- **Date:** 2026-12-30
- **Amends:** ADR-0017, decision 5: the adapter is the cloud's own, not LiveKit's Google plugin extended upstream. ADR-0017's decisions 1 to 4 and 6 to 9 stand, and so does what decision 5 asks of the adapter: compression, resumption, a new session told of what was said, and nothing of the conversation in a log.

## Context

- **ADR-0017** chose LiveKit's plugin, extended upstream, one week before ADR-0032 was written. Its reasons were that the rest of LiveKit's agent stays, and that LiveKit keeps the plugin current. Until its changes are merged, it accepts a mode of less: a session without tools, a silence that only `answer_wait` infers, and a `GoAway` that cuts an answer.
- **ADR-0032 then left that agent out:** the cloud runs LiveKit Agents' server, and not its `AgentSession`, the one consumer of the plugin's `RealtimeModel`. The engine is a port of the cloud's, which hears samples and tells of speech, words, voice and their ends. ADR-0032 has the plugin weighed again behind that port.
- **What decides a turn is what the plugin drops** (`livekit-plugins-google` 1.9.7, `realtime/realtime_api.py`, read 2026-12-30): it reads none of `interactionStatus`, `voiceActivity`, `waitingForInput` and `interimInputTranscription`. Google's own SDK has all four (`google-genai` 3.12.0, 2026-12-18, `types.py`).
- **The Live API today** (Google's API reference, Live API, and its guides, Capabilities, Session management and Transcription, read 2026-12-30), against ADR-0017's reading of a week before:
  - `gemini-4-live` is still the model of the free tier, with proactive audio always on, and no date for its end;
  - `voiceActivity` is in the reference, "Start of sentence signal" and "End of sentence signal", and still not in the guides. The setting that asks for it, `explicitVadSignal`, is for Gemini Enterprise alone: the SDK refuses it for the API that a key of AI Studio's opens. It comes unasked all the same in what others recorded of the service: in 44 of 44 runs of kizuna-ai-lab/sokuji (2026-09). The live test confirms it first (ADR-0017, decision 9);
  - `interactionStatus` is "Always sent alongside `turnComplete`". The SDK calls its `REQUIRES_ACTION` "Deprecated: Use IDLE instead", and it ends finished answers in recordings of 2026-08 (kwindla/aiewf-eval);
  - **`waitingForInput` and the `turnComplete` of the same turn are two signs of one end,** whose order the reference does not give. The one message that we found with both is in the SDK's own test (`tests/live/test_live_response.py`, 3.12.0): both in one, with the reason `NEED_MORE_INPUT` and no status. No recording that is public holds a `waitingForInput`;
  - an answer that the person speaks over ends with `interrupted`, then a `turnComplete` some 5 to 40 ms later; one that had said nothing yet can end with neither (sokuji, 2026-09; autonomous-ai/physical-ai, 2026-10);
  - a transcript comes "independently", with "no guaranteed ordering", and has no mark of its last piece;
  - a session's close has a code: 1007 for an invalid argument, 1008 for a wrong key, an expired session or one in use, and 1011 for a fault of Google's own and for `429 RESOURCE_EXHAUSTED` alike, which its reason alone tells apart;
  - in the fast mode, which is the default, a function can be `BLOCKING`: the model says nothing until it has the result;
  - a connection lasts about 60 minutes, and its `GoAway` comes at about 57; a handle can resume it for 2 hours.

## Decision

1. **The engine is the cloud's own adapter of the `Engine` port,** `conversation/adapters/gemini.py`, over Google's SDK, which holds the socket and the messages' types. It alone knows that SDK, by an import contract, and the agent's process alone loads it.
2. **Both modes of ADR-0017's decision 2 are there,** by `[conversation.gemini] detection`, for a model to have the one that the live test finds to work:
   - `automatic`, as shipped: the model finds each speech, and says so in `voiceActivity`. An answer with no speech found is said in the log, once: the device is then told of no turn;
   - `manual`: Gemini Transcribe Live hears everything, and the model hears each speech alone, between an `activityStart` and an `activityEnd`. A speech begins with its first words, which come after its sound: the engine keeps the last `lead` seconds for it. The transcriber is left for a new one before its 10 minutes, between speeches.
3. **The verdict on each turn** is what the model says, or `answer_wait`:
   - its first sound or call to a tool is an answer. Text alone is none, since the last words of an answer can come late: it waits for a sound, and is the answer's before if none comes;
   - `waitingForInput`, or the reason `NEED_MORE_INPUT`, is a wait for the person; a `turnComplete` with nothing said, a silence. `IN_PROGRESS` alone says that more follows;
   - **a verdict is on the speech that the person finished last.** One that comes while they speak ends the turn before, and says nothing of what they are saying. A silence drops the turn `verdict_wait` after it, 0.25 seconds, since the wait may come second. So the order of these messages decides nothing, up to the end of the person's next speech: in one or apart, before the person goes on or after, nobody is cut off, and no conversation ends, by the verdict on what they said before. One that comes later than that is taken for the next speech's;
   - past `answer_wait`, the agent decides alone (ADR-0032). The turn's reason comes from its transcript in both cases. A `waitingForInput` that comes later than that finds its turn dropped, and the conversation ended if it was the first;
   - what the model says of a turn that was dropped, or that the person went on from, is thrown away until it ends that turn, by whichever status. The model is told to stop with an empty client content, since any "will interrupt any current model generation": this is to work in both modes, where an `activityStart` is for one alone. The live test shows whether it does.
4. **A turn that the model waits on has an end:** `input_wait`, 5 seconds from the end of the person's speech, past which it is dropped, `unfinished` (ai-platform's ADR-0036, decision 1). It ends no conversation.
5. **The goodbye is a tool,** `end_conversation`, which the model calls when the person says goodbye, or that they are done. It understands that in any language of the home, and the cloud keeps no list of phrases. The conversation then ends `user`, with nothing said, as ai-platform's ADR-0026 has it (decision 4). The tool is `BLOCKING`, so that the model does not speak over it. It is not answered: the model waits until the engine closes, which stops it for Google to count the turn ([ADR-0034](0034-metering-and-the-daily-budget.md), decision 1). A call to anything else is answered with an error, and the model goes on. So is a goodbye that it calls as the person speaks on: they had not said it, or take it back.
6. **A conversation outlives its sessions:**
   - at a `GoAway`, the engine waits until nothing is under way, or until `leave_margin` before Google closes, then opens the next session with the newest handle. Google has `close_timeout`, a second, to answer the close of the one before;
   - a session that is lost is opened again the same way. When Google opens none with the handle, or closes the one that it opened before it said a word, the next is a new one, told of what was said as `user` and `model` turns (`initialHistoryInClientContent`), without the turns that were dropped;
   - **what the lost session was judging, the next is asked,** by its words. The person hears their answer a second or two late, and does not ask again. Their turn stays open for it, for `input_wait` at most. If the session was lost before their words were written down, or none opens in time, they hear nothing, and the turn ends `unfinished`: never as one that was not for the device, which would end a conversation at its first question. A speech that was not over goes on in the next session, as the rest of the same turn; one that was over, but not told so yet, is not asked, and ends `unfinished`;
   - what the person says meanwhile waits, and is heard then;
   - **the sessions are paced, however each ended:** after one that failed, or that did not last a minute (`lasting`), the next waits `retry_delay`, then twice as long each time, up to `retry_delay_max`, less up to half at random, as Google asks ("Retry strategy"). Only a session that lasted makes up for those that failed: after `attempts` with none between them that did, the conversation ends `error`;
   - **a refusal of what a session asks for ends it at once,** `error`: a wrong key, or a setup that Google does not take (1007, 1008, or HTTP's 4xx but 408 and 429). "Do not retry on client errors";
   - **a quota that ran out ends it `limit_reached`,** at once: HTTP 429 at the handshake, or a close with 1011 whose reason names it, which is read for that and logged nowhere. It is not waited for. The quota counts over a minute, and the device ends a conversation that hears nothing after 10 seconds. ChatGPT's voice does the same: "A call may end when you reach a usage limit", with a notice.
7. **What each session is told** is configuration: the model, the voice, the instructions, with the home's languages in their order and the local time, and Google's codes for each language, the model's and the transcriber's, whose guides list others (`vi`, `vi-VN`). The code of the first is given to the voice, since without one Google speaks as for `en-US`. A device in a time zone that the cloud does not know has its time told as UTC, and a line in the log says so.
8. **The key goes to Google alone.** The address is configuration, `https` only, and the environment variables by which the SDK would send it elsewhere change nothing. A log or an error names an SDK's error by its type, its code and its place, and never by its text, which can hold a message whole. The loggers of `websockets`, which write the headers and the beginnings of the messages, are silent below `WARNING`.
9. **Without a key, the agent runs with the echo engine,** and says so: once in its log as it starts, at `WARNING`, and in each of its checks, which pass. A deployment stays whole until its owner gives it one.

## Alternatives considered

| Alternative | Why not |
|---|---|
| LiveKit's plugin, extended upstream (ADR-0017, decision 5) | Its one consumer is `AgentSession`, which the cloud does not run. The port needs an adapter over it all the same, with the turn's states, which are most of this one. It waits for an issue, a contributor's agreement and five merges, and brings `google-cloud-speech` and `google-cloud-texttospeech`. |
| The plugin as it is, in the manual mode, until then | No tools, so no goodbye; an answer cut at each `GoAway`; and a judge whose one doubt is whether it stays silent (ADR-0017, decision 5). |
| The WebSocket with no SDK | The messages' types, which change with each model, would be the cloud's to follow. The SDK is what Google documents. |
| Phrases for the goodbye, in the catalogs | Each language would need its list, which never ends, and which a sentence that only holds one would set off. |
| To count the ends that the model owes, and so tell whose each is | It owes none for a turn that it had said nothing of when the person spoke again, and the count would be wrong from there on. Where the person is when an end comes needs none. |
| To drop the turn that a lost session was judging | They would ask again, and a conversation's first question would end it. |
| To wait for a quota to come back | A minute, of which the device waits 10 seconds. |
| A refusal to start without a key | The deployment's rooms, turns and ends then have no test until there is one, and an update could stop the agent of a deployment that works. |

## Consequences

- Positive: the first turn with the model needs the owner's key alone. Nothing waits on LiveKit, its agreement or a merge, and the issue of ADR-0017 is not needed.
- Positive: both modes, a silence told at any status but `IN_PROGRESS`, the goodbye and a `GoAway` between answers are there from the first conversation.
- Negative / accepted trade-offs: resumption, the history and the tools are the cloud's to keep current with Google's models. The tests' own Live API follows the reference, so what Google does otherwise is found by the live test alone.
- Negative / accepted trade-offs: a question that is asked again is asked in its words, and not in the person's voice. The next session is told of an answer that the person cut short as if they had heard all of it.
- Negative / accepted trade-offs: each silence drops its turn `verdict_wait` later, and a wait that comes later than that finds it dropped. If Google sent nothing after an `interrupted`, the next silence would be taken for its end, and its turn dropped at `answer_wait`: the other way round, a person's question could be lost.
- Negative / accepted trade-offs: a turn that Google's own rules stop, with a reason such as `PROHIBITED_INPUT_CONTENT`, and with nothing said, is a silence like any other.
- Negative / accepted trade-offs: in the automatic mode, a transcript's words go to the latest speech, since the API gives no order; and a turn with no words waits for `answer_wait` before it is noise.
- Negative / accepted trade-offs: in the manual mode, the model's session hears nothing between the speeches, and Google closes one that hears nothing for 120 seconds. It is resumed like any that is lost, and a line in the log says so.
- Negative / accepted trade-offs: in the manual mode, a short speech that comes while the one before is judged can be given that one's answer. The model does not say which speech it answers, and counting does not tell (above). This is to be settled before that mode is chosen.
- Negative / accepted trade-offs: the history has `model` turns, which `gemini-live-1` does not take (ADR-0017): a paid project that chooses it needs another way first.
- Follow-up: the live test (ADR-0017, decision 9), by [tools/live_test](../../tools/live_test/README.md), which plays the clips through this engine, then the cascade after it (decision 6). The metering and the daily budget are [ADR-0034](0034-metering-and-the-daily-budget.md)'s, which asks eight things more of that test. **The live test is to show:**
  1. that `voiceActivity` comes unasked;
  2. in which messages, and in which order, `waitingForInput`, its `turnComplete` and the person's next `ACTIVITY_START` come, and how far apart, for `verdict_wait`;
  3. that the empty client content stops the model, in both modes, and what comes after it;
  4. the delay of the first output and of a `waitingForInput`, for `answer_wait`, and what `silence` and `lead` are to be;
  5. the order of the transcripts, and whether an answer's last words come after its end;
  6. that a session told of what was said, and asked the last question by its words, answers it; and what a session resumed by a handle still knows of a sentence cut in two;
  7. the code and the reason of a close for the quota;
  8. which mode serves.

## References

- Google, Gemini API: the API reference, Live API (`BidiGenerateContentServerContent`, `VoiceActivity`, `SessionResumptionUpdate`, `GoAway`, `HistoryConfig`, "WebSocket close codes"); the guides Capabilities, Session management, Tool use, Transcription, Rate limits and Troubleshooting ("Retry strategy") (aistudio.google.com/docs); read 2026-12-30.
- Google AI Developers Forum, what a close says: threads [184631](https://discuss.ai.google.dev/t/184631), [177118](https://discuss.ai.google.dev/t/177118), [186840](https://discuss.ai.google.dev/t/186840) and [61037](https://discuss.ai.google.dev/t/61037), of a quota; [186392](https://discuss.ai.google.dev/t/186392) and [190881](https://discuss.ai.google.dev/t/190881), of a handle that is refused, with 1007, 1008 or 1011: in the first, a new session told of what was said worked on one day, and was closed on another; read 2026-12-30.
- What others recorded of the service: [kizuna-ai-lab/sokuji](https://github.com/kizuna-ai-lab/sokuji), [autonomous-ai/physical-ai](https://github.com/autonomous-ai/physical-ai) and [kwindla/aiewf-eval](https://github.com/kwindla/aiewf-eval), read 2026-12-30. None is Google's word.
- OpenAI, [Voice mode FAQ](https://help.openai.com/en/articles/8400625-voice-mode-faqs), read 2026-12-30.
- googleapis/python-genai, `google-genai` 3.12.0 (2026-12-18): `live.py`, `types.py`, `_live_converters.py`, and its tests; through context7 `/googleapis/python-genai` and its sources, read 2026-12-30.
- livekit/agents, `livekit-plugins-google` 1.9.7 (2026-12-22): `realtime/realtime_api.py`, read 2026-12-30.
- ai-platform, the cloud link 3.19, `protocols/cloud/README.md` (Turns and responses) and ADR-0036, read 2026-12-30.

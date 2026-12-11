# The voice assistant's processing flow

- **Date:** 2026-12-11
- **Scope:** what happens to a conversation between the audio and the answer: turns, whether speech was meant for the device, routing, tools, memory, output, and inputs other than voice. Infrastructure (accounts, devices, updates, hosting) is out of scope.
- **Informs:** [ADR-0016](../decisions/0016-turns-and-channels.md) (proposed)

Web pages were read on 2026-12-11; a date in brackets is the page's own date of update. Figures marked *estimate* are this survey's, not measured on the robot.

## Summary

**Recommendation:** the cloud keeps its own turn controller, shared by both engines. Gemini Live speaks; addressee detection, the router, slow tools and memory run beside it and never block the answer.

1. **A realtime engine gives no text before it answers.** The two open questions after recognition (was it meant for the device, and who answers) need text. With Gemini Live they cannot stand in front of the model: they run beside it on the transcript, with the right to cancel (`turn.cancel`, stopping the response), or the cloud decides the end of the turn itself, with Gemini Live's manual activity detection.
2. **The end of a Vietnamese turn has an open model.** Smart Turn v3.2 (Pipecat) covers 23 languages, Vietnamese among them; about 8M parameters, 12.6 ms on a c7a.2xlarge CPU, BSD-2. LiveKit's turn detector still has no Vietnamese. It needs measuring on real voices: turn-taking models transfer poorly between languages (Inoue et al.).
3. **Tools in a realtime session must be asynchronous.** Gemini 3.1 Flash Live calls tools synchronously only (the model waits); 2.5 Flash Live has `NON_BLOCKING` tools, with `INTERRUPT`, `WHEN_IDLE` and `SILENT` scheduling. Which Live model to use is therefore an architectural choice, not only a price.
4. **Memory should be tiers of dated facts.** Mem0 (extract facts, then add, update or delete) cuts p95 latency by 91% and tokens by over 90% against the full history. LongMemEval finds commercial assistants about 30% less accurate across sessions, and recommends indexing by fact and by time.
5. **1.5 s (PERF-2) is tight for the cascaded engine.** The P50 figures of a typical cascaded pipeline add up to about 1.7 s, so it needs preemptive generation and speech synthesized sentence by sentence.

## What the repositories already fix

| Point | Fixed | Source |
|---|---|---|
| Audio | The robot streams the whole conversation into one LiveKit room; the cloud's agent sends `turn.start`, `turn.speech_end`, `turn.cancel`, `response.*` | the cloud link 3.10, Conversations |
| Who ends a turn | The cloud; the robot only bounds the conversation (`idle`, `longest`, `nothing_heard`) | ai-robot ADR-0012, ADR-0018 |
| Barge-in | The robot stops playing within 200 ms and reports `response.interrupted` (PERF-3); the XVF3800's echo cancellation lets it hear while it speaks | ai-robot ADR-0011, ADR-0018 |
| Tools | The robot's capabilities are MCP tools on the control channel, with safety classes `informational`, `privacy`, `physical`, `system` | the cloud link 3.10, Capabilities |
| Engines | Gemini Live first, a cascaded chain of free tiers behind it; every call metered | [ADR-0003](../decisions/0003-conversation-pipeline.md) |
| Latency | End of speech to first sound: 1.5 s on a home network (PERF-2) | ai-platform requirements |
| Language | Vietnamese mixed with English in one conversation | ai-platform ADR-0002 |

Open, and answered here:

- after the text, whether the speech was meant for the device (people and a television talk around it): the cloud drops the turn with `turn.cancel` (ai-robot ADR-0018, decision 7; [architecture](../architecture.md#the-conversation-pipeline), step 3), and Gemini 3.1 Flash Live has no proactive audio to do it;
- if it was, who answers: the router (architecture, step 4);
- the end of speech in the cascaded engine, since LiveKit's turn detector has no Vietnamese (ADR-0003, decision 2);
- long tools that make the model wait, hence fillers (ADR-0003, consequences);
- memory: what to write after a conversation, what to load at its start (ADR-0003, decision 4).

## Three families of voice assistant

They differ in where text appears: between the stages, nowhere, or only inside the model.

| | Cascaded | Realtime speech-to-speech | Full duplex |
|---|---|---|---|
| Flow | VAD → ASR → LLM → TTS, each a service, streaming and overlapped | One model hears and speaks; VAD and barge-in inside the service | One model listens and speaks continuously, without turns |
| Examples | LiveKit Agents, Pipecat with Deepgram or Soniox, an LLM and a TTS | Gemini Live, OpenAI Realtime | Moshi (Kyutai); Qwen3-Omni's Thinker–Talker is close |
| Text in between | Yes, before the answer: it can block, route, filter | Only a transcript, with or after the answer | An inner monologue the application cannot touch |
| First sound | About 0.75 s before recognition and the wait for the end; 1.2–1.8 s in practice | About 0.5–1 s once the model detects the end (*estimate*) | 160 ms in theory, about 200 ms in practice (Moshi) |
| Tools, memory | Most flexible: a model per turn, tools outside, memory per turn | The service's function calling; memory at session start or through a tool | Weak; no standard tools yet |
| Vietnamese | Good, with recognition and synthesis that support it | Gemini Live supports it | Moshi is English only; Qwen3-Omni's Vietnamese voice unverified |

**For ai-cloud:** Gemini Live gives the best quality and latency at the lowest cost, but answers before the cloud sees text. Recent work pairs a fast speaking layer with a slow reasoning layer that has tools: Talker–Reasoner (Christakopoulou, Mourad, Matarić) and Qwen3-Omni's Thinker–Talker (first packet 234 ms). Gemini Live is the talker; the cloud keeps the orchestration. Salesforce's tutorial sums up cascaded design as "realtime = streaming + pipelining": each stage starts on the previous stage's first output, and synthesis runs sentence by sentence.

## From audio to text

With Gemini Live, recognition is inside the model and its `inputTranscription` is for observation. The cloud still needs text for addressee detection, the router, the cascaded fallback, and memory, which is written from transcripts.

| Option | Strengths | Weaknesses | Source |
|---|---|---|---|
| Gemini Live's transcript | Free with the session, no extra hop | Arrives with or after the answer; quality unpublished | Gemini Live capabilities [2026-10-29] |
| Soniox realtime | Streaming, endpoint detection, handles Vietnamese mixed with English | Paid, about $0.12 an hour | soniox.com |
| VietASR (Zipformer, 68M, RNN-T) | Mean WER 8.31%, against Azure 11.78%, Google USM 13.03%, Whisper large-v3 16.44%; a streaming variant | Self-hosted; 50 labelled hours; the test data is the authors' | Zhuo et al., arXiv 2505.21527 |
| PhoWhisper | 844 hours of Vietnamese, five sizes, open | Whisper does not truly stream | Le, Nguyen, Nguyen, arXiv 2406.02555 |
| Groq's Whisper, Azure | Already ADR-0003's fallbacks | Whisper does not stream; Azure's free tier is small | ADR-0003 |

The cloud calls hosted APIs and runs no large model (ADR-0003), so VietASR and PhoWhisper are out. Nobody has published figures for Vietnamese mixed with English in a home with a television: that is the cloud's own measurement.

### The cases after the text

1. **Not meant for the device:** people talking to each other, a television, a phone. The cloud sends `turn.cancel` and the robot listens again (ai-robot ADR-0018). See [Addressee detection](#addressee-detection).
2. **Meant for the device:** the router picks a path. See [Orchestration](#orchestration).

Cases the design does not cover yet:

- **An unfinished sentence:** a pause to think mid-sentence. Taken as the end, the robot interrupts. The end-of-turn detector's job.
- **Not heard:** an empty, very short or low-confidence transcript. Ask again briefly rather than guess; after two, end with `nothing_heard`.
- **A correction:** "no, seven, not six" right after the previous turn. Merge it into that turn.
- **Speech while the robot speaks:** "yeah", "ừ", "vâng" are backchannels; "stop", "thôi" are barge-in.
- **Dangerous or private commands:** "open the camera", "shut down" go through the tool's safety class, not the model.
- **A change of language mid-sentence:** recognition and synthesis must cope, and the router must not read it as a new turn.
- **Another person in the home:** without speaker recognition, "remind me" is attributed to the wrong person, a limit to state.

## Turns, barge-in and backchannels

Full-Duplex-Bench (Lin et al., arXiv 2503.04721, ASRU 2025) measures four abilities: pauses, backchannels, turn changes and interruptions.

| Approach | How | Vietnamese | Source |
|---|---|---|---|
| VAD and silence | Silero VAD; the end after enough silence (500–800 ms) | Language-free, but interrupts thinking pauses | Salesforce, arXiv 2603.05413 (700 ms) |
| Gemini Live's automatic detection | Start and end sensitivity, `prefixPaddingMs`, `silenceDurationMs` (500–800 ms advised) | Yes, but only silence and the model | Gemini Live capabilities [2026-10-29] |
| LiveKit's turn detector | A text model on the transcript | 14 languages, not Vietnamese | LiveKit turn detector docs |
| Smart Turn v3.2 | An audio model, 8M parameters, Whisper Tiny's encoder, 8 s of audio, beside Silero | Yes, among 23 languages; BSD-2; open data | github.com/pipecat-ai/smart-turn; Daily's blog [2025-09-11] |
| OpenAI's semantic VAD | Whether the speaker finished the thought, with low, medium or high eagerness | Unpublished; no free tier | OpenAI Realtime VAD guide |
| Voice Activity Projection | Who speaks in the next 2 s, on both channels | English, Mandarin, Japanese; transfers poorly | Inoue et al., arXiv 2403.06487 |

Smart Turn v3 takes 12.6 ms on a c7a.2xlarge and 94.8 ms on a t3.medium (Daily's blog on Smart Turn v3).

Three options:

- **A. Gemini Live decides.** Simplest and fastest. The cloud cannot stop an answer before it starts: speech not meant for the device is answered, and cancelled only once playing.
- **B. The cloud decides, Gemini Live only answers.** Automatic detection off (`automaticActivityDetection.disabled`); the cloud runs Silero and Smart Turn on the audio and sends `activityStart` and `activityEnd`. One turn controller for both engines, at 20–100 ms for Smart Turn, and a point where addressee detection and the router run before the model answers.
- **C. Cascaded throughout.** Most control, most latency.

**Recommended:** A first, to get conversations running and measure how often the robot interrupts and answers what it should not; then B. B is also what ADR-0003's cascaded path lacks, so one controller serves both.

**Barge-in:** the robot already stops within 200 ms. The cloud stops generating on `response.interrupted` and truncates the history to what was played, so the model does not think it said it all; Gemini Live cancels generation itself when it hears speech. LiveKit's `interruption.mode = "adaptive"` separates backchannels with an audio model, and `false_interruption_timeout` (2 s) with `resume_false_interruption` resumes when no words follow; its `min_duration` defaults to 0.5 s.

**Backchannels:** Vietnamese listeners say "ừ", "ờ", "vâng". At first, a simple rule on the robot: a sound under 0.5 s lowers the volume instead of stopping. The robot's own backchannels ("mm" while the user talks) wait: Full-Duplex-Bench treats them as a separate ability, and no Vietnamese system does them well yet.

## Addressee detection

With one wake word for many turns (ai-robot ADR-0018), every utterance in the idle window may be meant for the robot or for someone else.

- **SAS** (arXiv 2604.08412, 2026-04): sequential routing on the interaction's history. F1 0.86 from audio alone, 0.95 with a camera, about 0.57 without the history: context matters more than the utterance. English, unpublished data.
- **Apple, modality dropout** (arXiv 2310.15261): text and prosody, trained to cope without one. At 10% false rejects, false accepts fall from 11.46% to 10.61%. Prosody helps, but does not solve it alone.
- **Gemini Live's proactive audio:** the model ignores what is not meant for it. In Gemini 3.8 Live, not in 3.1 Flash Live (capabilities [2026-10-29]).

Three tiers, cheapest first:

| Tier | What | Latency | When |
|---|---|---|---|
| 1. Rules on the robot | The XVF3800's direction of arrival, and the face's direction from the camera if any; a television's sound comes from one fixed direction | About 0 | Before the audio leaves |
| 2. Rules on the transcript | The robot's name, a command or question, a follow-on to what the robot just said | Under 10 ms | As the transcript arrives |
| 3. A small model on the transcript and history | A fast LLM given the last few turns and the new one answers "for the robot", "not", "unsure" | 150–400 ms (*estimate*) | Beside Gemini Live |

With A, tier 3 runs beside the model, and "not" sends `turn.cancel`, cutting the answer being played. With B, the controller waits for tier 3 up to a threshold (300 ms proposed) before `activityEnd`; past it, the model answers and the cloud keeps the right to cancel. "Unsure" answers: ignoring someone who asked is worse than one extra answer, and every interruption is a sample to tune the threshold. With proactive audio (Gemini 3.8 Live), tier 3 stays, since the cloud needs the label for memory and measurement.

## Orchestration

Once speech is for the device: who answers, and with what.

- **RouteLLM** (Ong et al., arXiv 2406.18665, ICLR 2025): a router trained on preference data picks a strong or a weak model, cutting cost over 2× at the same quality.
- **FrugalGPT** (Chen, Zaharia, Zou, arXiv 2305.05176): models from cheap to expensive until an answer is confident, up to 98% cheaper in its experiments. A cascade delays the first sound, so it suits the background reasoner only.
- **Talker–Reasoner** (arXiv 2410.08328): the talker answers fast and keeps the rhythm; the reasoner plans, calls tools and hands results to the talker.

Gemini Live is the talker. The cloud gives it tools, one of which asks the reasoner: a stronger model or a skill, run outside. The talker says a filler while it waits.

| Path | Examples | How | Added latency |
|---|---|---|---|
| 1. No model | "what time is it", "volume up", "a 5-minute timer", "stop" | Intent by rules or a small classifier; answer from a template, speech cached | About 0 |
| 2. The talker | Chat, short questions, the robot's MCP tools | Gemini Live answers, calling fast tools synchronously | Gemini Live's |
| 3. The talker asks the reasoner | Lookups, many steps, deep memory, skills | A filler, then an asynchronous tool; the result read when it comes | 1–10 s, with a filler |

Path 1 runs before the model (B) or cuts its answer (A), and is the reliable path for commands that must work, such as "stop". Between 2 and 3 the talker decides through function calling, as current systems do; a separate router comes only if measurements show it calls the reasoner badly.

**Long tools and fillers** (Gemini Live tools [2026-09-15]):

- 2.5 Flash Live: `behavior: NON_BLOCKING`, the model keeps talking; the result's `scheduling` is `INTERRUPT`, `WHEN_IDLE` or `SILENT`.
- 3.1 Flash Live: synchronous tools only.
- 3.8 Live: the page mentions asynchronous tools and migrating from 2.5; the details are **unverified** and need checking before choosing.

With synchronous tools only, the cloud makes its own filler: the tool answers "searching" at once, runs the work in the background, and pushes the result into the conversation as a new turn. Fillers are short, varied, and only for work over about 1 s.

**The robot's tools and safety:** confirmations belong to the cloud, not the prompt. `informational` runs; `physical` runs within the robot's limits and is reported in words; `privacy` (camera, microphone) asks a yes or no first; `system` (shut down, update) asks, and the model may not call it unless the user said so plainly. A model can be fooled by a stray sentence from a television; a confirmation outside the model keeps that from becoming an act.

## Memory

ADR-0003 loads memory at the start of a session and has `worker` write it after the conversation. Open: its structure, and retrieval mid-conversation.

| Work | Idea | Reported results | Source |
|---|---|---|---|
| MemGPT / Letta | Context as computer memory, in and out of the prompt; the model pages it with functions | Opened the approach | Packer et al., arXiv 2310.08560 |
| Mem0 | Extract facts each turn, merge them (add, update, delete); a graph variant | p95 latency −91%, tokens −90% against full context; +26% LLM-judge against OpenAI's memory | arXiv 2504.19413 |
| Zep / Graphiti | A temporal knowledge graph: each fact knows when it held and what replaced it | DMR 94.8% (MemGPT 93.4%); LongMemEval +18.5% accuracy, −90% latency | arXiv 2501.13956 |
| LongMemEval | Five abilities: extraction, multi-session reasoning, temporal reasoning, knowledge updates, abstention | Commercial assistants about 30% worse over long histories; session decomposition, fact-keyed indexes, time-aware queries | Wu et al., arXiv 2410.10813, ICLR 2025 |

Do not put the history in the prompt: keep short dated facts, and know which were replaced.

| Tier | Holds | Lives | Enters the prompt |
|---|---|---|---|
| Working | The current conversation's turns | One session (Gemini compresses long context) | Always |
| Profile | Name, how to address them, language, preferences, the user's rules | Long, editable by the user | At session start, a few hundred tokens |
| Facts | Dated facts with source and whether they still hold (Mem0, Graphiti), vectors in pgvector | Months, years | A few at session start, and through a `memory.search` tool |
| Summaries | A short paragraph per conversation | Weeks, months | When asked "what did we say yesterday" |

- **Writing:** after the conversation, `worker` reads the transcript (only turns meant for the device), extracts facts, and adds, updates or marks replaced. No latency, as ADR-0003 has it. "Remember this" writes at once, through a tool.
- **Reading:** the profile and a few recent facts at the start; `memory.search` when the talker needs it, under 200 ms with pgvector on a few thousand facts (*estimate*), so synchronous without a filler. Queries expand time ("last week" to dates), as LongMemEval advises.
- **Limits:** without speaker recognition, memory belongs to the home, not to each person. Owners see and delete it (PRIV-4).

## Output

- **Sentence by sentence:** the LLM's text is buffered to the first sentence or clause and sent to synthesis at once (Salesforce); first packet 219–236 ms P50 in that paper.
- **A short first sentence:** the cheapest cut in perceived latency.
- **Cached answers:** path 1 plays stored audio ("done", "5 minutes, starting").
- **Mixed languages:** Azure's HoaiMy and NamMinh read English words the Vietnamese way; the test set needs names and terms.
- **Truncation at barge-in:** the robot reports how far it played, and the cloud cuts the history there; LiveKit does it with the timeline of the answer's transcript.
- **Expressions:** eyes, head and lights are MCP tools the talker calls alongside speech. Listening, thinking and speaking states follow turn events from the cloud, not the model.

## Latency against PERF-2 (1.5 s)

| Stage | Cascaded | Gemini Live, A | Gemini Live, B | Source |
|---|---|---|---|---|
| Robot → cloud | 30–80 ms | 30–80 ms | 30–80 ms | *estimate*, a home network in Vietnam |
| Waiting for the end | 500–700 ms of silence | 500–800 ms (`silenceDurationMs`) | 200–400 ms of silence + 20–100 ms Smart Turn | Salesforce; Gemini capabilities; Smart Turn |
| Final transcript | 100–300 ms after the end | in the model | in the model | *estimate* from Salesforce (Deepgram P50 337–509 ms per segment) |
| LLM first token | 340–460 ms P50 | in the model | in the model | Salesforce |
| TTS first audio | 220–240 ms P50 | in the model | in the model | Salesforce |
| Model first audio | | 300–700 ms | 300–700 ms | *estimate*; Google publishes none |
| Cloud → robot and its buffer | 50–120 ms | 50–120 ms | 50–120 ms | *estimate* |
| **Total** | **about 1.25–1.9 s** | **about 0.9–1.7 s** | **about 0.6–1.4 s** | |

- Cascaded meets 1.5 s only when every stage does well; its p95 almost surely does not. ADR-0003 is right to keep it as the fallback.
- The largest item in every column is the wait for the end of the turn, not the model. B wins because Smart Turn waits less when the sentence is clearly done, and more when it is not.
- Addressee detection adds latency only if the model waits for it; run during the wait for the end, it is nearly free.

Further cuts:

- **Preemptive generation:** call the LLM on the interim transcript before the end is certain, and drop it if the user goes on. LiveKit enables it for the LLM, not for synthesis (`preemptive_tts` false), with a 10 s limit and 3 retries. Cascaded only.
- **Path 1** and a short first sentence.
- **Keep the Gemini Live session open** while the robot is in a conversation, resuming it (handles valid 2 hours) rather than reopening.
- **A "heard you" cue:** a short sound or a light as soon as the turn ends. It cuts no real latency, but the user knows the robot heard.

Gemini Live's session limits (sessions [2026-09-15]): 15 minutes of audio, a connection of about 10 minutes, warned by `GoAway`. `contextWindowCompression` lifts the first, resumption the second. The robot's longest conversation is 900 s (the cloud link 3.10), right at the limit.

## Systems worth learning from

| Name | Kind | Lesson | Source |
|---|---|---|---|
| LiveKit Agents | Agent framework, cascaded and realtime | Preemptive generation, false interruptions and resuming, adaptive interruption; no Vietnamese turn detector | docs.livekit.io |
| Pipecat and Smart Turn | Framework and end-of-turn model | Smart Turn v3.2 has Vietnamese, open and small | github.com/pipecat-ai/smart-turn |
| Gemini Live | Realtime speech-to-speech | The main engine; manual detection, asynchronous tools (2.5), proactive audio (3.8) | ai.google.dev [2026-09-15, 2026-10-29] |
| OpenAI Realtime | Realtime speech-to-speech | Semantic VAD with eagerness; design reference, no free tier | developers.openai.com |
| Moshi | Full duplex | Inner monologue; about 200 ms; English only | Défossez et al., arXiv 2410.00037 |
| Qwen3-Omni | Thinker–Talker, open | 234 ms first packet; Apache 2.0; Vietnamese voice unverified | arXiv 2509.17765 |
| Talker–Reasoner | Agent architecture | Fast speech apart from slow reasoning | arXiv 2410.08328 |
| Mem0, Zep/Graphiti | Memory | Dated facts, merged on write | arXiv 2504.19413, 2501.13956 |
| VietASR, PhoWhisper | Vietnamese ASR | Open, measured on Vietnamese | arXiv 2505.21527, 2406.02555 |
| Full-Duplex-Bench, LongMemEval | Benchmarks | Measuring turns and memory | arXiv 2503.04721, 2410.10813 |

## The proposed architecture

The cloud has one turn controller for Gemini Live and the cascaded engine. Gemini Live speaks; addressee detection, the router, slow tools and memory run beside it, Talker–Reasoner style.

A turn:

1. The robot streams audio. The turn controller, recognition and Gemini Live hear it at once.
2. When Smart Turn finds the sentence likely done, the controller waits for addressee detection up to a short threshold (300 ms proposed, tuned by measurement).
3. Not meant for the device: the cloud sends `turn.cancel` and no `activityEnd`, so Gemini does not answer.
4. A familiar command: the router plays the cached answer and sends the MCP command; Gemini need not answer.
5. Otherwise the cloud sends `activityEnd`. Gemini answers at once and calls tools; slow tools run asynchronously while it says a filler.
6. On barge-in the robot stops playing; the cloud stops generating and truncates the history where the robot stopped.
7. After the conversation, `worker` reads the transcript and writes memory and measurements.

Three phases:

1. **Running:** Gemini Live decides the end (A). Addressee detection runs beside it but only labels, for measurement. Path 1 for a few familiar commands. Memory is the profile only.
2. **The cloud in control:** manual detection with Silero and Smart Turn (B). Addressee detection may cancel. The reasoner runs asynchronously.
3. **Deeper:** fact memory (Mem0 or Graphiti style), `memory.search`. Gemini 3.8 Live if proactive audio and asynchronous tools are worth their cost. The cascaded path reuses the turn controller.

## If the cloud only calls APIs

The cloud calls providers' APIs and runs no large model (ADR-0003). Only two blocks are not APIs, and both are small CPU models in the agent's process.

| Block | An API? | Note |
|---|---|---|
| Gemini Live (talker) | Yes | As ADR-0003 |
| Addressee detection | Yes | A small model over an API, such as Gemini Flash-Lite or one on Groq |
| Reasoner, skills | Yes | A stronger model over an API |
| Memory | Yes | pgvector in the PostgreSQL the cloud already runs; embeddings over an API |
| Recognition | Yes, without VietASR and PhoWhisper | Gemini Live's transcript, Soniox, or ADR-0003's Groq and Azure |
| Silero VAD | No, but already chosen | ADR-0003 chose it: an ONNX file of a few MB that LiveKit Agents loads in the process, no GPU |
| Smart Turn v3.2 | No | An 8 MB ONNX file on CPU, under 100 ms; Pipecat runs it locally by default. Cloudflare Workers AI hosts only v2 ($0.000338 a minute), which has no Vietnamese |

- **Smart Turn in the process,** as Silero already is: a library, not model infrastructure, and it keeps option B.
- **APIs only:** stop at A, tune `silenceDurationMs` and end sensitivity. The end rests on silence alone, thinking pauses get cut, and addressee detection cancels only once Gemini is speaking; Gemini 3.8 Live's proactive audio may carry part of it. The cascaded path uses Soniox's endpoint detection instead of Smart Turn.

Phase 1 is APIs only anyway; the choice is due at phase 2, on phase 1's measurements of false ends and extra answers.

Sources: Pipecat's Smart Turn overview (docs.pipecat.ai/server/utilities/smart-turn/smart-turn-overview); Cloudflare Workers AI, smart-turn-v2 (developers.cloudflare.com/workers-ai/models/smart-turn-v2/); Daily's blog on Smart Turn v2 (daily.co/blog/smart-turn-v2-faster-inference-and-13-new-languages-for-voice-ai/).

## Inputs other than voice

Goal: one core (turns, router, models, tools, memory) serves the robot's voice and the app's text chat; only the input and output modules change.

**The boundary is text events.** Every input module turns its channel's signal into user turns in text. The core sees only these events, never whether the channel is a microphone or a keyboard.

| Event | Direction | Holds | Voice | Text chat |
|---|---|---|---|---|
| `session.start` | in | The channel, the device or user, whether it can speak, the device's tools | On `conversation.start` | When the chat opens |
| `user.partial` | in | Interim text | The interim transcript | None |
| `user.turn` | in | Final text, language, confidence, whether meant for the assistant | After Smart Turn and addressee detection | Each message, always meant |
| `user.interrupt` | in | How far the answer was played or shown | The robot's `response.interrupted` | A new message during an answer |
| `assistant.delta`, `assistant.end` | out | The answer's text, piece by piece | Spoken by the module | Shown by the module |
| `action` | out | Expressions, MCP commands | Sent to the robot | Ignored, or shown as a card |

**Gemini Live's exception:** it hears and speaks audio, so for voice the audio goes straight from the module to the responder as a fast lane. The core keeps what matters: the end and the cancelling of a turn pass through `user.turn`, both sides' transcripts enter the history, and tools and memory are the core's. For text, the responder is a text model over an API (such as Gemini Flash), with the same prompt, tools and memory.

**Precedent:** LiveKit Agents takes text on the `lk.chat` topic, a new message interrupts the speech, and a session can be text only with `audio_input=False`, `audio_output=False` (LiveKit, Text and transcriptions). The framework already has a text channel; the design work is keeping the router, tools, memory and history in the core rather than in the voice agent.

**What the robot's Pi 5 (8 GB) can take,** beside its other work:

| Work | On the Pi 5 | Source |
|---|---|---|
| microWakeWord | 1.0% of a core, running | ai-robot ADR-0013, measured 2026-10-28 |
| Silero VAD | 2.8% of a core, running | ai-robot ADR-0013, measured 2026-10-28 |
| ROS 2 | 9 Python nodes, 5.5% to 26% of a core each; about 170 MB a process | ai-robot ADR-0017, measured 2026-10-28 |
| Smart Turn v3.2 | **Not measured.** 94.8 ms a run on a t3.medium, only at pauses, so a small mean load; the Pi 5 likely similar (*estimate*) | Daily's blog on Smart Turn v3 |
| Vietnamese recognition on the robot | Runs all the time while listening, against ROS 2, the camera and navigation; not advised | *estimate* |
| A local LLM | A 7–8B model at 1.5–2 tokens/s; not for conversation | ai-robot ADR-0001 |

**Where Smart Turn runs:** the Pi 5 could likely run it, but the cloud's voice module, on CPU in the agent's process, is the better place:

- voice in the app, if built, needs it too, and one copy in the cloud serves both voice channels;
- ai-robot ADR-0012 already has the cloud decide the end, since it has the text and is upgraded without updating the robot; on the Pi it would need new messages on the cloud link, an ai-platform ADR;
- the Pi would save one network hop, about 30–80 ms, since the audio still goes to the cloud;
- the Pi keeps what must be instant (wake word, VAD, barge-in), and its CPU for seeing, moving and its arms.

The owner chose the cloud's voice module on 2026-12-11; [ADR-0016](../decisions/0016-turns-and-channels.md) records it, with the boundary above.

Sources: LiveKit, Text and transcriptions (docs.livekit.io/agents/build/text/); ai-robot ADR-0001, ADR-0012, ADR-0013, ADR-0017; Daily's blog on Smart Turn v3 (daily.co/blog/announcing-smart-turn-v3-with-cpu-inference-in-just-12ms/).

## Measuring

Most figures here were measured in English or on someone else's machines. The cloud needs its own set before choosing between options; it is also how to judge new papers.

**Data, recorded** through the robot's own XVF3800, in a real home, with and without a television: Vietnamese, mixed with English, pauses to think, corrections; speech to the robot and to others, labelled by hand; real barge-in and "ừ", "vâng" while the robot speaks. A few hundred utterances are enough to compare options.

| Measure | What | First target |
|---|---|---|
| First sound | End of speech to first sound on the robot, p50 and p95 | p50 under 1.5 s (PERF-2) |
| False ends | How often the robot answers before the user finished | Set after the first measurement |
| False barge-in | How often the robot stops for a noise or a backchannel | Set after the first measurement |
| Addressee | F1, misses and extra answers | Against SAS's 0.86 (audio only) |
| Recognition | WER on Vietnamese and on mixed speech | The options on the same set |
| Tools | The right tool and arguments; asking again at the right time | Set after the first measurement |
| Memory | LongMemEval's five abilities, on questions of our own | Set after the first measurement |
| Cost | USD per minute of conversation, per engine | Within ADR-0003's daily budget |

ADR-0003's metering already records latency and cost per turn. Each turn also needs addressee detection's label, the turn controller's decision, and whether the user interrupted, so that phase 1 produces phase 2's data.

**To watch:** new Gemini Live versions (asynchronous tools, proactive audio, prices), Smart Turn and other end-of-turn models with Vietnamese, streaming Vietnamese recognition, full-duplex models with Vietnamese, and new results on Full-Duplex-Bench and LongMemEval.

## References

The repositories: ai-cloud's README, AGENTS.md, [architecture](../architecture.md), [providers](../providers.md), [ADR-0003](../decisions/0003-conversation-pipeline.md), the dev log of 2026-12; ai-platform's cloud link 3.10, requirements PERF-1 to PERF-5, ADR-0002; ai-robot's ADR-0001, ADR-0011, ADR-0012, ADR-0013, ADR-0017, ADR-0018.

Papers:

- Christakopoulou, Mourad, Matarić. Agents Thinking Fast and Slow: A Talker-Reasoner Architecture. https://arxiv.org/abs/2410.08328
- Défossez et al. Moshi: a speech-text foundation model for real-time dialogue. https://arxiv.org/abs/2410.00037
- Qwen team. Qwen3-Omni Technical Report. https://arxiv.org/abs/2509.17765
- Lin et al. Full-Duplex-Bench. https://arxiv.org/abs/2503.04721
- Salesforce. A tutorial on building realtime voice agents. https://arxiv.org/abs/2603.05413
- Inoue et al. Multilingual Turn-taking Prediction Using Voice Activity Projection. https://arxiv.org/abs/2403.06487
- Le, Nguyen, Nguyen. PhoWhisper. https://arxiv.org/abs/2406.02555
- Zhuo et al. VietASR. https://arxiv.org/abs/2505.21527
- SAS: device-directed speech with interaction history. https://arxiv.org/abs/2604.08412
- Apple. Modality dropout for device-directed speech detection. https://arxiv.org/abs/2310.15261
- Ong et al. RouteLLM. https://arxiv.org/abs/2406.18665
- Chen, Zaharia, Zou. FrugalGPT. https://arxiv.org/abs/2305.05176
- Packer et al. MemGPT. https://arxiv.org/abs/2310.08560
- Mem0. https://arxiv.org/abs/2504.19413
- Wu et al. LongMemEval. https://arxiv.org/abs/2410.10813
- Zep: a temporal knowledge graph for agent memory. https://arxiv.org/abs/2501.13956

Documentation:

- Gemini Live API, capabilities [2026-10-29]. https://ai.google.dev/gemini-api/docs/live-api/capabilities
- Gemini Live API, tools [2026-09-15]. https://ai.google.dev/gemini-api/docs/live-tools
- Gemini Live API, sessions [2026-09-15]. https://ai.google.dev/gemini-api/docs/live-session
- LiveKit, turn detector. https://docs.livekit.io/agents/logic/turns/turn-detector
- LiveKit, turns and interruptions. https://docs.livekit.io/agents/logic/turns/tuning
- LiveKit, text and transcriptions. https://docs.livekit.io/agents/build/text/
- Pipecat, Smart Turn. https://github.com/pipecat-ai/smart-turn
- OpenAI Realtime, VAD. https://developers.openai.com/api/docs/guides/realtime-vad
- Soniox. https://soniox.com

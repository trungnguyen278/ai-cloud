# 0035 — The assistant acts on its device: what it offers is kept, a gate says what the model gets, and one generic call carries it

- **Status:** Proposed. Technical decisions delegated to the assistant by the coordinator's brief on the assistant's acts (2027-01-01), within [ADR-0001](0001-architecture.md), [ADR-0003](0003-conversation-pipeline.md), decision 3, and [ADR-0033](0033-the-cloud-s-own-engine-over-gemini-live.md).
- **Date:** 2027-01-01
- **Amends:** [0002](0002-stack.md), decision 3: the cloud speaks MCP to a device with a few messages of its own, not through MCP's SDK. [0032](0032-the-agent-process.md), decision 6: an agent uses Redis, for these calls alone.

## Context

- **A person says "show the clock", "make a sad face", "open the settings"** (in Vietnamese), and the robot only talks: the engine's one tool is the goodbye (ADR-0033, decision 5). What is missing is between the two: the robot offers its tools on the cloud link, and the cloud never asked for them.
- **The cloud link settles the way.** The device is an MCP server on its control channel, at MCP's revision 2026-07-28. It **MUST** say when its catalogue changes, and the cloud **MUST** read it again (EXT-4); one generic call reaches any capability (EXT-2); the model **SHOULD** get name, description and schema unchanged (EXT-10). Each tool has a safety class: `informational`, `system`, `privacy` or `physical`. What an owner switched off is not in the catalogue, and a call of it is refused as an unknown tool.
- **What the robot offers today** (ai-robot 0de2d01): `screen.set_mood`, `screen.show_expression`, `screen.show_scene` and `settings.open`, all `informational`, and none of `system`. The catalogue is 5,865 characters of JSON, 4,696 of them what a model gets. The robot gives up on a call of its own after 10 seconds. Its answers say what is so, such as that a more important scene may hide this one.
- **The agent is another process than the one that holds the device's session,** often on another replica, and it holds no connection while nothing happens (ADR-0032, decision 6).
- **Gemini Live,** on `gemini-4-live` (Google, Tool use and Session management):
  - a function is `NON_BLOCKING` by default: the model goes on, and the answer comes with a `scheduling`, `SILENT` ("only add the result to the conversation context"), `WHEN_IDLE` or `INTERRUPT`;
  - the declarations are part of the preamble, charged on every turn. They can be replaced within a session (`contextUpdate`), "only when needed";
  - past some 20 to 30 tools, Google advises retrieval in place of declaring them all.
- **Prior art:**
  - **Home Assistant's LLM API** gives a model the entities that the person exposed, and "no administrative tasks can be performed". A tool that fails returns a result with `error` set, in words for the model.
  - **LiveKit Agents' tools over MCP** filter by name (`allowed_tools`), keep the list until it is said to have changed, give up after a timeout, and hand the model the words of an error.
  - **Reachy Mini's conversation app** gives the model tools for the body and the face, such as `play_emotion`, "Play a recorded emotion clip".
  - **MCP itself:** clients "MUST consider tool annotations to be untrusted unless they come from trusted servers", and should set timeouts and keep a log.

## Decision

1. **`devices` reads each device's catalogue and keeps it in PostgreSQL,** with the device's registration, so a conversation has it from its first turn, and waits for nothing.
   - **When:** as each connection of a device opens, and after each `list_changed`. The session asks to hear of changes before it asks for the catalogue, so none falls between the two; one that resumes ends the subscription it may hold first. One read at a time, given up after `device_answer_timeout`: a device that says "changed" without end is read no faster than it answers.
   - **What was kept stays** if a read fails, or answers with an error. It is written only when it differs, and goes with the device.
   - **A conversation takes the catalogue as it is when it begins.** What changes meanwhile changes its next one. A tool switched off meanwhile is refused by the device, whose word is the last on what may run, and the person is told so; one switched on is there the next time that they speak to it.
   - **A device that offers nothing,** or never answers, has conversations without tools.
   - `[devices.link] capabilities = 0` stops the asking. What a model gets is the gate's to say (decision 3): with no class, it gets nothing, whatever was kept.
2. **One generic call, from the agent to the device's session.** `conversation` has a port for it, `Capabilities`, which the process fills with `devices`' api: a name, arguments, an answer, and no type for any tool. The call goes the way that a request to a device goes already, over Redis, to the replica that holds its session, which sends the `tools/call` and hands back the answer.
   - **12 seconds** at most: the robot's own 10, and the way there and back. Four at once, and 200 in a conversation, so that a model that loops stops. An answer of up to 4,096 characters is given as it came, and a longer one is a failure, since half a JSON is none.
   - **Never sent twice:** nobody knows whether a call that was not answered ran.
   - **The device's link drops:** the call waits on, since a session that resumes in time brings its answer, and fails once its time is up; it fails at once when no session is there. A session that resumes sends again what the device did not receive, as the link has it; a `tools/call` among it is followed by its cancel, since nobody waits for it.
   - **The person speaks over the answer:** the call goes on. They cut the voice, not the face that they asked for. When the model itself withdraws a call, its cancel goes to the device.
   - **The conversation ends:** each call under way is cancelled with MCP's `notifications/cancelled`, and the end waits for none.
   - **Redis is away, or anything else fails:** the call fails, in words, and the conversation goes on.
   - **MCP in a few messages of the cloud's own.** A session of MCP's SDK lives on one connection, in one process. The cloud link's sessions are numbered, sent again after a reconnect, and outlive their connections, and a call comes from another process than the one that holds it. What is left is four messages: `subscriptions/listen`, `tools/list`, `tools/call` and `notifications/cancelled`.
3. **The model gets what a gate lets through,** `[conversation.capabilities]`, each definition unchanged:
   - `classes`, the safety classes that it gets whole: `informational`, and it alone;
   - `names`, the capabilities of `system` that it gets, one by one. None to start, since no device offers one. The rule for adding one is that **a person asks for it aloud, and can undo it aloud**: the volume, yes; an update, a reset, a restart or a removal, never;
   - a configuration that names `privacy` or `physical`, or `system` as a class, is refused as the process starts. They need a person's confirmation, which is a decision of its own.
   - The gate is asked again at each call: the model calls what it was given, and nothing else.
4. **What a device says is data, and has a bound.**
   - **Kept:** the first 64 definitions, each up to 8,192 characters of JSON, with a name that MCP allows, once each, a description, an object's schema and a safety class. The rest is left out, and the log says how many.
   - **Given to the model:** 16,384 characters of declarations in all, in the catalogue's order; what does not fit is left out, whole, and logged.
   - **Where:** in the declarations and in the answers of calls, never in the instructions, and never in the log.
   - **What a lying device reaches at most** is the model of its own conversations. It can make it talk nonsense, call the device's own tools, or end the conversation, and it can waste tokens within the day's budget ([ADR-0034](0034-metering-and-the-daily-budget.md)). A device can do as much today with what its microphone sends. The device that a call goes to comes from the conversation's row, never from the model. A class that it misstates harms itself alone: the gate guards people from a model's mistakes, not from their own device. **The cloud's skills will change that,** such as a memory, or a message to someone: each must then hold for a model that a device's words may steer.
5. **The person sees a face, and hears a fact.** Calls are `NON_BLOCKING`, so the robot talks as it acts. How the answer comes back:
   - **done:** `SILENT`. The screen shows it, and the model knows it for later;
   - **done, by a tool that says it only reads** (`readOnlyHint: true` in its annotations): `WHEN_IDLE`, since its answer is what was asked for. An annotation that lies costs a sentence too many or too few;
   - **refused, failed, late, or no longer there:** `WHEN_IDLE`, as `{"error": …}`. The words are the device's own where it gave some, and otherwise the cloud's, a sentence in the configuration for each case. The instructions ask the model to say plainly that it could not do it, and never to claim what it was not told is done.
   - **The assistant's own mood** goes by the same tool, which the model calls unasked. The instructions ask for it as the mood of the talk changes, and not at each sentence.
   - The goodbye stays `BLOCKING` (ADR-0033, decision 5).
6. **Tools cost some 1,200 to 1,350 tokens a turn** for the robot's four, by 3.5 to 4 characters a token: about $0.001 of text, so $0.006 in a conversation of six turns, a tenth of what it costs. Google counts them in each turn's prompt, and so does the metering. Only its estimate of a turn that Google does not count knows nothing of them: it begins with the instructions and the declarations both.

**In three parts:** what a device offers, read and kept (decision 1, and 4's first bound); the call, its port and the gate (2, 3); Gemini's declarations, answers and estimate (4 to 6).

## Alternatives considered

| Alternative | Why not |
|---|---|
| To ask the device for its catalogue as a conversation begins | Its first turn would wait for the device, or go without tools. LiveKit Agents keeps the list for the same reason. |
| The catalogue in Redis | A restart of Redis would leave every connected device without tools until it reconnects or changes. PostgreSQL is the source of truth (ADR-0001, decision 5). |
| To change the tools within a conversation, by `contextUpdate` | It renews the preamble, and someone must tell a process that holds no connection. A catalogue changes when an owner switches a class, or a robot updates, and a conversation lasts some minutes. To revisit for a device whose tools change by what it does. |
| MCP's Python SDK over the relay (ADR-0002, decision 3) | See decision 2: its session would have to cross processes and reconnects, to save four messages. |
| A tool of the cloud's own for each act, such as `show_clock` | EXT-2. Each new device, and each new scene, would need a release of the cloud. |
| A call by HTTP to the api, or PostgreSQL's `NOTIFY` | The first needs an internal address for each replica, and a credential; the second takes less than 8,000 bytes a message, and a connection held to listen. The relay over Redis is there, and is tested. |
| To let the model have every class, and trust its instructions | Instructions are not a guard. Home Assistant draws the same line with exposed entities. |
| `BLOCKING` calls, the answer waited for | The robot would fall silent for each change of its face. |
| Every answer told (`WHEN_IDLE`, Google's default) | "I have now changed my face", after each mood. |
| Retrieval of tools, or a small model that chooses them | The robot offers four. Google advises it past some 20 to 30. |

## Consequences

- Positive: a new capability of a device reaches the model by an update of that device alone.
- Positive: the catalogue is there for what else needs it, such as the app.
- Negative / accepted trade-offs:
  - **A call sent just before its caller goes may still run,** if the cancel crosses it. A face that changes late harms nobody. It must be settled before any `physical` capability is allowed.
  - Each connection of a device costs two messages more, or three as a session resumes, and a catalogue read.
  - The agent's process gets Redis's address, a secret that it did not hold.
- **What only the real model can tell,** for the live test's tool to play (`tools/live_test`): the clock, a sad face, the settings, and something that the robot cannot do. It should show whether:
  - Google takes the robot's schemas and names as they are. `screen.show_scene` has `allOf`, `if` and `then`, and Google says that it supports only a part of what a schema may say; its reference allows dots in a declaration's name, and not in a call's;
  - a `SILENT` answer stays silent, and a failure is told, in Vietnamese, without being claimed as done;
  - the mood changes as the talk does, and not at each sentence;
  - a turn with tools costs what decision 6 says.

  If Google refuses a schema, that one tool is left out and logged: a translation would break EXT-10, and be a decision of its own.
- Follow-up: the owner's confirmation, before `privacy` and `physical`; the cloud's own skills, in the same list of tools.

## References

Read 2027-01-01, unless dated otherwise.

- ai-platform, the cloud link 3.19: [README](../../platform/protocols/cloud/README.md), Capabilities: MCP; [requirements](../../platform/protocols/cloud/requirements.md), EXT-2, EXT-4, EXT-10.
- ai-robot at 0de2d01: the catalogue that its modules offer.
- Model Context Protocol, specification 2026-07-28: Tools; Cancellation; Subscriptions (modelcontextprotocol.io).
- Google, Gemini API: Live API, Tool use ("Asynchronous function calling"); Session management ("Mid-session instruction and tool updates"); Capabilities; API reference, `FunctionDeclaration`, `FunctionResponse` (aistudio.google.com/docs).
- Home Assistant, developer docs: LLM API (developers.home-assistant.io/docs/core/llm).
- LiveKit Agents, `livekit/agents/llm/mcp.py` (github.com/livekit/agents).
- PostgreSQL 19, docs: NOTIFY (postgresql.org/docs/current).
- Pollen Robotics, `reachy_mini_conversation_app`, README (github.com/pollen-robotics), read 2026-12-31.

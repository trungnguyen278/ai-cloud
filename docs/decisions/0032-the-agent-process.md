# 0032 — The agent process: a server of LiveKit Agents, one process for each conversation, an engine behind a port, and an update that waits for the conversations

- **Status:** Proposed. Technical decisions delegated to the assistant by the coordinator's brief on the agent process (2026-12-30), within [ADR-0003](0003-conversation-pipeline.md), [ADR-0004](0004-hosting.md), [ADR-0017](0017-voice-models.md) and [ADR-0031](0031-conversations.md), and ai-platform's [ADR-0026](https://github.com/trungnguyen278/ai-platform/blob/main/docs/decisions/0026-voice-conversations-across-the-sides.md).
- **Date:** 2026-12-30
- **Amended by:** [0035](0035-the-assistant-acts-on-its-device.md), 2027-01-01: an agent uses Redis, for the calls to its device's capabilities alone (decision 6).

## Context

- **ADR-0031** makes a row and a room for each conversation, and has LiveKit dispatch the agent `[conversation] agent_name` to it. No agent registers yet: each device gives its conversation up, as no agent joins it.
- **ADR-0003** chose LiveKit Agents, ADR-0017 the engine, Gemini Live, and ai-platform's ADR-0026 how the agent tells the device of its turns. What is left is the process: what runs in it, where, how many conversations it holds, and how it is replaced while people talk.
- **LiveKit Agents' server** connects out to LiveKit by WebSocket, registers, and is offered jobs, one for each dispatch; it runs each in a process of its own, with some that wait ready (`livekit-agents` 1.9.7, `worker.py`, `ipc/proc_pool.py`, read 2026-12-29).
- **Its guidance for hosting it oneself** (docs.livekit.io, Self-hosted deployments, read 2026-12-30):
  - "LiveKit recommends 4 cores and 8GB per agent server as a starting rule for most voice AI apps. This agent server can handle 10-25 concurrent jobs"; 30 agents in its load test, on such a machine, peaked at about 3.8 cores and 2.8 GB, or 0.13 of a core and 93 MB each;
  - "Agent servers stop accepting jobs upon SIGINT or SIGTERM. Any job still running … continues to run to completion", for which "voice AI apps might require a 10+ minute grace period";
  - `load_fnc` and `load_threshold` say when a server is full.
- **LiveKit's server has a threshold of its own:** it offers no job to a server of agents whose load is `[agents] target_load` or more, 0.7 by default, whatever that server's own threshold (`JobRequestAffinity`, `pkg/service/agenthandler.go`; `selectServerUntil`, psrpc's `pkg/client/rpc.go`; read 2026-12-30). Its open-source server does not offer again a job that no server takes; LiveKit Cloud's keeps offering it: "Dispatch has no timeout" (docs.livekit.io, Agent dispatch, read 2026-12-30).
- **A conversation lasts** `longest` at most, 15 minutes as a starting point (the cloud link, Ending), which the device keeps.
- **The device learns of the end** of a conversation by `conversation.end`, on its control channel. LiveKit disconnects it when the room is deleted, and it takes its media for lost if the end has not come (ai-robot 2547d25, read 2026-12-29).

## Decision

1. **A role of the cloud's one image, `ai-cloud agent`,** beside `api` and `worker`. It alone loads LiveKit's real-time library, whose native code takes memory and time that the others have no use for: the conversation module offers it `agent.py`, beside the `api.py` that the other processes call, and the import contracts and a test keep the library there.
2. **It runs LiveKit Agents' server, and not its `AgentSession`.** The server gives what a fleet needs: registration, the offers, a process for each conversation, its memory's bound, the draining. `AgentSession` holds turns of its own, which it says in messages of its own; the cloud link's turns are ADR-0026's, which a pure state machine, `Turns`, makes of what the engine hears and says. The agent sends them on the topic `conversation`, takes the device's microphone alone, and what the device heard before it came.
   - **Nothing of a conversation goes to LiveKit Cloud from it.** A project with "Agent observability" asks LiveKit Agents to send each conversation's sound, log and transcript, and LiveKit Agents does, for an agent that has not said otherwise (`job.py`, 1.9.7). The agent refuses all of it before anything else, whatever the project says, and `deploy/README.md` has the owner turn it off there too.
   - It registers under `[conversation] agent_name`, and does not start without a name, nor where LiveKit Agents' environment variable would give it another (ADR-0031, Consequences).
3. **The engine is a port,** `Engine`: it hears samples, and tells of speech, words, voice, and the ends of each. `[conversation] engine` names it: `gemini`, Gemini Live (ADR-0033), or `echo`, which says back what it hears, with no key and no network. Development, the tests and the deployment's CI run the echo, and so does a deployment that has no key.
   - **An engine that hangs ends its conversation:** each stop, drop and close has `engine_timeout`. The end is written before the engine is closed.
4. **Every conversation that the agent leaves has an end, and one agent.** LiveKit starts a job again whose process crashed, by default (`JRP_ON_FAILURE`, `livekit_agent_dispatch.proto`): the cloud asks it not to (`JRP_NEVER`), as the device was told of the loss, and a second agent would speak in the room of a conversation that ended. It decides `user`, on a goodbye, `done`, as nothing was meant for the device, and `limit_reached`; whatever else takes it out of a conversation ends it `error`. Each is ADR-0031's one conditional `UPDATE`, so the device's own end, if it came first, stands, and one end is recorded.
5. **A room closes once its device left it,** or `leave_timeout`, 2 seconds, after its conversation's end: the device has heard of the end by then, and does not take the room's closing for a loss.
   - The worker does it after each end. Checking the device's session, by which the end reaches it, is a consumer of its own, `conversation.session_checks`, and closing the room another, `conversation.room_closings`: a wait for one device then holds back no other's end.
   - The agent does it, without joining, for a room whose conversation ended before it came. A room whose conversation the cloud does not hold, it closes at once. LiveKit made each after its opening gave it up, and would keep it for its `empty_timeout`, 5 minutes.
6. **It holds no database connection while a conversation runs.** It reads the row as it begins, writes what each turn took of the model ([ADR-0034](0034-metering-and-the-daily-budget.md), decision 5) and writes the end, each over a connection that it closes after: each conversation has its own process, so each would hold one of its own for minutes. It uses no Redis: the end's event goes through the outbox.
7. **It runs beside the rest,** in `deploy/`, in a profile that is on once the deployment names a LiveKit server. It needs no port: LiveKit reaches it over the connection that it opened.
   - **It grows by copies:** each takes `[agent] max_conversations`, 10, the low end of LiveKit's 10 to 25, and LiveKit shares the conversations among them, on one machine or many. Its load is that count, and not the machine's CPU, LiveKit Agents' default: the api and the stores share the machine, and their work says nothing of what the agent can take. The count is scaled so that the last conversation reaches LiveKit's 0.7: as a plain share, the eighth of ten would never have been offered.
   - **Four processes wait ready** (`idle_processes`), the most that LiveKit Agents has by default. While the agent holds none, it takes each conversation that begins for a fourth of all that it can hold, until it counts one: a fifth in the same moment finds no agent.
   - **LiveKit Agents' own models are not loaded:** each of its servers preloads one for a voice and one for the end of a turn, about 400 MiB, which only `AgentSession` uses.
   - **Its check** is LiveKit Agents' own, asked on the container's loopback: `200` while it is registered.
   - **LiveKit's own hosting of agents** (LiveKit Cloud's deployments) is not used: it would hold the database's address and the models' keys, and reach a database at home from outside.
8. **An update waits for the conversations.** `docker compose stop agent` comes first, while the api and the worker still serve: the agent takes no conversation more, and stops as its last one ends, `drain_timeout`, 16 minutes, at the longest, which is more than `longest`. Past it, or told to stop a second time, it has those left end `error`: LiveKit Agents gives each 15 seconds more, then cancels it. `stop_timeout`, 50 seconds in all, holds those and what it then does one after the other: it keeps its end and what its models took last, each within `write_timeout`, 10 seconds, though PostgreSQL answers nothing, and lets go of its model in between, within `engine_timeout` (amended 2026-12-31: it was 20, and each write was bounded by 10 seconds to connect and 30 a statement, so that Docker could kill the process before it logged what was lost). The container's `stop_grace_period` is longer than both, so that Docker kills none.
9. **Its container has limits:** memory for ten conversations, the processes that wait, and one conversation that leaks up to its own bound, `conversation_memory`, which ends it alone; 2 CPUs; and a number of processes and threads.

## What one conversation costs

Measured on 2026-12-30 on a runner of GitHub's with 4 cores (Ubuntu), four processes waiting, for 25 seconds in the middle of each number of conversations. In each room a device spoke 3 seconds, then was silent for 4, again and again. The model was the tests' own Live API on the same machine, over TLS, which answered each speech with 3 seconds of voice. The memory is Linux's PSS, which counts what processes share once.

| Conversations | Processes | Threads | `echo` | Gemini, `automatic` | Gemini, `manual` |
|---|---|---|---|---|---|
| 0 | 7 | 30 | 503 MiB, 0.02 core | 492 MiB, 0.02 core | 491 MiB, 0.02 core |
| 1 | 8 | 49 | 537 MiB, 0.05 core | 540 MiB, 0.06 core | 541 MiB, 0.06 core |
| 5 | 12 | 125 | 665 MiB, 0.17 core | 714 MiB, 0.22 core | 715 MiB, 0.23 core |
| 10 | 14 | 205 | 787 MiB, 0.33 core | 889 MiB, 0.42 core | 897 MiB, 0.51 core |

So the server takes about 500 MiB with those that wait, and ten conversations with a model add about 41 MiB and 0.05 core each. LiveKit's own load test, of 30 conversations with a model's plugins, peaked at about 2.8 GB and 3.8 cores (docs.livekit.io, Self-hosted deployments, read 2026-12-30): 93 MB and 0.13 core each.

The limits count LiveKit's larger figures, since this is the first minute of conversations that can last a quarter of an hour (`longest`). Ten of 95 MiB, 500 MiB for the rest and 500 MiB for one that leaks make 1,950 MiB, so the container has 2 GiB; ten of 0.13 core make 1.3, so it has 2 CPUs; and 1,000 processes and threads are over four times what ten take.

## Alternatives considered

| Alternative | Why not |
|---|---|
| `AgentSession`, with a plugin for each model | Its turns are LiveKit's, and its messages another protocol than the cloud link's, whose turns close by rules of their own (ADR-0026, decision 1). The adapter from one to the other would hold as much as `Turns`, and depend on what LiveKit changes. Gemini's plugin is weighed again with the engine, behind the port. |
| The agent in the `api` or in the `worker` | A conversation's sound has a deadline every few milliseconds: another conversation, or a request, would stall it. An update of the api would cut every conversation. |
| All of a server's conversations in one process, in threads (`JobExecutorType.THREAD`) | Less memory for each, but one that crashes, leaks or holds Python's lock takes the others with it. |
| Agents on LiveKit Cloud | Decision 7. |
| A new agent beside the old one, and no wait | Compose replaces a container in its place. Two at once fit an update without a migration, which the operator can do with `--scale`; the others stop the api too. |
| Close the room as the conversation ends | The device takes a room that closes before its end came for a loss, and says so to the person. |

## Consequences

- Positive: a device's conversation is answered from its wake word to its end, with no key, in development, in the tests and in the deployment's CI. The model comes behind a port, and changes no turn, no end and no deployment.
- Positive: a conversation that crashes, or leaks, ends alone; an update cuts none.
- Negative / accepted trade-offs: while an update waits, no agent takes a new conversation: its device gives it up by itself. A home's own cloud, updated when its owner likes, can take that.
- Negative / accepted trade-offs: past ten conversations at once, the eleventh finds no agent, until another copy runs.
- Negative / accepted trade-offs: a room whose device left without a word keeps its agent until LiveKit closes it, 20 seconds later (`departure_timeout`), as the device may come back.
- Follow-up: none left. What the models take is metered against a daily budget by [ADR-0034](0034-metering-and-the-daily-budget.md).

## References

- docs.livekit.io, Self-hosted deployments (deploy/custom/deployments), Agent dispatch, and Agent server, through context7 `/websites/livekit_io`, read 2026-12-29 and 2026-12-30.
- livekit/agents, `livekit-agents` 1.9.7 (2026-12-22): `worker.py`, `ipc/proc_pool.py`, `ipc/job_proc_lazy_main.py`, `ipc/log_queue.py`, `voice/room_io/`; livekit/python-sdks, `livekit` 1.3.0; livekit/livekit v1.14.1, `pkg/rtc/room.go` (`CloseIfEmpty`); read 2026-12-29.
- Pinned `platform/protocols/cloud/README.md`: Conversations (Turns and responses, The room, Ending); ai-platform's ADR-0026; read 2026-12-29.
- ai-robot origin/main 2547d25, `software/src/ai_robot/adapters/websocket/room.py`, read 2026-12-29.

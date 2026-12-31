# 0034 — What the conversations take of their models, and the day's budget in dollars that every process shares

- **Status:** Proposed. Technical decisions delegated to the assistant by the coordinator's brief on the metering (2026-12-30), within [ADR-0003](0003-conversation-pipeline.md), decision 3, [ADR-0017](0017-voice-models.md), decision 7, [ADR-0031](0031-conversations.md), decision 1, and [ADR-0032](0032-the-agent-process.md), decision 6.
- **Date:** 2026-12-30

## Context

- **ADR-0003 asks for the metering:** "every call records its provider and its units (seconds, tokens, characters)", and phase one has one daily budget for the whole cloud. The cloud link has the words for its end: the error `limit_reached`, "A budget or a quota is spent. `retry_after` may say when to try again", and the same reason for a conversation under way.
- **Each conversation has a process of its own** (ADR-0032), and the api opens them in others. They share PostgreSQL alone.
- **What Gemini Live costs is what its session holds.** Google "charges you per turn for all tokens present in the session context window", since "past tokens are re-processed and accounted for in each new turn" (Best practices, Pricing and billing). So the same minute costs more, the later it comes.
- **How Google counts it.** Each server message may carry `usageMetadata`. The reference gives its fields, by modality, and does not say whether two of them add up. Google's staff do, on its forum: "The `turnComplete` message carries the final token count for each turn, and there is no way to look up token counts if a turn drops or times out before `turnComplete`" (188765, 2026-10-26); the input is the sum of `promptTokensDetails` at each modality's rate, the output that of `responseTokensDetails`, with the thoughts at the text's (202430, 2026-12-04). Recordings agree: 110 counts for 110 `turnComplete`, each in the same message, those of interrupted turns included, and a prompt that grows from turn to turn (kwindla/aiewf-eval, 2026-08). So a turn that never comes to its `turnComplete` is never counted, and each goodbye is one: its tool is `BLOCKING`, and is not answered ([ADR-0033](0033-the-cloud-s-own-engine-over-gemini-live.md), decision 5).
- **The prices,** for a million tokens (Gemini Developer API pricing, the paid tier's Standard): for `gemini-4-live`, $0.75 of text and $3.00 of sound heard, $4.50 of text and thoughts and $12.00 of sound said; for `gemini-transcribe-live-1`, $2.50 of sound heard and $15.00 of text. A second of sound is about 25 tokens. On the free tier nothing is charged, and the limits are by the minute.

## Decision

1. **Each turn is counted once, by the last count that came before its `turnComplete` or with it.** The turns of a session add up. A turn that the person spoke over, or one of an answer in several, ends with a `turnComplete` too.
   - **The turn that a conversation ends in is stopped, for its count:** a goodbye's, and that of an answer or a speech that the device cuts. As the engine closes, it tells the model to stop, as it does for an answer that the person interrupts, and waits for that `turnComplete`, `count_timeout`, half a second, at most. That count is taken for all that was under way. Nobody waits for it: the conversation's end is written before. In what others recorded of `gemini-3.8-live`, a client's message after such a call of a tool brought the turn's end and its count within 0.31 seconds, 15 times of 15 (chrislazar25/stopbench, 2026-10).
   - **A turn that Google still does not count is estimated, too much rather than too little:** one that does not end in that half second, one whose session is lost, and one whose `turnComplete` has no count. It is held to have been given what the last turn was, that one's answer, and all the sound since, silences too, at 25 tokens a second; and to have given the voice that came of it, heard or not, with as many thoughts as the last. A speech that was not answered yet is a turn, too. But one that the person goes on over before the model's first word is not: Google may end it with nothing (ADR-0033, Context), and their next turn is given all that it was. What Google did count of a turn before its session was lost is taken as it is.
   - **Gemini Transcribe Live is not estimated,** the ears of the manual mode, which is not the one shipped. Its pages do not say whether it tells what it takes. If it does not, no total has it: the manual mode is not for a paid key before the live test has shown that it does.
   - **The kinds** are the text, the sound and the rest of what the model was given, the same of what it said, and its thoughts. What tools give the model is given to it; what Google breaks down no further is "the rest", at the dearer price. What it kept from before (`cachedContentTokenCount`) is in the prompt already, and has no price of its own here.
   - The words that Google writes down are charged as text, and in none of its counts. At four tokens for a second of speech, they are a hundredth of what a conversation costs.
2. **A day's use is the whole cloud's:** `conversation.model_use` has a row for each day, provider, model and kind, with the units and what they cost at the prices as they were. What was estimated is in rows of its own, `estimated`: the day spends both, and the rest can be held against Google's figures. It names no conversation, home, device or person, and holds nothing that was said, so it stays as a home or a device goes (PRIV-4). It is some 28 rows a day at most, and is kept.
3. **The budget is in US dollars, at the providers' list prices,** `[conversation.budget]` and `[conversation.prices]`. The same budget then holds for the free tier, where it is a rehearsal, and for a paid key: `daily` is all that changes. A model without a price is refused as the process starts.
   - **`daily` is 5.** With a turn every 20 seconds, half of it the answer, and a goodbye that is charged its context once more, a conversation of 2 minutes costs $0.06, and one of 15, the longest, $1.74: some 85 of the first a day, or nearly three of the second. Whoever pays chooses it, before the key is a paid one.
   - **A day begins at midnight in `zone`, `America/Los_Angeles`,** as Google's own do: its quotas "reset at midnight Pacific time", and so does the day in its bills. The figures can then be held against Google's.
   - **What a session holds is bound:** past `context_trigger`, 25,000 tokens, it forgets the oldest down to `context_target`, 8,000. They are Google's own example of a bound on the cost. A quarter of an hour of sound is 22,500, so a conversation seldom meets it. One that does goes on, and its model knows only about the last five minutes of it; the instructions always stay.
4. **Each conversation under way holds what one turn may take,** `hold`, $0.10: all that a session can hold, as sound, and 80 seconds of voice.
   - **One opens** when what the day took, what those under way hold and its own hold are within `daily`. Otherwise its device hears `limit_reached`, with `retry_after`, the seconds to the next day, if the day has no room for even one (86,400 at most, the link's longest, though one day a year has 25 hours); and without it if those under way have what is left, since any end may give it back.
   - **One under way ends `limit_reached`** as soon as what the day took and what all of them hold are over `daily`. Its answer is said to its end first, since it is paid for. A person who is speaking by then is cut, with no word of why: the robot's face alone tells them.
   - **So a day takes no more than `daily`,** however many conversations there are, in however many processes, while each turn takes no more than `hold`, but for what [Consequences](#consequences) names: the turn that a conversation ends in, and what is lost with a process or while PostgreSQL is away. The most at once are `daily / hold`, 50.
   - **No table of holds:** a conversation's row is its hold, from the transaction that opens it to the one that ends it. The orphans sweep, which ends the conversation of a process that died, within a minute or so, gives its hold back.
   - **One at a time:** an opening, and each count, hold the budget (`pg_advisory_xact_lock`) for a transaction of a few statements, before they hold any conversation.
5. **Each turn is written as it ends, so a crash loses the turn under way:** $0.10 of each conversation that the process held, at most. When PostgreSQL does not answer, the count waits for the next, or for the conversation's end; past a `hold` of them, the conversation ends `error`, so that what is spent unseen has a bound (Consequences). What cannot be written even then goes to the log, as `lost`, within `write_timeout`, twice, and `engine_timeout` of its conversation's end, which an agent that is told to stop has the time for (ADR-0032, decision 8), unless the process is killed first. It is in no total, and nothing adds it later: it tells the operator how much more the day took. A `COMMIT` whose answer is lost can count a turn twice, and never misses one.
6. **The operator reads the day in two places:**
   - **the log:** `the day's use of the models` at the end of each conversation that took something, with the day, what it took, what is left, `daily` and how many are under way; and a warning when a conversation is refused, or ends, for the budget;
   - **the agent's check,** `ai-cloud health agent`, which Docker runs and `docker inspect` shows: the same, and each model's units by kind, the estimates apart. What is left can be more than nothing while every opening is refused, since each needs a `hold`. A check that cannot read them says so, and passes: the agent works.

## Alternatives considered

| Alternative | Why not |
|---|---|
| A budget in tokens, in turns or in minutes | Sound said costs 16 times what text heard does, and the last minute of a conversation many times its first. None of them holds a paid key to a sum. |
| Google's own spend caps | By the month, "experimental", and some 10 minutes late (Billing, read 2026-12-30). A second guard for a paid key, not this one. |
| To add up every count | A turn's counts each hold the ones before. LiveKit's plugin does it (`livekit-plugins-google` 1.9.7); Pipecat counts the one that comes with `turnComplete`, as here. |
| To leave out what Google does not count | Each goodbye is charged its whole context once more: a fifth of a conversation of two minutes, by the sums of decision 3. The budget cannot end what it does not see, such as a device that breaks off each of its conversations in the middle of an answer. |
| To answer the goodbye's call, or to make its tool `NON_BLOCKING`, for its turn to end by itself | The model would take the answer, and speak on, for nobody; `BLOCKING` keeps it from speaking over the call (ADR-0033, decision 5). |
| To count by the length of the sound alone | It misses what each turn is charged again. It is what is left if the transcriber's sessions turn out to tell nothing (below). |
| To check the budget after each turn, with no hold | Each conversation under way could go one turn over, and an opening could start what the day has no room for. LiteLLM holds the estimate of each call before it is made for the same reason ("Budget reservation"). |
| Leases with a time to renew them, as Doorman's | The conversation's row and its sweep are a lease already. A second one can disagree with the first. |
| Counters in Redis, as LiteLLM's | The agent uses no Redis (ADR-0032, decision 6), and a day's total that a restart can lose is no budget. |
| The use on the conversation's row | It goes with its home (ADR-0031, decision 1), and the day's total would go with it. |
| To end the conversation at once, in its answer | The answer is paid for, and the person would hear it break off. |
| The day of the owner's home, or UTC's | Neither is the day of Google's quotas or of its bill. A home's day comes with the budgets of each home. |

## Consequences

- Positive: a paid key can come by configuration alone, with a day's cost bounded before it does.
- Positive: nothing about anyone is kept to count what they took, and a home's removal changes no total.
- Negative / accepted trade-offs, **what can take a day over `daily`:**
  - **the turn that a conversation ends in:** its hold goes back as the end is written, a moment before that turn is counted. The day sees the turn then, and goes over by it at most, for each conversation that ends as the budget does: $5.10 of $5 with one robot;
  - **a turn that takes more than `hold`,** by what it takes more: an answer longer than 80 seconds at the end of a long conversation, or an estimate of such a turn;
  - **a process that dies,** by the turn under way in each of its conversations, which no total has;
  - **an outage of PostgreSQL,** by what each conversation under way as it begins took unwritten, if it is not back by that conversation's end: two holds, and the turn that it ends in, three at most. With one robot that is $5.30 of $5; with 50 at once, the worst of one outage, $20. A PostgreSQL that hangs, and does not refuse, adds the turns of the 40 seconds or so that a write waits for it (`[database] connect_timeout` and `command_timeout`). No conversation opens meanwhile.
- Negative / accepted trade-offs: an estimate is more than the turn took, and is made though Google may charge nothing for a turn that is cut, which it does not say. A connection that is often lost in a turn has the day spent sooner.
- Negative / accepted trade-offs: each opening waits for the counts of the moment, some milliseconds each. The echo engine's conversations hold a part of the day too, and take nothing.
- Negative / accepted trade-offs: in Vietnam a day begins at 15:00, or at 14:00 in the American summer.
- Negative / accepted trade-offs: a price that Google changes is wrong here until someone changes it. [providers.md](../providers.md) is checked every three months.
- Follow-up: a budget for each home and each device, as the cloud grows ([Growth](../architecture.md#growth)).
- Follow-up, with the first tools: a turn that calls a tool is charged its context once for each step, and `hold` covers one. In the same recordings of `gemini-3.8-live`, a turn whose call was answered counts twice the sound of its call's own prompt, 5 times of 5. Today only a goodbye that is refused has two steps. The tools need a bound on the steps of a turn, and a `hold` that covers them.
- Follow-up: **the live test ([tools/live_test](../../tools/live_test/README.md)) is to show, too:**
  1. whether Gemini Transcribe Live tells what it takes, and when: its pages say nothing of it. If it does not, its sound is to be counted by its length before the manual mode is chosen;
  2. what the first count of a resumed session holds;
  3. whether an answer in several turns counts each alone;
  4. whether a day's counts are AI Studio's;
  5. whether the free tier's 65,000 tokens a minute count the session again at each turn: a long conversation would then meet them before the budget;
  6. whether Google charges a turn that is cut, or one that was gone on over before its first word, which no total has, and for what: AI Studio's figures against the day's counts and estimates. Its billing FAQ says of a stream canceled after its first chunk that it "May be billed up to the last delivered chunk", and does not name the Live API;
  7. whether `gemini-4-live` ends a turn that is stopped with its count, as the recordings of `gemini-3.8-live` do: by an empty client content, in an answer, in a speech and after the goodbye's call; and how soon, for `count_timeout`;
  8. whether a count can come after its `turnComplete`, in a message of its own: the turn is estimated by then.

## References

- Google, Gemini API: the API reference, Live API (`LiveUsageMetadata`, `ContextWindowCompressionConfig`); the guides Capabilities ("Token count"), Best practices ("Pricing and billing") and Rate limits; Gemini Developer API pricing; Billing (aistudio.google.com/docs); Cloud Billing reports (docs.cloud.google.com/billing): a day "starts at midnight US and Canadian Pacific Time"; read 2026-12-30.
- Google AI Developers Forum, its staff on what a turn counts: threads [173248](https://discuss.ai.google.dev/t/173248), [188765](https://discuss.ai.google.dev/t/188765), [202430](https://discuss.ai.google.dev/t/202430) and [203104](https://discuss.ai.google.dev/t/203104), read 2026-12-30.
- What others recorded of the service: [kwindla/aiewf-eval](https://github.com/kwindla/aiewf-eval), read 2026-12-30; [chrislazar25/stopbench](https://github.com/chrislazar25/stopbench), `runs/gemini-live-gemini-3.8-live.jsonl`, of a tool's calls, read 2026-12-30.
- LiteLLM: Budget reservation, Fail-closed budgets, and Budget reset and time zones (docs.litellm.ai/docs/proxy), read 2026-12-30.
- youtube/doorman, `doc/design.md`, on leases of a shared capacity, read 2026-12-30.
- PostgreSQL 18: [advisory locks](https://www.postgresql.org/docs/18/explicit-locking.html#ADVISORY-LOCKS).
- ai-platform, the cloud link 3.19 (`cloud/v3.19`), `protocols/cloud/README.md`: Conversations, Ending, and Errors.

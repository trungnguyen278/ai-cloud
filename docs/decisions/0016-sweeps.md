# 0016 — The worker's sweeps: what is past its time, removed in every worker by batches that skip what a request holds

- **Status:** Accepted, 2026-12-22: a technical decision delegated to the assistant, accepted by the coordinator after the review of ai-cloud#63.
- **Date:** 2026-12-22, revised the same day after that review: the wait after a run that failed, whatever failed it; the batch's upper bound; and what indexing `last_use_time` costs a refresh

## Context

- **What is decided already:**
  - The app API (ai-platform eb81818, its Settings): a session left unused for `refresh_idle`, 90 days, ends; a retry with an `Idempotency-Key` gets the first answer for `idempotency_retention`, 24 hours; an invitation's code is valid for `invitation_lifetime`, 3 days, and a device's challenge for `challenge_lifetime`, 300 s, once (SEC-12).
  - [ADR-0009](0009-domain-events.md), decision 4: the events and the dead letters are kept 7 days, which the relay and the consumers already sweep every `[events] sweep_interval`. Its follow-ups: "the worker's schedules: sweeping idle sessions, and old first answers". [ADR-0010](0010-device-registrations.md): a challenge that expires unused "stays until the worker sweeps it".
  - What the requests forget on their way: a sign-in ends its own account's idle sessions; a new invitation forgets its own home's expired ones; a refresh forgets its session's used refresh tokens older than `refresh_idle`. Redis lets the nonces and the devices' assertions go by their expiry.
- **What is left open:** what nobody's request reaches stays forever: the sessions of an account that never signs in again, the expired invitations of a home that makes no new one, every first answer, and every expired challenge. Left open too: when the sweeps run, how several workers share them, how a worker that was stopped catches up, and how a sweep and the api work on the same rows at once.

## Decision

1. **Five sweeps,** each in the module whose data it removes, each by the rule by which the requests already refuse that data, so that a sweep removes nothing a request would still use. Their ages are the settings above: none is new.
   - `accounts.idle_sessions`: the sessions last used before now less `refresh_idle`, with their refresh tokens;
   - `accounts.expired_invitations`: the invitations whose `expire_time` has come, used or not;
   - `accounts.first_answers` and `devices.first_answers`: the first answers kept before now less `idempotency_retention`;
   - `devices.expired_challenges`: the challenges whose `expire_time` has come.
2. **A sweep removes everything past its time as of its run,** so nothing records the runs: one that no worker ran is made up by the next, which removes what piled up meanwhile, however long that was.
3. **Each runs as the worker starts, then once its interval has passed since its run before ended,** an hour each to start with (`[accounts.sweeps]`, `[devices.sweeps]`), or `[sweeps] reconnect_delay` after a run that failed, whatever failed it, as the relay waits after any failure.
4. **A run removes `[sweeps] batch_size` rows a transaction, 1000, again until a batch finds fewer** (`shared.database.delete_some`), and 16,383 at most: the delete binds a parameter for each column of each row's key, two for a first answer, and asyncpg binds 32,767 at most. It holds them by `SELECT … LIMIT … FOR UPDATE SKIP LOCKED`, then deletes them by their primary key. It never waits for a row: one that a request holds, as a refresh holds its session, a registration its challenge and a retry its first answer, is skipped, and the next run takes it if it is still past its time.
5. **Every worker runs every sweep.** Two that run at once share the rows, each skipping what the other holds; no lock chooses one.
6. **The columns that the rules read are indexed:** the sessions' `last_use_time`, the invitations' and the challenges' `expire_time`, and the first answers' `create_time`. The requests' own forgetting stays.
7. **A run logs at INFO how many rows it removed,** when it removed some, and a failure at WARNING with its traceback, as the relay does: counts, never values.

## Alternatives considered

| Alternative | Why not |
|---|---|
| Sweeping only on the way, as a sign-in does | What no request reaches stays: Django keeps its expired sessions too, until `clearsessions` runs, "for example as a daily cron job". |
| Times on the clock, as Solid Queue's `recurring.yml` clears its finished jobs "every hour at minute 12" | Every worker would start at the same minute, and a run missed while they were stopped would wait for the next. An interval after the run before needs neither: each worker starts its own at its start. |
| A record of the runs, unique by task and time, as Solid Queue's `recurring_executions` (`unique_by: [:task_key, :run_at]`) | It exists so that a job runs once a time. A sweep may run twice, or in two workers at once, and remove each row once: the record would add a table and a write, and nothing that a sweep needs. Solid Queue does not make up a missed run either: it schedules each task at its next time from now. |
| pg_cron, in PostgreSQL | An extension that a managed PostgreSQL may not offer, and a job outside the code and its tests. It runs "only one instance of each specific job at a time", and makes up no minute it missed while it was stopped: its `lastMinute` starts at its own start. The worker is already the process for background work (ADR-0001, decision 3). |
| One worker at a time, under an advisory lock, as one relay numbers an outbox | The relay's lock keeps an order. Sweeps keep none: `SKIP LOCKED` shares their rows without a lock to hold, or a case where its holder stopped. |
| One `DELETE` of everything past its time | One transaction that may hold many rows and waits for each that a request holds. Solid Queue clears its finished jobs 500 at a time, until none is left. |
| Holding the rows in the order of their key and waiting, as the devices' forgetting does | Forgetting must wait, so that what a registration adds goes too. A sweep need not: what it skips stays for the next run, and the api never waits for it. |
| No indexes | Each run would read its whole table. Django indexes its sessions' `expire_date`. The cost: a refresh changes its session's `last_use_time`, so PostgreSQL can no longer update the session in place (a heap-only tuple, only for an update that changes no indexed column), and each refresh writes all three of the sessions' indexes, its key's, its account's and `last_use_time`'s, as each save of a Django session writes its indexed `expire_date`. |

## Consequences

- Positive:
  - what the app API says ends does end, without a request to reach it: the tables grow with the people who use the cloud, not with the time it has run;
  - a worker that was stopped catches up as it starts, and several workers share the work without a lock or a record.
- Negative / accepted trade-offs:
  - a row goes up to an interval after its time, an hour, and later while no worker runs. Nothing reads it meanwhile: the requests refuse what is past its time;
  - a request that read a row a moment before its time, and changes it after a sweep removed it, finds it gone, as it would a moment later. An invitation accepted in that moment brings its person in, and is gone rather than marked used: past its time, it brings in nobody again either way;
  - each refresh writes the sessions' three indexes, which an update in place could spare it while `last_use_time` had none.
- Follow-up: none.

## References

Retrieved 2026-12-22:

- ai-platform eb81818: the app API's [Settings](https://github.com/trungnguyen278/ai-platform/blob/eb81818/protocols/app/README.md#settings), [Sessions](https://github.com/trungnguyen278/ai-platform/blob/eb81818/protocols/app/README.md#sessions), the retries with an `Idempotency-Key`, and SEC-12.
- Django 5.2, [Clearing the session store](https://docs.djangoproject.com/en/5.2/topics/http/sessions/#clearing-the-session-store): "Django does not provide automatic purging of expired sessions"; [`backends/db.py`](https://github.com/django/django/blob/main/django/contrib/sessions/backends/db.py), `clear_expired`: `filter(expire_date__lt=timezone.now()).delete()`; [`base_session.py`](https://github.com/django/django/blob/main/django/contrib/sessions/base_session.py): `expire_date`, `db_index=True`.
- Solid Queue b9c646a: [`recurring_schedule.rb`](https://github.com/rails/solid_queue/blob/b9c646a8486e/lib/solid_queue/scheduler/recurring_schedule.rb), each task scheduled at its `next_time`; [`recurring_execution.rb`](https://github.com/rails/solid_queue/blob/b9c646a8486e/app/models/solid_queue/recurring_execution.rb), `unique_by: [ :task_key, :run_at ]`; [`job/clearable.rb`](https://github.com/rails/solid_queue/blob/b9c646a8486e/app/models/solid_queue/job/clearable.rb), `clear_finished_in_batches(batch_size: 500, …)`; [`recurring.yml`](https://github.com/rails/solid_queue/blob/b9c646a8486e/lib/generators/solid_queue/install/templates/config/recurring.yml).
- pg_cron 5cedfa4: [README](https://github.com/citusdata/pg_cron/blob/5cedfa472ccc/README.md), "only one instance of each specific job at a time"; [`src/pg_cron.c`](https://github.com/citusdata/pg_cron/blob/5cedfa472ccc/src/pg_cron.c), `lastMinute`.
- PostgreSQL 18, [Heap-Only Tuples (HOT)](https://www.postgresql.org/docs/18/storage-hot.html): an update is made in place only if it "does not modify any columns referenced by the table's indexes, not including summarizing indexes".
- asyncpg 0.32.0 ([d701e11](https://github.com/MagicStack/asyncpg/blob/v0.32.0/asyncpg/protocol/prepared_stmt.pyx#L130)), `protocol/prepared_stmt.pyx`: "the number of query arguments cannot exceed 32767".
- PostgreSQL 18, [SELECT, The Locking Clause](https://www.postgresql.org/docs/18/sql-select.html#SQL-FOR-UPDATE-SHARE): "With SKIP LOCKED, any selected rows that cannot be immediately locked are skipped … to avoid lock contention with multiple consumers accessing a queue-like table."

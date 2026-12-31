# SPDX-License-Identifier: MIT
"""The whole configuration, as every process role reads it.

Each role checks all of it when it starts, not only its own tables, so a mistake
anywhere stops every role at once rather than one of them later. Each module adds its
table here as it comes.
"""

import ipaddress
from typing import Annotated, Self

from pydantic import AfterValidator, Field, model_validator

from ai_cloud.accounts.api import AccountsSettings
from ai_cloud.conversation.api import ConversationSettings
from ai_cloud.devices.api import DevicesSettings
from ai_cloud.drop_ins.api import DropInsSettings
from ai_cloud.shared.app_api import AppApiSettings
from ai_cloud.shared.config import Settings
from ai_cloud.shared.database import DatabaseSettings
from ai_cloud.shared.events import EventsSettings
from ai_cloud.shared.jose import TokenSettings
from ai_cloud.shared.livekit import LiveKitSettings
from ai_cloud.shared.logs import LoggingSettings
from ai_cloud.shared.redis import RedisSettings
from ai_cloud.shared.sweeps import SweepsSettings
from ai_cloud.updates.api import UpdatesSettings


def _address_or_network(value: str) -> str:
    # As uvicorn reads each one (uvicorn/middleware/proxy_headers.py, _TrustedHosts), which
    # keeps any other as a literal that no peer's address matches: the proxy would go
    # untrusted without a word. A network takes an address as well, as a network of one.
    try:
        ipaddress.ip_network(value)
    except ValueError:
        raise ValueError("must be an IP address, or a network without host bits") from None
    return value


class ApiSettings(Settings):
    # The address the process listens on.
    host: str
    # Its TCP port.
    port: Annotated[int, Field(ge=1, le=65535)]
    # Whether it logs each request: each WebSocket handshake too, and each request that it
    # cannot parse or upgrade.
    access_log: bool
    # The addresses or networks of the proxies whose X-Forwarded-For names the client
    # (uvicorn's forwarded_allow_ips): the proxy in front of the api. Rate limits count by
    # the address they give.
    forwarded_allow_ips: list[Annotated[str, AfterValidator(_address_or_network)]]
    # Seconds a WebSocket connection may take to close, for its peer's close frame, then for
    # what it has not read, before the process cuts it (SEC-15).
    ws_close_timeout: Annotated[float, Field(gt=0)]
    # Seconds the process waits, as it stops, for its requests and connections to end once
    # its devices were asked to connect again, before it cancels what is left (uvicorn's
    # timeout_graceful_shutdown, whole seconds).
    shutdown_timeout: Annotated[int, Field(ge=1)]
    # Seconds ``ai-cloud health api`` waits for the process's answer, for its container's check.
    health_timeout: Annotated[float, Field(gt=0)]
    # Bytes a request's target may hold, before the process answers 414: less than
    # max_request_head, which holds it (docs/decisions/0019).
    max_request_target: Annotated[int, Field(ge=1)]
    # Bytes a request's head may hold, from its request line to the blank line after its
    # fields, before the process answers 431; and a chunked body's trailer section, with the
    # chunk framing before it.
    max_request_head: Annotated[int, Field(ge=1)]
    # Header and trailer fields a request may hold, before the process answers 431.
    max_request_fields: Annotated[int, Field(ge=1)]

    @model_validator(mode="after")
    def _targets_fit_in_heads(self) -> Self:
        # A longer target would pass the head's limit first, and be answered 431.
        if self.max_request_target >= self.max_request_head:
            raise ValueError("max_request_target must be less than max_request_head")
        return self


class WorkerSettings(Settings):
    # Seconds the worker's heartbeat may be old before ``ai-cloud health worker`` fails it;
    # the worker renews it every half of this.
    heartbeat_timeout: Annotated[float, Field(gt=0)]


# Seconds that LiveKit Agents gives a conversation to end by itself, once its process is told to
# stop, before it cancels it (ipc/job_proc_lazy_main.py, 1.9.7).
_LIVEKIT_WAITS = 15


class AgentSettings(Settings):
    # The address that LiveKit Agents answers its health check on.
    host: str
    # Its TCP port.
    port: Annotated[int, Field(ge=1, le=65535)]
    # Seconds ``ai-cloud health agent`` waits for the process's answer, for its container's
    # check.
    health_timeout: Annotated[float, Field(gt=0)]
    # Conversations that the process holds at once, each in a process of its own; past them,
    # LiveKit offers the next to another agent.
    max_conversations: Annotated[int, Field(ge=1)]
    # Processes that wait, ready, each for a conversation: as many may begin at the same moment
    # while the process holds none.
    idle_processes: Annotated[int, Field(ge=1)]
    # MiB that a conversation's process may hold before it is ended.
    conversation_memory: Annotated[int, Field(ge=1)]
    # Seconds a conversation's process may take to be ready.
    ready_timeout: Annotated[float, Field(gt=0)]
    # Seconds a conversation's process may take to stop, once it is told to.
    stop_timeout: Annotated[float, Field(gt=0)]
    # Seconds the process waits, as it stops, for the conversations under way to end, before it
    # ends them.
    drain_timeout: Annotated[int, Field(ge=1)]

    @model_validator(mode="after")
    def _no_process_waits_in_vain(self) -> Self:
        if self.idle_processes > self.max_conversations:
            raise ValueError("idle_processes must not be more than max_conversations")
        return self


class CloudSettings(Settings):
    api: ApiSettings
    worker: WorkerSettings
    agent: AgentSettings
    logging: LoggingSettings
    database: DatabaseSettings
    redis: RedisSettings
    livekit: LiveKitSettings
    tokens: TokenSettings
    events: EventsSettings
    sweeps: SweepsSettings
    app_api: AppApiSettings
    accounts: AccountsSettings
    devices: DevicesSettings
    drop_ins: DropInsSettings
    conversation: ConversationSettings
    updates: UpdatesSettings

    @model_validator(mode="after")
    def _reads_end_before_redis_gives_up(self) -> Self:
        # Redis's client would cut a longer read short, as if Redis had failed.
        if self.events.read_wait >= self.redis.timeout:
            raise ValueError("events.read_wait must be less than redis.timeout")
        return self

    @model_validator(mode="after")
    def _no_transaction_is_cut_as_it_waits(self) -> Self:
        # The longest that one of the cloud's own waits, open, for something else: a Drop In's
        # start, for a second connection and for the device's presence in Redis.
        waits = (
            max(self.database.pool_timeout, self.database.connect_timeout)
            + self.redis.connect_timeout
            + self.redis.timeout
        )
        if self.database.idle_in_transaction_timeout <= waits:
            raise ValueError(
                "database.idle_in_transaction_timeout must be longer than the longer of"
                " database.pool_timeout and database.connect_timeout, redis.connect_timeout and"
                " redis.timeout together"
            )
        return self

    @model_validator(mode="after")
    def _a_conversation_has_the_time_to_end(self) -> Self:
        # Past stop_grace_period, which holds stop_timeout, Docker kills its process: what its
        # models took last would go unsaid. LiveKit Agents waits, then cancels it, and it then
        # keeps its end, lets go of its engine, and keeps what its models took last, one after
        # the other (conversation/service/agent.py).
        talk = self.conversation
        if (
            self.agent.stop_timeout
            <= _LIVEKIT_WAITS + talk.write_timeout + talk.engine_timeout + talk.write_timeout
        ):
            raise ValueError(
                f"agent.stop_timeout must be longer than LiveKit Agents' {_LIVEKIT_WAITS}"
                " seconds, conversation.engine_timeout and twice conversation.write_timeout"
                " together"
            )
        return self

    @model_validator(mode="after")
    def _requests_end_before_their_drop_ins_are_abandoned(self) -> Self:
        # The sweep would end a Drop In that a request still waits for.
        if self.drop_ins.abandoned_after <= self.devices.device_answer_timeout:
            raise ValueError(
                "drop_ins.abandoned_after must be longer than devices.device_answer_timeout"
            )
        return self

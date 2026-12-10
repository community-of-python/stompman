import asyncio
import time
from asyncio import sleep as _sleep
from collections.abc import AsyncGenerator, Awaitable, Callable
from dataclasses import dataclass, field
from datetime import timedelta
from ssl import SSLContext
from time import time as _time
from types import TracebackType
from typing import TYPE_CHECKING, Literal, Self

from stompman.config import ConnectionId, ConnectionParameters, Heartbeat, ReceiptTimeoutRecovery
from stompman.connection import AbstractConnection
from stompman.errors import (
    AllServersUnavailable,
    AnyConnectionIssue,
    ConnectionLostError,
    ConnectionLostOnLifespanEnter,
    FailedAllConnectAttemptsError,
    FailedAllWriteAttemptsError,
)
from stompman.frames import AbortFrame, AckFrame, AnyClientFrame, AnyServerFrame, CommitFrame, NackFrame
from stompman.logger import LOGGER

if TYPE_CHECKING:
    from stompman.connection_lifespan import AbstractConnectionLifespan, ConnectionLifespanFactory

ConnectionRestoration = Callable[[], Awaitable[None]]


@dataclass(frozen=True, kw_only=True, slots=True)
class ActiveConnectionState:
    connection: AbstractConnection
    lifespan: "AbstractConnectionLifespan"
    server_heartbeat: Heartbeat
    connected_at: float
    connection_id: ConnectionId = field(default_factory=ConnectionId, repr=False, compare=False)
    restoration_task: asyncio.Task[None] | None = field(default=None, repr=False, compare=False)

    def is_alive(self, check_server_alive_interval_factor: int) -> bool:
        if self.server_heartbeat.will_send_interval_ms == 0:
            return True  # No heart-beats are expected, so silence says nothing.
        threshold_seconds = self.server_heartbeat.will_send_interval_ms / 1000 * check_server_alive_interval_factor
        now = _time()
        if (last_read_time := self.connection.last_read_time) is None:
            return (now - self.connected_at) < threshold_seconds
        return (now - last_read_time) < threshold_seconds


def _log_dropped_frame(frame: AnyClientFrame, *, reason: str) -> None:
    if isinstance(frame, NackFrame):
        LOGGER.error("dropping NACK: %s. headers=%s", reason, frame.headers)
    elif isinstance(frame, AckFrame):
        LOGGER.warning("dropping ACK: %s. headers=%s", reason, frame.headers)
    else:
        LOGGER.info("dropping %s: %s", type(frame).__name__, reason)


@dataclass(kw_only=True, slots=True)
class ConnectionManager:
    servers: list[ConnectionParameters]
    lifespan_factory: "ConnectionLifespanFactory"
    connection_class: type[AbstractConnection]
    connect_retry_attempts: int
    connect_retry_interval: int
    connect_timeout: int
    ssl: Literal[True] | SSLContext | None
    read_max_chunk_size: int
    write_retry_attempts: int
    check_server_alive_interval_factor: int
    no_message_restart_interval: timedelta | None
    keep_alive_on_connection_failure: bool = False
    background_connect: bool = False
    check_server_heartbeat: bool = False
    on_connection_lost: Callable[[AbstractConnection], None] | None = None
    restore_connection: Callable[[AbstractConnection], ConnectionRestoration | None] | None = None

    receipt_timeout_recovery: ReceiptTimeoutRecovery | None = None

    _closing: bool = field(default=False, init=False, repr=False)
    _send_receipt_timeouts: int = field(default=0, init=False)
    _receipt_recovery_not_before: float = field(default=0, init=False)
    _active_connection_state: ActiveConnectionState | None = field(default=None, init=False)
    _reconnect_lock: asyncio.Lock = field(init=False, default_factory=asyncio.Lock)
    _task_group: asyncio.TaskGroup = field(init=False, default_factory=asyncio.TaskGroup)
    _send_heartbeat_task: asyncio.Task[None] = field(init=False, repr=False)
    _monitor_no_message_task: asyncio.Task[None] | None = field(default=None, init=False, repr=False)
    _monitor_server_heartbeat_task: asyncio.Task[None] | None = field(default=None, init=False, repr=False)
    _has_connected: bool = field(default=False, init=False)
    _reconnection_count: int = field(default=0, init=False)
    _last_message_received_time: float = field(init=False, default_factory=_time)
    _connected_at_monotonic: float = field(init=False, default=0)
    _reconnect_not_before: float = field(init=False, default=0)

    async def __aenter__(self) -> Self:
        await self._task_group.__aenter__()
        self._send_heartbeat_task = self._task_group.create_task(_sleep(0))
        if not self.background_connect:
            self._active_connection_state = await self._get_restored_connection_state(is_initial_call=True)
        return self

    async def __aexit__(
        self, exc_type: type[BaseException] | None, exc_value: BaseException | None, traceback: TracebackType | None
    ) -> None:
        self._closing = True
        self._send_heartbeat_task.cancel()
        tasks = [self._send_heartbeat_task]
        if self._monitor_no_message_task is not None:
            self._monitor_no_message_task.cancel()
            tasks.append(self._monitor_no_message_task)
        if self._monitor_server_heartbeat_task is not None:
            self._monitor_server_heartbeat_task.cancel()
            tasks.append(self._monitor_server_heartbeat_task)
        if (state := self._active_connection_state) is not None and state.restoration_task is not None:
            state.restoration_task.cancel()
            tasks.append(state.restoration_task)
        await asyncio.wait(tasks)
        try:
            await self._task_group.__aexit__(exc_type, exc_value, traceback)
        finally:
            await self._close_active_connection_state()

    async def _close_active_connection_state(self) -> None:
        connection_state = self._active_connection_state
        if connection_state is None:
            return
        try:
            await connection_state.lifespan.exit()
        except ConnectionLostError:
            pass
        finally:
            if self._active_connection_state is connection_state:
                self._active_connection_state = None
            await connection_state.connection.close()

    def _restart_background_tasks(self, server_heartbeat: Heartbeat) -> None:
        self._send_heartbeat_task.cancel()
        if server_heartbeat.want_to_receive_interval_ms > 0:
            self._send_heartbeat_task = self._task_group.create_task(
                self._send_heartbeats_forever(server_heartbeat.want_to_receive_interval_ms)
            )
        if self._monitor_server_heartbeat_task is not None:
            self._monitor_server_heartbeat_task.cancel()
            self._monitor_server_heartbeat_task = None
        if self.check_server_heartbeat and server_heartbeat.will_send_interval_ms > 0:
            self._monitor_server_heartbeat_task = self._task_group.create_task(
                self._monitor_server_heartbeat(server_heartbeat.will_send_interval_ms / 1000)
            )

    def _restart_no_message_monitor(self) -> None:
        if self._monitor_no_message_task is not None:
            self._monitor_no_message_task.cancel()
        if self.no_message_restart_interval is not None:
            self._monitor_no_message_task = self._task_group.create_task(
                self._monitor_no_message_timeout(self.no_message_restart_interval)
            )

    async def _send_heartbeats_forever(self, send_heartbeat_interval_ms: int) -> None:
        send_heartbeat_interval_seconds = send_heartbeat_interval_ms / 1000
        while True:
            try:
                await self.write_heartbeat_reconnecting()
            except (FailedAllConnectAttemptsError, FailedAllWriteAttemptsError) as error:
                if not self.keep_alive_on_connection_failure:
                    raise
                LOGGER.warning("background heartbeat recovery exhausted; keeping client alive. error: %r", error)
                await _sleep(self.connect_retry_interval)
            else:
                await _sleep(send_heartbeat_interval_seconds)

    async def _monitor_server_heartbeat(self, receive_interval_seconds: float) -> None:
        # STOMP 1.2, Heart-beating: "if, inside a time window of at least <n> milliseconds, the receiver did not
        # receive any new data, it MAY consider the connection as dead"; is_alive is that window, made tolerant by
        # check_server_alive_interval_factor. The next connection's lifespan starts a new monitor.
        while True:
            await _sleep(receive_interval_seconds)
            connection_state = self._active_connection_state
            if connection_state is not None and not connection_state.is_alive(self.check_server_alive_interval_factor):
                await self._discard_failed_connection_state(
                    connection_state, ConnectionLostError(reason="no server heart-beat within timeout")
                )
                return

    async def _monitor_no_message_timeout(self, interval: timedelta) -> None:
        interval_seconds = interval.total_seconds()
        while True:
            elapsed = _time() - self._last_message_received_time
            if (remaining := interval_seconds - elapsed) > 0:
                await _sleep(remaining)
            else:
                if connection_state := self._active_connection_state:
                    LOGGER.warning(
                        "no messages received for %s seconds, forcing reconnect",
                        interval_seconds,
                    )
                    await self._discard_failed_connection_state(
                        connection_state,
                        ConnectionLostError(reason="no messages received within timeout"),
                    )
                await _sleep(interval_seconds)

    async def _create_connection_to_one_server(
        self, server: ConnectionParameters
    ) -> tuple[AbstractConnection, ConnectionParameters] | None:
        if connection := await self.connection_class.connect(
            host=server.host,
            port=server.port,
            timeout=self.connect_timeout,
            read_max_chunk_size=self.read_max_chunk_size,
            ssl=self.ssl,
            ws_uri_path=server.ws_uri_path,
        ):
            return (connection, server)
        return None

    async def _create_connection_to_any_server(self) -> tuple[AbstractConnection, ConnectionParameters] | None:
        attempts = [asyncio.create_task(self._create_connection_to_one_server(server)) for server in self.servers]
        selected = None

        async def close_unused_connections() -> None:
            for attempt_task in attempts:
                if not attempt_task.done():
                    attempt_task.cancel()
            results = await asyncio.gather(*attempts, return_exceptions=True)
            close_results = await asyncio.gather(
                *(result[0].close() for result in results if isinstance(result, tuple) and result is not selected),
                return_exceptions=True,
            )
            for result in close_results:
                if isinstance(result, BaseException):
                    LOGGER.warning("failed to close an unused connection: %r", result)

        try:
            for attempt in asyncio.as_completed(attempts):
                if (selected := await attempt) is not None:
                    return selected
            return None
        finally:
            cleanup = asyncio.create_task(close_unused_connections())
            try:
                await asyncio.shield(cleanup)
            except BaseException:
                try:
                    await cleanup
                finally:
                    if selected is not None:
                        await selected[0].close()
                raise

    async def _connect_to_any_server(self) -> ActiveConnectionState | AnyConnectionIssue:
        from stompman.connection_lifespan import EstablishedConnectionResult  # ruff: ignore[import-outside-top-level]

        if not (connection_and_server := await self._create_connection_to_any_server()):
            return AllServersUnavailable(servers=self.servers, timeout=self.connect_timeout)
        connection, connection_parameters = connection_and_server
        lifespan = self.lifespan_factory(
            connection=connection,
            connection_parameters=connection_parameters,
            set_heartbeat_interval=self._restart_background_tasks,
        )

        connection_established = False
        try:
            try:
                connection_result = await lifespan.enter()
            except ConnectionLostError:
                return ConnectionLostOnLifespanEnter()

            if isinstance(connection_result, EstablishedConnectionResult):
                restoration = self.restore_connection(connection) if self.restore_connection is not None else None
                connection_established = True
                return ActiveConnectionState(
                    connection=connection,
                    lifespan=lifespan,
                    server_heartbeat=connection_result.server_heartbeat,
                    connected_at=_time(),
                    restoration_task=(
                        self._task_group.create_task(self._restore_connection(connection, restoration))
                        if restoration is not None
                        else None
                    ),
                )
            return connection_result
        finally:
            if not connection_established:
                if self.on_connection_lost is not None:
                    self.on_connection_lost(connection)
                await connection.close()

    async def _restore_connection(self, connection: AbstractConnection, restoration: ConnectionRestoration) -> None:
        try:
            await restoration()
        except ConnectionLostError as error:
            state = self._active_connection_state
            if state is not None and state.connection is connection:
                await self._discard_failed_connection_state(state, error)

    async def _get_restored_connection_state(self, *, is_initial_call: bool = False) -> ActiveConnectionState:
        issues: list[AnyConnectionIssue] = []
        for _ in range(self.connect_retry_attempts):
            state = await self._get_active_connection_state(is_initial_call=is_initial_call)
            if state.restoration_task is not None and not state.restoration_task.done():
                # Wait without forwarding caller cancellation to shared replay.
                # The frame reader uses the established connection immediately,
                # so receipts are processed even while replay writes are blocked.
                await asyncio.wait([state.restoration_task])
            if self._active_connection_state is state:
                if state.restoration_task is not None:
                    state.restoration_task.result()
                return state
            issues.append(ConnectionLostOnLifespanEnter())
        raise FailedAllConnectAttemptsError(retry_attempts=self.connect_retry_attempts, issues=issues)

    async def _get_active_connection_state(self, *, is_initial_call: bool = False) -> ActiveConnectionState:
        if self._active_connection_state:
            return self._active_connection_state

        connection_issues: list[AnyConnectionIssue] = []

        async with self._reconnect_lock:
            if self._active_connection_state:
                return self._active_connection_state

            if (delay := self._reconnect_not_before - time.monotonic()) > 0:
                await _sleep(delay)

            for attempt in range(self.connect_retry_attempts):
                connection_result = await self._connect_to_any_server()

                if isinstance(connection_result, ActiveConnectionState):
                    self._active_connection_state = connection_result
                    self._connected_at_monotonic = time.monotonic()
                    self._last_message_received_time = _time()
                    self._restart_no_message_monitor()
                    if self._has_connected or (not is_initial_call and not self.background_connect):
                        LOGGER.warning(
                            "reconnected after connection failure. connection_parameters: %s",
                            connection_result.lifespan.connection_parameters,
                        )
                    self._has_connected = True
                    return connection_result

                connection_issues.append(connection_result)
                await _sleep(self.connect_retry_interval * (attempt + 1))

        raise FailedAllConnectAttemptsError(retry_attempts=self.connect_retry_attempts, issues=connection_issues)

    def record_send_confirmation(self, connection_id: ConnectionId) -> None:
        if (state := self._active_connection_state) is not None and state.connection_id is connection_id:
            self._send_receipt_timeouts = 0

    def record_send_timeout(self, connection_id: ConnectionId) -> None:
        policy = self.receipt_timeout_recovery
        state = self._active_connection_state
        if policy is None or self._closing or state is None or state.connection_id is not connection_id:
            return

        self._send_receipt_timeouts += 1
        now = time.monotonic()
        if self._send_receipt_timeouts >= policy.consecutive_timeouts and now >= self._receipt_recovery_not_before:
            self._receipt_recovery_not_before = now + policy.cooldown_seconds
            self._start_recovery(state, reason="SEND receipt timeout threshold reached")

    async def recycle_connection(self, connection_id: ConnectionId) -> bool:
        state = self._active_connection_state
        if self._closing or state is None or state.connection_id is not connection_id:
            return False
        await asyncio.shield(self._start_recovery(state, reason="recovery requested"))
        return True

    def _start_recovery(self, state: ActiveConnectionState, *, reason: str) -> asyncio.Task[None]:
        self._mark_connection_lost(state, ConnectionLostError(reason=reason))
        return self._task_group.create_task(self._close_failed_connection(state))

    async def _discard_failed_connection_state(
        self,
        connection_state: ActiveConnectionState,
        error_reason: ConnectionLostError,
    ) -> None:
        if self._active_connection_state is connection_state:
            self._mark_connection_lost(connection_state, error_reason)
            await self._close_failed_connection(connection_state)

    def _mark_connection_lost(self, connection_state: ActiveConnectionState, error_reason: ConnectionLostError) -> None:
        LOGGER.warning(
            "connection lost. reason: %r, connection_parameters: %s",
            error_reason.reason,
            connection_state.lifespan.connection_parameters,
        )
        self._active_connection_state = None
        self._send_receipt_timeouts = 0
        self._reconnection_count += 1
        # A successful handshake must not bypass retry spacing when the peer
        # immediately closes the connection again.
        self._reconnect_not_before = self._connected_at_monotonic + self.connect_retry_interval
        if self.on_connection_lost is not None:
            self.on_connection_lost(connection_state.connection)

    @staticmethod
    async def _close_failed_connection(connection_state: ActiveConnectionState) -> None:
        try:
            restoration = connection_state.restoration_task
            if restoration is not None and restoration is not asyncio.current_task() and not restoration.done():
                restoration.cancel()
                await asyncio.gather(restoration, return_exceptions=True)
        finally:
            await connection_state.connection.close()

    async def write_heartbeat_reconnecting(self) -> None:
        for _ in range(self.write_retry_attempts):
            connection_state = await self._get_active_connection_state()
            try:
                return connection_state.connection.write_heartbeat()
            except ConnectionLostError as error:
                await self._discard_failed_connection_state(connection_state, error)

        raise FailedAllWriteAttemptsError(retry_attempts=self.write_retry_attempts)

    async def write_frame_reconnecting(self, frame: AnyClientFrame) -> None:
        for _ in range(self.write_retry_attempts):
            connection_state = await self._get_restored_connection_state()
            try:
                return await connection_state.connection.write_frame(frame)
            except ConnectionLostError as error:
                await self._discard_failed_connection_state(connection_state, error)

        raise FailedAllWriteAttemptsError(retry_attempts=self.write_retry_attempts)

    async def read_frames_reconnecting(self) -> AsyncGenerator[tuple[AnyServerFrame, int], None]:
        while True:
            try:
                connection_state = await self._get_active_connection_state()
            except FailedAllConnectAttemptsError as error:
                if not (self.keep_alive_on_connection_failure or (self.background_connect and not self._has_connected)):
                    raise
                LOGGER.warning("background read recovery exhausted; keeping client alive. error: %r", error)
                await _sleep(self.connect_retry_interval)
                continue
            epoch = self._reconnection_count
            try:
                async for frame in connection_state.connection.read_frames():
                    yield frame, epoch
            except ConnectionLostError as error:
                await self._discard_failed_connection_state(connection_state, error)

    async def maybe_write_frame(self, frame: AnyClientFrame) -> bool:
        if not (connection_state := self._active_connection_state):
            _log_dropped_frame(frame, reason="no active connection")
            return False
        if (
            isinstance(frame, CommitFrame | AbortFrame)
            and connection_state.restoration_task is not None
            and not connection_state.restoration_task.done()
        ):
            # Finalization must not overtake replay of buffered transaction
            # messages. ACK/NACK and subscription cleanup remain available.
            _log_dropped_frame(frame, reason="connection replay in progress")
            return False
        try:
            await connection_state.connection.write_frame(frame)
        except ConnectionLostError as error:
            _log_dropped_frame(frame, reason="connection lost mid-write")
            await self._discard_failed_connection_state(connection_state, error)
            return False
        return True

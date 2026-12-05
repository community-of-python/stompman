import asyncio
import logging
import time
from collections.abc import AsyncGenerator, AsyncIterable, Callable
from dataclasses import dataclass
from datetime import timedelta
from functools import partial
from ssl import SSLContext
from typing import Any, Literal, Self
from unittest import mock

import pytest
import stompman
from stompman import (
    AnyServerFrame,
    ConnectedFrame,
    ConnectFrame,
    ConnectionLostError,
    ConnectionParameters,
    ErrorFrame,
    FailedAllConnectAttemptsError,
    FailedAllWriteAttemptsError,
    Heartbeat,
    MessageFrame,
)
from stompman.connection import AbstractConnection
from stompman.connection_lifespan import (
    AbstractConnectionLifespan,
    ConnectionLifespanFactory,
    EstablishedConnectionResult,
)
from stompman.connection_manager import ActiveConnectionState

from test_stompman.conftest import (
    BaseMockConnection,
    EnrichedConnectionManager,
    build_dataclass,
)

pytestmark = [pytest.mark.anyio, pytest.mark.usefixtures("mock_sleep")]


@pytest.mark.parametrize("ok_on_attempt", [1, 2, 3])
async def test_connect_attempts_ok(ok_on_attempt: int, monkeypatch: pytest.MonkeyPatch) -> None:
    attempts = 0

    class MockConnection(BaseMockConnection):
        @classmethod
        async def connect(
            cls,
            *,
            host: str,
            port: int,
            timeout: int,
            read_max_chunk_size: int,
            ssl: Literal[True] | SSLContext | None,
            ws_uri_path: str | None = None,
        ) -> Self | None:
            assert (host, port) == (manager.servers[0].host, manager.servers[0].port)
            nonlocal attempts
            attempts += 1

            return (
                await super().connect(
                    host=host,
                    port=port,
                    timeout=timeout,
                    read_max_chunk_size=read_max_chunk_size,
                    ssl=ssl,
                )
                if attempts == ok_on_attempt
                else None
            )

    sleep_mock = mock.AsyncMock()
    monkeypatch.setattr("stompman.connection_manager._sleep", sleep_mock)
    manager = EnrichedConnectionManager(connection_class=MockConnection)
    active_connection_state = await manager._get_active_connection_state()
    assert isinstance(active_connection_state, ActiveConnectionState)
    assert attempts == ok_on_attempt == (len(sleep_mock.mock_calls) + 1)


async def test_connect_to_one_server_fails() -> None:
    class MockConnection(BaseMockConnection):
        connect = mock.AsyncMock(return_value=None)

    manager = EnrichedConnectionManager(connection_class=MockConnection)
    assert await manager._create_connection_to_one_server(manager.servers[0]) is None


async def test_unused_connection_close_failure_does_not_discard_successful_dial() -> None:
    connections = [BaseMockConnection() for _ in range(3)]
    manager = EnrichedConnectionManager(
        connection_class=BaseMockConnection,
        servers=[ConnectionParameters(host, 12345, "login", "passcode") for host in ("one", "two", "three")],
    )

    with (
        mock.patch.object(BaseMockConnection, "connect", side_effect=connections),
        mock.patch.object(BaseMockConnection, "close", side_effect=ConnectionError("close failed")) as close,
    ):
        result = await manager._create_connection_to_any_server()

    assert result is not None
    assert close.await_count == len(connections) - 1


async def test_connect_to_any_server_ok() -> None:
    class MockConnection(BaseMockConnection):
        @classmethod
        async def connect(
            cls,
            *,
            host: str,
            port: int,
            timeout: int,
            read_max_chunk_size: int,
            ssl: Literal[True] | SSLContext | None,
            ws_uri_path: str | None = None,
        ) -> Self | None:
            return (
                await super().connect(
                    host=host,
                    port=port,
                    timeout=timeout,
                    read_max_chunk_size=read_max_chunk_size,
                    ssl=ssl,
                )
                if port == successful_server.port
                else None
            )

    successful_server = build_dataclass(ConnectionParameters)
    manager = EnrichedConnectionManager(
        servers=[
            build_dataclass(ConnectionParameters),
            build_dataclass(ConnectionParameters),
            successful_server,
            build_dataclass(ConnectionParameters),
        ],
        connection_class=MockConnection,
    )
    active_connection_state = await manager._create_connection_to_any_server()
    assert active_connection_state
    assert active_connection_state[1] == successful_server


async def test_connect_to_any_server_fails() -> None:
    class MockConnection(BaseMockConnection):
        connect = mock.AsyncMock(return_value=None)

    manager = EnrichedConnectionManager(
        servers=[
            build_dataclass(ConnectionParameters),
            build_dataclass(ConnectionParameters),
            build_dataclass(ConnectionParameters),
            build_dataclass(ConnectionParameters),
        ],
        connection_class=MockConnection,
    )
    assert not await manager._create_connection_to_any_server()


async def test_get_active_connection_state_lifespan_flaky_ok() -> None:
    enter = mock.AsyncMock(
        side_effect=[build_dataclass(ConnectionLostError), build_dataclass(EstablishedConnectionResult)]
    )
    lifespan_factory = mock.Mock(return_value=mock.Mock(enter=enter))
    manager = EnrichedConnectionManager(lifespan_factory=lifespan_factory, connection_class=BaseMockConnection)

    await manager._get_active_connection_state()

    assert enter.mock_calls == [mock.call(), mock.call()]
    assert lifespan_factory.mock_calls == [
        mock.call(
            connection=BaseMockConnection(),
            connection_parameters=manager.servers[0],
            set_heartbeat_interval=manager._restart_background_tasks,
        ),
        mock.call(
            connection=BaseMockConnection(),
            connection_parameters=manager.servers[0],
            set_heartbeat_interval=manager._restart_background_tasks,
        ),
    ]


async def test_get_active_connection_state_lifespan_flaky_fails() -> None:
    connection_close = mock.AsyncMock()

    class MockConnection(BaseMockConnection):
        close = connection_close

    enter = mock.AsyncMock(side_effect=build_dataclass(ConnectionLostError))
    lifespan_factory = mock.Mock(return_value=mock.Mock(enter=enter))
    manager = EnrichedConnectionManager(lifespan_factory=lifespan_factory, connection_class=MockConnection)

    with pytest.raises(FailedAllConnectAttemptsError) as exc_info:
        await manager._get_active_connection_state()

    assert (
        exc_info.value.retry_attempts
        == len(lifespan_factory.mock_calls)
        == len(enter.mock_calls)
        == manager.connect_retry_attempts
    )
    assert connection_close.await_count == manager.connect_retry_attempts


async def test_get_active_connection_state_fails_to_connect() -> None:
    class MockConnection(BaseMockConnection):
        connect = mock.AsyncMock(return_value=None)

    with pytest.raises(FailedAllConnectAttemptsError):
        await EnrichedConnectionManager(connection_class=MockConnection)._get_active_connection_state()


async def test_get_active_connection_state_ok_concurrent() -> None:
    server_heartbeat = build_dataclass(Heartbeat)
    enter = mock.AsyncMock(return_value=EstablishedConnectionResult(server_heartbeat=server_heartbeat))
    lifespan_factory = mock.Mock(return_value=mock.Mock(enter=enter))
    manager = EnrichedConnectionManager(lifespan_factory=lifespan_factory, connection_class=BaseMockConnection)

    first_state, second_state, third_state = await asyncio.gather(
        manager._get_active_connection_state(),
        manager._get_active_connection_state(),
        manager._get_active_connection_state(),
    )
    fourth_state = await manager._get_active_connection_state()

    assert (
        first_state
        == second_state
        == third_state
        == fourth_state
        == ActiveConnectionState(
            connection=BaseMockConnection(),
            lifespan=lifespan_factory.return_value,
            server_heartbeat=server_heartbeat,
            connected_at=first_state.connected_at,
        )
    )
    assert first_state is second_state is third_state is fourth_state

    enter.assert_called_once_with()
    lifespan_factory.assert_called_once_with(
        connection=BaseMockConnection(), connection_parameters=manager.servers[0], set_heartbeat_interval=mock.ANY
    )


async def test_connection_manager_context_connection_lost() -> None:
    async with EnrichedConnectionManager(connection_class=BaseMockConnection) as manager:
        connection_state = manager._active_connection_state
        assert connection_state is not None
        await manager._discard_failed_connection_state(connection_state, build_dataclass(ConnectionLostError))
        await manager._discard_failed_connection_state(connection_state, build_dataclass(ConnectionLostError))


async def test_connection_manager_context_lifespan_aexit_raises_connection_lost() -> None:
    connection_close = mock.AsyncMock()

    class MockConnection(BaseMockConnection):
        close = connection_close

    async with EnrichedConnectionManager(
        lifespan_factory=mock.Mock(
            return_value=mock.Mock(
                enter=mock.AsyncMock(return_value=build_dataclass(EstablishedConnectionResult)),
                exit=mock.AsyncMock(side_effect=[build_dataclass(ConnectionLostError)]),
            )
        ),
        connection_class=MockConnection,
    ):
        pass

    connection_close.assert_awaited_once_with()


async def test_connection_manager_context_exits_ok() -> None:
    close = mock.AsyncMock()
    connection_close = mock.AsyncMock()

    class MockConnection(BaseMockConnection):
        close = connection_close

    async with EnrichedConnectionManager(
        lifespan_factory=mock.Mock(
            return_value=mock.Mock(
                enter=mock.AsyncMock(return_value=build_dataclass(EstablishedConnectionResult)), exit=close
            )
        ),
        connection_class=MockConnection,
    ):
        pass

    close.assert_called_once()
    connection_close.assert_called_once_with()


async def test_connection_manager_context_closes_connection_after_background_failure() -> None:
    connection_close = mock.AsyncMock()

    class MockConnection(BaseMockConnection):
        close = connection_close

    async def fail_background_task() -> None:
        await asyncio.sleep(0)
        raise FailedAllWriteAttemptsError(retry_attempts=1)

    manager = EnrichedConnectionManager(connection_class=MockConnection)

    async def run_manager() -> None:
        async with manager:
            manager._task_group.create_task(fail_background_task())
            await asyncio.Event().wait()

    (result,) = await asyncio.gather(asyncio.create_task(run_manager()), return_exceptions=True)

    assert isinstance(result, ExceptionGroup)
    connection_close.assert_awaited_once_with()


async def test_write_heartbeat_reconnecting_raises() -> None:
    write_heartbeat_mock = mock.Mock(
        side_effect=[
            build_dataclass(ConnectionLostError),
            build_dataclass(ConnectionLostError),
            build_dataclass(ConnectionLostError),
        ]
    )

    class MockConnection(BaseMockConnection):
        write_heartbeat = write_heartbeat_mock

    manager = EnrichedConnectionManager(connection_class=MockConnection)

    with pytest.raises(FailedAllWriteAttemptsError):
        await manager.write_heartbeat_reconnecting()


async def test_write_heartbeat_reconnecting_closes_failed_connections() -> None:
    connection_close = mock.AsyncMock()

    class MockConnection(BaseMockConnection):
        close = connection_close
        write_heartbeat = mock.Mock(side_effect=build_dataclass(ConnectionLostError))

    manager = EnrichedConnectionManager(connection_class=MockConnection, write_retry_attempts=1)

    with pytest.raises(FailedAllWriteAttemptsError):
        await manager.write_heartbeat_reconnecting()

    connection_close.assert_awaited_once_with()


async def test_stale_connection_failure_does_not_clear_new_connection() -> None:
    first_connection = BaseMockConnection()
    second_connection = BaseMockConnection()
    first_state = ActiveConnectionState(
        connection=first_connection,
        lifespan=mock.Mock(),
        server_heartbeat=build_dataclass(Heartbeat),
        connected_at=time.time(),
    )
    second_state = ActiveConnectionState(
        connection=second_connection,
        lifespan=mock.Mock(),
        server_heartbeat=build_dataclass(Heartbeat),
        connected_at=time.time(),
    )
    manager = EnrichedConnectionManager(connection_class=BaseMockConnection)
    manager._active_connection_state = second_state

    await manager._discard_failed_connection_state(first_state, build_dataclass(ConnectionLostError))

    assert manager._active_connection_state is second_state
    assert manager._reconnection_count == 0


@pytest.mark.parametrize("stable_connection", [True, False])
async def test_short_lived_connection_obeys_retry_spacing(
    monkeypatch: pytest.MonkeyPatch, *, stable_connection: bool
) -> None:
    manager = EnrichedConnectionManager(connection_class=BaseMockConnection)
    state = ActiveConnectionState(
        connection=BaseMockConnection(),
        lifespan=mock.Mock(),
        server_heartbeat=build_dataclass(Heartbeat),
        connected_at=time.time(),
    )
    manager._active_connection_state = state
    manager._connected_at_monotonic = time.monotonic() - (2 if stable_connection else 0)
    await manager._discard_failed_connection_state(state, ConnectionLostError(reason="peer closed"))
    delay = manager._reconnect_not_before - time.monotonic()
    if stable_connection:
        assert delay <= 0
    else:
        assert 0 < delay <= manager.connect_retry_interval
    sleep = mock.AsyncMock()
    monkeypatch.setattr("stompman.connection_manager._sleep", sleep)
    # Fail connecting so that no heartbeat or lifespan tasks are introduced.
    monkeypatch.setattr(BaseMockConnection, "connect", mock.AsyncMock(return_value=None))
    with pytest.raises(FailedAllConnectAttemptsError):
        await manager._get_active_connection_state()
    assert len(sleep.await_args_list) == manager.connect_retry_attempts + (not stable_connection)


async def test_heartbeat_failure_is_fatal_by_default() -> None:
    class MockConnection(BaseMockConnection):
        write_heartbeat = mock.Mock(side_effect=build_dataclass(ConnectionLostError))

    manager = EnrichedConnectionManager(connection_class=MockConnection, write_retry_attempts=1)

    with pytest.raises(FailedAllWriteAttemptsError):
        await manager._send_heartbeats_forever(send_heartbeat_interval_ms=1)


async def test_heartbeat_failure_keeps_manager_alive_when_enabled() -> None:
    expected_minimum_heartbeat_attempts = 2
    heartbeat_recovered = asyncio.Event()
    heartbeat_attempts = 0

    class MockConnection(BaseMockConnection):
        async def close(self) -> None:
            return None

        def write_heartbeat(self) -> None:
            nonlocal heartbeat_attempts
            heartbeat_attempts += 1
            if heartbeat_attempts == 1:
                raise build_dataclass(ConnectionLostError)
            heartbeat_recovered.set()

    manager = EnrichedConnectionManager(
        connection_class=MockConnection,
        write_retry_attempts=1,
        keep_alive_on_connection_failure=True,
    )
    heartbeat_task = asyncio.create_task(manager._send_heartbeats_forever(send_heartbeat_interval_ms=1))

    await asyncio.wait_for(heartbeat_recovered.wait(), timeout=1)

    assert not heartbeat_task.done()
    assert heartbeat_attempts >= expected_minimum_heartbeat_attempts
    heartbeat_task.cancel()
    await asyncio.gather(heartbeat_task, return_exceptions=True)


async def test_read_reconnect_exhaustion_keeps_manager_alive_when_enabled() -> None:
    expected_connect_attempts = 2
    connect_attempts = 0

    class MockConnection(BaseMockConnection):
        @classmethod
        async def connect(
            cls,
            *,
            host: str,
            port: int,
            timeout: int,
            read_max_chunk_size: int,
            ssl: Literal[True] | SSLContext | None,
            ws_uri_path: str | None = None,
        ) -> Self | None:
            del host, port, timeout, read_max_chunk_size, ssl, ws_uri_path
            nonlocal connect_attempts
            connect_attempts += 1
            return None if connect_attempts == 1 else cls()

        @staticmethod
        async def read_frames() -> AsyncGenerator[AnyServerFrame, None]:
            yield build_dataclass(ConnectedFrame)

    manager = EnrichedConnectionManager(
        connection_class=MockConnection,
        connect_retry_attempts=1,
        keep_alive_on_connection_failure=True,
    )

    frame, epoch = await anext(manager.read_frames_reconnecting())

    assert isinstance(frame, ConnectedFrame)
    assert epoch == 0
    assert connect_attempts == expected_connect_attempts


async def test_write_frame_reconnecting_raises() -> None:
    connection_close = mock.AsyncMock()
    write_frame_mock = mock.AsyncMock(
        side_effect=[
            build_dataclass(ConnectionLostError),
            build_dataclass(ConnectionLostError),
            build_dataclass(ConnectionLostError),
        ]
    )

    class MockConnection(BaseMockConnection):
        close = connection_close
        write_frame = write_frame_mock

    manager = EnrichedConnectionManager(connection_class=MockConnection)

    with pytest.raises(FailedAllWriteAttemptsError):
        await manager.write_frame_reconnecting(build_dataclass(ConnectFrame))

    assert connection_close.await_count == manager.write_retry_attempts


async def test_read_frames_reconnecting_closes_failed_connection() -> None:
    connection_close = mock.AsyncMock()
    read_attempts = 0

    class MockConnection(BaseMockConnection):
        close = connection_close

        @staticmethod
        async def read_frames() -> AsyncGenerator[AnyServerFrame, None]:
            nonlocal read_attempts
            read_attempts += 1
            if read_attempts == 1:
                raise build_dataclass(ConnectionLostError)
            yield build_dataclass(ConnectedFrame)

    manager = EnrichedConnectionManager(connection_class=MockConnection)

    frame, epoch = await anext(manager.read_frames_reconnecting())

    assert isinstance(frame, ConnectedFrame)
    assert epoch == 1
    connection_close.assert_awaited_once_with()


SIDE_EFFECTS = [
    (None,),
    (build_dataclass(ConnectionLostError), None),
    (build_dataclass(ConnectionLostError), build_dataclass(ConnectionLostError), None),
]


@pytest.mark.parametrize("side_effect", SIDE_EFFECTS)
async def test_write_heartbeat_reconnecting_ok(side_effect: tuple[ConnectionLostError | None, ...]) -> None:
    write_heartbeat_mock = mock.Mock(side_effect=side_effect)

    class MockConnection(BaseMockConnection):
        write_heartbeat = write_heartbeat_mock

    manager = EnrichedConnectionManager(connection_class=MockConnection)

    await manager.write_heartbeat_reconnecting()

    assert len(write_heartbeat_mock.mock_calls) == len(side_effect)


@pytest.mark.parametrize("side_effect", SIDE_EFFECTS)
async def test_write_frame_reconnecting_ok(side_effect: tuple[ConnectionLostError | None, ...]) -> None:
    write_frame_mock = mock.AsyncMock(side_effect=side_effect)

    class MockConnection(BaseMockConnection):
        write_frame = write_frame_mock

    manager = EnrichedConnectionManager(connection_class=MockConnection)

    await manager.write_frame_reconnecting(frame := build_dataclass(ConnectFrame))

    assert write_frame_mock.mock_calls == [mock.call(frame)] * len(side_effect)


@pytest.mark.parametrize("side_effect", SIDE_EFFECTS)
async def test_read_frames_reconnecting_ok(side_effect: tuple[ConnectionLostError | None, ...]) -> None:
    frames: list[AnyServerFrame] = [
        build_dataclass(ConnectedFrame),
        build_dataclass(MessageFrame),
        build_dataclass(ErrorFrame),
    ]
    attempt = -1

    class MockConnection(BaseMockConnection):
        @staticmethod
        async def read_frames() -> AsyncGenerator[AnyServerFrame, None]:
            nonlocal attempt
            attempt += 1
            current_effect = side_effect[attempt]
            if isinstance(current_effect, ConnectionLostError):
                raise current_effect
            for frame in frames:
                yield frame

    manager = EnrichedConnectionManager(connection_class=MockConnection)
    expected_epoch = sum(1 for effect in side_effect if isinstance(effect, ConnectionLostError))

    async def take_all_frames() -> AsyncIterable[tuple[AnyServerFrame, int]]:
        iterator = manager.read_frames_reconnecting()
        for _ in frames:
            yield await anext(iterator)

    assert [(frame, expected_epoch) for frame in frames] == [item async for item in take_all_frames()]


async def test_maybe_write_frame_connection_already_lost() -> None:
    manager = EnrichedConnectionManager(connection_class=BaseMockConnection)
    assert not await manager.maybe_write_frame(build_dataclass(ConnectFrame))


async def test_maybe_write_frame_connection_now_lost() -> None:
    class MockConnection(BaseMockConnection):
        write_frame = mock.AsyncMock(side_effect=[build_dataclass(ConnectionLostError)])

    async with EnrichedConnectionManager(connection_class=MockConnection) as manager:
        assert not await manager.maybe_write_frame(build_dataclass(ConnectFrame))


async def test_maybe_write_frame_ok() -> None:
    async with EnrichedConnectionManager(connection_class=BaseMockConnection) as manager:
        assert await manager.maybe_write_frame(build_dataclass(ConnectFrame))


async def test_no_message_restart_triggers_reconnect(monkeypatch: pytest.MonkeyPatch) -> None:
    frozen_time = [time.time()]
    monkeypatch.setattr("stompman.connection_manager._time", lambda: frozen_time[0])

    async with EnrichedConnectionManager(
        connection_class=BaseMockConnection, no_message_restart_interval=timedelta(seconds=10)
    ) as manager:
        frozen_time[0] += 11
        for _ in range(10):
            await asyncio.sleep(0)
        assert manager._reconnection_count >= 1
        old_monitor_task = manager._monitor_no_message_task
        await manager._get_active_connection_state()
        assert manager._monitor_no_message_task is not old_monitor_task


async def test_no_message_restart_does_not_trigger_when_messages_flow(monkeypatch: pytest.MonkeyPatch) -> None:
    frozen_time = [time.time()]
    monkeypatch.setattr("stompman.connection_manager._time", lambda: frozen_time[0])

    async with EnrichedConnectionManager(
        connection_class=BaseMockConnection, no_message_restart_interval=timedelta(seconds=10)
    ) as manager:
        initial_reconnection_count = manager._reconnection_count
        frozen_time[0] += 5
        manager._last_message_received_time = frozen_time[0]
        for _ in range(10):
            await asyncio.sleep(0)
        assert manager._reconnection_count == initial_reconnection_count


async def test_no_message_restart_disabled(monkeypatch: pytest.MonkeyPatch) -> None:
    frozen_time = [time.time()]
    monkeypatch.setattr("stompman.connection_manager._time", lambda: frozen_time[0])

    async with EnrichedConnectionManager(
        connection_class=BaseMockConnection, no_message_restart_interval=None
    ) as manager:
        assert manager._monitor_no_message_task is None
        frozen_time[0] += 99999
        for _ in range(10):
            await asyncio.sleep(0)
        assert manager._reconnection_count == 0


async def test_maybe_write_frame_logs_dropped_nack_at_error(
    caplog: pytest.LogCaptureFixture,
) -> None:
    manager = EnrichedConnectionManager(connection_class=BaseMockConnection)
    # no active connection state -> drop path 1
    with caplog.at_level(logging.ERROR, logger="stompman"):
        wrote = await manager.maybe_write_frame(stompman.NackFrame(headers={"id": "a", "subscription": "s"}))
    assert wrote is False
    assert any(r.levelno == logging.ERROR and "dropping nack" in r.message.lower() for r in caplog.records)


async def test_maybe_write_frame_logs_dropped_ack_at_warning(
    caplog: pytest.LogCaptureFixture,
) -> None:
    manager = EnrichedConnectionManager(connection_class=BaseMockConnection)
    with caplog.at_level(logging.WARNING, logger="stompman"):
        wrote = await manager.maybe_write_frame(stompman.AckFrame(headers={"id": "a", "subscription": "s"}))
    assert wrote is False
    assert any(r.levelno == logging.WARNING and "dropping ack" in r.message.lower() for r in caplog.records)


async def test_maybe_write_frame_logs_dropped_unsubscribe_at_info(
    caplog: pytest.LogCaptureFixture,
) -> None:
    manager = EnrichedConnectionManager(connection_class=BaseMockConnection)
    with caplog.at_level(logging.INFO, logger="stompman"):
        wrote = await manager.maybe_write_frame(stompman.UnsubscribeFrame(headers={"id": "s"}))
    assert wrote is False
    assert any(r.levelno == logging.INFO and "dropping unsubscribeframe" in r.message.lower() for r in caplog.records)


@dataclass(frozen=True, kw_only=True, slots=True)
class _AgreeingLifespan(AbstractConnectionLifespan):
    """A lifespan reporting negotiated server intervals, as `ConnectionLifespan.enter` does."""

    connection: AbstractConnection
    connection_parameters: stompman.ConnectionParameters
    set_heartbeat_interval: Callable[[Heartbeat], Any]
    server_heartbeat: Heartbeat

    async def enter(self) -> EstablishedConnectionResult:
        self.set_heartbeat_interval(self.server_heartbeat)
        return EstablishedConnectionResult(server_heartbeat=self.server_heartbeat)

    async def exit(self) -> None: ...


def _agreeing(receive_interval_ms: int) -> ConnectionLifespanFactory:
    return partial(
        _AgreeingLifespan,
        server_heartbeat=Heartbeat(will_send_interval_ms=receive_interval_ms, want_to_receive_interval_ms=0),
    )


async def test_server_heartbeat_check_reconnects_after_silence(monkeypatch: pytest.MonkeyPatch) -> None:
    frozen_time = [time.time()]
    monkeypatch.setattr("stompman.connection_manager._time", lambda: frozen_time[0])

    async with EnrichedConnectionManager(
        connection_class=BaseMockConnection, lifespan_factory=_agreeing(10), check_server_heartbeat=True
    ) as manager:
        first_state = manager._active_connection_state
        first_monitor = manager._monitor_server_heartbeat_task
        assert first_state is not None
        assert first_monitor is not None
        # Nothing read for longer than 3 agreed intervals (30 ms).
        frozen_time[0] += 1
        for _ in range(10):
            await asyncio.sleep(0)
        assert manager._reconnection_count == 1
        assert manager._active_connection_state is None
        # The next read/write uses the existing recovery path and starts a new monitor.
        second_state = await manager._get_active_connection_state()
        assert second_state is not first_state
        assert manager._monitor_server_heartbeat_task is not first_monitor
        assert second_state.is_alive(manager.check_server_alive_interval_factor)


async def test_server_heartbeat_check_keeps_a_connection_that_receives_data(monkeypatch: pytest.MonkeyPatch) -> None:
    frozen_time = [time.time()]
    monkeypatch.setattr("stompman.connection_manager._time", lambda: frozen_time[0])

    async with EnrichedConnectionManager(
        connection_class=BaseMockConnection, lifespan_factory=_agreeing(10), check_server_heartbeat=True
    ) as manager:
        state = manager._active_connection_state
        assert state is not None
        for _ in range(10):
            # STOMP 1.2: any new data received is an indication that the remote end is alive.
            frozen_time[0] += 0.01
            state.connection.last_read_time = frozen_time[0]
            await asyncio.sleep(0)
        assert manager._reconnection_count == 0


@pytest.mark.parametrize(
    ("check_server_heartbeat", "receive_interval_ms"),
    [(False, 10), (True, 0)],
)
async def test_server_heartbeat_check_inactive(
    monkeypatch: pytest.MonkeyPatch, *, check_server_heartbeat: bool, receive_interval_ms: int
) -> None:
    frozen_time = [time.time()]
    monkeypatch.setattr("stompman.connection_manager._time", lambda: frozen_time[0])

    async with EnrichedConnectionManager(
        connection_class=BaseMockConnection,
        lifespan_factory=_agreeing(receive_interval_ms),
        check_server_heartbeat=check_server_heartbeat,
    ) as manager:
        assert manager._monitor_server_heartbeat_task is None
        frozen_time[0] += 99999
        for _ in range(5):
            await asyncio.sleep(0)
        assert manager._reconnection_count == 0

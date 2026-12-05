import asyncio
from collections.abc import AsyncGenerator
from typing import Self
from unittest import mock

import pytest
import stompman
from stompman.connection import AbstractConnection

from test_stompman.conftest import BaseMockConnection, EnrichedClient

pytestmark = [pytest.mark.anyio, pytest.mark.timeout(10)]


@pytest.mark.parametrize("keep_alive", [False, True])
async def test_background_connect_survives_exhaustion_and_publishes_after_recovery(  # ruff: ignore[complex-structure]
    *, keep_alive: bool
) -> None:
    attempted = asyncio.Queue[None]()
    available = False

    class RecoveringConnection(AbstractConnection):
        def __init__(self) -> None:
            self.frames = asyncio.Queue[stompman.AnyServerFrame | stompman.ConnectionLostError]()

        @classmethod
        async def connect(cls, **kwargs: object) -> Self | None:
            attempted.put_nowait(None)
            if available:
                connection = cls()
                connections.put_nowait(connection)
                return connection
            return None

        async def write_frame(self, frame: stompman.AnyClientFrame) -> None:
            if isinstance(frame, stompman.ConnectFrame):
                self.frames.put_nowait(stompman.ConnectedFrame(headers={"version": "1.2", "heart-beat": "0,0"}))
            elif isinstance(frame, stompman.SendFrame | stompman.DisconnectFrame) and (
                receipt_id := frame.headers.get("receipt")
            ):
                self.frames.put_nowait(stompman.ReceiptFrame(headers={"receipt-id": receipt_id}))

        async def close(self) -> None: ...

        def write_heartbeat(self) -> None: ...

        async def read_frames(self) -> AsyncGenerator[stompman.AnyServerFrame, None]:
            while True:
                frame = await self.frames.get()
                if isinstance(frame, stompman.ConnectionLostError):
                    raise frame
                yield frame

    connections = asyncio.Queue[RecoveringConnection]()
    async with (
        asyncio.timeout(2),
        EnrichedClient(
            background_connect=True,
            connection_class=RecoveringConnection,
            connect_retry_attempts=1,
            connect_retry_interval=0,
            keep_alive_on_connection_failure=keep_alive,
        ) as client,
    ):
        for _ in range(3):
            await attempted.get()
        assert not client.is_alive()

        available = True
        first = await connections.get()
        await client.send(b"first", "queue", receipt_timeout=1)

        if not keep_alive:
            return

        available = False
        while not attempted.empty():
            attempted.get_nowait()
        first.frames.put_nowait(stompman.ConnectionLostError(reason="test outage"))
        for _ in range(3):
            await attempted.get()
        assert not client.is_alive()

        available = True
        await connections.get()
        await client.send(b"second", "queue", receipt_timeout=1)


@pytest.mark.parametrize("connect_pending", [True, False])
async def test_background_connect_shutdown_cancels_pending_dial_or_retry(*, connect_pending: bool) -> None:
    started = asyncio.Event()
    cancelled = asyncio.Event()

    async def dial(**kwargs: object) -> None:
        started.set()
        if connect_pending:
            try:
                await asyncio.Future()
            finally:
                cancelled.set()

    with mock.patch.object(BaseMockConnection, "connect", side_effect=dial) as connect:
        async with (
            asyncio.timeout(2),
            EnrichedClient(background_connect=True, connection_class=BaseMockConnection) as client,
        ):
            await started.wait()
            assert not client.is_alive()
        connect.assert_awaited_once()
        assert cancelled.is_set() is connect_pending


async def test_operations_keep_bounded_retries_before_first_connection() -> None:
    with mock.patch.object(BaseMockConnection, "connect", return_value=None):
        async with (
            asyncio.timeout(2),
            EnrichedClient(
                background_connect=True,
                connection_class=BaseMockConnection,
                connect_retry_attempts=1,
                connect_retry_interval=0,
            ) as client,
        ):
            with pytest.raises(stompman.FailedAllConnectAttemptsError):
                await client.send(b"offline", "queue", receipt_timeout=1)

            with pytest.raises(stompman.FailedAllConnectAttemptsError):
                await client.subscribe_with_manual_ack("queue", mock.AsyncMock())

            assert not client.is_alive()

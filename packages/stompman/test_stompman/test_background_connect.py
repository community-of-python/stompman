import asyncio
from collections.abc import AsyncGenerator
from unittest import mock

import pytest
import stompman
from stompman.connection import AbstractConnection

from test_stompman.conftest import BaseMockConnection, EnrichedClient

pytestmark = [pytest.mark.anyio, pytest.mark.timeout(10)]


class ReceiptConnection(AbstractConnection):
    connect = mock.AsyncMock()

    def __init__(self) -> None:
        self.handshake = asyncio.Event()
        self.frames = asyncio.Queue[stompman.AnyServerFrame | stompman.ConnectionLostError]()

    async def write_frame(self, frame: stompman.AnyClientFrame) -> None:
        if isinstance(frame, stompman.ConnectFrame):
            self.frames.put_nowait(stompman.ConnectedFrame(headers={"version": "1.2", "heart-beat": "0,0"}))
            self.handshake.set()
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

    def drop(self) -> None:
        self.frames.put_nowait(stompman.ConnectionLostError(reason="test outage"))


async def test_background_connect_retries_until_first_handshake() -> None:
    recovered = ReceiptConnection()
    dial_results = [None, None, None, recovered]

    with mock.patch.object(ReceiptConnection, "connect", side_effect=dial_results) as dial:
        async with (
            asyncio.timeout(2),
            EnrichedClient(
                background_connect=True,
                connection_class=ReceiptConnection,
                connect_retry_attempts=1,
                connect_retry_interval=0,
            ) as client,
        ):
            assert not client.is_alive()
            await recovered.handshake.wait()
            assert dial.await_count == len(dial_results)
            await client.send(b"first", "queue", receipt_timeout=1)


async def test_background_client_recovers_from_later_outage_with_keep_alive() -> None:
    first = ReceiptConnection()
    recovered = ReceiptConnection()
    dial_results = [first, None, None, None, recovered]

    with mock.patch.object(ReceiptConnection, "connect", side_effect=dial_results) as dial:
        async with (
            asyncio.timeout(2),
            EnrichedClient(
                background_connect=True,
                connection_class=ReceiptConnection,
                connect_retry_attempts=1,
                connect_retry_interval=0,
                keep_alive_on_connection_failure=True,
            ) as client,
        ):
            await first.handshake.wait()
            await client.send(b"first", "queue", receipt_timeout=1)

            first.drop()
            await recovered.handshake.wait()
            assert dial.await_count == len(dial_results)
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

import asyncio
from collections.abc import AsyncGenerator
from contextlib import asynccontextmanager, suppress
from dataclasses import dataclass, field

import pytest
import stompman
from faststream_stomp import StompBroker
from stompman.connection import Connection


@dataclass
class ScriptedBroker:
    withhold_first_connection: bool = True
    connections: int = 0
    second_handshake: asyncio.Event | None = None
    withheld_payloads: set[bytes] = field(default_factory=set)
    sends: list[tuple[int, bytes]] = field(default_factory=list)

    async def handle(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        self.connections += 1
        connection = self.connections
        try:
            await reader.readuntil(b"\x00")
            if connection > 1 and self.second_handshake is not None:
                await self.second_handshake.wait()
            writer.write(b"CONNECTED\nversion:1.2\nheart-beat:10,0\n\n\x00")
            await writer.drain()
            async with asyncio.TaskGroup() as tasks:
                heartbeat = tasks.create_task(self.send_heartbeats(writer))
                try:
                    with suppress(asyncio.IncompleteReadError, ConnectionError):
                        await self.read_commands(connection, reader, writer)
                finally:
                    heartbeat.cancel()
        finally:
            writer.close()
            with suppress(ConnectionError):
                await writer.wait_closed()

    async def read_commands(self, connection: int, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        while True:
            raw = (await reader.readuntil(b"\x00")).lstrip(b"\n")
            headers, body = raw[:-1].split(b"\n\n", 1)
            command, *lines = headers.split(b"\n")
            if command == b"SEND":
                self.sends.append((connection, body))
            if command == b"DISCONNECT" or (
                command == b"SEND"
                and (connection > 1 or not self.withhold_first_connection)
                and body not in self.withheld_payloads
            ):
                receipt = next(line.removeprefix(b"receipt:") for line in lines if line.startswith(b"receipt:"))
                writer.write(b"RECEIPT\nreceipt-id:" + receipt + b"\n\n\x00")
                await writer.drain()

    @staticmethod
    async def send_heartbeats(writer: asyncio.StreamWriter) -> None:
        with suppress(ConnectionError):
            while True:
                await asyncio.sleep(0.01)
                writer.write(b"\n")
                await writer.drain()


@asynccontextmanager
async def scripted_broker(
    connection_class: type[Connection] = Connection,
    *,
    receipt_timeout_recovery: stompman.ReceiptTimeoutRecovery | None = None,
) -> AsyncGenerator[tuple[ScriptedBroker, StompBroker], None]:
    script = ScriptedBroker()
    async with await asyncio.start_server(script.handle, "127.0.0.1", 0) as server:
        port = server.sockets[0].getsockname()[1]
        client = stompman.Client(
            [stompman.ConnectionParameters(host="127.0.0.1", port=port, login="", passcode="")],
            heartbeat=stompman.Heartbeat(0, 10),
            check_server_heartbeat=True,
            check_server_alive_interval_factor=10,
            connect_retry_interval=0,
            connection_class=connection_class,
            receipt_timeout_recovery=receipt_timeout_recovery,
        )
        broker = StompBroker(client)
        yield script, broker


@pytest.mark.anyio
async def test_receipt_timeouts_leave_a_heartbeating_connection_open() -> None:
    async with scripted_broker() as (script, broker), broker:
        for index in range(3):
            with pytest.raises(stompman.SendReceiptError) as failure:
                await broker.publish(str(index), "/queue/test", receipt_timeout=0.1)
            assert failure.value.reason == "timeout"
        assert script.connections == 1
        assert script.sends == [(1, b"0"), (1, b"1"), (1, b"2")]


@pytest.mark.anyio
async def test_auto_recovery_resets_on_receipt_and_respects_cooldown() -> None:
    policy = stompman.ReceiptTimeoutRecovery(consecutive_timeouts=3, cooldown_seconds=30)
    async with scripted_broker(receipt_timeout_recovery=policy) as (script, broker), broker:
        script.withhold_first_connection = False
        script.withheld_payloads.add(b"unconfirmed")

        async def send_without_receipt(count: int) -> set[stompman.ConnectionId]:
            connections = set()
            for _ in range(count):
                with pytest.raises(stompman.SendReceiptError) as failure:
                    await broker.publish(b"unconfirmed", "/queue/test", receipt_timeout=0.1)
                assert failure.value.reason == "timeout"
                assert failure.value.connection_id is not None
                connections.add(failure.value.connection_id)
            return connections

        confirmed: list[stompman.ConnectionId] = []
        first_connection = await send_without_receipt(2)
        await broker.publish(b"reset", "/queue/test", receipt_timeout=1, on_receipt=confirmed.append)
        assert set(confirmed) == first_connection
        assert await send_without_receipt(3) == first_connection

        await broker.publish(b"recovered", "/queue/test", receipt_timeout=1, on_receipt=confirmed.append)
        original, replacement = confirmed
        assert replacement not in first_connection

        assert await send_without_receipt(3) == {replacement}
        await broker.publish(b"still connected", "/queue/test", receipt_timeout=1, on_receipt=confirmed.append)
        assert confirmed == [original, replacement, replacement]


@pytest.mark.anyio
async def test_recover_timed_out_publish_without_replaying_it() -> None:
    async with scripted_broker() as (script, broker), broker:
        with pytest.raises(stompman.SendReceiptError) as failure:
            await broker.publish("first", "/queue/test", receipt_timeout=0.1)
        assert failure.value.reason == "timeout"
        connection_id = failure.value.connection_id
        assert connection_id is not None
        assert sorted(await asyncio.gather(*(broker.recycle_connection(connection_id) for _ in range(2)))) == [
            False,
            True,
        ]

        confirmed: list[stompman.ConnectionId] = []
        await broker.publish("second", "/queue/test", receipt_timeout=1, on_receipt=confirmed.append)
        assert len(confirmed) == 1
        assert confirmed[0] != connection_id
        assert not await broker.recycle_connection(connection_id)
        await broker.publish("third", "/queue/test", receipt_timeout=1)
        assert script.sends == [(1, b"first"), (2, b"second"), (2, b"third")]

    assert not await broker.recycle_connection(confirmed[0])


@pytest.mark.anyio
async def test_publish_waiting_for_replacement_reports_its_failure_connection() -> None:
    async with scripted_broker() as (script, broker), broker:
        script.second_handshake = asyncio.Event()
        script.withheld_payloads.add(b"second")
        with pytest.raises(stompman.SendReceiptError) as failure:
            await broker.publish("first", "/queue/test", receipt_timeout=0.1)
        first_connection = failure.value.connection_id
        assert first_connection is not None
        assert await broker.recycle_connection(first_connection)

        async def publish_during_reconnect() -> stompman.SendReceiptError:
            with pytest.raises(stompman.SendReceiptError) as second_failure:
                await broker.publish("second", "/queue/test", receipt_timeout=0.1)
            return second_failure.value

        async with asyncio.TaskGroup() as tasks:
            publish = tasks.create_task(publish_during_reconnect())
            await asyncio.sleep(0)
            assert not publish.done()
            script.second_handshake.set()

        second_failure = publish.result()
        assert second_failure.reason == "timeout"
        assert second_failure.connection_id is not None
        assert second_failure.connection_id != first_connection
        confirmed: list[stompman.ConnectionId] = []
        await broker.publish("third", "/queue/test", receipt_timeout=1, on_receipt=confirmed.append)
        assert confirmed == [second_failure.connection_id]
        assert script.sends == [(1, b"first"), (2, b"second"), (2, b"third")]


@pytest.mark.anyio
async def test_shutdown_waits_for_recovery_cleanup_after_caller_cancels() -> None:
    close_started = asyncio.Event()
    release_close = asyncio.Event()
    close_completed = asyncio.Event()

    class SlowCloseConnection(Connection):
        async def close(self) -> None:
            if close_started.is_set():
                await super().close()
                return
            close_started.set()
            await release_close.wait()
            await super().close()
            close_completed.set()

    async with scripted_broker(SlowCloseConnection) as (_, broker), asyncio.timeout(3):
        async with broker:
            with pytest.raises(stompman.SendReceiptError) as failure:
                await broker.publish("first", "/queue/test", receipt_timeout=0.1)
            connection_id = failure.value.connection_id
            assert connection_id is not None
            async with asyncio.TaskGroup() as tasks:
                recovery = tasks.create_task(broker.recycle_connection(connection_id))
                await close_started.wait()
                recovery.cancel()
            asyncio.get_running_loop().call_soon(release_close.set)
        assert close_completed.is_set()
        assert not await broker.recycle_connection(connection_id)

import asyncio
import logging
import typing
from collections.abc import AsyncGenerator
from contextlib import asynccontextmanager
from dataclasses import dataclass
from typing import TYPE_CHECKING, Annotated, assert_never
from unittest import mock
from uuid import uuid4

import faker
import faststream_stomp
import pydantic
import pytest
import stompman
from asgi_lifespan import LifespanManager
from faststream import BaseMiddleware, Context, FastStream
from faststream.asgi import AsgiFastStream
from faststream.exceptions import AckMessage, NackMessage, RejectMessage
from faststream.message import gen_cor_id
from faststream_stomp.models import StompStreamMessage
from faststream_stomp.router import StompRoutePublisher
from polyfactory.factories.pydantic_factory import ModelFactory
from stompman.connection import Connection

if TYPE_CHECKING:
    from faststream_stomp.broker import StompBroker

pytestmark = pytest.mark.anyio


@pytest.fixture
def broker(first_server_connection_parameters: stompman.ConnectionParameters) -> faststream_stomp.StompBroker:
    return faststream_stomp.StompBroker(
        stompman.Client([first_server_connection_parameters], connect_retry_attempts=10)
    )


@asynccontextmanager
async def run_faststream_app(application: FastStream) -> AsyncGenerator[None, None]:
    async with asyncio.TaskGroup() as task_group:
        run_task = task_group.create_task(application.run())
        try:
            yield
        finally:
            application.exit()
            await asyncio.wait([run_task])


async def test_publisher_starts_before_first_handshake(
    first_server_connection_parameters: stompman.ConnectionParameters, faker: faker.Faker
) -> None:
    dial = Connection.connect
    client = stompman.Client(
        [first_server_connection_parameters],
        background_connect=True,
        connect_retry_attempts=1,
        connect_retry_interval=1,
    )
    broker = faststream_stomp.StompBroker(client)

    with mock.patch.object(Connection, "connect", return_value=None) as unavailable:
        async with asyncio.timeout(10):
            await broker.start()
            try:
                assert not await broker.ping(timeout=0.1)
                unavailable.assert_awaited()
                unavailable.side_effect = dial
                assert await broker.ping(timeout=5)
                await broker.publish(b"recovered", faker.pystr(), receipt_timeout=2)
            finally:
                await broker.stop()


async def test_artemis_recovery_does_not_replay_sends_with_dropped_receipts(
    first_server_connection_parameters: stompman.ConnectionParameters,
) -> None:
    destination = f"receipt-recovery-{uuid4()}"
    messages: asyncio.Queue[bytes] = asyncio.Queue()
    producer = stompman.Client([first_server_connection_parameters], connect_retry_interval=0)
    broker = faststream_stomp.StompBroker(
        producer,
        receipt_timeout_recovery=stompman.ReceiptTimeoutRecovery(consecutive_timeouts=3, cooldown_seconds=30),
    )
    consumer = stompman.Client([first_server_connection_parameters], max_concurrent_handlers=1)
    original_payloads = [b"first", b"second", b"third"]
    recovery_payload = b"after recovery"

    async def collect(frame: stompman.MessageFrame) -> None:
        await messages.put(frame.body)

    async with consumer, broker:
        subscription = await consumer.subscribe(
            destination,
            collect,
            ack="auto",
            receipt_timeout=5,
            on_suppressed_exception=lambda error, _: pytest.fail(str(error)),
        )
        try:
            failed_connections: set[stompman.ConnectionId] = set()
            for payload in original_payloads:
                with pytest.raises(stompman.SendReceiptError) as failure:
                    await broker.publish(
                        payload,
                        destination,
                        headers={"test-drop-stomp-receipt": "true"},
                        receipt_timeout=0.25,
                    )
                assert failure.value.reason == "timeout"
                assert failure.value.connection_id is not None
                failed_connections.add(failure.value.connection_id)

            assert len(failed_connections) == 1
            (original_connection,) = failed_connections
            async with asyncio.timeout(5):
                delivered = [await messages.get() for _ in original_payloads]
            assert delivered == original_payloads

            confirmed: list[stompman.ConnectionId] = []
            await broker.publish(recovery_payload, destination, receipt_timeout=5, on_receipt=confirmed.append)
            assert len(confirmed) == 1
            assert confirmed[0] != original_connection
            async with asyncio.timeout(5):
                assert await messages.get() == recovery_payload
            with pytest.raises(TimeoutError):
                async with asyncio.timeout(0.25):
                    await messages.get()
        finally:
            await subscription.unsubscribe()


@pytest.mark.parametrize("publish_method", ["regular", "batch", "broker_regular", "broker_batch"])
async def test_simple_publish(
    faker: faker.Faker,
    broker: faststream_stomp.StompBroker,
    publish_method: typing.Literal["regular", "batch", "broker_regular", "broker_batch"],
) -> None:
    app = FastStream(broker)
    destination = faker.pystr()
    publisher = broker.publisher(destination)
    event = asyncio.Event()
    sent_bodies = [faker.pystr() for _ in range(faker.pyint(min_value=3, max_value=10))]
    received_bodies = []

    @broker.subscriber(destination)
    def handle_destination(body: str, message: stompman.MessageFrame = Context("message.raw_message")) -> None:  # noqa: B008
        received_bodies.append(body)
        if len(received_bodies) == len(sent_bodies):
            event.set()

    @app.after_startup
    async def _() -> None:
        await broker.connect()
        match publish_method:
            case "regular":
                for one_body in sent_bodies:
                    await publisher.publish(one_body.encode(), correlation_id=gen_cor_id())
            case "batch":
                await publisher.publish_batch(*sent_bodies, correlation_id=gen_cor_id())
            case "broker_regular":
                for one_body in sent_bodies:
                    await broker.publish(one_body.encode(), destination, correlation_id=gen_cor_id())
            case "broker_batch":
                await broker.publish_batch(*sent_bodies, destination=destination, correlation_id=gen_cor_id())
            case _:  # pragma: no cover
                assert_never(publish_method)

    async with asyncio.timeout(10), run_faststream_app(app):
        await event.wait()
    assert sorted(received_bodies) == sorted(sent_bodies)


async def test_republish(faker: faker.Faker, broker: faststream_stomp.StompBroker) -> None:
    app = FastStream(broker)
    broker.add_middleware(BaseMiddleware)
    expected_body, first_destination, second_destination = faker.pystr(), faker.pystr(), faker.pystr()
    first_publisher, second_publisher = broker.publisher(first_destination), broker.publisher(second_destination)
    event = asyncio.Event()

    @broker.subscriber(first_destination)
    @second_publisher
    def handle_first_destination(body: str) -> str:
        return body

    @broker.subscriber(second_destination)
    def handle_second_destination(body: str) -> None:
        assert body == expected_body
        event.set()

    @app.after_startup
    async def _() -> None:
        await broker.connect()
        await first_publisher.publish(expected_body.encode())

    async with asyncio.timeout(10), run_faststream_app(app):
        await event.wait()


async def test_router(faker: faker.Faker, broker: faststream_stomp.StompBroker) -> None:
    expected_body, prefix, destination = faker.pystr(), faker.pystr(), faker.pystr()

    def route(body: str, message: stompman.MessageFrame = Context("message.raw_message")) -> bytes:  # noqa: B008
        assert body == expected_body
        event.set()
        return message.body

    router = faststream_stomp.StompRouter(
        prefix=prefix,
        handlers=[faststream_stomp.StompRoute(route, destination, publishers=[StompRoutePublisher(faker.pystr())])],
    )
    publisher = router.publisher(destination)

    broker.include_router(router)
    app = FastStream(broker)
    event = asyncio.Event()

    @app.after_startup
    async def _() -> None:
        await broker.connect()
        await publisher.publish(expected_body)

    async with asyncio.timeout(1), run_faststream_app(app):
        await event.wait()


async def test_broker_close(broker: faststream_stomp.StompBroker) -> None:
    async with broker:
        pass


async def test_subscriber_lifespan(faker: faker.Faker, broker: faststream_stomp.StompBroker) -> None:
    @broker.subscriber(faker.pystr())
    def handle() -> None: ...

    await broker.start()
    await broker.stop()


class TestPing:
    async def test_ok(self, broker: faststream_stomp.StompBroker) -> None:
        async with broker:
            assert await broker.ping()

    async def test_no_connection(self, broker: faststream_stomp.StompBroker) -> None:
        assert not await broker.ping()

    async def test_timeout(self, broker: faststream_stomp.StompBroker) -> None:
        async with broker:
            assert not await broker.ping(0)


@pytest.mark.parametrize("exception", [Exception, NackMessage, AckMessage, RejectMessage])
async def test_ack_nack_reject_exception(
    faker: faker.Faker, broker: faststream_stomp.StompBroker, exception: type[Exception]
) -> None:
    event = asyncio.Event()

    @broker.subscriber(destination := faker.pystr())
    def handle_destination() -> None:
        event.set()
        raise exception

    async with broker:
        await broker.start()
        await broker.publish(faker.pystr(), destination)
        await event.wait()
        await asyncio.sleep(0)
        await asyncio.sleep(0)


@pytest.mark.parametrize("method_name", ["ack", "nack", "reject"])
async def test_ack_nack_reject_method_call(
    faker: faker.Faker, broker: faststream_stomp.StompBroker, method_name: str
) -> None:
    event = asyncio.Event()

    @broker.subscriber(destination := faker.pystr())
    async def handle_destination(message: Annotated[StompStreamMessage, Context()]) -> None:
        await getattr(message, method_name)()
        event.set()

    async with broker:
        await broker.start()
        await broker.publish(faker.pystr(), destination)
        await event.wait()


class TestLogging:
    async def test_ok(
        self, monkeypatch: pytest.MonkeyPatch, request: pytest.FixtureRequest, faker: faker.Faker
    ) -> None:
        monkeypatch.delenv("PYTEST_CURRENT_TEST")
        broker: StompBroker = request.getfixturevalue("broker")
        broker.config.logger.logger = mock.Mock(log=(log_mock := mock.Mock()), handlers=[])

        @broker.subscriber(destination := faker.pystr())
        def handle_destination() -> None: ...

        async with broker:
            await broker.start()

        assert log_mock.mock_calls == [
            mock.call(
                logging.INFO,
                "`HandleDestination` waiting for messages",
                extra={"destination": destination, "message_id": ""},
                exc_info=None,
            )
        ]

    async def test_raises(
        self, monkeypatch: pytest.MonkeyPatch, request: pytest.FixtureRequest, faker: faker.Faker
    ) -> None:
        monkeypatch.delenv("PYTEST_CURRENT_TEST")
        broker: StompBroker = request.getfixturevalue("broker")
        broker.config.broker_config.logger = mock.Mock(log=(log_mock := mock.Mock()))
        event = asyncio.Event()
        message_id: str | None = None

        @dataclass
        class MyError(Exception): ...

        @broker.subscriber(destination := faker.pystr())
        def handle_destination(message_frame: Annotated[stompman.MessageFrame, Context("message.raw_message")]) -> None:
            nonlocal message_id
            message_id = message_frame.headers["message-id"]
            event.set()
            raise MyError

        async with broker:
            await broker.start()
            await broker.publish(faker.pystr(), destination)
            await event.wait()
            await asyncio.sleep(0)
            await asyncio.sleep(0)

        assert message_id
        extra = {"destination": destination, "message_id": message_id}
        assert log_mock.mock_calls[-3:] == [
            mock.call("Received", extra=extra),
            mock.call(message="MyError: ", extra=extra, exc_info=MyError(), log_level=logging.ERROR),
            mock.call(message="Processed", extra=extra),
        ]


async def test_broker_connect_twice(broker: faststream_stomp.StompBroker) -> None:
    app = AsgiFastStream(broker, on_startup=[broker.connect])
    async with LifespanManager(app):
        pass


async def test_publish_pydantic(faker: faker.Faker, broker: faststream_stomp.StompBroker) -> None:
    class SomePydanticModel(pydantic.BaseModel):
        foo: str

    async with broker:
        await broker.publish(ModelFactory.create_factory(SomePydanticModel).build(), faker.pystr())

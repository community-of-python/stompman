import asyncio
import logging
import types
import typing
from collections.abc import Callable, Iterable, Sequence
from typing import Any

import anyio
import stompman
from fast_depends.dependencies import Dependant
from faststream import BaseMiddleware, ContextRepo, PublishType
from faststream._internal.basic_types import LoggerProto, SendableMessage
from faststream._internal.broker import BrokerUsecase
from faststream._internal.broker.registrator import Registrator
from faststream._internal.configs import BrokerConfig
from faststream._internal.constants import EMPTY
from faststream._internal.di import FastDependsConfig
from faststream._internal.logger import DefaultLoggerStorage, make_logger_state
from faststream._internal.logger.logging import get_broker_logger
from faststream._internal.types import BrokerMiddleware, CustomCallable
from faststream.security import BaseSecurity
from faststream.specification.schema import BrokerSpec
from faststream.specification.schema.extra import Tag, TagDict

from faststream_stomp.models import BrokerConfigWithStompClient, StompPublishCommand
from faststream_stomp.publisher import StompProducer, StompPublisher
from faststream_stomp.registrator import StompRegistrator
from faststream_stomp.subscriber import StompSubscriber


class StompSecurity(BaseSecurity):
    def __init__(self) -> None:
        self.ssl_context = None
        self.use_ssl = False

    def get_requirement(self) -> list[dict[str, Any]]:  # noqa: PLR6301
        return [{"user-password": []}]

    def get_schema(self) -> dict[str, dict[str, str]]:  # noqa: PLR6301
        return {"user-password": {"type": "userPassword"}}


def _handle_listen_task_done(listen_task: asyncio.Task[None]) -> None:
    # Not sure how to test this. See https://github.com/community-of-python/stompman/pull/117#issuecomment-2983584449.
    try:
        task_exception = listen_task.exception()
    except asyncio.CancelledError:
        return
    if task_exception is None:
        return
    if isinstance(task_exception, ExceptionGroup) and isinstance(
        task_exception.exceptions[0],
        stompman.FailedAllConnectAttemptsError,
    ):
        raise SystemExit(1)
    logging.getLogger("faststream.stomp").error("listen task exited with unhandled exception", exc_info=task_exception)


class StompParamsStorage(DefaultLoggerStorage):
    __max_msg_id_ln = -1
    _max_channel_name = 4

    def get_logger(self, *, context: ContextRepo) -> LoggerProto:
        if logger := self._get_logger_ref():
            return logger
        logger = get_broker_logger(
            name="stomp",
            default_context={"destination": "", "message_id": ""},
            message_id_ln=self.__max_msg_id_ln,
            fmt=(
                "%(asctime)s %(levelname)-8s - "
                f"%(destination)-{self._max_channel_name}s | "
                f"%(message_id)-{self.__max_msg_id_ln}s "
                "- %(message)s"
            ),
            context=context,
            log_level=self.logger_log_level,
        )
        self._logger_ref.add(logger)
        return logger


class StompBroker(
    StompRegistrator,
    BrokerUsecase[
        stompman.MessageFrame,
        stompman.Client,
        BrokerConfig,  # Using BrokerConfig to avoid typing issues when passing broker to FastStream app
    ],
):
    _subscribers: list[StompSubscriber]  # type: ignore[assignment]
    _publishers: list[StompPublisher]  # type: ignore[assignment]

    def __init__(
        self,
        client: stompman.Client,
        *,
        decoder: CustomCallable | None = None,
        parser: CustomCallable | None = None,
        dependencies: Sequence[Dependant] = (),
        middlewares: Sequence[type[BaseMiddleware] | BrokerMiddleware[stompman.MessageFrame, StompPublishCommand]] = (),
        graceful_timeout: float | None = 15.0,
        routers: Sequence[Registrator[stompman.MessageFrame]] = (),
        add_content_length: bool = True,
        receipt_timeout: float | None = None,
        receipt_timeout_recovery: "stompman.ReceiptTimeoutRecovery | None" = None,
        # Logging args
        logger: LoggerProto | None = EMPTY,
        log_level: int = logging.INFO,
        # FastDepends args
        apply_types: bool = True,
        # AsyncAPI args
        description: str | None = None,
        tags: Iterable[Tag | TagDict] = (),
    ) -> None:
        if receipt_timeout_recovery is not None:
            client.receipt_timeout_recovery = receipt_timeout_recovery
        fd_config = FastDependsConfig(use_fastdepends=apply_types)
        broker_config = BrokerConfigWithStompClient(
            broker_middlewares=middlewares,  # type: ignore[arg-type]
            broker_parser=parser,
            broker_decoder=decoder,
            logger=make_logger_state(
                logger=logger,
                log_level=log_level,
                default_storage_cls=StompParamsStorage,  # type: ignore[type-abstract]
            ),
            fd_config=fd_config,
            broker_dependencies=dependencies,
            graceful_timeout=graceful_timeout,
            extra_context={"broker": self},
            producer=StompProducer(
                client=client,
                serializer=fd_config._serializer,
                add_content_length=add_content_length,
                receipt_timeout=receipt_timeout,
            ),
            client=client,
        )
        specification = BrokerSpec(
            url=[f"{one_server.host}:{one_server.port}" for one_server in broker_config.client.servers],
            protocol="STOMP",
            protocol_version="1.2",
            description=description,
            tags=tags,
            security=StompSecurity(),
        )

        super().__init__(config=broker_config, specification=specification, routers=routers)
        self._attempted_to_connect = False
        self._stopping = False

    async def _connect(self) -> stompman.Client:
        if self._attempted_to_connect:
            return self.config.broker_config.client
        self._attempted_to_connect = True
        await self.config.broker_config.client.__aenter__()
        self.config.broker_config.client._listen_task.add_done_callback(_handle_listen_task_done)
        return self.config.broker_config.client

    async def start(self) -> None:
        await self.connect()
        await super().start()

    async def stop(
        self,
        exc_type: type[BaseException] | None = None,
        exc_val: BaseException | None = None,
        exc_tb: types.TracebackType | None = None,
    ) -> None:
        self._stopping = True
        for sub in self.subscribers:
            await sub.stop()
        if self._connection:
            await self._connection.__aexit__(exc_type, exc_val, exc_tb)
        self.running = False

    async def ping(self, timeout: float | None = None) -> bool:
        # broker can be stuck in stopping state
        if self._stopping:
            return False

        sleep_time = (timeout or 10) / 10
        with anyio.move_on_after(timeout) as cancel_scope:
            if self._connection is None:
                return False

            while True:
                if cancel_scope.cancel_called:
                    return False

                if self._connection.is_alive():
                    return True

                await anyio.sleep(sleep_time)  # pragma: no cover

        return False  # pragma: no cover

    async def recycle_connection(self, connection_id: "stompman.ConnectionId") -> bool:
        """Invalidate the identified active connection within this broker lifecycle."""
        if self._stopping or self._connection is None:
            return False
        return await self._connection.recycle_connection(connection_id)

    async def publish(
        self,
        message: SendableMessage,
        destination: str,
        *,
        correlation_id: str | None = None,
        headers: dict[str, str] | None = None,
        add_content_length: bool | None = None,
        receipt_timeout: float | None = None,
        send_timeout: float | None = None,
        on_receipt: "Callable[[stompman.ConnectionId], None] | None" = None,
    ) -> None:
        publish_command = StompPublishCommand(
            message,
            _publish_type=PublishType.PUBLISH,
            destination=destination,
            correlation_id=correlation_id,
            headers=headers,
            add_content_length=add_content_length,
            receipt_timeout=receipt_timeout,
            send_timeout=send_timeout,
            on_receipt=on_receipt,
        )
        return typing.cast("None", await self._basic_publish(publish_command, producer=self.config.producer))

    async def request(  # type: ignore[override]
        self,
        message: SendableMessage,
        destination: str,
        *,
        correlation_id: str | None = None,
        headers: dict[str, str] | None = None,
        add_content_length: bool | None = None,
        receipt_timeout: float | None = None,
    ) -> Any:  # noqa: ANN401
        publish_command = StompPublishCommand(
            message,
            _publish_type=PublishType.REQUEST,
            destination=destination,
            correlation_id=correlation_id,
            headers=headers,
            add_content_length=add_content_length,
            receipt_timeout=receipt_timeout,
        )
        return await self._basic_request(publish_command, producer=self.config.producer)

    async def publish_batch(  # type: ignore[override]
        self,
        *messages: SendableMessage,
        destination: str,
        correlation_id: str | None = None,
        headers: dict[str, str] | None = None,
        add_content_length: bool | None = None,
    ) -> None:
        publish_command = StompPublishCommand(
            *messages,
            _publish_type=PublishType.PUBLISH,
            destination=destination,
            correlation_id=correlation_id,
            headers=headers,
            add_content_length=add_content_length,
        )
        return typing.cast("None", await self._basic_publish_batch(publish_command, producer=self.config.producer))

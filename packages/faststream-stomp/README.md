# FastStream STOMP broker

## How To Use

Install the package:

```sh
uv add faststream-stomp
poetry add faststream-stomp
```

Basic usage:

```python
import asyncio

import faststream
import faststream_stomp
import stompman

server = stompman.ConnectionParameters(host="127.0.0.1", port=61616, login="admin", passcode="password")
broker = faststream_stomp.StompBroker(stompman.Client([server]))


@broker.subscriber("first")
@broker.publisher("second")
def _(message: str) -> str:
    print(message)  # this will print message from startup
    return "Hi from first handler!"


@broker.subscriber("second")
def _(message: str) -> None:
    print(message)  # this will print message from first handler


app = faststream.FastStream(broker)


@app.after_startup
async def send_first_message() -> None:
    await broker.connect()
    await broker.publish("Hi from startup!", "first")


if __name__ == "__main__":
    asyncio.run(app.run())
```

Also there are `StompRouter` and `TestStompBroker` for testing. It works similarly to built-in brokers from FastStream, I recommend to read the original [FastStream documentation](https://faststream.airt.ai/latest/getting-started).

By default, published frames include the STOMP `content-length` header. You can change this for the whole broker or
override it for a publisher or individual publish call:

```python
broker = faststream_stomp.StompBroker(stompman.Client([server]), add_content_length=False)
publisher = broker.publisher("events", add_content_length=True)

await broker.publish("text message", "events", add_content_length=False)
await publisher.publish("bytes message")
```

Use `reply_add_content_length` on `subscriber()` when automatic replies need a different setting. The same options
are available for batch publishing and delayed `StompRoute`/`StompRoutePublisher` registrations. Per-call settings
override publisher or subscriber reply defaults, which in turn override the broker default.

### Confirming publication

By default `publish()` returns once the frame has been written to the socket, which does not mean the broker
accepted the message. Pass `receipt_timeout` to wait for the broker's STOMP `RECEIPT` instead. It follows the same precedence as
`add_content_length`: per-call, then publisher, then broker default.

```python
broker = faststream_stomp.StompBroker(stompman.Client([server]), receipt_timeout=3.0)
publisher = broker.publisher("events", receipt_timeout=5.0)

await broker.publish("text message", "events", receipt_timeout=1.0)
await publisher.publish("another message")
```

The default is `None` everywhere, which preserves the existing behavior. A failed confirmation raises
`stompman.SendReceiptError` from `publish()`, with `reason` equal to `rejected`, `timeout`, or `connection_lost`.

Use `send_timeout` on an individual `publish()` call to bound connection restoration and receipt waiting together.
It requires an effective `receipt_timeout`. An elapsed send deadline before the write raises `TimeoutError`,
while an elapsed deadline after a write attempt raises `stompman.SendReceiptError`.

An uncorrelated broker error, `timeout` or `connection_lost` is an ambiguous outcome: the broker may have accepted the message even though its
receipt was lost. Nothing is replayed automatically: give each application event a stable ID and deduplicate in the
broker or downstream consumer if you retry. `JMSCorrelationID` alone does not deduplicate anything. And a receipt only
means the broker took ownership: it does not mean a consumer has processed the message.

`receipt_timeout` is not available for batch publishing, which publishes inside a transaction: a receipt for a
transactional `SEND` says nothing about whether the `COMMIT` succeeded. A broker or publisher default is ignored there
rather than silently claiming confirmation.

### Caveats

- When exception is raised in consumer handler, the message will be nacked (FastStream doesn't do this by default)

### Recovering after a SEND receipt timeout

A broker may keep sending heartbeats while it stops acknowledging sends. Handle
`stompman.SendReceiptError` in your application and pass its `connection_id` to
`await broker.recycle_connection(connection_id)` when your recovery policy calls for it.
The broker stays in the same lifecycle and the failed message is never replayed by recovery.

To enable automatic recovery without service-side counting, configure the broker:

```python
broker = faststream_stomp.StompBroker(
    stompman.Client([server]),
    receipt_timeout=3.0,
    receipt_timeout_recovery=stompman.ReceiptTimeoutRecovery(
        consecutive_timeouts=3,
        cooldown_seconds=30,
    ),
)
```

The broker option overrides the supplied client's policy. Omitting it uses the client's policy,
which is disabled by default. A successful SEND receipt resets the count for the sending connection.
A receipt timeout still raises `SendReceiptError`, including when it triggers recovery.

Pass a synchronous `on_receipt` callback to `broker.publish()` with a per-publish or broker-wide
`receipt_timeout` to receive the connection identifier on successful confirmation.

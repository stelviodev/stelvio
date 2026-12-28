"""Tests for the Lambda function stub that forwards invocations to local dev server."""

import asyncio
import base64
import contextlib
import json
import threading
import time
from types import SimpleNamespace
from unittest.mock import ANY, AsyncMock, MagicMock, patch

import pytest
import websockets
from websockets.asyncio.server import serve

from stelvio.bridge._chunking import MAX_CHUNK_SIZE, split_message

from .conftest import Socket, sent_events

TEST_EPOCH_DEADLINE_MS = 1768780800000  # 2026-01-18 00:00:00 UTC
ACK = '{"type":"connection_ack"}'
SUBSCRIBED = '{"type":"subscribe_success","id":"response-sub"}'
OK = {"statusCode": 200, "body": "ok"}
HTTP_GET = {"httpMethod": "GET", "requestContext": {"stage": "v1"}}


def _run(coro):
    return asyncio.get_event_loop().run_until_complete(coro)


def make_lambda_context(request_id: str = "req-123") -> SimpleNamespace:
    """Create a realistic Lambda context object for testing."""
    return SimpleNamespace(
        aws_request_id=request_id,
        identity=None,
        client_context=None,
        invoked_function_arn="arn:aws:lambda:us-east-1:123456789:function:test",
        _epoch_deadline_time_in_ms=0,
        tenant_id=None,
        get_remaining_time_in_millis=lambda: 30_000,
    )


def answer(sent):
    """The local server's success for the stub's last request."""
    request_id = sent_events(sent)[-1]["requestId"]
    event = {"requestId": request_id, "success": True, "result": json.dumps(OK)}
    return json.dumps({"type": "data", "event": json.dumps(event)})


def assert_subscribed(ws):
    assert any(message.get("type") == "subscribe" for message in ws.sent), (
        "New AppSync connection did not subscribe to the response channel"
    )


def test_handler_reuses_one_connection_for_two_calls(reset_global_state, monkeypatch):
    stub = reset_global_state
    ws = Socket([ACK, SUBSCRIBED, answer, ACK, answer])
    connect = AsyncMock(return_value=ws)
    monkeypatch.setattr(stub.websockets, "connect", connect)

    assert stub.handler({}, make_lambda_context("first")) == OK
    assert stub.handler({}, make_lambda_context("second")) == OK

    connect.assert_awaited_once()
    assert_subscribed(ws)


def test_stub_connections_disable_background_pings(reset_global_state, monkeypatch):
    stub = reset_global_state
    ws = Socket([ACK, SUBSCRIBED, answer])
    connect = AsyncMock(return_value=ws)
    monkeypatch.setattr(stub.websockets, "connect", connect)

    assert stub.handler({}, make_lambda_context("first")) == OK

    assert connect.call_args.kwargs.get("ping_interval", object()) is None
    assert_subscribed(ws)


def test_handler_recovers_after_a_failed_reconnect(reset_global_state, monkeypatch):
    stub = reset_global_state
    old = Socket([ACK, SUBSCRIBED, answer])
    healthy = Socket([ACK, SUBSCRIBED, answer])
    monkeypatch.setattr(
        stub.websockets,
        "connect",
        AsyncMock(side_effect=[old, ConnectionError("Connection failed"), healthy]),
    )

    assert stub.handler({}, make_lambda_context("first")) == OK
    failed = stub.handler(HTTP_GET, make_lambda_context("second"))
    assert failed["statusCode"] == 500
    assert json.loads(failed["body"])["error"] == "Failed to connect to AppSync: Connection failed"
    assert stub.handler({}, make_lambda_context("third")) == OK

    old.transport.abort.assert_called_once_with()
    assert_subscribed(old)
    assert_subscribed(healthy)


def test_handler_recovers_after_a_failed_subscription(reset_global_state, monkeypatch):
    stub = reset_global_state
    rejected = Socket([ACK, '{"type":"subscribe_error","errors":[{"message":"denied"}]}'])
    healthy = Socket([ACK, SUBSCRIBED, answer])
    monkeypatch.setattr(stub.websockets, "connect", AsyncMock(side_effect=[rejected, healthy]))

    failed = stub.handler(HTTP_GET, make_lambda_context("first"))
    assert failed["statusCode"] == 500
    assert json.loads(failed["body"])["error"] == (
        "Failed to subscribe: AppSync subscribe to '/stelvio/test-app/dev/out' failed: "
        "[{'message': 'denied'}]"
    )
    rejected.transport.abort.assert_called_once_with()
    assert stub.handler({}, make_lambda_context("second")) == OK

    assert_subscribed(rejected)
    assert_subscribed(healthy)


def test_call_after_a_timeout_gets_its_answer_on_a_new_connection(reset_global_state, monkeypatch):
    stub = reset_global_state
    silent = Socket([ACK, SUBSCRIBED])
    healthy = Socket([ACK, SUBSCRIBED, answer])
    monkeypatch.setattr(stub.websockets, "connect", AsyncMock(side_effect=[silent, healthy]))
    first = make_lambda_context("first")
    first.get_remaining_time_in_millis = lambda: 600

    result = stub.handler(HTTP_GET, first)

    assert result["statusCode"] == 500
    assert json.loads(result["body"])["error"] == "Local dev server did not respond within 0.1 s"
    silent.transport.abort.assert_called_once_with()
    assert stub.handler({}, make_lambda_context("second")) == OK
    assert_subscribed(silent)
    assert_subscribed(healthy)


@pytest.mark.parametrize(
    ("errors", "shown"), [('["denied"]', "['denied']"), ("null", "[]")], ids=["listed", "null"]
)
def test_refused_request_fails_at_once_and_the_next_call_works(
    reset_global_state, monkeypatch, errors, shown
):
    stub = reset_global_state
    # AppSync refuses each part of a large request on its own
    refusal = f'{{"type":"publish_error","errors":{errors}}}'
    refusing = Socket([ACK, SUBSCRIBED, refusal, refusal])
    healthy = Socket([ACK, SUBSCRIBED, answer])
    monkeypatch.setattr(stub.websockets, "connect", AsyncMock(side_effect=[refusing, healthy]))

    result = stub.handler(HTTP_GET, make_lambda_context("first"))

    assert json.loads(result["body"]) == {
        "error": f"AppSync refused the request, so nothing was run: {shown}",
        "hint": "The usual cause is half an emoji in a text of the event, from a client that cut "
        "the text in the middle of one. Send the text whole.",
    }
    refusing.transport.abort.assert_called_once_with()
    assert stub.handler({}, make_lambda_context("second")) == OK


def test_connection_that_still_answers_is_kept_for_hours(reset_global_state, monkeypatch):
    stub = reset_global_state
    ws = Socket([ACK, SUBSCRIBED, answer, ACK, answer])
    connect = AsyncMock(return_value=ws)
    monkeypatch.setattr(stub.websockets, "connect", connect)
    assert stub.handler({}, make_lambda_context("first")) == OK
    now = time.time
    monkeypatch.setattr(time, "time", lambda: now() + 12 * 3600)

    assert stub.handler({}, make_lambda_context("second")) == OK

    connect.assert_awaited_once()


@pytest.fixture
def appsync(reset_global_state, monkeypatch):
    """AppSync on a real socket: answers each request the stub publishes. It runs in a thread of
    its own, as the stub's event loop stands still between two calls."""
    connect = websockets.connect
    loop = asyncio.new_event_loop()
    thread = threading.Thread(target=loop.run_forever, daemon=True)
    thread.start()
    connections, orders = [], []

    async def serve_stub(ws):
        connections.append(ws)
        with contextlib.suppress(websockets.ConnectionClosed):
            async for raw in ws:
                message = json.loads(raw)
                match message["type"]:
                    case "connection_init":
                        await ws.send(ACK)
                    case "subscribe":
                        await ws.send(SUBSCRIBED)
                    case "publish":
                        orders.append(json.loads(message["events"][0])["event"]["order"])
                        await ws.send(answer([message]))

    def run(coro):
        return asyncio.run_coroutine_threadsafe(coro, loop).result(timeout=5)

    async def start():
        return await serve(serve_stub, "127.0.0.1", 0)

    async def stop():
        for ws in connections:
            ws.transport.abort()
        server.close()
        await server.wait_closed()

    server = run(start())
    port = server.sockets[0].getsockname()[1]
    monkeypatch.setattr(
        reset_global_state.websockets,
        "connect",
        lambda _uri, **options: connect(
            f"ws://127.0.0.1:{port}", **{**options, "subprotocols": None, "proxy": None}
        ),
    )
    yield SimpleNamespace(connections=connections, orders=orders, run=run)

    run(stop())
    loop.call_soon_threadsafe(loop.stop)
    thread.join()
    loop.close()


def test_connection_that_died_while_the_lambda_was_frozen_is_replaced(reset_global_state, appsync):
    stub = reset_global_state
    assert stub.handler({"order": 1}, make_lambda_context()) == OK

    async def die():
        appsync.connections[0].transport.abort()
        await appsync.connections[0].wait_closed()

    appsync.run(die())

    assert stub.handler({"order": 2}, make_lambda_context()) == OK
    assert len(appsync.connections) == 2
    assert appsync.orders == [1, 2]


class ClosingSocket(Socket):
    """The library holds a message back while the connection closes, for up to 10 s."""

    async def send(self, message):
        await super().send(message)
        if len(self.sent) > 3 and self.sent[-1]["type"] == "connection_init":
            await asyncio.sleep(2)
            self.frames.append(ACK)


ANOTHER_STUBS_ANSWER = json.dumps(
    {"type": "data", "event": '{"requestId": "another", "success": true, "result": "1"}'}
)


@pytest.mark.parametrize(
    ("dying", "queued"),
    [(Socket, []), (Socket, [ANOTHER_STUBS_ANSWER]), (ClosingSocket, [])],
    ids=["silent", "silent_since_another_stubs_answer", "closing"],
)
def test_connection_that_does_not_answer_is_replaced(
    reset_global_state, monkeypatch, dying, queued
):
    """A network that forgot the connection sends no reset: only a missing answer shows it."""
    stub = reset_global_state
    old = dying([ACK, SUBSCRIBED, answer, *queued])
    new = Socket([ACK, SUBSCRIBED, answer])
    monkeypatch.setattr(stub.websockets, "connect", AsyncMock(side_effect=[old, new]))
    first, second = {"order": 1}, {"order": 2}

    assert stub.handler(first, make_lambda_context()) == OK
    assert stub.handler(second, make_lambda_context()) == OK

    assert [e["event"] for e in sent_events(old.sent)] == [first]
    assert [e["event"] for e in sent_events(new.sent)] == [second]
    old.transport.abort.assert_called_once_with()


def test_connection_full_of_other_stubs_answers_is_kept(reset_global_state, appsync):
    """Every stub hears every answer. A frozen one reads none until its next call."""
    stub = reset_global_state
    assert stub.handler({"order": 1}, make_lambda_context()) == OK

    async def answer_other_stubs():
        for _ in range(40):
            event = json.dumps({"requestId": "another stub's", "success": True, "result": "1"})
            await appsync.connections[0].send(json.dumps({"type": "data", "event": event}))

    appsync.run(answer_other_stubs())

    assert stub.handler({"order": 2}, make_lambda_context()) == OK
    assert len(appsync.connections) == 1


def lambda_context_with(seconds):
    """The context of a call that has this much time left, and less as it goes by."""
    end = time.time() + seconds
    context = make_lambda_context()
    context.get_remaining_time_in_millis = lambda: (end - time.time()) * 1000
    return context


def slow_connect(ws, seconds):
    async def connect(*_, **__):
        await asyncio.sleep(seconds)
        return ws

    return connect


NO_TIME_LEFT = "Connecting to AppSync took all the time this call had, so nothing was run"


def test_slow_connecting_answers_an_http_request_before_lambda_ends_the_call(
    reset_global_state, monkeypatch
):
    stub = reset_global_state
    slow = Socket([ACK, SUBSCRIBED, answer])
    monkeypatch.setattr(stub.websockets, "connect", slow_connect(slow, seconds=1))
    context = lambda_context_with(seconds=0.8)

    response = stub.handler(HTTP_GET, context)

    assert context.get_remaining_time_in_millis() > 0
    assert response["statusCode"] == 500
    assert json.loads(response["body"]) == {
        "error": NO_TIME_LEFT,
        "hint": "Try again. If this keeps happening, raise the Function's timeout.",
    }
    assert slow.sent == []


def test_slow_connecting_fails_the_lambda_for_a_queue_before_it_is_ended(
    reset_global_state, monkeypatch
):
    stub = reset_global_state
    slow = Socket([ACK, SUBSCRIBED, answer])
    fast = Socket([ACK, SUBSCRIBED, answer])
    monkeypatch.setattr(stub.websockets, "connect", slow_connect(slow, seconds=1))
    context = lambda_context_with(seconds=0.8)

    with pytest.raises(stub.StlvDevError, match=NO_TIME_LEFT):
        stub.handler({"Records": []}, context)

    assert context.get_remaining_time_in_millis() > 0
    assert slow.sent == []
    monkeypatch.setattr(stub.websockets, "connect", AsyncMock(return_value=fast))
    assert stub.handler({"Records": []}, make_lambda_context()) == OK


def test_silent_connection_fails_a_short_call_before_lambda_ends_it(
    reset_global_state, monkeypatch
):
    stub = reset_global_state
    silent = Socket([ACK, SUBSCRIBED, answer])
    healthy = Socket([ACK, SUBSCRIBED, answer])
    monkeypatch.setattr(stub.websockets, "connect", AsyncMock(side_effect=[silent, healthy]))
    assert stub.handler({"order": 1}, make_lambda_context()) == OK
    context = lambda_context_with(seconds=0.8)

    with pytest.raises(stub.StlvDevError, match=NO_TIME_LEFT):
        stub.handler({"order": 2}, context)

    assert context.get_remaining_time_in_millis() > 0
    assert stub.handler({"order": 3}, make_lambda_context()) == OK
    assert [e["event"] for e in sent_events(healthy.sent)] == [{"order": 3}]


@pytest.mark.parametrize("frames", [[], [ACK]], ids=["connecting", "subscribing"])
def test_half_made_connection_is_dropped_when_the_time_is_up(
    reset_global_state, monkeypatch, frames
):
    stub = reset_global_state
    half_made = Socket(frames)
    monkeypatch.setattr(stub.websockets, "connect", AsyncMock(return_value=half_made))

    with pytest.raises(stub.StlvDevError, match=NO_TIME_LEFT):
        stub.handler({"order": 1}, lambda_context_with(seconds=0.6))

    half_made.transport.abort.assert_called_once_with()


def test_part_of_a_large_answer_is_not_kept_after_a_timeout(reset_global_state, monkeypatch):
    # Reads a private name: the memory it holds shows nowhere else
    def first_part(sent):
        request_id = sent_events(sent)[-1]["requestId"]
        large = {"requestId": request_id, "success": True, "result": "x" * MAX_CHUNK_SIZE * 2}
        part = split_message(large, request_id)[0]
        return json.dumps({"type": "data", "event": json.dumps(part)})

    stub = reset_global_state
    ws = Socket([ACK, SUBSCRIBED, first_part])
    monkeypatch.setattr(stub.websockets, "connect", AsyncMock(return_value=ws))

    with pytest.raises(stub.StlvDevError, match="did not respond"):
        stub.handler({"order": 1}, lambda_context_with(seconds=0.7))

    assert stub._response_chunk_buffers == {}


def test_time_to_connect_counts_against_the_http_cap(reset_global_state, monkeypatch):
    """API Gateway's 29 s start with the call, not once the stub is connected."""
    stub = reset_global_state
    ws = Socket([ACK, SUBSCRIBED, answer])
    monkeypatch.setattr(stub.websockets, "connect", slow_connect(ws, seconds=0.5))
    start = time.time()

    assert stub.handler(HTTP_GET, make_lambda_context()) == OK

    [request] = sent_events(ws.sent)
    assert request["waitsUntil"] == pytest.approx(start + 25, abs=0.2)


def test_creates_new_loop_when_none_exists(reset_global_state):
    """Should create a new event loop when none exists."""
    stub = reset_global_state

    loop = stub.get_or_create_loop()

    assert loop is not None
    assert isinstance(loop, asyncio.AbstractEventLoop)
    assert stub._event_loop is loop


def test_reuses_existing_loop(reset_global_state):
    """Should reuse existing event loop if available."""
    stub = reset_global_state

    loop1 = stub.get_or_create_loop()
    loop2 = stub.get_or_create_loop()

    assert loop1 is loop2


def test_creates_new_loop_when_closed(reset_global_state):
    """Should create new loop if existing one is closed."""
    stub = reset_global_state

    loop1 = stub.get_or_create_loop()
    loop1.close()

    loop2 = stub.get_or_create_loop()

    assert loop2 is not loop1
    assert not loop2.is_closed()


@patch("stelvio.bridge.remote.stub.function_stub.websockets.connect", new_callable=AsyncMock)
def test_connect_with_correct_uri_and_subprotocols(mock_connect, reset_global_state):
    """Should connect to AppSync with correct URI and auth subprotocols."""
    stub = reset_global_state

    mock_ws = AsyncMock()
    mock_connect.return_value = mock_ws
    mock_ws.recv = AsyncMock(return_value='{"type":"connection_ack"}')

    result = _run(stub.connect_to_appsync())

    # Verify connection was made
    mock_connect.assert_called_once()
    call_args = mock_connect.call_args

    # Check URI
    assert call_args[0][0] == "wss://realtime.example.com/event/realtime"

    # Check subprotocols - exactly 2: protocol and auth header
    subprotocols = call_args[1]["subprotocols"]
    assert len(subprotocols) == 2
    assert subprotocols[0] == "aws-appsync-event-ws"
    assert subprotocols[1].startswith("header-")

    # Verify header contains correct auth info
    header_b64 = subprotocols[1].replace("header-", "")
    header_b64 = header_b64.replace("-", "+").replace("_", "/")
    while len(header_b64) % 4:
        header_b64 += "="
    decoded = json.loads(base64.b64decode(header_b64))
    assert decoded["host"] == "https://example.com"
    assert decoded["x-api-key"] == "test_api_key"

    # Verify connection_init was sent
    mock_ws.send.assert_called_once()
    sent_data = json.loads(mock_ws.send.call_args[0][0])
    assert sent_data["type"] == "connection_init"

    assert result == mock_ws


def test_sends_subscribe_message(reset_global_state):
    """Should send correct subscribe message to response channel."""
    stub = reset_global_state
    mock_ws = AsyncMock()
    mock_ws.recv = AsyncMock(return_value='{"type":"subscribe_success","id":"response-sub"}')

    _run(stub.subscribe_to_channel(mock_ws))

    # Verify subscribe message sent
    mock_ws.send.assert_called_once()
    sent_data = json.loads(mock_ws.send.call_args[0][0])

    assert sent_data["type"] == "subscribe"
    assert sent_data["id"] == "response-sub"
    assert sent_data["channel"] == "/stelvio/test-app/dev/out"
    assert sent_data["authorization"]["x-api-key"] == "test_api_key"


@patch("stelvio.bridge.remote.stub.function_stub.connect_to_appsync", new_callable=AsyncMock)
def test_creates_new_connection_when_none_exists(mock_connect, reset_global_state):
    """Should create new connection when no existing connection."""
    stub = reset_global_state

    mock_ws = AsyncMock()
    mock_ws.close_code = None
    mock_connect.return_value = mock_ws

    ws, reused = _run(stub.get_or_create_connection())

    assert ws == mock_ws
    assert reused is False
    mock_connect.assert_called_once()


@patch("stelvio.bridge.remote.stub.function_stub.connect_to_appsync", new_callable=AsyncMock)
def test_creates_new_connection_when_closed(mock_connect, reset_global_state):
    """Should create new connection when existing one is closed."""
    stub = reset_global_state

    # Set up closed connection
    closed_ws = AsyncMock()
    closed_ws.close_code = 1000  # Normal closure
    closed_ws.transport = MagicMock(spec=asyncio.Transport)
    stub._ws_connection = closed_ws

    new_ws = AsyncMock()
    new_ws.close_code = None
    mock_connect.return_value = new_ws

    ws, reused = _run(stub.get_or_create_connection())

    assert ws == new_ws
    assert reused is False


@patch("stelvio.bridge.remote.stub.function_stub.subscribe_to_channel", new_callable=AsyncMock)
def test_subscribes_when_not_subscribed(mock_subscribe, reset_global_state):
    """Should subscribe when not already subscribed."""
    stub = reset_global_state
    mock_ws = AsyncMock()

    _run(stub.ensure_subscribed(mock_ws))

    mock_subscribe.assert_called_once_with(mock_ws)
    assert stub._subscribed is True


@patch("stelvio.bridge.remote.stub.function_stub.subscribe_to_channel", new_callable=AsyncMock)
def test_skips_subscribe_when_already_subscribed(mock_subscribe, reset_global_state):
    """Should skip subscription when already subscribed."""
    stub = reset_global_state
    stub._subscribed = True
    mock_ws = AsyncMock()

    _run(stub.ensure_subscribed(mock_ws))

    mock_subscribe.assert_not_called()


@patch("uuid.uuid4")
def test_publishes_correct_message(mock_uuid, reset_global_state):
    """Should publish message with correct format."""
    stub = reset_global_state
    mock_uuid.return_value = "test-uuid-1234"
    mock_ws = AsyncMock()

    channel = "/stelvio/test_app/dev/in"
    data = {"requestId": "req-123", "event": {"test": "data"}}

    _run(stub.publish_to_appsync(mock_ws, channel, data))

    mock_ws.send.assert_called_once()
    sent_data = json.loads(mock_ws.send.call_args[0][0])

    assert sent_data["id"] == "test-uuid-1234"
    assert sent_data["type"] == "publish"
    assert sent_data["channel"] == channel
    assert json.loads(sent_data["events"][0]) == data
    assert sent_data["authorization"]["x-api-key"] == "test_api_key"


def test_returns_matching_response(reset_global_state):
    """Should return response when requestId matches."""
    stub = reset_global_state
    mock_ws = AsyncMock()

    response_data = {
        "requestId": "test-request-123",
        "success": True,
        "result": '{"statusCode": 200}',
    }

    mock_ws.recv = AsyncMock(
        return_value=json.dumps({"type": "data", "event": json.dumps(response_data)})
    )

    result = _run(stub.wait_for_response(mock_ws, "test-request-123", timeout=5))

    assert result == response_data


def test_skips_keepalive_messages(reset_global_state):
    """Should skip keepalive messages and continue waiting."""
    stub = reset_global_state
    mock_ws = AsyncMock()

    response_data = {
        "requestId": "test-request-123",
        "success": True,
        "result": '{"statusCode": 200}',
    }

    # First return keepalive, then return actual response
    mock_ws.recv = AsyncMock(
        side_effect=[
            json.dumps({"type": "ka"}),
            json.dumps({"type": "data", "event": json.dumps(response_data)}),
        ]
    )

    result = _run(stub.wait_for_response(mock_ws, "test-request-123", timeout=5))

    assert result == response_data
    assert mock_ws.recv.call_count == 2


def test_skips_non_matching_request_ids(reset_global_state):
    """Should skip responses with non-matching requestId."""
    stub = reset_global_state
    mock_ws = AsyncMock()

    wrong_response = {"requestId": "wrong-id", "success": True}
    correct_response = {"requestId": "correct-id", "success": True}

    mock_ws.recv = AsyncMock(
        side_effect=[
            json.dumps({"type": "data", "event": json.dumps(wrong_response)}),
            json.dumps({"type": "data", "event": json.dumps(correct_response)}),
        ]
    )

    result = _run(stub.wait_for_response(mock_ws, "correct-id", timeout=5))

    assert result == correct_response


def test_returns_none_on_timeout(reset_global_state):
    """Should return None when timeout is reached."""
    stub = reset_global_state
    mock_ws = AsyncMock()

    async def slow_recv():
        await asyncio.sleep(10)
        return json.dumps({"type": "data"})

    mock_ws.recv = slow_recv

    result = _run(stub.wait_for_response(mock_ws, "test-id", timeout=0.1))

    assert result is None


def failed_answer(sent):
    """The local server's failure for the stub's first request."""
    event = {
        "requestId": sent_events(sent)[0]["requestId"],
        "success": False,
        "error": "Unauthorized",
        "errorType": "AuthError",
        "stackTrace": ["line 1\n", "line 2\n"],
    }
    return json.dumps({"type": "data", "event": json.dumps(event)})


# The fields AWS documents for each caller's event, cut to the ones that tell callers apart
@pytest.mark.parametrize(
    "event",
    [
        pytest.param(
            {"resource": "/", "httpMethod": "GET", "requestContext": {"stage": "v1"}},
            id="rest_api",
        ),
        pytest.param(
            {"version": "2.0", "requestContext": {"http": {"method": "GET"}}},
            id="http_api_or_function_url",
        ),
    ],
)
def test_failed_handler_answers_an_http_request_with_500(reset_global_state, monkeypatch, event):
    stub = reset_global_state
    ws = Socket([ACK, SUBSCRIBED, failed_answer])
    monkeypatch.setattr(stub.websockets, "connect", AsyncMock(return_value=ws))

    result = stub.handler(event, make_lambda_context())

    assert result["statusCode"] == 500
    assert json.loads(result["body"]) == {
        "error": "Unauthorized",
        "errorType": "AuthError",
        "stackTrace": ["line 1\n", "line 2\n"],
    }


@pytest.mark.parametrize(
    "event",
    [
        pytest.param({"Records": [{"eventSource": "aws:sqs"}]}, id="queue"),
        pytest.param({"source": "aws.events", "detail": {}}, id="cron"),
        pytest.param(
            {"type": "TOKEN", "authorizationToken": "x", "methodArn": "arn:aws:execute-api:x"},
            id="token_authorizer",
        ),
        pytest.param(
            {
                "type": "REQUEST",
                "methodArn": "arn:aws:execute-api:x",
                "httpMethod": "GET",
                "requestContext": {"httpMethod": "GET"},
            },
            id="rest_api_request_authorizer",
        ),
        pytest.param(
            {
                "type": "REQUEST",
                "routeArn": "arn:aws:execute-api:x",
                "requestContext": {"http": {"method": "GET"}},
            },
            id="http_api_authorizer",
        ),
        pytest.param(
            {"requestContext": {"routeKey": "$default", "connectionId": "c1"}}, id="websocket"
        ),
        pytest.param({"order": 7, "requestContext": None}, id="own_payload"),
        pytest.param({"url": "/x", "httpMethod": "POST"}, id="own_payload_with_an_http_method"),
        pytest.param({"requestContext": {"http": "x"}}, id="own_payload_with_an_http_context"),
        pytest.param(["httpMethod"], id="not_an_object"),
        pytest.param(None, id="null"),
    ],
)
def test_failed_handler_fails_the_lambda_for_every_other_caller(
    reset_global_state, monkeypatch, event
):
    stub = reset_global_state
    ws = Socket([ACK, SUBSCRIBED, failed_answer])
    monkeypatch.setattr(stub.websockets, "connect", AsyncMock(return_value=ws))

    with pytest.raises(Exception, match=r"^Unauthorized$") as error:
        stub.handler(event, make_lambda_context())

    assert type(error.value).__name__ == "AuthError"


def test_handlers_traceback_is_in_the_lambdas_log(reset_global_state, monkeypatch, capsys):
    """The error AWS gets has only the class name and message."""
    stub = reset_global_state
    ws = Socket([ACK, SUBSCRIBED, failed_answer])
    monkeypatch.setattr(stub.websockets, "connect", AsyncMock(return_value=ws))

    with pytest.raises(Exception, match=r"^Unauthorized$"):
        stub.handler({"Records": []}, make_lambda_context())

    assert capsys.readouterr().out == "line 1\nline 2\n"


def test_traceback_the_log_cannot_write_keeps_the_answer(reset_global_state, monkeypatch, capsys):
    """Half an emoji, as in text a client cut, has no UTF-8 form."""

    def cut_emoji_answer(sent):
        event = {
            "requestId": sent_events(sent)[0]["requestId"],
            "success": False,
            "error": "bad name \ud83d",
            "errorType": "ValueError",
            "stackTrace": ["ValueError: bad name \ud83d\n"],
        }
        return json.dumps({"type": "data", "event": json.dumps(event)})

    stub = reset_global_state
    ws = Socket([ACK, SUBSCRIBED, cut_emoji_answer])
    monkeypatch.setattr(stub.websockets, "connect", AsyncMock(return_value=ws))

    result = stub.handler({"httpMethod": "GET", "requestContext": {}}, make_lambda_context())

    assert result["statusCode"] == 500
    assert json.loads(result["body"])["error"] == "bad name \ud83d"
    assert capsys.readouterr().out == "ValueError: bad name \\ud83d\n"


def test_retried_event_does_not_take_an_earlier_attempts_answer(reset_global_state, monkeypatch):
    """Every stub hears every answer, and AWS sends a retry with the first attempt's request id."""
    stub = reset_global_state
    ws = Socket([ACK, SUBSCRIBED, failed_answer, ACK, failed_answer, answer])
    monkeypatch.setattr(stub.websockets, "connect", AsyncMock(return_value=ws))
    event = {"source": "aws.events"}

    with pytest.raises(Exception, match=r"^Unauthorized$"):
        stub.handler(event, make_lambda_context("same-id"))

    assert stub.handler(event, make_lambda_context("same-id")) == OK


def refuse_connection():
    raise ConnectionError("refused")


class BrokenSocket(Socket):
    """Drops the connection when the stub sends a publish, or when it waits for the answer."""

    def __init__(self, frames, *, on_publish=False):
        super().__init__(frames)
        self.on_publish = on_publish

    async def send(self, message):
        await super().send(message)
        if self.on_publish and self.sent[-1]["type"] == "publish":
            raise ConnectionError("connection lost")

    async def recv(self):
        if self.frames:
            return await super().recv()
        raise ConnectionError("connection lost")


APPSYNC_FAILURES = pytest.mark.parametrize(
    ("connect", "error"),
    [
        pytest.param(refuse_connection, "Failed to connect to AppSync: refused", id="connect"),
        pytest.param(
            lambda: Socket([ACK, '{"type":"subscribe_error","errors":["denied"]}']),
            "Failed to subscribe: AppSync subscribe to '/stelvio/test-app/dev/out' failed: "
            "['denied']",
            id="subscribe",
        ),
        pytest.param(
            lambda: BrokenSocket([ACK, SUBSCRIBED], on_publish=True),
            "Failed to publish to AppSync: connection lost",
            id="publish",
        ),
        pytest.param(
            lambda: BrokenSocket([ACK, SUBSCRIBED]),
            "Error waiting for response: connection lost",
            id="wait",
        ),
    ],
)


@APPSYNC_FAILURES
def test_appsync_failure_answers_an_http_request_with_500(
    reset_global_state, monkeypatch, connect, error
):
    stub = reset_global_state
    monkeypatch.setattr(
        stub.websockets, "connect", AsyncMock(side_effect=lambda *_, **__: connect())
    )

    response = stub.handler(HTTP_GET, make_lambda_context())

    assert (response["statusCode"], json.loads(response["body"])["error"]) == (500, error)


@APPSYNC_FAILURES
def test_appsync_failure_fails_the_lambda_for_a_queue(
    reset_global_state, monkeypatch, connect, error
):
    """A message must stay in the queue when AppSync can't be reached."""
    stub = reset_global_state
    monkeypatch.setattr(
        stub.websockets, "connect", AsyncMock(side_effect=lambda *_, **__: connect())
    )

    with pytest.raises(Exception) as raised:  # noqa: PT011  # the whole text is checked below
        stub.handler({"Records": [{"eventSource": "aws:sqs"}]}, make_lambda_context())

    # The class name is what a Step Functions Catch matches
    assert (type(raised.value).__name__, str(raised.value)) == ("StlvDevError", error)


@pytest.mark.parametrize("on_publish", [True, False], ids=["publish", "wait"])
def test_request_is_not_sent_again_when_the_connection_is_lost(
    reset_global_state, monkeypatch, on_publish
):
    """The handler may be running already, and must not run twice."""
    stub = reset_global_state
    lost = BrokenSocket([ACK, SUBSCRIBED], on_publish=on_publish)
    healthy = Socket([ACK, SUBSCRIBED, answer])
    monkeypatch.setattr(stub.websockets, "connect", AsyncMock(side_effect=[lost, healthy]))

    with pytest.raises(stub.StlvDevError, match="connection lost"):
        stub.handler({"order": 1}, make_lambda_context())

    assert [e["event"] for e in sent_events(lost.sent + healthy.sent)] == [{"order": 1}]


def test_failed_publish_shows_an_http_client_the_request(reset_global_state, monkeypatch):
    stub = reset_global_state
    ws = BrokenSocket([ACK, SUBSCRIBED], on_publish=True)
    monkeypatch.setattr(stub.websockets, "connect", AsyncMock(return_value=ws))

    body = json.loads(stub.handler(HTTP_GET, make_lambda_context())["body"])

    assert body["request_channel"] == "/stelvio/test-app/dev/in"
    assert body["request_message"]["event"] == HTTP_GET


def test_no_answer_tells_an_http_client_what_to_check(reset_global_state, monkeypatch):
    stub = reset_global_state
    monkeypatch.setattr(
        stub.websockets, "connect", AsyncMock(return_value=Socket([ACK, SUBSCRIBED]))
    )
    context = make_lambda_context()
    context.get_remaining_time_in_millis = lambda: 600

    response = stub.handler(HTTP_GET, context)

    assert response["statusCode"] == 500
    body = json.loads(response["body"])
    assert body["error"] == "Local dev server did not respond within 0.1 s"
    assert body["hint"] == (
        "Is 'stlv dev' running? If it is, the handler took longer than the Function's timeout "
        "or the 25 s dev cap."
    )
    assert body["env"] == {
        "APP_NAME": "test_app",
        "STAGE": "dev",
        "FUNCTION_NAME": "test_function",
        "ENDPOINT_ID": "test_endpoint_id",
    }


def test_no_answer_fails_the_lambda_for_a_queue(reset_global_state, monkeypatch):
    """With `stlv dev` off a message must stay in the queue."""
    stub = reset_global_state
    monkeypatch.setattr(
        stub.websockets, "connect", AsyncMock(return_value=Socket([ACK, SUBSCRIBED]))
    )
    context = make_lambda_context()
    context.get_remaining_time_in_millis = lambda: 600

    with pytest.raises(Exception) as raised:  # noqa: PT011  # the whole text is checked below
        stub.handler({"Records": [{"eventSource": "aws:sqs"}]}, context)

    # No 25 s cap here: only HTTP has one
    assert (type(raised.value).__name__, str(raised.value)) == (
        "StlvDevError",
        "Local dev server did not respond within 0.1 s. Is 'stlv dev' running? If it is, the "
        "handler took longer than the Function's timeout.",
    )


@patch("stelvio.bridge.remote.stub.function_stub.async_handler", new_callable=AsyncMock)
def test_handler_calls_async_handler(mock_async_handler, reset_global_state):
    """Should call async_handler with event and context."""
    stub = reset_global_state
    mock_async_handler.return_value = {"statusCode": 200}

    event = {"httpMethod": "GET", "path": "/test"}
    context = make_lambda_context()

    result = stub.handler(event, context)

    mock_async_handler.assert_called_once_with(event, context)
    assert result == {"statusCode": 200}


@patch("stelvio.bridge.remote.stub.function_stub.wait_for_response", new_callable=AsyncMock)
@patch("stelvio.bridge.remote.stub.function_stub.publish_to_appsync", new_callable=AsyncMock)
@patch("stelvio.bridge.remote.stub.function_stub.ensure_subscribed", new_callable=AsyncMock)
@patch("stelvio.bridge.remote.stub.function_stub.get_or_create_connection", new_callable=AsyncMock)
def test_successful_invocation(
    mock_get_connection,
    mock_ensure_subscribed,
    mock_publish,
    mock_wait_response,
    reset_global_state,
):
    """Should return response from local dev server on success."""
    stub = reset_global_state

    mock_ws = AsyncMock()
    mock_get_connection.return_value = (mock_ws, True)

    mock_wait_response.return_value = {
        "requestId": "req-123",
        "success": True,
        "result": '{"statusCode": 200, "body": "OK"}',
    }

    event = {"httpMethod": "GET", "path": "/test"}
    context = make_lambda_context()

    result = _run(stub.async_handler(event, context))

    assert result == {"statusCode": 200, "body": "OK"}


@patch("stelvio.bridge.remote.stub.function_stub.wait_for_response", new_callable=AsyncMock)
@patch("stelvio.bridge.remote.stub.function_stub.publish_to_appsync", new_callable=AsyncMock)
@patch("stelvio.bridge.remote.stub.function_stub.ensure_subscribed", new_callable=AsyncMock)
@patch("stelvio.bridge.remote.stub.function_stub.get_or_create_connection", new_callable=AsyncMock)
def test_publishes_correct_request_message(
    mock_get_connection,
    mock_ensure_subscribed,
    mock_publish,
    mock_wait_response,
    reset_global_state,
):
    """Should publish invocation with correct message format."""
    stub = reset_global_state
    lambda_env = {
        "AWS_LAMBDA_FUNCTION_NAME": "test-app-dev-test-function",
        "AWS_LAMBDA_FUNCTION_VERSION": "$LATEST",
        "AWS_LAMBDA_LOG_GROUP_NAME": "/aws/lambda/test-app-dev-test-function",
        "AWS_LAMBDA_LOG_STREAM_NAME": "2026/10/27/[$LATEST]abc",
    }

    mock_ws = AsyncMock()
    mock_get_connection.return_value = (mock_ws, True)
    mock_wait_response.return_value = {
        "requestId": "req-123",
        "success": True,
        "result": '{"statusCode": 200}',
    }

    event = {"httpMethod": "GET", "path": "/api/test"}
    context = make_lambda_context()
    context._epoch_deadline_time_in_ms = TEST_EPOCH_DEADLINE_MS
    context.invoked_function_arn = "arn:aws:lambda:us-east-1:123456789:function:test"
    context.tenant_id = None

    with patch.dict("os.environ", lambda_env):
        _run(stub.async_handler(event, context))

    # Verify publish was called with correct channel and message
    mock_publish.assert_called_once()
    call_args = mock_publish.call_args[0]
    channel = call_args[1]
    message = call_args[2]

    assert channel == "/stelvio/test-app/dev/in"

    # The bridge's own id for this attempt; the handler's context keeps the one AWS gave
    attempt_id = message["requestId"]
    assert attempt_id != "req-123"

    # Verify complete message structure
    expected_message = {
        "requestId": attempt_id,
        "invoke_id": attempt_id,
        "waitsUntil": ANY,
        "endpointId": "test_endpoint_id",
        "functionName": "test_function",
        "lambdaEnv": lambda_env,
        "event": event,
        "context": {
            "invoke_id": "req-123",
            "client_context": None,
            "cognito_identity": None,
            "epoch_deadline_time_in_ms": TEST_EPOCH_DEADLINE_MS,
            "invoked_function_arn": "arn:aws:lambda:us-east-1:123456789:function:test",
            "tenant_id": None,
        },
    }
    assert message == expected_message


@pytest.mark.parametrize(
    ("event", "remaining_ms", "expected"),
    [
        (HTTP_GET, 30_000, 25),
        (HTTP_GET, 10_000, 9.5),
        ({"Records": []}, 60_000, 59.5),
        ({"Records": []}, 900, 0.4),
    ],
)
def test_waits_for_the_functions_remaining_time_and_caps_it_for_http(
    reset_global_state, event, remaining_ms, expected
):
    # Below `handler` on purpose: the wait is up to 59.5 s, so only the limit it is given can
    # be checked
    stub = reset_global_state
    mock_ws = AsyncMock()
    context = make_lambda_context()
    context.get_remaining_time_in_millis = lambda: remaining_ms
    response = {"requestId": "req-123", "success": True, "result": json.dumps(OK)}

    with (
        patch.object(stub, "get_or_create_connection", AsyncMock(return_value=(mock_ws, True))),
        patch.object(stub, "ensure_subscribed", AsyncMock()),
        patch.object(stub, "publish_to_appsync", AsyncMock()) as mock_publish,
        patch.object(stub, "wait_for_response", AsyncMock(return_value=response)) as mock_wait,
    ):
        assert stub.handler(event, context) == OK

    mock_wait.assert_called_once_with(mock_ws, ANY, timeout=pytest.approx(expected, abs=0.3))
    # `stlv dev` is told the same limit, as a time
    waits_until = mock_publish.call_args.args[2]["waitsUntil"]
    assert waits_until == pytest.approx(time.time() + expected, abs=0.3)


@patch("stelvio.bridge.remote.stub.function_stub.wait_for_response", new_callable=AsyncMock)
@patch("stelvio.bridge.remote.stub.function_stub.ensure_subscribed", new_callable=AsyncMock)
@patch("stelvio.bridge.remote.stub.function_stub.get_or_create_connection", new_callable=AsyncMock)
def test_large_event_gets_chunked(
    mock_get_connection,
    mock_ensure_subscribed,
    mock_wait_response,
    reset_global_state,
):
    """Should chunk large events when publishing via publish_with_chunking."""
    stub = reset_global_state

    mock_ws = AsyncMock()
    mock_get_connection.return_value = (mock_ws, True)
    mock_wait_response.return_value = {
        "requestId": "req-123",
        "success": True,
        "result": '{"statusCode": 200}',
    }

    # Create event large enough to require chunking
    large_data = "x" * (MAX_CHUNK_SIZE * 2)
    event = {"body": large_data}
    context = make_lambda_context()

    _run(stub.async_handler(event, context))

    # Verify multiple send calls (chunks) were made
    # At minimum: connection_init + multiple publish calls for chunks
    assert mock_ws.send.call_count >= 3

    # Verify at least one chunk message was sent with chunked=True
    sent_messages = [call[0][0] for call in mock_ws.send.call_args_list]
    publish_messages = [json.loads(m) for m in sent_messages if "publish" in m]
    assert len(publish_messages) >= 2  # Multiple chunks

    # Check that chunks have the correct structure
    first_chunk_event = json.loads(publish_messages[0]["events"][0])
    assert first_chunk_event.get("chunked") is True
    assert "chunkId" in first_chunk_event
    assert "totalChunks" in first_chunk_event
    assert first_chunk_event["totalChunks"] > 1


@patch("stelvio.bridge.remote.stub.function_stub.publish_to_appsync", new_callable=AsyncMock)
@patch("stelvio.bridge.remote.stub.function_stub.ensure_subscribed", new_callable=AsyncMock)
@patch("stelvio.bridge.remote.stub.function_stub.get_or_create_connection", new_callable=AsyncMock)
def test_chunked_response_gets_reassembled(
    mock_get_connection,
    mock_ensure_subscribed,
    mock_publish,
    reset_global_state,
):
    """Should reassemble chunked responses from dev server."""
    stub = reset_global_state

    mock_ws = AsyncMock()
    mock_get_connection.return_value = (mock_ws, True)

    # Create large response that will be chunked
    large_data = "x" * (MAX_CHUNK_SIZE * 2)
    chunks = []

    async def next_chunk():
        """What the dev server would send"""
        if not chunks:
            request_id = mock_publish.call_args.args[2]["requestId"]
            complete_response = {
                "requestId": request_id,
                "success": True,
                "result": json.dumps({"statusCode": 200, "body": large_data}),
            }
            chunks.extend(split_message(complete_response, request_id))
            assert len(chunks) > 1  # Verify it actually gets chunked
        return json.dumps({"type": "data", "event": json.dumps(chunks.pop(0))})

    mock_ws.recv = next_chunk

    event = HTTP_GET
    context = make_lambda_context()

    result = _run(stub.async_handler(event, context))

    # Verify complete response was reassembled correctly
    assert result == {"statusCode": 200, "body": large_data}

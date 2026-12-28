import asyncio
import io
import json
import sys
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
import websockets
from websockets.asyncio.server import serve

from stelvio.bridge.local import listener
from stelvio.bridge.local.dtos import BridgeInvocationResult
from stelvio.bridge.local.listener import (
    connect_to_appsync,
    log_invocation,
    publish,
    publish_to_channel,
    subscribe_to_channel,
)
from stelvio.bridge.remote.infrastructure import AppSyncResource
from stelvio.component import BridgeableMixin


def _run(coro):
    return asyncio.get_event_loop().run_until_complete(coro)


@patch("stelvio.bridge.local.listener.websockets.connect", new_callable=AsyncMock)
@patch("stelvio.bridge.local.listener.base64.b64encode")
@patch("stelvio.bridge.local.listener.json.dumps")
def test_connect_to_appsync(mock_json_dumps, mock_b64encode, mock_connect):
    # Mock config
    config = {
        "http_endpoint": "https://example.com",
        "api_key": "test_key",
        "realtime_endpoint": "realtime.example.com",
    }

    # Mock auth header encoding
    mock_json_dumps.side_effect = [
        '{"host":"https://example.com","x-api-key":"test_key"}',
        '{"type": "connection_init"}',
    ]
    mock_encoded = MagicMock()
    mock_encoded.decode.return_value = "encoded_auth"
    mock_b64encode.return_value = mock_encoded

    # Mock websocket
    mock_ws = AsyncMock()
    mock_connect.return_value = mock_ws
    mock_ws.recv = AsyncMock(return_value='{"type":"connection_ack"}')

    # Call function
    result = _run(connect_to_appsync(config))

    # Assertions
    mock_connect.assert_called_once_with(
        "wss://realtime.example.com/event/realtime",
        subprotocols=["aws-appsync-event-ws", "header-encoded_auth"],
        max_queue=None,
    )
    mock_ws.send.assert_called_once_with('{"type": "connection_init"}')
    assert result == mock_ws


def test_connection_stays_alive_while_a_burst_of_requests_waits(monkeypatch):
    """Nothing reads the requests while a handler runs. The connection must still answer pings, or
    it is closed and `stlv dev` ends."""
    real_connect = websockets.connect

    async def burst():
        pong = asyncio.get_running_loop().create_future()

        async def appsync(ws):
            await ws.recv()
            await ws.send('{"type":"connection_ack"}')
            for _ in range(40):
                await ws.send('{"type":"data"}')
                # After each one: a ping that arrives together with the last is answered anyway
                await (await ws.ping())
            pong.set_result(None)

        async with serve(appsync, "127.0.0.1", 0) as server:
            port = server.sockets[0].getsockname()[1]
            monkeypatch.setattr(
                listener.websockets,
                "connect",
                lambda _uri, **options: real_connect(
                    f"ws://127.0.0.1:{port}", **{**options, "subprotocols": None, "proxy": None}
                ),
            )
            ws = await connect_to_appsync(
                {"http_endpoint": "h", "realtime_endpoint": "r", "api_key": "k"}
            )
            answered, _ = await asyncio.wait({pong}, timeout=5)
            await ws.close()
            return bool(answered)

    assert _run(burst()), "stlv dev stops answering pings while requests wait"


def test_subscribe_to_channel():
    mock_ws = AsyncMock()
    mock_ws.recv = AsyncMock(return_value='{"type":"subscribe_success","id":"request-sub"}')
    channel = "test_channel"
    api_key = "test_key"

    # Call function
    _run(subscribe_to_channel(mock_ws, channel, api_key))

    # Assertions
    expected_message = {
        "type": "subscribe",
        "id": "request-sub",
        "channel": channel,
        "authorization": {"x-api-key": api_key},
    }
    mock_ws.send.assert_called_once_with(json.dumps(expected_message))


@patch("uuid.uuid4", return_value="test-uuid")
def test_publish_to_channel(mock_uuid):
    mock_ws = AsyncMock()
    channel = "test_channel"
    data = {"key": "value"}
    api_key = "test_key"

    # Call function
    _run(publish_to_channel(mock_ws, channel, data, api_key))

    # Assertions
    expected_message = {
        "id": "test-uuid",
        "type": "publish",
        "channel": channel,
        "events": [json.dumps(data)],
        "authorization": {"x-api-key": api_key},
    }
    mock_ws.send.assert_called_once_with(json.dumps(expected_message))


@patch("stelvio.bridge.local.listener.publish_to_channel")
@patch("stelvio.bridge.local.listener.json.loads")
def test_publish_success(mock_json_loads, mock_publish_to_channel):
    # Mock result
    result = BridgeInvocationResult(
        success_result={"statusCode": 200, "body": "OK"},
        error_result=None,
        request_path="/test",
        request_method="GET",
        process_time_local=100,
        status_code=200,
    )

    mock_ws = AsyncMock()
    api_key = "test_key"
    message = {"event": json.dumps({"invoke_id": "test_id"})}
    app_name = "test_app"
    stage = "dev"

    mock_json_loads.return_value = {"invoke_id": "test_id"}

    # Call function
    _run(publish(result, mock_ws, api_key, message, app_name, stage))

    # Assertions
    expected_response = {
        "requestId": "test_id",
        "success": True,
        "result": '{"statusCode": 200, "body": "OK"}',
    }
    mock_publish_to_channel.assert_called_once_with(
        mock_ws, "/stelvio/test-app/dev/out", expected_response, api_key
    )


@patch("stelvio.bridge.local.listener.publish_to_channel")
@patch("stelvio.bridge.local.listener.json.loads")
@patch("stelvio.bridge.local.listener.traceback.format_exception")
def test_publish_error(mock_format_exception, mock_json_loads, mock_publish_to_channel):
    # Mock result
    error = ValueError("test error")
    result = BridgeInvocationResult(
        success_result=None,
        error_result=error,
        request_path="/test",
        request_method="GET",
        process_time_local=100,
        status_code=-1,
    )

    mock_ws = AsyncMock()
    api_key = "test_key"
    message = {"event": json.dumps({"invoke_id": "test_id"})}
    app_name = "test_app"
    stage = "dev"

    mock_json_loads.return_value = {"invoke_id": "test_id"}
    mock_format_exception.return_value = ["trace1", "trace2"]

    # Call function
    _run(publish(result, mock_ws, api_key, message, app_name, stage))

    # Assertions
    expected_response = {
        "requestId": "test_id",
        "success": False,
        "error": "test error",
        "errorType": "ValueError",
        "stackTrace": ["trace1", "trace2"],
    }
    mock_publish_to_channel.assert_called_once_with(
        mock_ws, "/stelvio/test-app/dev/out", expected_response, api_key
    )


@pytest.mark.parametrize(
    ("status_code", "shown"),
    [
        (201, "\x1b[1;32m201\x1b[0m"),
        ("404", "\x1b[1;33m404\x1b[0m"),
        (503, "\x1b[1;31m503\x1b[0m"),
        (302, "\x1b[1;37m302\x1b[0m"),
        (-1, "\x1b[1;32mOK \x1b[0m"),
        (418, "❌🫖"),
    ],
    ids=["success", "client_error", "server_error", "other", "no_status", "teapot"],
)
def test_terminal_colors_the_status_of_a_request(monkeypatch, capsys, status_code, shown):
    monkeypatch.setenv("FORCE_COLOR", "1")
    monkeypatch.setenv("TERM", "xterm")
    monkeypatch.setenv("COLUMNS", "200")
    monkeypatch.delenv("NO_COLOR", raising=False)
    result = BridgeInvocationResult(
        success_result=None,
        error_result=None,
        request_path="/orders",
        request_method="GET",
        process_time_local=123.45,
        status_code=status_code,
        handler_name="functions/job.py:main",
    )

    async def log():
        log_invocation(result)

    _run(log())

    line = capsys.readouterr().out
    assert shown in line
    assert line.endswith("  123.45ms\n")


class ConcreteBridgeableComponent(BridgeableMixin):
    """Concrete implementation for testing purposes."""

    def __init__(self, endpoint_id: str | None = None):
        self._dev_endpoint_id = endpoint_id
        self._handle_bridge_event_called = False
        self._handle_bridge_event_data = None

    async def _handle_bridge_event(self, data: dict) -> BridgeInvocationResult | None:
        self._handle_bridge_event_called = True
        self._handle_bridge_event_data = data
        return BridgeInvocationResult(
            success_result={"statusCode": 200},
            error_result=None,
            request_path="/test",
            request_method="GET",
            process_time_local=10.0,
            status_code=200,
            handler_name="test_handler",
        )


@pytest.mark.parametrize(
    ("component_endpoint_id", "event_endpoint_id", "should_call_handler"),
    [
        # Matching endpointId - should call handler
        ("endpoint-123", "endpoint-123", True),
        ("my-endpoint", "my-endpoint", True),
        # Non-matching endpointId - should NOT call handler
        ("endpoint-123", "endpoint-456", False),
        ("my-endpoint", "other-endpoint", False),
        # Component has no endpoint_id set - should NOT call handler
        (None, "endpoint-123", False),
        (None, "any-endpoint", False),
        # Event has no endpointId - should NOT call handler (None != component_id)
        ("endpoint-123", None, False),
        # Both None - should NOT call handler (component._dev_endpoint_id check fails first)
        (None, None, False),
    ],
    ids=[
        "matching_endpoint_ids",
        "matching_endpoint_ids_different_values",
        "non_matching_endpoint_ids",
        "non_matching_endpoint_ids_different_values",
        "component_has_no_endpoint_id",
        "component_has_no_endpoint_id_any_event",
        "event_has_no_endpoint_id",
        "both_none",
    ],
)
def test_handle_bridge_event_endpoint_id_filtering(
    component_endpoint_id, event_endpoint_id, should_call_handler
):
    component = ConcreteBridgeableComponent(endpoint_id=component_endpoint_id)

    event_data = {"invoke_id": "test-invoke-id"}
    if event_endpoint_id is not None:
        event_data["endpointId"] = event_endpoint_id

    data = {"event": json.dumps(event_data)}

    result = _run(component.handle_bridge_event(data))

    assert component._handle_bridge_event_called == should_call_handler
    if should_call_handler:
        assert result is not None
        assert component._handle_bridge_event_data == data
    else:
        assert result is None


def test_handle_bridge_event_with_event_as_dict():
    """Test handle_bridge_event when event is already a dict (not JSON string)."""
    component = ConcreteBridgeableComponent(endpoint_id="endpoint-123")

    event_data = {"invoke_id": "test-invoke-id", "endpointId": "endpoint-123"}
    data = {"event": event_data}  # event is a dict, not a JSON string

    result = _run(component.handle_bridge_event(data))

    assert component._handle_bridge_event_called is True
    assert result is not None


def test_handle_bridge_event_with_empty_event_string():
    """Test handle_bridge_event when event is an empty JSON object string."""
    component = ConcreteBridgeableComponent(endpoint_id="endpoint-123")

    data = {"event": "{}"}  # Empty JSON object, no endpointId

    result = _run(component.handle_bridge_event(data))

    # Should not call handler since event has no endpointId
    assert component._handle_bridge_event_called is False
    assert result is None


class FakeWs:
    def __init__(self, messages):
        self._messages = iter(messages)

    def __aiter__(self):
        return self

    async def __anext__(self):
        try:
            return next(self._messages)
        except StopIteration:
            raise StopAsyncIteration from None


@pytest.mark.parametrize(
    ("error", "expected_log"),
    [
        (KeyError("context"), "KeyError: 'context'"),
        (ConnectionError("handler failed"), "ConnectionError: handler failed"),
        (ValueError("bad name \ud83d"), "ValueError: bad name \\ud83d"),
        (ValueError("no [/x] in :secret:"), "ValueError: no [/x] in :secret:"),
    ],
    ids=["key_error", "connection_error", "character_the_terminal_cannot_write", "markup"],
)
def test_main_keeps_listening_after_a_message_the_handler_cannot_process(
    monkeypatch, capsys, error, expected_log
):
    """Anyone with the AppSync key can publish on the channel; one bad message must not end
    `stlv dev`."""

    config = AppSyncResource(api_id="id", http_endpoint="h", realtime_endpoint="r", api_key="k")
    data_message = json.dumps({"type": "data", "event": "{}"})
    handle = AsyncMock(side_effect=[error, None])

    websocket = FakeWs([data_message] * 2)
    monkeypatch.setattr(listener, "discover_or_create_appsync", lambda *_: config)
    monkeypatch.setattr(listener, "connect_to_appsync", AsyncMock(return_value=websocket))
    monkeypatch.setattr(listener, "subscribe_to_channel", AsyncMock())
    monkeypatch.setattr(listener, "_handle_data_message", handle)

    _run(listener.main("us-east-1", "default", "app", "dev"))

    assert handle.await_count == 2
    assert expected_log in capsys.readouterr().out


def test_main_shows_what_appsync_refused_and_keeps_listening(monkeypatch):
    # A terminal that takes less than UTF-8 must not end the server
    terminal = io.TextIOWrapper(io.BytesIO(), encoding="ascii")
    monkeypatch.setattr(sys, "stdout", terminal)
    config = AppSyncResource(api_id="id", http_endpoint="h", realtime_endpoint="r", api_key="k")
    messages = [
        {"type": "publish_error", "errors": ["é :secret:"]},
        {"type": "publish_error"},
        {"type": "publish_success", "successful": [{"index": 0}], "failed": []},
        {"type": "publish_success", "successful": [], "failed": [{"index": 0}]},
    ]
    websocket = FakeWs(json.dumps(message) for message in messages)
    monkeypatch.setattr(listener, "discover_or_create_appsync", lambda *_: config)
    monkeypatch.setattr(listener, "connect_to_appsync", AsyncMock(return_value=websocket))
    monkeypatch.setattr(listener, "subscribe_to_channel", AsyncMock())

    _run(listener.main("us-east-1", "default", "app", "dev"))

    terminal.seek(0)
    assert terminal.read().splitlines()[-3:] == [
        "AppSync refused an answer: ['\\xe9 :secret:']",
        "AppSync refused an answer: []",
        "AppSync refused an answer: [{'index': 0}]",
    ]

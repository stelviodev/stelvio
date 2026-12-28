# noqa: INP001  # shipped alone as stlv_function_stub.py in the stub Lambda zip, no package

"""
Stub Lambda handler - forwards invocations to local dev server via AppSync.
Uses connection reuse for better performance.
"""

import asyncio
import base64
import json
import os
import time
import uuid

import stlv_chunking
import websockets
from stlv_chunking import STUB_LAMBDA_ENV_KEYS, channel_segment, wait_for_appsync_ack

# Environment variables (set by deployment)
APPSYNC_REALTIME = os.environ["STLV_APPSYNC_REALTIME"]
APPSYNC_HTTP = os.environ["STLV_APPSYNC_HTTP"]
API_KEY = os.environ["STLV_APPSYNC_API_KEY"]
APP_NAME = os.environ.get("STLV_APP_NAME", "stlv")
STAGE = os.environ.get("STLV_STAGE", "dev")
FUNCTION_NAME = os.environ.get("STLV_FUNCTION_NAME", "unknown")
ENDPOINT_ID = os.environ.get("STLV_DEV_ENDPOINT_ID", "endpoint_id")

APP_SEGMENT = channel_segment(APP_NAME)
STAGE_SEGMENT = channel_segment(STAGE)

WEBSOCKET_STALE_TIMEOUT = 240  # 4 minutes
REUSE_ANSWER_TIMEOUT = 1  # an answer takes one round trip
HTTP_RESPONSE_WAIT_MAX = 25  # under API Gateway's 29 s integration timeout

# Global state for connection reuse (survives across warm container invocations)
_event_loop = None
_ws_connection = None
_last_connected = None
_subscribed = False

# Chunk buffers for reassembling chunked responses
_response_chunk_buffers = {}


def get_or_create_loop() -> asyncio.AbstractEventLoop:
    """Get existing event loop or create new one."""
    global _event_loop  # noqa: PLW0603
    if _event_loop is None or _event_loop.is_closed():
        _event_loop = asyncio.new_event_loop()
        asyncio.set_event_loop(_event_loop)
    return _event_loop


async def connect_to_appsync() -> websockets.WebSocketClientProtocol:
    """Connect to AppSync Events WebSocket."""
    # Create auth header
    auth_header = {"host": APPSYNC_HTTP, "x-api-key": API_KEY}

    # Encode as base64 subprotocol
    auth_b64 = base64.b64encode(json.dumps(auth_header).encode()).decode()
    auth_b64 = auth_b64.replace("+", "-").replace("/", "_").replace("=", "")

    # Connect
    uri = f"wss://{APPSYNC_REALTIME}/event/realtime"
    # Lambda freezes this event loop between invocations. A background ping deadline can expire
    # while frozen and close a healthy reused connection on thaw.
    ws = await websockets.connect(
        uri, subprotocols=["aws-appsync-event-ws", f"header-{auth_b64}"], ping_interval=None
    )

    try:
        # Send connection_init
        await ws.send(json.dumps({"type": "connection_init"}))

        # Wait for connection_ack
        await wait_for_appsync_ack(ws, "connection_ack")
    except BaseException:
        ws.transport.abort()
        raise

    return ws


async def subscribe_to_channel(ws: websockets.WebSocketClientProtocol) -> None:
    """Subscribe to response channel."""
    response_channel = f"/stelvio/{APP_SEGMENT}/{STAGE_SEGMENT}/out"
    await ws.send(
        json.dumps(
            {
                "type": "subscribe",
                "id": "response-sub",
                "channel": response_channel,
                "authorization": {"x-api-key": API_KEY},
            }
        )
    )

    await wait_for_appsync_ack(
        ws, "subscribe_success", operation_id="response-sub", channel=response_channel
    )


def _drop_connection() -> None:
    """Forget the cached connection and abort its socket, so the next call reconnects."""
    global _ws_connection, _last_connected, _subscribed  # noqa: PLW0603

    if _ws_connection is not None:
        _ws_connection.transport.abort()
    _ws_connection = None
    _last_connected = None
    _subscribed = False
    _response_chunk_buffers.clear()  # the rest of a large answer went to the old connection


async def _check_it_answers(ws: websockets.WebSocketClientProtocol) -> None:
    """Raise unless AppSync still answers on this connection. It acknowledges a second
    connection_init at once, but takes over a second to answer a WebSocket ping."""
    async with asyncio.timeout(REUSE_ANSWER_TIMEOUT):
        await ws.send(json.dumps({"type": "connection_init"}))
        # What came while the Lambda was frozen is before it, such as answers to other stubs
        while json.loads(await ws.recv()).get("type") != "connection_ack":
            pass


async def get_or_create_connection() -> tuple[websockets.WebSocketClientProtocol, bool]:
    """Get existing connection or create new one."""
    global _ws_connection, _last_connected  # noqa: PLW0603

    # Check if we have a valid connection
    if _ws_connection is not None:
        try:
            # Check if connection is still open (websockets uses close_code)
            # If close_code is None, connection is still open
            if _ws_connection.close_code is None:
                # Check that the connection is recent enough to reuse.
                age = time.time() - _last_connected
                if age < WEBSOCKET_STALE_TIMEOUT:
                    # It may have died while the Lambda was frozen. Checked before the request goes
                    # out: once it is sent the handler may be running, and sending it again on a
                    # new connection could run it twice.
                    await _check_it_answers(_ws_connection)
                    return _ws_connection, True  # Reused!
        except Exception:  # noqa: S110
            pass  # Connection is bad, create new one

    _drop_connection()
    _ws_connection = await connect_to_appsync()
    _last_connected = time.time()
    return _ws_connection, False  # New connection


async def ensure_subscribed(ws: websockets.WebSocketClientProtocol) -> None:
    """Ensure we're subscribed to response channel."""
    global _subscribed  # noqa: PLW0603
    if not _subscribed:
        await subscribe_to_channel(ws)
        _subscribed = True


async def publish_to_appsync(
    ws: websockets.WebSocketClientProtocol, channel: str, data: dict
) -> None:
    """Publish message to AppSync channel."""

    await ws.send(
        json.dumps(
            {
                "id": str(uuid.uuid4()),  # Required by AppSync Events!
                "type": "publish",
                "channel": channel,
                "events": [json.dumps(data)],
                "authorization": {"x-api-key": API_KEY},
            }
        )
    )


async def publish_with_chunking(
    ws: websockets.WebSocketClientProtocol, channel: str, data: dict, request_id: str
) -> None:
    """Publish message to AppSync channel, chunking if necessary."""
    chunks = stlv_chunking.split_message(data, request_id)
    for chunk in chunks:
        await publish_to_appsync(ws, channel, chunk)


async def wait_for_response(
    ws: websockets.WebSocketClientProtocol, request_id: str, timeout: float
) -> dict | None:
    """Wait for response from local dev server."""
    global _response_chunk_buffers  # noqa: PLW0602
    start = time.time()

    while time.time() - start < timeout:
        try:
            message = await asyncio.wait_for(ws.recv(), timeout=timeout - (time.time() - start))

            data = json.loads(message)

            # Check for keepalive - also clean up stale buffers
            if data.get("type") == "ka":
                stlv_chunking.cleanup_stale_buffers(_response_chunk_buffers)
                continue

            refusal = stlv_chunking.publish_refusal(data)
            if refusal is not None:
                raise ConnectionError(f"AppSync refused the request: {refusal}")

            # Check if this is a data message
            if data.get("type") == "data":
                event_data = json.loads(data["event"])

                # Handle chunked messages
                if stlv_chunking.is_chunked_message(event_data):
                    # Only process chunks for our request
                    if event_data.get("requestId") == request_id:
                        complete_msg, is_complete = stlv_chunking.reassemble_chunk(
                            event_data, _response_chunk_buffers
                        )
                        if is_complete:
                            return complete_msg
                    continue

                # Check if it matches our request ID (non-chunked message)
                if event_data.get("requestId") == request_id:
                    return event_data

        except TimeoutError:
            break

    return None


class StlvDevError(Exception):
    """Dev mode itself failed: `stlv dev` isn't running, or AppSync can't be reached."""


class _InvocationError(Exception):
    """An invocation with no result: `error` for a caller that sees Lambda errors, `details`
    for one that gets an HTTP response."""

    def __init__(self, error: Exception, details: dict) -> None:
        super().__init__(str(error))
        self.error = error
        self.details = details


def _dev_failure(error: str, hint: str | None = None, **details: object) -> _InvocationError:
    if hint is None:
        return _InvocationError(StlvDevError(error), {"error": error, **details})
    message = f"{error}. {hint}"
    return _InvocationError(StlvDevError(message), {"error": error, "hint": hint, **details})


def _is_http_request(event: object) -> bool:
    """Whether an API Gateway REST or HTTP API route or a Function URL sent the event."""
    # A Lambda authorizer's event has the HTTP fields too, plus the ARN it decides on
    if not isinstance(event, dict) or "methodArn" in event or "routeArn" in event:
        return False
    # Both parts, as a job's own payload may well name an `httpMethod`
    request_context = event.get("requestContext")
    return isinstance(request_context, dict) and (
        "httpMethod" in event or isinstance(request_context.get("http"), dict)
    )


def handler(event: object, context: object) -> object:
    """Lambda handler - manages event loop manually for connection reuse."""
    loop = get_or_create_loop()
    try:
        return loop.run_until_complete(async_handler(event, context))
    except _InvocationError as failed:
        # An HTTP client sees only what we return: a raise would hide the details behind the
        # API's own 5xx. For every other caller the Lambda must fail, or AWS takes the event as
        # processed: a queue message is deleted, and no retry, DLQ or Step Functions Catch starts.
        if _is_http_request(event):
            return {"statusCode": 500, "body": json.dumps(failed.details)}
        raise failed.error from failed.__cause__


async def _connect_and_subscribe() -> websockets.WebSocketClientProtocol:
    """The connection to send on, new or reused. Raises _InvocationError when there is none."""
    try:
        ws, _reused = await get_or_create_connection()
    except Exception as e:
        raise _dev_failure(f"Failed to connect to AppSync: {e!s}") from e
    try:
        await ensure_subscribed(ws)
    except Exception as e:
        _drop_connection()
        raise _dev_failure(f"Failed to subscribe: {e!s}") from e
    return ws


async def async_handler(event: object, context: object) -> object:
    """Run the invocation on the local dev server. Raises _InvocationError when it failed."""

    # Track timing
    t_start = time.time()
    timings = {}

    # The stub runs with the Function's timeout. The 0.5 s left over returns the hints below,
    # not Lambda's "Task timed out".
    timeout = context.get_remaining_time_in_millis() / 1000 - 0.5
    # Capped for HTTP only: there the hint must beat API Gateway's 29 s. A queue or stream
    # would redeliver the message of a slower handler while it still runs, again and again.
    if _is_http_request(event):
        timeout = min(timeout, HTTP_RESPONSE_WAIT_MAX)
    waits_until = t_start + timeout

    try:
        async with asyncio.timeout(timeout):
            ws = await _connect_and_subscribe()
        timings["connect"] = int((time.time() - t_start) * 1000)
    except TimeoutError as e:
        _drop_connection()
        raise _dev_failure(
            "Connecting to AppSync took all the time this call had, so nothing was run",
            hint="Try again. If this keeps happening, raise the Function's timeout.",
        ) from e

    # Publish invocation to local dev server
    request_channel = f"/stelvio/{APP_SEGMENT}/{STAGE_SEGMENT}/in"
    cognito_identity = None
    if getattr(context, "identity", None) is not None:
        cognito_identity = {
            "cognito_identity_id": getattr(context.identity, "cognito_identity_id", None),
            "cognito_identity_pool_id": getattr(
                context.identity, "cognito_identity_pool_id", None
            ),
        }
    # Not AWS's request id: a retry has the same one, and this stub may still hold the answer
    # another one got for an earlier attempt.
    request_id = str(uuid.uuid4())
    request_message = {
        "requestId": request_id,
        "invoke_id": request_id,
        # `stlv dev` skips the request after this: nobody would take the answer
        "waitsUntil": waits_until,
        "endpointId": ENDPOINT_ID,
        "functionName": FUNCTION_NAME,
        # The local handler sees the deployed function's values, as in a real invocation
        "lambdaEnv": {key: os.environ[key] for key in STUB_LAMBDA_ENV_KEYS if key in os.environ},
        "event": event,
        "context": {
            "invoke_id": getattr(context, "aws_request_id", None),
            "client_context": getattr(context, "client_context", None),
            "cognito_identity": cognito_identity,
            "epoch_deadline_time_in_ms": context._epoch_deadline_time_in_ms,  # noqa: SLF001
            "invoked_function_arn": getattr(context, "invoked_function_arn", None),
            "tenant_id": getattr(context, "tenant_id", None),
        },
    }

    t_publish_start = time.time()
    try:
        await publish_with_chunking(ws, request_channel, request_message, request_id)
        timings["publish"] = int((time.time() - t_publish_start) * 1000)
    except Exception as e:
        raise _dev_failure(
            f"Failed to publish to AppSync: {e!s}",
            request_channel=request_channel,
            request_message=request_message,
        ) from e

    # Wait for response
    t_wait_start = time.time()
    try:
        response = await wait_for_response(ws, request_id, timeout=waits_until - time.time())
        timings["wait"] = int((time.time() - t_wait_start) * 1000)
    except Exception as e:
        # AppSync may refuse the other chunks of this request too: the next call must not read that
        _drop_connection()
        raise _dev_failure(f"Error waiting for response: {e!s}") from e

    if response is None:
        _drop_connection()
        timings["total"] = int((time.time() - t_start) * 1000)
        cap = f" or the {HTTP_RESPONSE_WAIT_MAX} s dev cap" if _is_http_request(event) else ""
        raise _dev_failure(
            f"Local dev server did not respond within {timeout:.1f} s",
            hint="Is 'stlv dev' running? If it is, the handler took longer than "
            f"the Function's timeout{cap}.",
            timings=timings,
            env={
                "APP_NAME": APP_NAME,
                "STAGE": STAGE,
                "FUNCTION_NAME": FUNCTION_NAME,
                "ENDPOINT_ID": ENDPOINT_ID,
            },
        )

    # Calculate total time
    timings["total"] = int((time.time() - t_start) * 1000)

    if response.get("success"):
        return json.loads(response["result"])
    # For CloudWatch: the error raised below carries this file's frames, not the handler's
    # Escaped: text cut inside an emoji has no UTF-8 form, and the print would raise
    trace = "".join(response.get("stackTrace", []))
    print(trace.encode(errors="backslashreplace").decode(), end="")  # noqa: T201
    # Step Functions matches the class name, a REST API authorizer's 401 the exact message
    error_class = type(str(response.get("errorType")), (Exception,), {})
    raise _InvocationError(
        error_class(response.get("error")),
        {
            "error": response.get("error"),
            "errorType": response.get("errorType"),
            "stackTrace": response.get("stackTrace"),
        },
    )

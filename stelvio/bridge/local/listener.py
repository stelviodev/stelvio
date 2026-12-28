import asyncio
import base64
import contextlib
import datetime
import json
import math
import signal
import socket
import sys
import threading
import time
import traceback
import uuid
from collections.abc import Iterator
from dataclasses import asdict

import websockets
from rich.console import Console
from rich.text import Text

from stelvio.bridge._chunking import (
    ChunkBuffer,
    channel_segment,
    cleanup_stale_buffers,
    is_chunked_message,
    publish_refusal,
    reassemble_chunk,
    split_message,
    wait_for_appsync_ack,
)
from stelvio.bridge.local.dtos import BridgeInvocationResult
from stelvio.bridge.local.handlers import WebsocketHandlers
from stelvio.bridge.remote.infrastructure import discover_or_create_appsync

NOT_A_TEAPOT = 418

# Chunk buffers for reassembling chunked requests from Lambda stub
_request_chunk_buffers: dict[str, ChunkBuffer] = {}


async def connect_to_appsync(config: dict) -> websockets.WebSocketClientProtocol:
    """Connect to AppSync Events WebSocket."""
    # Create auth header
    auth_header = {"host": config["http_endpoint"], "x-api-key": config["api_key"]}

    # Encode as base64 subprotocol
    auth_b64 = base64.b64encode(json.dumps(auth_header).encode()).decode()
    auth_b64 = auth_b64.replace("+", "-").replace("/", "_").replace("=", "")

    # Connect
    uri = f"wss://{config['realtime_endpoint']}/event/realtime"

    # Nothing reads messages while a handler runs. With the default limit of 16 the library stops
    # reading too, misses the answer to its own ping and closes the connection.
    ws = await websockets.connect(
        uri, subprotocols=["aws-appsync-event-ws", f"header-{auth_b64}"], max_queue=None
    )

    # Send connection_init (optional but recommended)
    init_message = {"type": "connection_init"}
    await ws.send(json.dumps(init_message))
    await wait_for_appsync_ack(ws, "connection_ack")
    return ws


async def subscribe_to_channel(
    ws: websockets.WebSocketClientProtocol, channel: str, api_key: str
) -> None:
    """Subscribe to AppSync channel."""
    await ws.send(
        json.dumps(
            {
                "type": "subscribe",
                "id": "request-sub",
                "channel": channel,
                "authorization": {"x-api-key": api_key},
            }
        )
    )
    await wait_for_appsync_ack(
        ws, "subscribe_success", operation_id="request-sub", channel=channel
    )


async def publish_to_channel(
    ws: websockets.WebSocketClientProtocol, channel: str, data: dict, api_key: str
) -> None:
    """Publish message to AppSync channel."""

    await ws.send(
        json.dumps(
            {
                "id": str(uuid.uuid4()),  # Required by AppSync Events!
                "type": "publish",
                "channel": channel,
                "events": [json.dumps(data)],
                "authorization": {"x-api-key": api_key},
            }
        )
    )


def _error_text(error: BaseException) -> str:
    """`str(error)`; an exception class whose own `__str__` fails must not cost the reply."""
    try:
        return str(error)
    except Exception:
        return "<exception str() failed>"  # what `traceback` prints for it


def _writable(text: str, encoding: str = "utf-8") -> str:
    """The text with an escape, such as `\\ud83d`, for each character the encoding lacks."""
    return text.encode(encoding, "backslashreplace").decode(encoding)


def _shown(text: str, style: str = "") -> Text:
    """Text from outside, for a Rich print. A `Text`, as Rich reads markup and emoji codes such as
    `:secret:` in a `str`. Without what the terminal can't write: the print would raise on that and
    hide the error it is part of."""
    # A stdout the user's `stlv_app.py` replaced may have only a `write`
    encoding = getattr(sys.stdout, "encoding", None) or "utf-8"
    return Text(_writable(text, encoding), style)


async def publish(  # noqa: PLR0913
    result: BridgeInvocationResult,
    ws: websockets.WebSocketClientProtocol,
    api_key: str,
    message: dict,
    app_name: str,
    stage: str,
) -> None:
    """Publish result back to stub lambda."""
    event_data = json.loads(message["event"])
    request_id = event_data["invoke_id"]

    if result.error_result is None:
        # As JSON text: a handler may return NaN, which Lambda sends on and AppSync refuses
        response = {
            "requestId": request_id,
            "success": True,
            "result": json.dumps(result.success_result),
        }
    else:
        response = {
            "requestId": request_id,
            "success": False,
            # AppSync drops an event with half an emoji, and the stub would wait for it in vain
            "error": _writable(_error_text(result.error_result)),
            "errorType": type(result.error_result).__name__,
            "stackTrace": [
                _writable(line)
                for line in traceback.format_exception(
                    type(result.error_result),
                    result.error_result,
                    result.error_result.__traceback__,
                )
            ],
        }
    response_channel = f"/stelvio/{channel_segment(app_name)}/{channel_segment(stage)}/out"

    # Split response into chunks if needed
    chunks = split_message(response, request_id)
    for chunk in chunks:
        await publish_to_channel(ws, response_channel, chunk, api_key)


def log_invocation(result: BridgeInvocationResult) -> None:
    """Log invocation result."""

    console = Console()

    loop_time = asyncio.get_running_loop().time()
    wall_clock = datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    request = Text.assemble(
        (f"[{wall_clock}: {loop_time:06.0f}]", "grey50"),
        " ",
        _shown(f"{result.request_method:7s}", "bold"),
        " ",
        _shown(f"{result.request_path:48s}", "bold blue"),
        " ",
    )
    duration = f" {result.process_time_local:7.2f}ms"

    if result.error_result is not None:
        console.print(Text.assemble(request, ("ERR", "bold red"), duration))
        console.print(_shown(_error_text(result.error_result), "red"))
        tb_lines = traceback.format_exception(
            type(result.error_result), result.error_result, result.error_result.__traceback__
        )
        for line in tb_lines:
            console.print(_shown(line.rstrip(), "red"))
        return

    if result.status_code == NOT_A_TEAPOT:
        status = _shown("❌🫖")
    elif result.status_code == -1:
        status = Text("OK ", "bold green")
    else:
        # A handler may return any value as its status, an empty text too
        status_code = str(result.status_code)
        color = {"2": "green", "4": "yellow", "5": "red"}.get(status_code[:1], "white")
        status = _shown(status_code, f"bold {color}")
    handler_name = _shown(f"{result.handler_name:48s}", "bold blue")
    console.print(Text.assemble(request, handler_name, status, duration))


async def _handle_data_message(
    data: dict, ws: object, api_key: str, app_name: str, env: str
) -> None:
    event_data = json.loads(data["event"])

    if is_chunked_message(event_data):
        complete_msg, is_complete = reassemble_chunk(event_data, _request_chunk_buffers)
        if not is_complete:
            return
        event_data = complete_msg
        data = {"type": "data", "event": json.dumps(complete_msg)}

    # One handler runs at a time, so requests wait here. AWS sends a queue message or an async
    # event again when its stub gave up: running the old copy too would delay the live ones until
    # they are too late as well. Absent from the stubs of somebody's older Stelvio on the same env,
    # whose requests no handler here takes.
    late_by = time.time() - event_data.get("waitsUntil", math.inf)
    if late_by > 0:
        Console().print(
            _shown(
                f"Skipped a request for {event_data.get('functionName')}: "
                f"AWS stopped waiting for it {late_by:.1f} s ago. If this happens to every "
                "request, check that this computer's clock is right.",
                "yellow",
            )
        )
        return

    for handler in WebsocketHandlers.all():
        result = await handler.handle_bridge_event(data)
        if result:
            await publish(result, ws, api_key, data, app_name, env)
            log_invocation(result)


async def main(region: str, profile: str, app_name: str, env: str) -> None:
    """Main loop."""

    # Discover AppSync API
    config = discover_or_create_appsync(region, profile)

    # Connect
    ws = await connect_to_appsync(asdict(config))

    # Subscribe to request channel
    request_channel = f"/stelvio/{channel_segment(app_name)}/{channel_segment(env)}/in"
    await subscribe_to_channel(ws, request_channel, config.api_key)

    console = Console()
    console.print("[bold cyan]Stelvio[/bold cyan] local dev server connected to AppSync.")
    console.print("Press Ctrl+C to stop.\n")

    # Handle messages
    async for message in ws:
        data = json.loads(message)

        # Debug: log all message types
        msg_type = data.get("type")

        match msg_type:
            # Keepalive - also clean up stale buffers
            case "ka":
                cleanup_stale_buffers(_request_chunk_buffers)
                continue
            # Shown, or the stub's timeout would be the only sign of an answer that never left
            case "publish_success" | "publish_error":
                refusal = publish_refusal(data)
                if refusal is not None:
                    console.print(
                        "[bold red]AppSync refused an answer:[/bold red]", _shown(str(refusal))
                    )
                continue
            # Data message (Lambda invocation)
            case "data":
                # Anyone with the API key can publish here; one bad message must not end the
                # server
                try:
                    await _handle_data_message(data, ws, config.api_key, app_name, env)
                except Exception:
                    console.print(
                        "[bold red]Error handling a request:[/bold red]\n",
                        _shown(traceback.format_exc(), "red"),
                        sep="",
                    )
            case _:
                pass


@contextlib.contextmanager
def _signal_wakeup(loop: asyncio.AbstractEventLoop) -> Iterator[None]:
    """Wake the selector even when a worker receives the OS signal.

    Python runs signal handlers on the main thread. Without a wakeup fd, that
    thread can stay asleep in select before our handler can schedule cancellation.
    """
    if threading.current_thread() is not threading.main_thread():
        yield
        return

    reader, writer = socket.socketpair()
    with reader, writer:
        reader.setblocking(False)
        writer.setblocking(False)

        def drain() -> None:
            with contextlib.suppress(BlockingIOError):
                while reader.recv(4096):
                    pass

        try:
            loop.add_reader(reader.fileno(), drain)
        except NotImplementedError:
            # ProactorEventLoop manages its own wakeup descriptor.
            yield
            return
        try:
            previous_fd = signal.set_wakeup_fd(writer.fileno(), warn_on_full_buffer=False)
            try:
                yield
            finally:
                signal.set_wakeup_fd(previous_fd)
        finally:
            loop.remove_reader(reader.fileno())


@contextlib.contextmanager
def _alarms_survived() -> Iterator[None]:
    """Keep `stlv dev` alive when a handler's alarm goes off. A handler file can start one, but not
    set its handler: Python takes that on the main thread only. Without any, the alarm ends the
    process."""
    if (
        threading.current_thread() is not threading.main_thread()
        or not hasattr(signal, "SIGALRM")
        or signal.getsignal(signal.SIGALRM) is not signal.SIG_DFL
    ):
        yield
        return

    # Not SIG_IGN: the programs a handler starts would inherit it
    signal.signal(signal.SIGALRM, lambda *_: None)
    try:
        yield
    finally:
        signal.signal(signal.SIGALRM, signal.SIG_DFL)


def run_bridge_server(region: str, profile: str, app_name: str, env: str) -> None:
    """Run the bridge without joining its handler pool on interruption."""
    with asyncio.Runner() as runner, _signal_wakeup(runner.get_loop()), _alarms_survived():
        runner.run(main(region=region, profile=profile, app_name=app_name, env=env))

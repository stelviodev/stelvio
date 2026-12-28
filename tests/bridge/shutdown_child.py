"""A real Click exit while a Function's production executor worker remains blocked."""

import asyncio
import importlib
import json
import selectors
import signal
import sys
from contextlib import suppress
from pathlib import Path
from threading import Event, get_ident

import click

from stelvio.aws.function.config import FunctionConfig
from stelvio.aws.function.function import Function
from stelvio.bridge.local import listener
from stelvio.bridge.remote.infrastructure import AppSyncResource

HANDLER_FILES = {
    "import": "from __main__ import blocked_handler\nblocked_handler(None, None)\n",
    # Such as a graceful shutdown for Lambda. Not a reason to miss the user's Ctrl+C.
    "own_signal_handlers": (
        "import signal\n"
        "from __main__ import blocked_handler as main\n"
        "for number in (signal.SIGTERM, signal.SIGINT):\n"
        "    signal.signal(number, lambda *_: None)\n"
    ),
    # A timeout of the handler's own. Its handler is not set, and an alarm without one ends
    # the process.
    "own_alarm": (
        "import os, signal, subprocess, sys, time\n"
        "from __main__ import blocked_handler\n"
        "signal.signal(signal.SIGALRM, lambda *_: None)\n"
        "def main(event, context):\n"
        "    signal.setitimer(signal.ITIMER_REAL, 0.05)\n"
        "    time.sleep(0.2)\n"
        # A program the handler starts must not inherit an ignored alarm
        "    check = 'import signal; assert not signal.getsignal(signal.SIGALRM)'\n"
        "    if subprocess.run([sys.executable, '-c', check]).returncode:\n"
        "        print('A program the handler started ignores SIGALRM', flush=True)\n"
        "        os._exit(1)\n"
        "    blocked_handler(event, context)\n"
    ),
    # Such as a class that sends prints to a log service, one line at a time
    "locked_stream": (
        "import sys, threading\n"
        "class ToLog:\n"
        "    lock = threading.Lock()\n"
        "    def write(self, text):\n"
        "        with self.lock:\n"
        "            print('HANDLER_STARTED', file=sys.__stdout__, flush=True)\n"
        "            threading.Event().wait()\n"
        "    def flush(self):\n        with self.lock:\n            pass\n"
        "sys.stdout = ToLog()\n"
        "def main(event, context):\n    print('order')\n"
    ),
    # Prints into a pipe that is full, as nothing reads it
    "full_pipe": (
        "import os, sys\n"
        "sys.stdout = open(os.pipe()[1], 'w')\n"
        "def main(event, context):\n"
        "    print('HANDLER_STARTED', file=sys.__stdout__, flush=True)\n"
        "    while True:\n        print('x' * 1000, flush=True)\n"
    ),
}
for stream in ("stdout", "stderr"):
    HANDLER_FILES[f"detached_{stream}"] = (
        "import io, sys\n"
        "from __main__ import blocked_handler as main\n"
        f"sys.{stream} = io.TextIOWrapper(sys.{stream}.detach(), encoding='utf-8')\n"
    )
HANDLER_FILE = "from __main__ import blocked_handler as main\n"

handler_started = Event()
interrupt_phase = sys.argv[1]
project_root = Path(sys.argv[2])
bridge_loops = []


class WebSocket:
    def __aiter__(self):
        return self

    async def __anext__(self):
        return json.dumps(
            {
                "type": "data",
                "event": json.dumps(
                    {
                        "endpointId": "endpoint-1",
                        "event": {},
                        "context": {
                            "invoke_id": "request-1",
                            "client_context": None,
                            "cognito_identity": None,
                            "epoch_deadline_time_in_ms": 0,
                        },
                    }
                ),
            }
        )

    async def close(self):
        await asyncio.Future()


def blocked_handler(_event, _context):
    print("HANDLER_STARTED", flush=True)
    handler_started.set()
    if interrupt_phase == "worker":
        bridge_loops[0].call_soon_threadsafe(lambda: None)
        assert sys.stdin.buffer.read(1), "Parent did not release worker signal"
        signal.pthread_kill(get_ident(), signal.SIGINT)
    Event().wait()


async def connect(_config):
    bridge_loops.append(asyncio.get_running_loop())
    return WebSocket()


async def handler_environment():
    if interrupt_phase == "links":
        print("HANDLER_STARTED", flush=True)
        with suppress(BaseException):  # a link's own code may take Ctrl+C for its error
            await asyncio.Future()
    return {}


@click.command()
def run_bridge():
    listener.run_bridge_server("us-east-1", "default", "app", "dev")


def announce_selector_wait():
    select = selectors.DefaultSelector.select
    announced = False

    def select_when_ready(self, timeout=None):
        nonlocal announced
        if handler_started.is_set() and not announced:
            announced = True
            print("LOOP_WAITING", flush=True)
        return select(self, timeout)

    selectors.DefaultSelector.select = select_when_ready


if __name__ == "__main__":
    if interrupt_phase == "worker":
        announce_selector_wait()
    listener.discover_or_create_appsync = lambda *_args: AppSyncResource(
        api_id="api-id",
        http_endpoint="https://example.com",
        realtime_endpoint="realtime.example.com",
        api_key="api-key",
    )
    listener.connect_to_appsync = connect
    listener.subscribe_to_channel = lambda *_args: asyncio.sleep(0)

    # Bypass deployment plumbing, exercising the real handler import, context and executor.
    project_root.joinpath("blocked.py").write_text(
        HANDLER_FILES.get(interrupt_phase, HANDLER_FILE)
    )
    function_module = importlib.import_module("stelvio.aws.function.function")
    function_module.get_project_root = lambda: project_root
    function = object.__new__(Function)
    function._config = FunctionConfig(handler="blocked.main")
    function._dev_endpoint_id = "endpoint-1"
    function._stlv_resources_code = None
    function._get_environment_for_bridge_event = handler_environment
    listener.WebsocketHandlers.all = lambda: [function]
    cli_module = importlib.import_module("stelvio.cli")
    cli_module.cli = run_bridge
    sys.argv[:] = ["stlv"]
    cli_module.main()

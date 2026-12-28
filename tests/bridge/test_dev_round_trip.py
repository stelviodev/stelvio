"""One dev-mode invocation end to end: the stub Lambda's `handler`, the `stlv dev` listener and
the user's handler file, joined by an in-memory AppSync. Asserts what AWS gets back."""

import asyncio
import io
import json
import re
import signal
import sys
import time
from collections import defaultdict
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock

import pulumi
from pytest import fixture, mark, param, raises

from stelvio.aws.function import Function
from stelvio.aws.function.function import _DEV_HANDLER_EXECUTOR
from stelvio.bridge.local import listener
from stelvio.bridge.remote.infrastructure import AppSyncResource
from stelvio.link import Link

pytestmark = mark.usefixtures("project_cwd", "pulumi_mocks", "dev_mode_context")


def not_json(constant):
    raise AssertionError(f"AppSync takes only valid JSON, got {constant}")


def appsync_delivers(event):
    """AppSync refuses an event with half an emoji."""
    try:
        json.dumps(json.loads(event, parse_constant=not_json), ensure_ascii=False).encode()
    except UnicodeEncodeError:
        return False
    return True


class AppSync:
    """Delivers each published event to the subscribers of its channel."""

    def __init__(self):
        self.subscribers = defaultdict(list)

    async def connect(self, *_args, **_kwargs):
        return Connection(self)


class Connection:
    close_code = None

    def __init__(self, appsync):
        self.appsync = appsync
        self.frames = asyncio.Queue()
        self.transport = MagicMock(spec=asyncio.Transport)

    async def send(self, raw):
        message = json.loads(raw)
        match message["type"]:
            case "connection_init":
                self.frames.put_nowait('{"type": "connection_ack"}')
            case "subscribe":
                self.appsync.subscribers[message["channel"]].append(self)
                ack = {"type": "subscribe_success", "id": message["id"]}
                self.frames.put_nowait(json.dumps(ack))
            case "publish":
                # The answer is `publish_success` for a refused event too
                answer = {"type": "publish_success", "id": message["id"], "failed": []}
                for index, event in enumerate(message["events"]):
                    if not appsync_delivers(event):
                        answer["failed"].append({"index": index, "code": "InvalidEventException"})
                        continue
                    for subscriber in self.appsync.subscribers[message["channel"]]:
                        subscriber.frames.put_nowait(json.dumps({"type": "data", "event": event}))
                self.frames.put_nowait(json.dumps(answer))

    async def recv(self):
        return await self.frames.get()

    def __aiter__(self):
        return self

    async def __anext__(self):
        return await self.recv()


@fixture
def dev(reset_global_state, monkeypatch, project_cwd):
    """`stlv dev` serving one Function: `deploy` its handler source, then `call` its stub."""
    stub = reset_global_state
    appsync = AppSync()
    loop = asyncio.new_event_loop()
    config = AppSyncResource(api_id="id", http_endpoint="h", realtime_endpoint="r", api_key="k")
    monkeypatch.setattr(stub, "_event_loop", loop)
    monkeypatch.setattr(stub.websockets, "connect", appsync.connect)
    # What the stub prints goes to CloudWatch: captured output is the terminal of `stlv dev` only
    monkeypatch.setattr(stub, "print", lambda *_args, **_kwargs: None, raising=False)
    monkeypatch.setattr(listener, "discover_or_create_appsync", lambda *_: config)
    server = loop.create_task(listener.main("us-east-1", "default", stub.APP_NAME, stub.STAGE))

    async def server_subscribed():
        while not appsync.subscribers:
            await asyncio.sleep(0)

    loop.run_until_complete(asyncio.wait_for(server_subscribed(), timeout=5))

    def deploy(source, *, name="job", file="functions/job", **options):
        path = project_cwd / f"{file}.py"
        path.parent.mkdir(exist_ok=True)
        path.write_text(source)
        function = Function(name, handler=f"{file}.main", **options)

        @pulumi.runtime.test
        def run():
            return function.resources

        run()
        monkeypatch.setattr(stub, "ENDPOINT_ID", function._dev_endpoint_id)

    def call(event, timeout=3.0, **context_fields):
        deadline = time.time() + timeout
        context = SimpleNamespace(
            aws_request_id="req-1",
            _epoch_deadline_time_in_ms=int(deadline * 1000),
            get_remaining_time_in_millis=lambda: int((deadline - time.time()) * 1000),
            **context_fields,
        )
        return stub.handler(event, context)

    yield SimpleNamespace(deploy=deploy, call=call)

    server.cancel()
    # With a limit: a call that swallows the cancel would hang the run, and hide what failed
    loop.run_until_complete(asyncio.wait([server], timeout=5))
    loop.close()


@fixture
def invoke(dev):
    def invoke(source, event):
        dev.deploy(source)
        return dev.call(event)

    return invoke


@mark.parametrize(
    ("returned", "expected"),
    [
        ("None", None),
        ("''", ""),
        ("'done'", "done"),
        ("[1, 2]", [1, 2]),
        ("{'batchItemFailures': []}", {"batchItemFailures": []}),
        param(
            "{'price': Decimal('1.5'), 'count': Decimal('12345678901234567890123456789012')}",
            {"price": 1.5, "count": 12345678901234567890123456789012},
            id="decimals",
        ),
        param(
            "{'body': b'[1, 2]'}",
            {"body": "[1, 2]"},
            id="bytes",
        ),
        param("{b'id': 7}", {"id": 7}, id="bytes_key"),
        param("""b'{"id": 7}'""", {"id": 7}, id="json_as_bytes"),
        param("[Order(7, b'new')]", [{"id": 7, "state": "new"}], id="namedtuple"),
        # Such as a SQLAlchemy `Row`
        param("[Record()]", [{"id": 7, "state": "new"}], id="record_that_is_no_tuple"),
        # Any attribute it is asked for exists, `_asdict` too
        param("DotDict(id=7)", {"id": 7}, id="dict_with_attribute_access"),
        param("float('inf')", float("inf"), id="infinity"),
        param("Decimal('-Infinity')", float("-inf"), id="decimal_infinity"),
        param("Decimal('1e4299')", 10**4299, id="longest_decimal_python_writes_as_int"),
        param("Decimal('1e4300')", float("inf"), id="decimal_one_digit_longer"),
        param("Decimal('1e300000')", float("inf"), id="decimal_no_float_can_hold"),
        param("[order, {'same': order}]", [{"id": 7}, {"same": {"id": 7}}], id="used_twice"),
    ],
)
def test_result_reaches_the_caller_as_lambda_would_return_it(invoke, capsys, returned, expected):
    source = (
        "from collections import namedtuple\nfrom decimal import Decimal\n"
        "Order = namedtuple('Order', 'id state')\n"
        "class Record:\n"
        "    def _asdict(self):\n"
        "        return {'id': 7, 'state': b'new'}\n"
        "class DotDict(dict):\n"
        "    __getattr__ = dict.get\n"
        "order = {'id': 7}\n"
        f"def main(event, context):\n    return {returned}\n"
    )

    result = invoke(source, {"job": "nightly"})

    assert result == expected
    assert type(result) is type(expected)
    assert "OK" in capsys.readouterr().out


@mark.parametrize(
    "event",
    [
        None,
        "text",
        7,
        ["a", "b"],
        {"path": 5, "requestContext": None},
        {"requestContext": {"http": "x"}},
    ],
)
def test_handler_gets_any_json_event(invoke, capsys, event):
    source = "def main(event, context):\n    return {'got': event}\n"

    assert invoke(source, event) == {"got": event}
    assert "Traceback" not in capsys.readouterr().out


@mark.parametrize(
    ("event", "method", "path"),
    [
        param({"httpMethod": "GET", "path": "/orders"}, "GET", "/orders", id="rest_api"),
        param(
            {"rawPath": "/orders", "requestContext": {"http": {"method": "POST"}}},
            "POST",
            "/orders",
            id="http_api_or_function_url",
        ),
        # The terminal takes [x] for a style and hides it, and fails on [/x]
        param({"httpMethod": "GET", "path": "/[id]/[/x]"}, "GET", "/[id]/[/x]", id="brackets"),
        param({"Records": []}, "N/A", "N/A", id="queue"),
    ],
)
def test_terminal_names_the_request(invoke, capsys, event, method, path):
    invoke("def main(event, context):\n    return None\n", event)

    # "[<date> <time>: <loop time>] <method> <path> <handler> OK <ms>"
    assert capsys.readouterr().out.split()[3:7] == [method, path, "functions/job.py:main", "OK"]


@mark.parametrize(
    ("body", "error_type", "message"),
    [
        param(
            "raise LookupError('order 7 not found')",
            "LookupError",
            "order 7 not found",
            id="exception",
        ),
        param("raise SystemExit('job stopped')", "SystemExit", "job stopped", id="exit"),
        # A cancelled task and an exhausted iterator mean something to asyncio, which runs both
        # `stlv dev` and the handler
        param(
            "raise CancelledError('job cancelled')",
            "CancelledError",
            "job cancelled",
            id="cancelled",
        ),
        param("raise StopIteration('no order')", "StopIteration", "no order", id="stop_iteration"),
        param(
            "return {'at': datetime(2026, 1, 1)}",
            "Runtime.MarshalError",
            "Unable to marshal response: Object of type datetime is not JSON serializable",
            id="result_is_not_json",
        ),
        param(
            "return b'not json'",
            "Runtime.MarshalError",
            "Unable to marshal response: dev mode can return bytes only when they hold JSON: "
            "Expecting value: line 1 column 1 (char 0)",
            id="bytes_are_not_json",
        ),
        param(
            "loop = []\n    loop.append({'loop': loop})\n    return loop",
            "Runtime.MarshalError",
            "Unable to marshal response: Circular reference detected",
            id="circular_result",
        ),
    ],
)
def test_failed_handler_fails_the_lambda(invoke, capsys, body, error_type, message):
    source = (
        "from asyncio import CancelledError\nfrom datetime import datetime\n"
        f"def main(event, context):\n    {body}\n"
    )

    with raises(Exception) as error:  # noqa: PT011  # the class is made from the handler's error
        invoke(source, {"job": "nightly"})

    # What Lambda reports as errorType and errorMessage
    assert (type(error.value).__name__, str(error.value)) == (error_type, message)
    # The terminal wraps a long line
    assert message in " ".join(capsys.readouterr().out.split())


@mark.parametrize(
    "text",
    [
        # The terminal takes `:secret:` for an emoji
        param(
            "not authorized on arn:aws:secretsmanager:eu-west-1:123456789012:secret:my-db",
            id="secret_arn",
        ),
        param(r"no match for \[(\d+)\]", id="regex"),
        param("no folder C:\\\\", id="two_backslashes_at_the_end"),
    ],
)
def test_terminal_shows_the_error_as_it_is(invoke, capsys, text):
    with raises(Exception, match=re.escape(text)):
        invoke(f"def main(event, context):\n    raise ValueError({text!r})\n", {"a": 1})

    # The terminal wraps a long line, so without its spaces
    line, trace = "".join(capsys.readouterr().out.split()).split("Traceback", 1)
    assert line.endswith("ms" + text.replace(" ", ""))
    assert trace.endswith("ValueError:" + text.replace(" ", ""))


@mark.parametrize(
    ("body", "shown"),
    [
        param("return {'statusCode': 201}", "\x1b[1;32m201\x1b[0m", id="success"),
        param("return {'statusCode': '404'}", "\x1b[1;33m404\x1b[0m", id="client_error"),
        param("return {'statusCode': 503}", "\x1b[1;31m503\x1b[0m", id="server_error"),
        param("return {'statusCode': 302}", "\x1b[1;37m302\x1b[0m", id="other"),
        param("return None", "\x1b[1;32mOK \x1b[0m", id="no_status"),
        param("return {'statusCode': 418}", "❌🫖", id="teapot"),
        param("raise ValueError('boom')", "\x1b[1;31mERR\x1b[0m", id="error"),
    ],
)
def test_terminal_colors_a_request(invoke, monkeypatch, capsys, body, shown):
    monkeypatch.setenv("FORCE_COLOR", "1")
    monkeypatch.setenv("TERM", "xterm")
    monkeypatch.setenv("COLUMNS", "200")
    monkeypatch.delenv("COLORTERM", raising=False)  # more colors, so other codes
    monkeypatch.delenv("NO_COLOR", raising=False)

    event = {"httpMethod": "GET", "path": "/orders", "requestContext": {}}
    invoke(f"def main(event, context):\n    {body}\n", event)

    line = capsys.readouterr().out.splitlines()[0]
    assert re.match(r"\x1b\[37m\[.+\]\x1b\[0m ", line)  # the time, in grey
    assert "\x1b[1mGET    \x1b[0m" in line
    assert re.search(re.escape(shown) + r" +\d+\.\d\dms$", line)


def test_terminal_shows_the_time_of_the_handler_without_its_import(invoke, capsys):
    source = "import time\ntime.sleep(0.4)\ndef main(event, context):\n    time.sleep(0.1)\n"

    invoke(source, {})

    shown = capsys.readouterr().out.split()[-1]
    assert 100 <= float(shown.removesuffix("ms")) < 400


def test_empty_status_code_is_logged(invoke, capsys):
    source = "def main(event, context):\n    return {'statusCode': ''}\n"

    assert invoke(source, {}) == {"statusCode": ""}

    # "[<date> <time>: <loop time>] <method> <path> <handler> <ms>"
    shown = capsys.readouterr().out.split()
    assert shown[3:6] == ["N/A", "N/A", "functions/job.py:main"]
    assert len(shown) == 7


def test_request_whose_caller_gave_up_is_skipped(dev, project_cwd, capsys):
    """AWS sends a failed queue message again. Running the old copies too would keep the
    handler from ever catching up."""
    log = project_cwd / "runs.txt"
    dev.deploy(
        "import time\n"
        "def main(event, context):\n"
        f"    with open({str(log)!r}, 'a') as log:\n"
        "        log.write(event['order'] + ' ')\n"
        "    time.sleep(event['takes'])\n"
        "    return event['order']\n"
    )

    # The handler is still busy with the first order when the second one's caller gives up
    for order, takes in [("first", 1.2), ("second", 0)]:
        with raises(Exception, match="did not respond"):
            dev.call({"order": order, "takes": takes}, timeout=0.8)

    assert dev.call({"order": "third", "takes": 0}) == "third"
    assert log.read_text().split() == ["first", "third"]
    out = " ".join(capsys.readouterr().out.split())  # the terminal wraps the line
    skipped = r"Skipped a request for test_function: AWS stopped waiting for it \d\.\d s ago"
    assert re.search(skipped, out)
    assert "check that this computer's clock is right" in out


def test_error_that_has_no_text_still_fails_the_lambda(invoke, capsys):
    source = (
        "class OrderError(Exception):\n"
        "    def __str__(self):\n"
        "        return self.missing\n"
        "def main(event, context):\n    raise OrderError\n"
    )

    with raises(Exception, match=r"^<exception str\(\) failed>$") as error:
        invoke(source, {"job": "nightly"})

    assert type(error.value).__name__ == "OrderError"
    assert "OrderError: <exception str() failed>" in capsys.readouterr().out


def test_request_with_half_an_emoji_fails_at_once(dev):
    """AppSync refuses it, so it never reaches the handler."""
    dev.deploy("def main(event, context):\n    return event\n")

    refused = r"^AppSync refused the request, so nothing was run: .*InvalidEventException.* emoji "
    with raises(Exception, match=refused):
        dev.call({"name": "\ud83d"})

    assert dev.call({"name": "whole \U0001f600"}) == {"name": "whole \U0001f600"}


@mark.parametrize(("encoding", "shown_name"), [("utf-8", "é \\ud83d"), ("ascii", "\\xe9 \\ud83d")])
def test_error_with_half_an_emoji_reaches_the_caller_and_the_terminal(
    invoke, monkeypatch, encoding, shown_name
):
    """As in text a client cut. It has no UTF-8 form, and a terminal may take less than UTF-8."""
    terminal = io.TextIOWrapper(io.BytesIO(), encoding=encoding)
    monkeypatch.setattr(sys, "stdout", terminal)
    event = {"httpMethod": "GET", "path": "/orders", "requestContext": {}}

    response = invoke(
        "def main(event, context):\n    raise ValueError('bad name é \\ud83d')\n", event
    )

    assert json.loads(response["body"])["error"] == "bad name é \\ud83d"
    terminal.seek(0)
    shown = " ".join(terminal.read().split())  # the terminal wraps a long line
    # "[<date> <time>: <loop time>] <method> <path> ERR <ms> <error> <traceback>"
    assert shown.split()[3:6] == ["GET", "/orders", "ERR"]
    assert f"ms bad name {shown_name} Traceback" in shown
    assert shown.endswith(f" ValueError: bad name {shown_name}")


@mark.parametrize("stream", ["stdout", "stderr"])
@mark.parametrize(
    "wrapper",
    [
        param("io.TextIOWrapper(sys.{0}.buffer, encoding='utf-8')", id="buffer"),
        param("io.TextIOWrapper(sys.{0}.detach(), encoding='utf-8')", id="detach"),
        param("codecs.getwriter('utf-8')(sys.{0}.detach())", id="codecs"),
        param("open(sys.{0}.fileno(), 'w', encoding='utf-8')", id="fileno"),
    ],
)
def test_handler_file_that_wraps_a_stream_keeps_the_terminal_open(
    dev, monkeypatch, tmp_path, stream, wrapper
):
    """The usual ways to print UTF-8. Lambda imports the file once, `stlv dev` for each call, and a
    wrapper nobody holds any more closes what it wraps."""
    dev.deploy(
        "import codecs, io, sys\n"
        f"sys.{stream} = {wrapper.format(stream)}\n"
        "def main(event, context):\n"
        f"    print('order', event['order'], file=sys.{stream})\n"
        "    return event['order']\n"
    )

    terminal = tmp_path / "terminal"  # a real file, as what happens to its descriptor counts
    monkeypatch.setattr(sys, stream, terminal.open("w", encoding="utf-8"))

    assert [dev.call({"order": n}) for n in (1, 2, 3)] == [1, 2, 3]

    getattr(sys, stream).close()

    shown = terminal.read_text(encoding="utf-8")
    assert [line for line in shown.splitlines() if line.startswith("order")] == [
        "order 1",
        "order 2",
        "order 3",
    ]


def test_terminal_a_handler_file_detached_keeps_its_settings(dev, monkeypatch):
    terminal = io.TextIOWrapper(
        io.BytesIO(), encoding="latin-1", errors="replace", line_buffering=True, write_through=True
    )
    monkeypatch.setattr(sys, "stdout", terminal)
    dev.deploy("import sys\nsys.stdout.detach()\ndef main(event, context):\n    return event\n")

    dev.call({"order": 1})

    shown = sys.stdout
    assert (shown.encoding, shown.errors) == ("latin-1", "replace")
    assert (shown.line_buffering, shown.write_through) == (True, True)


def test_handler_file_that_sends_stdout_to_stderr_keeps_stderr_open(dev, monkeypatch, tmp_path):
    dev.deploy(
        "import io, sys\n"
        "sys.stdout = io.TextIOWrapper(sys.stderr.buffer, encoding='utf-8')\n"
        "def main(event, context):\n"
        "    print('order', event['order'])\n"
        "    return event['order']\n"
    )
    terminal = tmp_path / "terminal"  # a real file, as what happens to its descriptor counts
    monkeypatch.setattr(sys, "stderr", terminal.open("w", encoding="utf-8"))

    assert [dev.call({"order": n}) for n in (1, 2, 3)] == [1, 2, 3]

    sys.stderr.close()
    assert terminal.read_text(encoding="utf-8") == "order 1\norder 2\norder 3\n"


def open_files():
    return len(list(Path("/dev/fd").iterdir()))


def test_calls_leave_no_open_files(dev):
    """Each call has an event loop of its own, which holds three."""
    dev.deploy("def main(event, context):\n    return event\n")
    dev.call(0)
    before = open_files()

    for n in range(5):
        dev.call(n)

    assert open_files() == before


def test_log_file_a_handler_file_opens_as_stdout_is_closed_after_its_call(dev, tmp_path):
    source = (
        "import sys\nsys.stdout = open({!r}, 'a')\ndef main(event, context):\n    return event\n"
    )
    dev.deploy(source.format(str(tmp_path / "log")))
    dev.call(0)
    before = open_files()

    for n in range(5):
        dev.call(n)

    assert open_files() == before


@mark.parametrize("replacement", ["ToLog()", "None"])
def test_handler_file_that_replaces_stdout_does_not_hide_its_requests(dev, capsys, replacement):
    """The usual class that sends prints to a logger has only what `print` needs."""
    dev.deploy(
        "import sys\n"
        "class ToLog:\n"
        "    def write(self, text):\n        return len(text)\n"
        "    def flush(self):\n        pass\n"
        f"sys.stdout = {replacement}\n"
        "def main(event, context):\n    return event\n"
    )

    assert [dev.call({"order": n}) for n in (1, 2)] == [{"order": 1}, {"order": 2}]
    assert capsys.readouterr().out.count("functions/job.py:main") == 2


def test_stdout_with_only_what_print_needs_does_not_end_stlv_dev(dev, monkeypatch):
    """Such as one the user's `stlv_app.py` sets, to write to a log too. It has no `encoding`."""
    shown = []
    tee = SimpleNamespace(write=shown.append, flush=lambda: None)
    monkeypatch.setattr(sys, "stdout", tee)
    dev.deploy("def main(event, context):\n    return event\n")

    assert [dev.call({"order": n}) for n in (1, 2)] == [{"order": 1}, {"order": 2}]
    assert "".join(shown).count("functions/job.py:main") == 2


@mark.parametrize(("status", "shown_status"), [(418, "\\u274c\\U0001fad6"), ("2é", "2\\xe9")])
def test_terminal_names_a_request_it_cannot_write(dev, monkeypatch, status, shown_status):
    terminal = io.TextIOWrapper(io.BytesIO(), encoding="ascii")
    monkeypatch.setattr(sys, "stdout", terminal)
    dev.deploy(
        f"def main(event, context):\n    return {{'statusCode': {status!r}}}\n",
        file="functions/[id]/účet",
    )

    dev.call({"httpMethod": "GÉT", "path": "/účet"})

    terminal.seek(0)
    # "[<date> <time>: <loop time>] <method> <path> <handler> <status> <ms>"
    assert terminal.read().split()[3:7] == [
        "G\\xc9T",
        "/\\xfa\\u010det",
        "functions/[id]/\\xfa\\u010det.py:main",
        shown_status,
    ]


@mark.parametrize(
    ("source", "message"),
    [
        param(
            "import asyncio\nasyncio.get_event_loop().stop()\nraise ValueError('boom')\n",
            "boom",
            id="stops_the_loop",
        ),
        param("raise KeyboardInterrupt('boom')\n", "boom", id="keyboard_interrupt"),
        param(
            "def __getattr__(name):\n    raise ValueError(f'no {name}')\n",
            "no main",
            id="module_getattr",
        ),
    ],
)
def test_handler_file_that_fails_gets_a_reply_every_time(dev, source, message):
    dev.deploy(source)

    for _ in range(2):
        with raises(Exception, match=f"^{message}$"):
            dev.call({"job": "nightly"})


@mark.parametrize("run", ["asyncio.run", "asyncio.get_event_loop().run_until_complete"])
@mark.parametrize("where", ["import", "handler"])
def test_handler_runs_a_coroutine_as_on_lambda(invoke, run, where):
    at_import, in_handler = (f"{run}(load())", "") if where == "import" else ("", f"{run}(load())")
    source = (
        "import asyncio\nloaded = []\n"
        "async def load():\n    loaded.append('orders')\n"
        f"{at_import}\n"
        f"def main(event, context):\n    {in_handler}\n    return loaded\n"
    )

    assert invoke(source, {}) == ["orders"]


def test_signal_handler_set_while_the_handler_runs_fails_the_lambda(invoke):
    source = (
        "from signal import SIGTERM, signal\n"
        "def main(event, context):\n    signal(SIGTERM, print)\n"
    )

    with raises(Exception, match=r"^signal only works in main thread of the main interpreter$"):
        invoke(source, {})


def test_signal_functions_are_put_back_after_a_call(invoke):
    """Left in place, each call would wrap them once more, until Python's recursion limit."""
    before = signal.signal, asyncio.SelectorEventLoop.add_signal_handler

    invoke("def main(event, context):\n    return event\n", {})

    assert (signal.signal, asyncio.SelectorEventLoop.add_signal_handler) == before


def test_handler_file_can_set_a_signal_handler_on_its_loop(invoke):
    source = (
        "import asyncio, signal\n"
        "asyncio.get_event_loop().add_signal_handler(signal.SIGTERM, print)\n"
        "def main(event, context):\n    return event\n"
    )

    assert invoke(source, {"order": 1}) == {"order": 1}


def test_package_first_imported_by_a_handler_file_can_set_signals_later(
    invoke, tmp_path_factory, monkeypatch
):
    """`stlv dev` keeps an installed package for its life, and may use it itself."""
    packages = tmp_path_factory.mktemp("site-packages")
    (packages / "graceful.py").write_text("from signal import signal\n")
    monkeypatch.syspath_prepend(packages)
    invoke("import graceful\ndef main(event, context):\n    return None\n", {})
    package = sys.modules.pop("graceful")
    before = signal.getsignal(signal.SIGTERM)

    try:
        assert package.signal(signal.SIGTERM, signal.SIG_IGN) == before
        assert signal.getsignal(signal.SIGTERM) == signal.SIG_IGN
    finally:
        signal.signal(signal.SIGTERM, before)


def test_package_sets_signals_for_the_handler_file_in_every_call(
    dev, tmp_path_factory, monkeypatch
):
    """`stlv dev` loads the package once and the handler file for each call."""
    packages = tmp_path_factory.mktemp("site-packages")
    (packages / "shutdown_hooks.py").write_text(
        "from signal import SIGTERM, signal\ndef install():\n    signal(SIGTERM, print)\n"
    )
    monkeypatch.syspath_prepend(packages)
    dev.deploy(
        "import shutdown_hooks\nshutdown_hooks.install()\n"
        "def main(event, context):\n    return event\n"
    )

    try:
        assert [dev.call(n) for n in (1, 2, 3)] == [1, 2, 3]
    finally:
        sys.modules.pop("shutdown_hooks", None)


def test_decimal_precision_of_one_function_does_not_reach_another(dev):
    """Each Function is its own Lambda on AWS, and here they share one process."""
    source = (
        "from decimal import Decimal, getcontext\n{}\n"
        "def main(event, context):\n    return str(Decimal('1234.56') * 3)\n"
    )

    dev.deploy(source.format("getcontext().prec = 4"), name="rounds", file="functions/rounds")
    assert dev.call({}) == "3704"

    dev.deploy(source.format(""), name="exact", file="functions/exact")
    assert dev.call({}) == "3703.68"


def test_decimal_precision_an_installed_package_sets_holds_for_every_call(
    dev, tmp_path_factory, monkeypatch
):
    """`stlv dev` loads the package once, so only the first call runs what it does on import."""
    packages = tmp_path_factory.mktemp("site-packages")
    (packages / "money.py").write_text("from decimal import getcontext\ngetcontext().prec = 4\n")
    monkeypatch.syspath_prepend(packages)
    dev.deploy(
        "import money\nfrom decimal import Decimal\n"
        "def main(event, context):\n    return str(Decimal('1234.56') * 3)\n"
    )

    try:
        assert [dev.call({}) for _ in range(3)] == ["3704"] * 3
    finally:
        sys.modules.pop("money", None)


def test_package_keeps_a_connection_of_the_thread_that_opened_it(
    dev, tmp_path_factory, monkeypatch
):
    packages = tmp_path_factory.mktemp("site-packages")
    (packages / "db_cache.py").write_text("import sqlite3\ndb = sqlite3.connect(':memory:')\n")
    monkeypatch.syspath_prepend(packages)
    dev.deploy(
        "import db_cache\n"
        "def main(event, context):\n"
        "    return db_cache.db.execute('select 7').fetchone()[0]\n"
    )

    try:
        assert dev.call({}) == 7
        # A private name: calls alone meet a busy worker, and start a second one, about once in 200
        for _ in range(2):
            _DEV_HANDLER_EXECUTOR.submit(time.sleep, 0.2)
        assert dev.call({}) == 7
    finally:
        sys.modules.pop("db_cache", None)


def test_handler_that_leaves_its_loop_running_in_a_thread_gets_its_answer(invoke):
    source = (
        "import asyncio, threading\n"
        "loop = asyncio.get_event_loop()\n"
        "threading.Thread(target=loop.run_forever, daemon=True).start()\n"
        "def main(event, context):\n"
        "    return asyncio.run_coroutine_threadsafe(asyncio.sleep(0, 'done'), loop).result(2)\n"
    )

    assert invoke(source, {}) == "done"


@mark.parametrize("reads", [0, 1], ids=["for_the_env", "for_stlv_resources"])
def test_link_that_fails_at_call_time_fails_the_lambda(dev, capsys, reads):
    """`stlv dev` reads the links again for each call, before the handler runs."""

    class Vault:
        reads_left = 100

        def link(self):
            if not self.reads_left:
                raise ConnectionError("vault is offline")
            self.reads_left -= 1
            return Link("vault", properties={"url": "https://vault"}, permissions=[])

    vault = Vault()
    dev.deploy("def main(event, context):\n    return None\n", links=[vault])
    vault.reads_left = reads

    with raises(Exception, match=r"^vault is offline$") as error:
        dev.call({"job": "nightly"})

    assert type(error.value).__name__ == "ConnectionError"
    assert "vault is offline" in capsys.readouterr().out


@mark.parametrize("error", [SystemExit("no vault"), asyncio.CancelledError("no vault")], ids=repr)
@mark.parametrize("raised_by", ["link", "output", "combined_output"])
def test_link_that_exits_or_cancels_fails_the_lambda(dev, raised_by, error):
    class Vault:
        online = True

        def read(self, url):
            if not self.online:
                raise error
            return url

        def link(self):
            if raised_by == "link":
                url = self.read("https://vault")
            else:
                url = pulumi.Output.from_input("https://vault").apply(self.read)
            if raised_by == "combined_output":
                url = pulumi.Output.concat(url, "/v1")
            return Link("vault", properties={"url": url}, permissions=[])

    vault = Vault()
    dev.deploy("def main(event, context):\n    return event\n", links=[vault])
    vault.online = False

    with raises(Exception, match=r"^no vault$") as raised:
        dev.call({"order": 1})

    assert type(raised.value).__name__ == type(error).__name__
    vault.online = True
    assert dev.call({"order": 2}) == {"order": 2}


def test_link_whose_output_fails_at_call_time_does_not_block_later_calls(dev):
    class Vault:
        online = True

        def read(self, url):
            if not self.online:
                raise ConnectionError("vault is offline")
            return url

        def link(self):
            url = pulumi.Output.from_input("https://vault").apply(self.read)
            return Link("vault", properties={"url": url}, permissions=[])

    vault = Vault()
    dev.deploy(
        "import os\ndef main(event, context):\n    return os.environ['STLV_VAULT_URL']\n",
        links=[vault],
    )
    vault.online = False

    with raises(Exception, match=r"^vault is offline$") as error:
        dev.call({"order": 1})

    assert type(error.value).__name__ == "ConnectionError"
    vault.online = True
    assert dev.call({"order": 2}) == "https://vault"


@mark.parametrize("error", [ConnectionError("no vault"), SystemExit("no vault")], ids=repr)
def test_link_that_fails_does_not_cancel_an_output_another_link_keeps(dev, error):
    class Vault:
        online = True

        def read(self, url):
            if not self.online:
                raise error
            return url

        def link(self):
            url = pulumi.Output.from_input("https://vault").apply(self.read)
            return Link("vault", properties={"url": url}, permissions=[])

    async def look_up():
        await asyncio.sleep(0.05)
        return "https://search"

    class Search:
        url = "https://search"

        def link(self):
            if not vault.online and self.url == "https://search":
                # Made in the call whose other link fails, and still running then
                self.url = pulumi.Output.from_input(look_up())
            return Link("search", properties={"url": self.url}, permissions=[])

    vault = Vault()
    dev.deploy(
        "import os\ndef main(event, context):\n    return os.environ['STLV_SEARCH_URL']\n",
        links=[vault, Search()],
    )
    vault.online = False

    with raises(Exception, match=r"^no vault$"):
        dev.call({})

    vault.online = True
    assert [dev.call({}), dev.call({})] == ["https://search"] * 2


def test_context_the_local_side_cannot_read_fails_the_lambda(dev):
    dev.deploy("def main(event, context):\n    return None\n")

    with raises(Exception, match="'str' object has no attribute 'get'") as error:
        dev.call({"job": "nightly"}, client_context="not an object")

    assert type(error.value).__name__ == "AttributeError"

"""One dev-mode invocation end to end: the stub Lambda's `handler`, the `stlv dev` listener and
the user's handler file, joined by an in-memory AppSync. Asserts what AWS gets back."""

import asyncio
import json
import re
import time
from collections import defaultdict
from types import SimpleNamespace
from unittest.mock import MagicMock

import pulumi
from pytest import fixture, mark, param, raises

from stelvio.aws.function import Function
from stelvio.bridge.local import listener
from stelvio.bridge.remote.infrastructure import AppSyncResource
from stelvio.link import Link

pytestmark = mark.usefixtures("project_cwd", "pulumi_mocks", "dev_mode_context")


def not_json(constant):
    raise AssertionError(f"AppSync takes only valid JSON, got {constant}")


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
                for event in message["events"]:
                    json.loads(event, parse_constant=not_json)
                    for subscriber in self.appsync.subscribers[message["channel"]]:
                        subscriber.frames.put_nowait(json.dumps({"type": "data", "event": event}))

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

    def deploy(source, **options):
        (project_cwd / "functions/job.py").write_text(source)
        function = Function("job", handler="functions/job.main", **options)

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
    loop.run_until_complete(asyncio.gather(server, return_exceptions=True))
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


def test_link_that_fails_at_call_time_fails_the_lambda(dev, capsys):
    """`stlv dev` reads the links again for each call, before the handler runs."""

    class Vault:
        online = True

        def link(self):
            if not self.online:
                raise ConnectionError("vault is offline")
            return Link("vault", properties={"url": "https://vault"}, permissions=[])

    vault = Vault()
    dev.deploy("def main(event, context):\n    return None\n", links=[vault])
    vault.online = False

    with raises(Exception, match=r"^vault is offline$") as error:
        dev.call({"job": "nightly"})

    assert type(error.value).__name__ == "ConnectionError"
    assert "vault is offline" in capsys.readouterr().out


def test_context_the_local_side_cannot_read_fails_the_lambda(dev):
    dev.deploy("def main(event, context):\n    return None\n")

    with raises(Exception, match="'str' object has no attribute 'get'") as error:
        dev.call({"job": "nightly"}, client_context="not an object")

    assert type(error.value).__name__ == "AttributeError"

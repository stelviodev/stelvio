import asyncio
import json
import threading
import time
import urllib.request
from contextlib import contextmanager

import pytest

from stelvio.aws.api_gateway import RestApi
from stelvio.aws.function import Function
from stelvio.aws.queue import Queue
from stelvio.bridge.local.listener import main as bridge_main

from .assert_helpers import _boto3_session, http_request, send_sqs_message
from .export_helpers import export_api, export_function, export_queue

pytestmark = pytest.mark.integration

# The listener has no "ready" signal: time to connect and subscribe to AppSync
_LISTENER_WAIT = 8
# A new REST API answers 403 or 404 for a while after the deploy
_API_DEPLOY_WAIT = 15
_JOB_TIMEOUT = 10
_JOB_VISIBILITY = 15


class _BridgeRunner:
    """Run the local bridge listener in a background thread."""

    def __init__(self, *, region: str, profile: str | None, app_name: str, env: str):
        self._coro_kwargs = {
            "region": region,
            "profile": profile,
            "app_name": app_name,
            "env": env,
        }
        self._loop: asyncio.AbstractEventLoop | None = None
        self._task: asyncio.Task | None = None
        self._thread: threading.Thread | None = None
        self._ready = threading.Event()

    def start(self) -> None:
        def _runner() -> None:
            loop = asyncio.new_event_loop()
            asyncio.set_event_loop(loop)
            self._loop = loop
            self._task = loop.create_task(bridge_main(**self._coro_kwargs))
            self._ready.set()
            try:
                loop.run_until_complete(self._task)
            except asyncio.CancelledError:
                pass
            finally:
                loop.close()

        self._thread = threading.Thread(target=_runner, daemon=True)
        self._thread.start()
        self._ready.wait(timeout=5)

    def stop(self) -> None:
        if self._loop and self._task and not self._task.done():
            self._loop.call_soon_threadsafe(self._task.cancel)
        if self._thread:
            self._thread.join(timeout=10)


@contextmanager
def _stlv_dev(stelvio_env):
    """Run the local side of `stlv dev` for the deployed stack."""
    bridge = _BridgeRunner(
        region=stelvio_env.aws_region,
        profile=stelvio_env.aws_profile,
        app_name=f"stlv-{stelvio_env.run_id}",
        env="test",
    )
    bridge.start()
    try:
        time.sleep(_LISTENER_WAIT)
        yield
    finally:
        bridge.stop()


def _invoke_error(arn: str) -> dict:
    """What a caller such as Step Functions gets from a failed invocation."""
    response = _boto3_session().client("lambda").invoke(FunctionName=arn, Payload=b"{}")
    assert response["FunctionError"] == "Unhandled"
    error = json.loads(response["Payload"].read())
    return {"errorType": error["errorType"], "errorMessage": error["errorMessage"]}


def _wait_until(condition, *, timeout: float, what: str) -> None:
    deadline = time.monotonic() + timeout
    while not condition():
        assert time.monotonic() < deadline, f"not within {timeout} s: {what}"
        time.sleep(2)


def test_function_url_dev_mode(stelvio_env, project_dir):
    """Dev mode routes Function URL invocations to a locally-running handler.

    The deployed Lambda is just the Stelvio bridge stub; the real handler code
    runs in this test process. We prove local execution by setting an env var
    that exists only locally and asserting it round-trips through the URL.
    """
    marker = f"local-{stelvio_env.run_id}"

    def infra():
        fn = Function(
            "dev-url",
            handler="handlers/dev_echo.main",
            url="public",
            environment={"DEV_TEST_MARKER": marker},
        )
        export_function(fn)

    outputs = stelvio_env.deploy(infra, dev_mode=True)

    url = outputs["function_dev-url_url"]
    assert url.startswith("https://")

    with (
        _stlv_dev(stelvio_env),
        urllib.request.urlopen(url, timeout=90) as resp,  # noqa: S310
    ):
        assert resp.status == 200
        payload = json.loads(resp.read().decode())

    assert payload["marker"] == marker


def test_dev_mode_failure_reaches_http_and_direct_callers(stelvio_env, project_dir):
    """With `stlv dev` off an HTTP client gets a 500. When the handler raises, an HTTP client
    gets a 500 with the details and a direct caller a failed Lambda."""

    def infra():
        export_function(Function("dev-fail", handler="handlers/dev_fail.main", url="public"))

    outputs = stelvio_env.deploy(infra, dev_mode=True)
    url = outputs["function_dev-fail_url"]
    arn = outputs["function_dev-fail_arn"]

    status, body = http_request(url, timeout=60)
    assert status == 500
    assert json.loads(body)["error"] == "Local dev server did not respond within 25.0 s"

    with _stlv_dev(stelvio_env):
        status, body = http_request(url, timeout=60)
        assert status == 500
        details = json.loads(body)
        assert (details["errorType"], details["error"]) == ("LookupError", "order 7 not found")

        assert _invoke_error(arn) == {
            "errorType": "LookupError",
            "errorMessage": "order 7 not found",
        }


def test_dev_mode_authorizer_answers_401(stelvio_env, project_dir):
    def infra():
        api = RestApi("dev-auth")
        auth = api.add_token_authorizer("deny", "handlers/dev_fail.authorizer")
        api.route("GET", "/secure", "handlers/echo.main", auth=auth)
        export_api(api)

    outputs = stelvio_env.deploy(infra, dev_mode=True)
    time.sleep(_API_DEPLOY_WAIT)

    with _stlv_dev(stelvio_env):
        # With no token API Gateway answers 401 without asking the authorizer
        status, body = http_request(
            outputs["api_dev-auth_url"].rstrip("/") + "/secure",
            headers={"Authorization": "Bearer unknown"},
            timeout=60,
        )

    assert (status, json.loads(body)) == (401, {"message": "Unauthorized"})


def test_dev_mode_queue_keeps_a_message_until_a_handler_succeeds(stelvio_env, project_dir):
    """One message, seen by AWS as failed with `stlv dev` off and when the handler raises,
    then as done when the handler returns None."""
    log = project_dir / "deliveries.jsonl"

    def infra():
        queue = Queue("jobs", visibility_timeout=_JOB_VISIBILITY)
        queue.subscribe(
            "worker",
            "handlers/dev_job.main",
            timeout=_JOB_TIMEOUT,
            environment={"DEV_JOB_LOG": str(log)},
        )
        export_queue(queue)

    outputs = stelvio_env.deploy(infra, dev_mode=True)
    queue_url = outputs["queue_jobs_url"]

    send_sqs_message(queue_url, {"task": "resize-7"})
    # Long enough for a stub with no `stlv dev` behind it to take the message and give up
    time.sleep(_JOB_VISIBILITY + 2 * _JOB_TIMEOUT)

    def deliveries() -> list[dict]:
        lines = log.read_text().splitlines() if log.exists() else []
        return [json.loads(line) for line in lines]

    with _stlv_dev(stelvio_env):
        _wait_until(lambda: len(deliveries()) >= 2, timeout=120, what="the second delivery")
        # A message that isn't deleted comes back once its visibility timeout is over
        time.sleep(_JOB_VISIBILITY + _JOB_TIMEOUT)

    # The queue's own message counts are no use here: SQS reports 0 for a message in transit
    received = deliveries()
    # A third one means AWS did not take the handler's None as a success
    assert [delivery["task"] for delivery in received] == ["resize-7", "resize-7"]
    failed, succeeded = received
    assert failed["receive_count"] >= 2  # the stub failed at least once on its own
    assert succeeded["receive_count"] == failed["receive_count"] + 1

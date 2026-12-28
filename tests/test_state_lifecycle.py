"""What a `stlv` command leaves behind: the state, the lock, the records in storage and the
work folder. The real commands run on an in-memory home and a fake Pulumi stack.

The storage keys are written out here on purpose: an older CLI reads the same bucket."""

import io
import json
import shutil
import signal
import sys
import threading
import time
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from pathlib import Path
from unittest.mock import Mock

from click.testing import CliRunner, Result
from pulumi.automation import CommandError
from pulumi.automation._cmd import CommandResult
from pytest import fixture, mark, param, raises

from stelvio.app import StelvioApp
from stelvio.context import _ContextStore
from stelvio.project import get_project_root
from tests.cli_test_helpers import import_cli_commands_module, import_cli_module
from tests.state_fakes import FakeHome, FakePulumi, FakeStack, keys, resource_names, state_json

STATE = "state/shop/dev.json"
LOCK = "lock/shop/dev.json"
PASSPHRASE = "/stlv/passphrase/shop/dev"  # noqa: S105  # the parameter name, not a secret

DEPLOY = ("deploy", "dev", "--yes")
DEV = ("dev", "dev", "--yes")
REFRESH = ("refresh", "dev")
DESTROY = ("destroy", "dev", "--yes")
STATE_RM = ("state", "rm", "orders", "--env", "dev")
STATE_REPAIR = ("state", "repair", "--env", "dev")

APP = """
from stelvio.app import StelvioApp
from stelvio.config import AwsConfig, StelvioAppConfig

app = StelvioApp("shop")

@app.config
def configuration(env):
    return StelvioAppConfig(aws=AwsConfig(region="us-east-1"))

@app.run
def run():
    pass
"""

type Stlv = Callable[..., Result]


def _forget_app() -> None:
    """What the end of a `stlv` process clears."""
    get_project_root.cache_clear()
    sys.modules.pop("stlv_app", None)
    StelvioApp._StelvioApp__instance = None
    _ContextStore.clear()


@fixture
def home() -> FakeHome:
    return FakeHome()


@fixture
def pulumi() -> FakePulumi:
    return FakePulumi()


@fixture
def project(tmp_path, monkeypatch):
    (tmp_path / "stlv_app.py").write_text(APP)
    (tmp_path / ".stelvio").mkdir()
    (tmp_path / ".stelvio" / "userenv").write_text("dev")
    monkeypatch.chdir(tmp_path)
    for name in ("STLV_NO_CLEANUP", "STLV_RUN_ID", "STLV_DEBUG"):
        monkeypatch.delenv(name, raising=False)
    yield tmp_path
    _forget_app()


@fixture
def stlv(project, home, pulumi, monkeypatch) -> Stlv:
    """Run the CLI as a user does. A crash, or a failed assert in a script, fails the test."""
    cli = import_cli_module()
    monkeypatch.setattr(cli, "ensure_pulumi", Mock())
    monkeypatch.setattr(import_cli_commands_module(), "run_bridge_server", Mock())
    monkeypatch.setattr("stelvio.command_run.AwsHome", lambda *_: home)
    monkeypatch.setattr("stelvio.command_run.PulumiCommand", Mock())
    monkeypatch.setattr(
        "stelvio.command_run.create_or_select_stack", pulumi.create_or_select_stack
    )

    def run(*args: str) -> Result:
        _forget_app()
        return CliRunner().invoke(cli.cli, args, input="y\n", catch_exceptions=False)

    return run


def _work_folders(project: Path) -> list[Path]:
    # The dependency caches live in `.stelvio` too, and stay.
    return [path for path in (project / ".stelvio").glob("2*") if path.is_dir()]


def _pulumi_fails(message: str) -> CommandError:
    return CommandError(CommandResult(stdout="", stderr=message, code=255))


# --- State: pulled at the start, saved at the end ---


@mark.parametrize("command", [DEPLOY, DEV, REFRESH, DESTROY], ids=lambda c: c[0])
def test_run_starts_from_the_saved_state_and_saves_the_new_one(
    command, stlv, home, pulumi, project
) -> None:
    home.files[STATE] = state_json("orders", "emails").encode()
    started_from = []

    def script(stack: FakeStack) -> None:
        started_from.extend(stack.resources)
        stack.save("emails", "invoices")

    pulumi.script = script

    result = stlv(*command)

    assert result.exit_code == 0
    assert started_from == ["orders", "emails"]
    assert resource_names(home.files[STATE]) == ["emails", "invoices"]
    assert _work_folders(project) == []


@mark.parametrize(
    ("already_deployed", "header"),
    [(False, "Deploying NEW app shop → dev"), (True, "Deploying app shop → dev")],
)
def test_deploy_says_whether_the_app_is_new(already_deployed, header, stlv, home) -> None:
    if already_deployed:
        home.files[STATE] = state_json("orders").encode()

    assert header in stlv(*DEPLOY).output.splitlines()


def test_state_is_saved_for_a_user_whose_pulumi_compresses_its_state(
    stlv, home, pulumi, monkeypatch
) -> None:
    monkeypatch.setenv("PULUMI_SELF_MANAGED_STATE_GZIP", "true")
    pulumi.script = lambda stack: stack.save("orders")

    result = stlv(*DEPLOY)

    assert result.exit_code == 0, result.output
    assert resource_names(home.files[STATE]) == ["orders"]


@mark.parametrize("command", [REFRESH, DESTROY], ids=lambda c: c[0])
def test_run_without_a_deployed_app_does_nothing(command, stlv, home, pulumi, project) -> None:
    pulumi.script = lambda stack: stack.save("orders")

    result = stlv(*command)

    assert result.exit_code == 0
    assert result.output.splitlines()[-1] == (f"No app deployed yet. Nothing to {command[0]}.")
    assert STATE not in home.files
    assert LOCK not in home.files
    assert _work_folders(project) == []


def test_failed_deploy_saves_what_was_created_and_unlocks(stlv, home, pulumi, project) -> None:
    def script(stack: FakeStack) -> None:
        stack.save("orders")
        raise _pulumi_fails("creating Queue 'emails' failed")

    pulumi.script = script

    result = stlv(*DEPLOY)

    assert result.exit_code == 1
    assert "creating Queue 'emails' failed" in result.output
    assert resource_names(home.files[STATE]) == ["orders"]
    assert LOCK not in home.files
    assert _work_folders(project) == []


def test_state_rm_saves_the_state_without_the_resource(stlv, home, project) -> None:
    home.files[STATE] = state_json("orders", "emails").encode()

    result = stlv(*STATE_RM)

    assert result.exit_code == 0
    assert resource_names(home.files[STATE]) == ["emails"]
    assert LOCK not in home.files
    assert _work_folders(project) == []


def test_state_repair_saves_the_repaired_state(stlv, home) -> None:
    home.files[STATE] = state_json("orders", creating=["emails"]).encode()

    result = stlv(*STATE_REPAIR)

    assert result.exit_code == 0
    latest = json.loads(home.files[STATE])["checkpoint"]["latest"]
    assert latest["pending_operations"] == []
    assert resource_names(home.files[STATE]) == ["orders"]


# --- Output whose reader is gone: `| tee log`, where Ctrl-C ends `tee` first ---


class _DeadPipe(io.StringIO):
    def __init__(self, fd: int) -> None:
        super().__init__()
        self._fd = fd

    def write(self, _text: str) -> int:
        raise BrokenPipeError

    def fileno(self) -> int:
        return self._fd


@fixture
def end_reader_of(monkeypatch, tmp_path):
    """Makes every later write to this stream fail."""
    # Rich silences a console for good once its reader is gone, and keeps what it could not write.
    monkeypatch.setattr("stelvio.pulumi.console.quiet", False)
    commands = import_cli_commands_module()
    monkeypatch.setattr(commands, "console", type(commands.console)())
    replaced = []  # the test runner reads them at the end, so they must stay alive

    with (tmp_path / "pipe").open("w") as pipe:

        def end(name: str) -> None:
            replaced.append(getattr(sys, name))
            setattr(sys, name, _DeadPipe(pipe.fileno()))

        yield end


@mark.parametrize("command", [DEPLOY, DEV, REFRESH, DESTROY], ids=lambda c: c[0])
@mark.parametrize("dead", ["stdout", "stderr"])
def test_state_is_saved_when_nobody_reads_the_output_any_more(  # noqa: PLR0913
    dead, command, stlv, home, pulumi, project, end_reader_of
) -> None:
    home.files[STATE] = state_json("orders").encode()

    def script(stack: FakeStack) -> None:
        end_reader_of(dead)
        _ctrl_c()
        stack.save("orders", "emails")  # the resource in progress finishes
        stack.summarize()
        raise _pulumi_fails("update canceled")

    pulumi.script = script

    result = stlv(*command)

    assert result.exit_code == 1
    assert resource_names(home.files[STATE]) == ["orders", "emails"]
    assert LOCK not in home.files
    assert _work_folders(project) == []
    [record] = keys(home.files, "update/")
    assert json.loads(home.files[record])["errors"] == [str(_pulumi_fails("update canceled"))]


def test_failed_last_save_says_why_when_nobody_reads_stdout_any_more(
    stlv, home, pulumi, end_reader_of
) -> None:
    home.fail("write", "state/", ConnectionError("network down"))

    def script(_stack: FakeStack) -> None:
        end_reader_of("stdout")
        raise _pulumi_fails("update canceled")

    pulumi.script = script

    result = stlv(*DEPLOY)

    assert result.exit_code == 1
    assert "✗ Could not save the state of 'dev' to S3: network down" in result.stderr.splitlines()


def test_deploy_whose_json_nobody_reads_keeps_its_exit_code(stlv, pulumi, end_reader_of) -> None:
    pulumi.script = lambda _stack: end_reader_of("stdout")

    assert stlv(*DEPLOY, "--json").exit_code == 0


# --- State that could not be saved ---


def _kept_state(folder: Path) -> list[str]:
    return resource_names((folder / ".pulumi/stacks/shop/dev.json").read_text())


@mark.parametrize("command", [DEPLOY, DEV, REFRESH, DESTROY], ids=lambda c: c[0])
def test_failed_last_save_keeps_the_state_and_the_lock(
    command, stlv, home, pulumi, project
) -> None:
    home.files[STATE] = state_json("orders").encode()
    home.fail("write", "state/", ConnectionError("network down"))
    pulumi.script = lambda stack: stack.save("orders", "emails")

    result = stlv(*command)

    assert result.exit_code == 1
    [folder] = _work_folders(project)
    assert _kept_state(folder) == ["orders", "emails"]
    assert json.loads(home.files[LOCK])["update_id"] == folder.name
    # On stderr: stdout may be a pipe whose reader is gone.
    assert result.stderr.splitlines()[-3:] == [
        "✗ Could not save the state of 'dev' to S3: network down",
        f"  It is kept in .stelvio/{folder.name}, and 'dev' stays locked.",
        f"  Fix the cause, then on this machine: stlv unlock dev && stlv {command[0]} dev",
    ]


def _last_document(stdout: str) -> dict:
    """The last of the JSON documents. Anything else on stdout breaks the reader, and this."""
    while stdout := stdout.strip():
        document, end = json.JSONDecoder().raw_decode(stdout)
        stdout = stdout[end:]
    return document


@mark.parametrize(
    ("command", "event"),
    [
        param((*DEPLOY, "--json"), {}, id="deploy-json"),
        param((*DEPLOY, "--stream"), {"event": "error"}, id="deploy-stream"),
        param((*REFRESH, "--json"), {}, id="refresh-json"),
        param((*DESTROY, "--json"), {}, id="destroy-json"),
        param((*DESTROY, "--stream"), {"event": "error"}, id="destroy-stream"),
    ],
)
def test_failed_last_save_is_reported_to_machines(command, event, stlv, home, project) -> None:
    home.files[STATE] = state_json("orders").encode()
    home.fail("write", "state/", ConnectionError("network down"))

    result = stlv(*command)

    assert result.exit_code == 1
    payload = _last_document(result.stdout)
    assert isinstance(payload.pop("timestamp"), str)
    [error] = payload.pop("errors")
    assert payload == event | {
        "operation": command[0],
        "app": None,
        "env": "dev",
        "status": "failed",
        "exit_code": 1,
    }
    [folder] = _work_folders(project)
    assert "Could not save the state of 'dev' to S3: network down" in error["message"]
    assert f".stelvio/{folder.name}" in error["message"]
    assert error["message"].endswith(f"stlv unlock dev && stlv {command[0]} dev")


@mark.parametrize(
    "command",
    [
        (*DEPLOY, "--json"),
        (*DEPLOY, "--stream"),
        (*REFRESH, "--json"),
        (*DESTROY, "--json"),
        (*DESTROY, "--stream"),
    ],
    ids=lambda c: c[0] + c[-1],
)
def test_machines_get_pulumis_error_before_the_failed_save(command, stlv, home, pulumi) -> None:
    home.files[STATE] = state_json("orders").encode()
    home.fail("write", "state/", ConnectionError("network down"))

    def script(_stack: FakeStack) -> None:
        raise _pulumi_fails("Queue 'emails' failed")

    pulumi.script = script

    [first, second] = _last_document(stlv(*command).stdout)["errors"]

    assert "Queue 'emails' failed" in first["message"]
    assert "Could not save the state of 'dev' to S3: network down" in second["message"]


def test_machines_get_pulumis_error_when_ctrl_c_ends_the_last_save(stlv, home, pulumi) -> None:
    home.just_before("write", STATE, _ctrl_c)

    def script(stack: FakeStack) -> None:
        stack.save("orders")
        raise _pulumi_fails("Queue 'emails' failed")

    pulumi.script = script

    [first, second] = _last_document(stlv(*DEPLOY, "--json").stdout)["errors"]

    assert "Queue 'emails' failed" in first["message"]
    assert "'deploy' was stopped before the state of 'dev' was saved to S3" in second["message"]


@contextmanager
def _ctrl_c_in_the_wait_for_a_background_save(home: FakeHome, stack: FakeStack) -> Iterator[None]:
    """The block is the end of Pulumi's run. A background save runs since before it, and can't end
    before the Ctrl-C that comes after it."""
    main, saving, ended = threading.get_ident(), threading.Event(), threading.Event()

    def action() -> None:
        saving.set()
        ended.wait(4)
        time.sleep(0.3)  # the run gets from the end of Pulumi to the wait for this save
        signal.pthread_kill(main, signal.SIGINT)

    home.just_before("write", STATE, action)
    stack.finish("orders")
    assert saving.wait(4)
    try:
        yield
    finally:
        ended.set()


def test_machines_get_pulumis_error_when_ctrl_c_ends_the_wait_for_a_background_save(
    stlv, home, pulumi
) -> None:
    def script(stack: FakeStack) -> None:
        stack.save("orders")
        with _ctrl_c_in_the_wait_for_a_background_save(home, stack):
            _ctrl_c()
            raise _pulumi_fails("Queue 'emails' failed")

    pulumi.script = script

    [first, second] = _last_document(stlv(*DEPLOY, "--json").stdout)["errors"]

    assert "Queue 'emails' failed" in first["message"]
    assert "'deploy' was stopped before the state of 'dev' was saved to S3" in second["message"]


def test_failed_deploy_that_cannot_save_shows_both_errors(stlv, home, pulumi, project) -> None:
    home.fail("write", "state/", ConnectionError("network down"))

    def script(stack: FakeStack) -> None:
        stack.save("orders")
        raise _pulumi_fails("creating Queue 'emails' failed")

    pulumi.script = script

    result = stlv(*DEPLOY)

    assert result.exit_code == 1
    assert "creating Queue 'emails' failed" in result.output
    assert "✗ Could not save the state of 'dev' to S3: network down" in result.output
    assert LOCK in home.files
    [folder] = _work_folders(project)
    assert _kept_state(folder) == ["orders"]


def test_crash_while_pulumi_runs_keeps_the_state_and_the_lock(stlv, home, pulumi, project) -> None:
    def script(stack: FakeStack) -> None:
        stack.save("orders")
        raise RuntimeError("engine went away")

    pulumi.script = script

    result = stlv(*DEPLOY)

    assert result.exit_code == 1
    assert LOCK in home.files
    [folder] = _work_folders(project)
    assert _kept_state(folder) == ["orders"]
    [reason, kept, advice] = result.output.splitlines()[-3:]
    assert reason.endswith(" was saved to S3: RuntimeError: engine went away")
    assert f".stelvio/{folder.name}" in kept
    # No deploy behind it: `unlock` may name a resource to check in AWS first.
    assert advice.endswith(": stlv unlock dev")


@mark.parametrize("output", [(), ("--json",), ("--stream",)], ids=["text", "json", "stream"])
def test_crash_that_keeps_the_state_leaves_its_traceback_in_the_log(
    output, stlv, pulumi, caplog
) -> None:
    def script(_stack: FakeStack) -> None:
        raise RuntimeError("engine went away")

    pulumi.script = script

    stlv(*DEPLOY, *output)

    assert "Traceback (most recent call last)" in caplog.text
    assert "\nRuntimeError: engine went away\n" in caplog.text


def test_error_after_the_last_save_unlocks(stlv, home, pulumi, project) -> None:
    home.fail("write", "snapshot/", ConnectionError("network down"))
    pulumi.script = lambda stack: stack.save("orders")

    with raises(ConnectionError, match="network down"):
        stlv(*DEPLOY)

    assert resource_names(home.files[STATE]) == ["orders"]
    assert LOCK not in home.files
    assert _work_folders(project) == []


def test_state_rm_that_cannot_save_unlocks_since_aws_is_unchanged(stlv, home, project) -> None:
    home.files[STATE] = state_json("orders", "emails").encode()
    home.fail("write", "state/", ConnectionError("network down"))

    with raises(ConnectionError, match="network down"):
        stlv(*STATE_RM)

    assert resource_names(home.files[STATE]) == ["orders", "emails"]
    assert LOCK not in home.files
    assert _work_folders(project) == []


def test_state_rm_that_could_not_save_is_not_applied_by_a_later_unlock(stlv, home) -> None:
    home.files[STATE] = state_json("orders", "emails").encode()
    home.fail("write", "state/", ConnectionError("network down"), once=True)
    home.fail("delete", LOCK, ConnectionError("network down"), once=True)
    with raises(ConnectionError, match="network down"):
        stlv(*STATE_RM)

    assert stlv("unlock", "dev").exit_code == 0

    assert resource_names(home.files[STATE]) == ["orders", "emails"]


# --- Lock ---


@mark.parametrize(
    ("command", "locked_by"),
    [
        param(DEPLOY, "deploy", id="deploy"),
        param(DEV, "dev-mode", id="dev"),
        param(REFRESH, "refresh", id="refresh"),
        param(DESTROY, "destroy", id="destroy"),
    ],
)
def test_lock_is_held_while_pulumi_runs(  # noqa: PLR0913
    command, locked_by, stlv, home, pulumi, project, monkeypatch
) -> None:
    monkeypatch.setattr("socket.gethostname", lambda: "annas-mbp")
    home.files[STATE] = state_json("orders").encode()
    during = []

    def script(stack: FakeStack) -> None:
        during.append((json.loads(home.files[LOCK]), stack.work_folder.name))

    pulumi.script = script

    stlv(*command)

    [(lock, folder)] = during
    assert isinstance(lock.pop("created"), str)
    assert lock == {
        "command": locked_by,
        "update_id": folder,
        "run_id": None,
        "machine": "annas-mbp",
        "project_path": str(project),
    }
    assert LOCK not in home.files


@mark.parametrize(
    "command", [DEPLOY, DEV, REFRESH, DESTROY, STATE_RM, STATE_REPAIR], ids=lambda c: "-".join(c)
)
def test_locked_environment_refuses_the_run(command, stlv, home, pulumi, project) -> None:
    lock = {"command": "destroy", "created": "2026-03-17T12:00:00+00:00", "update_id": "other"}
    home.files[STATE] = state_json("orders").encode()
    home.files[LOCK] = json.dumps(lock).encode()
    before = dict(home.files)
    pulumi.script = lambda stack: stack.save("emails")

    result = stlv(*command)

    assert result.exit_code == 4
    assert "Environment 'dev' is locked by 'destroy'" in result.output
    assert "stlv unlock dev" in result.output
    assert home.files == before
    assert _work_folders(project) == []


@mark.parametrize(
    ("place", "where"),
    [
        param(
            {"machine": "annas-mbp", "project_path": "/Users/anna/shop"},
            " on annas-mbp in /Users/anna/shop",
            id="named",
        ),
        param({}, "", id="older-cli"),
    ],
)
def test_refusal_says_where_the_other_run_is(place, where, stlv, home) -> None:
    home.files[LOCK] = _lock_of_another_machine(**place)

    output = stlv(*DEPLOY).output
    [error] = json.loads(stlv(*DEPLOY, "--json").output)["errors"]

    [_, line, _, advice, command] = output.strip().splitlines()[-5:]
    assert line.startswith("  Environment 'dev' is locked by 'deploy' since 2026-03-17 ")
    assert line.endswith(where)
    assert advice == "  If it is no longer running, run this in the project folder it ran in:"
    assert command == "  stlv unlock dev"
    assert error["message"] == (
        f"Environment 'dev' is locked by 'deploy' since 2026-03-17T12:00:00+00:00{where}. "
        "If it is no longer running, run 'stlv unlock dev' in the project folder it ran in."
    )


@mark.parametrize("field", ["command", "created"])
def test_refusal_shows_the_text_of_the_lock_as_it_is(field, stlv, home) -> None:
    home.files[LOCK] = _lock_of_another_machine(**{field: "x[/nope]"})

    result = stlv(*DEPLOY)

    assert result.exit_code == 4
    assert "x[/nope]" in result.output


@mark.parametrize(
    ("locked_by", "typed"),
    [
        param("deploy", "deploy", id="deploy"),
        param("dev-mode", "dev", id="dev"),
        param("state-remove", "state rm", id="state-rm"),
        param("state-repair", "state repair", id="state-repair"),
    ],
)
def test_other_run_is_named_as_its_user_typed_it(locked_by, typed, stlv, home) -> None:
    home.files[LOCK] = _lock_of_another_machine(command=locked_by)

    assert f"is locked by '{typed}' since" in stlv(*DEPLOY).output
    assert f"  '{typed}' ran somewhere else" in stlv("unlock", "dev").output


def test_run_that_loses_the_race_for_the_lock_is_refused(stlv, home, pulumi, project) -> None:
    winner = {"command": "deploy", "created": "2026-03-17T12:00:00+00:00", "update_id": "other"}
    home.just_before("write", LOCK, lambda: home.files.update({LOCK: json.dumps(winner).encode()}))
    pulumi.script = lambda stack: stack.save("orders")

    result = stlv(*DEPLOY)

    assert result.exit_code == 4
    assert json.loads(home.files[LOCK]) == winner
    assert STATE not in home.files
    assert _work_folders(project) == []


def test_failed_lock_write_leaves_the_lock_of_another_run(stlv, home) -> None:
    other = {"command": "deploy", "created": "2026-03-17T12:00:00+00:00", "update_id": "other"}
    home.files[LOCK] = json.dumps(other).encode()
    home.fail("write", LOCK, ConnectionError("network down"))

    with raises(ConnectionError, match="network down"):
        stlv(*DEPLOY)

    assert json.loads(home.files[LOCK]) == other


def test_lock_released_while_a_run_reads_it_goes_to_that_run(stlv, home, pulumi) -> None:
    other = {"command": "deploy", "created": "2026-03-17T12:00:00+00:00", "update_id": "other"}
    home.files[LOCK] = json.dumps(other).encode()
    home.just_before("read", LOCK, lambda: home.files.pop(LOCK))
    pulumi.script = lambda stack: stack.save("orders")

    result = stlv(*DEPLOY)

    assert result.exit_code == 0
    assert resource_names(home.files[STATE]) == ["orders"]
    assert LOCK not in home.files


def test_run_starts_from_the_state_saved_until_it_got_the_lock(stlv, home, pulumi) -> None:
    home.files[STATE] = state_json("orders").encode()
    newer = state_json("orders", "emails").encode()
    home.just_before("write", LOCK, lambda: home.files.update({STATE: newer}))
    started_from = []
    pulumi.script = lambda stack: started_from.extend(stack.resources)

    stlv(*DEPLOY)

    assert started_from == ["orders", "emails"]


def test_run_whose_lock_landed_on_a_lost_answer_goes_on(stlv, home, pulumi, project) -> None:
    """The AWS client sends a request again when the answer is lost, and the second one finds
    the lock of the first."""

    def first_request_lands() -> None:
        [folder] = _work_folders(project)
        home.files[LOCK] = (folder / "lock.json").read_bytes()

    home.just_before("write", LOCK, first_request_lands)
    pulumi.script = lambda stack: stack.save("orders")

    result = stlv(*DEPLOY)

    assert result.exit_code == 0
    assert resource_names(home.files[STATE]) == ["orders"]
    assert LOCK not in home.files


@mark.parametrize(
    "command",
    [("diff", "dev"), ("outputs", "dev"), ("state", "list", "--env", "dev")],
    ids=lambda c: c[0],
)
def test_reading_commands_run_beside_a_lock_and_write_nothing(
    command, stlv, home, project
) -> None:
    lock = {"command": "deploy", "created": "2026-03-17T12:00:00+00:00", "update_id": "other"}
    home.files[STATE] = state_json("orders").encode()
    home.files[LOCK] = json.dumps(lock).encode()
    before = dict(home.files)

    result = stlv(*command)

    assert result.exit_code == 0
    assert home.files == before
    assert _work_folders(project) == []


def test_lock_is_released_when_the_stack_cannot_be_opened(
    stlv, home, project, monkeypatch
) -> None:
    monkeypatch.setattr(
        "stelvio.command_run.create_or_select_stack",
        Mock(side_effect=_pulumi_fails("no such plugin")),
    )

    with raises(CommandError, match="no such plugin"):
        stlv(*DEPLOY)

    assert LOCK not in home.files
    assert STATE not in home.files
    assert _work_folders(project) == []


@mark.parametrize("written", [LOCK, "update/"], ids=["lock", "update-record"])
def test_lock_is_released_when_a_write_landed_but_failed(written, stlv, home, project) -> None:
    home.fail("write", written, ConnectionError("network down"), after=True)

    with raises(ConnectionError, match="network down"):
        stlv(*DEPLOY)

    assert LOCK not in home.files
    assert _work_folders(project) == []


@mark.parametrize(
    "interrupted",
    [
        param(("write", LOCK), id="locking"),
        param(("write", "update/"), id="writing-the-record"),
        param(("read", STATE), id="reading-the-state"),
    ],
)
def test_ctrl_c_before_pulumi_starts_releases_the_lock(
    interrupted, stlv, home, pulumi, project
) -> None:
    home.files[STATE] = state_json("orders").encode()
    home.fail(*interrupted, KeyboardInterrupt(), once=True, after=True)
    pulumi.script = lambda stack: stack.save("emails")

    result = stlv(*DEPLOY)

    assert result.exit_code == 1
    assert LOCK not in home.files
    assert resource_names(home.files[STATE]) == ["orders"]
    assert _work_folders(project) == []


@mark.parametrize(
    ("command", "saved"),
    [
        param(DEPLOY, ["emails", "invoices"], id="deploy"),
        param(STATE_RM, ["emails"], id="state-rm"),
    ],
)
def test_folder_with_the_saved_state_stays_when_only_the_unlock_fails(  # noqa: PLR0913
    command, saved, stlv, home, pulumi, project
) -> None:
    home.files[STATE] = state_json("orders", "emails").encode()
    home.fail("delete", LOCK, ConnectionError("network down"))
    pulumi.script = lambda stack: stack.save("emails", "invoices")

    with raises(ConnectionError, match="network down"):
        stlv(*command)

    assert resource_names(home.files[STATE]) == saved
    [folder] = _work_folders(project)
    assert folder.name == json.loads(home.files[LOCK])["update_id"]
    assert _kept_state(folder) == saved


# --- Unlock: goes on from the state an interrupted run left ---


def _leave_unsaved_state(stlv: Stlv, home: FakeHome, pulumi: FakePulumi, *names: str) -> None:
    """A deploy whose last save fails. The next save works again."""
    home.fail("write", "state/", ConnectionError("network down"), once=True)
    pulumi.script = lambda stack: stack.save(*names)
    assert stlv(*DEPLOY).exit_code == 1


def _lock_of_another_machine(**fields: str) -> bytes:
    lock = {"command": "deploy", "created": "2026-03-17T12:00:00+00:00", "update_id": "run-1"}
    return json.dumps(lock | fields).encode()


def test_unlock_saves_the_kept_state_and_the_next_deploy_starts_from_it(
    stlv, home, pulumi, project
) -> None:
    home.files[STATE] = state_json("orders").encode()
    _leave_unsaved_state(stlv, home, pulumi, "orders", "emails")
    [folder] = _work_folders(project)

    result = stlv("unlock", "dev")

    assert result.exit_code == 0
    assert result.output.splitlines()[-2:] == [
        "✓ 'dev' unlocked.",
        f"  It was kept in .stelvio/{folder.name}, which can be deleted now.",
    ]
    assert LOCK not in home.files
    assert resource_names(home.files[STATE]) == ["orders", "emails"]
    assert _work_folders(project) == [folder]
    started_from = []
    pulumi.script = lambda stack: started_from.extend(stack.resources)
    assert stlv(*DEPLOY).exit_code == 0
    assert started_from == ["orders", "emails"]


def test_unlock_marks_the_interrupted_run_as_failed(stlv, home, pulumi) -> None:
    _leave_unsaved_state(stlv, home, pulumi, "orders")

    stlv("unlock", "dev")

    [key] = keys(home.files, "update/shop/dev/")
    record = json.loads(home.files[key])
    assert isinstance(record["time_completed"], str)
    assert record["errors"] == ["Unlocked - operation did not complete"]


def test_unlock_leaves_the_record_of_a_run_that_only_failed_to_unlock(stlv, home) -> None:
    home.fail("delete", LOCK, ConnectionError("network down"), once=True)
    with raises(ConnectionError, match="network down"):
        stlv(*DEPLOY)
    [key] = keys(home.files, "update/shop/dev/")
    completed = home.files[key]

    assert stlv("unlock", "dev").exit_code == 0

    assert home.files[key] == completed


@mark.parametrize(
    ("place", "ran_on"),
    [
        param(
            {"machine": "annas-mbp", "project_path": "/Users/anna/shop"},
            ["  'deploy' ran on annas-mbp in /Users/anna/shop, and its folder"],
            id="named",
        ),
        param({}, ["  'deploy' ran somewhere else, and its folder"], id="older-cli"),
    ],
)
def test_unlock_stops_when_the_folder_is_not_here(place, ran_on, stlv, home) -> None:
    home.files[STATE] = state_json("orders").encode()
    home.files[LOCK] = _lock_of_another_machine(**place)
    before = dict(home.files)

    result = stlv("unlock", "dev")

    assert result.exit_code == 1
    assert result.stderr.splitlines() == [
        "✗ The state of 'dev' may be on another machine",
        *ran_on,
        "  .stelvio/run-1 is not here.",
        "  Run 'stlv unlock dev' there. If that machine is gone: stlv unlock dev --force",
    ]
    assert home.files == before


@mark.parametrize(
    ("update_id", "leads_to"),
    [
        param("../other", "other", id="relative"),
        param("{project}/other", "other", id="absolute"),
        param("..", ".", id="parent"),
    ],
)
def test_unlock_takes_no_state_from_outside_the_work_folders(
    update_id, leads_to, stlv, home, project
) -> None:
    outside = project / leads_to / ".pulumi/stacks/shop/dev.json"
    outside.parent.mkdir(parents=True)
    outside.write_text(state_json("another-backend"))
    home.files[STATE] = state_json("orders").encode()
    home.files[LOCK] = _lock_of_another_machine(update_id=update_id.format(project=project))
    before = dict(home.files)

    result = stlv("unlock", "dev")

    assert result.exit_code == 1
    assert home.files == before


def test_forced_unlock_without_the_folder_goes_on_from_the_saved_state(stlv, home) -> None:
    home.files[STATE] = state_json("orders").encode()
    home.files[LOCK] = _lock_of_another_machine()

    result = stlv("unlock", "dev", "--force")

    assert result.exit_code == 0
    assert result.output.splitlines()[-1] == "✓ 'dev' unlocked."
    assert home.files == {STATE: state_json("orders").encode()}


def test_forced_unlock_when_no_state_was_ever_saved(stlv, home) -> None:
    home.files[LOCK] = _lock_of_another_machine()

    result = stlv("unlock", "dev", "--force")

    assert result.exit_code == 0
    assert home.files == {}


def test_forced_unlock_still_saves_a_state_kept_here(stlv, home, pulumi) -> None:
    _leave_unsaved_state(stlv, home, pulumi, "orders", "emails")

    assert stlv("unlock", "dev", "--force").exit_code == 0

    assert resource_names(home.files[STATE]) == ["orders", "emails"]
    assert LOCK not in home.files


def test_unlock_stops_at_a_kept_state_it_cannot_read_unless_forced(
    stlv, home, pulumi, project
) -> None:
    home.files[STATE] = state_json("orders").encode()
    _leave_unsaved_state(stlv, home, pulumi, "orders", "emails")
    [folder] = _work_folders(project)
    (folder / ".pulumi/stacks/shop/dev.json").write_text('{"version": 3, "check')
    before = dict(home.files)

    result = stlv("unlock", "dev")

    assert result.exit_code == 1
    [error, fix] = result.output.splitlines()[-2:]
    assert error.startswith(f"✗ The state kept in .stelvio/{folder.name} is not valid JSON: ")
    assert fix == ("  To go on from the last state saved to S3 instead: stlv unlock dev --force")
    assert home.files == before

    assert stlv("unlock", "dev", "--force").exit_code == 0
    assert LOCK not in home.files
    assert resource_names(home.files[STATE]) == ["orders"]


def test_unlock_that_cannot_save_either_keeps_the_state_and_the_lock(
    stlv, home, pulumi, project
) -> None:
    _leave_unsaved_state(stlv, home, pulumi, "orders")
    home.fail("write", "state/", ConnectionError("still down"))

    result = stlv("unlock", "dev")

    assert result.exit_code == 1
    [folder] = _work_folders(project)
    [reason, kept, advice] = result.output.splitlines()[-3:]
    assert reason.endswith("Could not save the state of 'dev' to S3: still down")
    assert f".stelvio/{folder.name}" in kept
    assert advice.endswith(": stlv unlock dev")
    assert LOCK in home.files
    assert _kept_state(folder) == ["orders"]


def test_unlock_of_a_run_that_stopped_before_it_read_the_state(stlv, home, project) -> None:
    home.files[STATE] = state_json("orders").encode()
    home.fail("read", STATE, ConnectionError("network down"), once=True)
    home.fail("delete", LOCK, ConnectionError("network down"), once=True)
    with raises(ConnectionError, match="network down"):
        stlv(*DEPLOY)
    [_] = _work_folders(project)

    result = stlv("unlock", "dev")

    assert result.exit_code == 0
    assert LOCK not in home.files
    assert home.files[STATE] == state_json("orders").encode()


def test_unlock_works_after_the_network_dropped_while_locking(stlv, home) -> None:
    """The lock landed, its answer was lost, and the check whether it landed failed too."""
    home.fail("write", LOCK, ConnectionError("answer lost"), once=True, after=True)
    home.fail("read", LOCK, ConnectionError("network down"), once=True)
    with raises(ConnectionError, match="network down"):
        stlv(*DEPLOY)
    assert LOCK in home.files

    result = stlv("unlock", "dev")

    assert result.exit_code == 0, result.output
    assert LOCK not in home.files


def test_unlock_stops_at_a_folder_copied_without_its_hidden_files_unless_forced(
    stlv, home, pulumi, project
) -> None:
    home.files[STATE] = state_json("orders").encode()
    _leave_unsaved_state(stlv, home, pulumi, "orders", "emails")
    [folder] = _work_folders(project)
    shutil.rmtree(folder / ".pulumi")
    before = dict(home.files)

    result = stlv("unlock", "dev")

    assert result.exit_code == 1
    [error, *_, force] = result.output.splitlines()[-3:]
    assert f"No state in .stelvio/{folder.name}" in error
    assert ".pulumi" in error
    assert force.endswith(": stlv unlock dev --force")
    assert home.files == before

    assert stlv("unlock", "dev", "--force").exit_code == 0
    assert LOCK not in home.files
    assert resource_names(home.files[STATE]) == ["orders"]


def test_unlock_without_a_lock_ignores_an_old_folder(stlv, home, pulumi) -> None:
    _leave_unsaved_state(stlv, home, pulumi, "orders", "emails")
    # Someone forced the unlock on another machine and deployed since.
    del home.files[LOCK]
    home.files[STATE] = state_json("invoices").encode()

    result = stlv("unlock", "dev")

    assert result.exit_code == 0
    assert result.output.splitlines()[-1] == "No lock found for environment 'dev'"
    assert resource_names(home.files[STATE]) == ["invoices"]


@fixture
def two_hours_ahead_of_utc(monkeypatch):
    with monkeypatch.context() as patch:
        patch.setenv("TZ", "UTC-2")
        time.tzset()
        yield
    time.tzset()


CHECK_AWS = "  Check AWS. If it exists, delete it before you deploy, or you may get a second one."


def test_unlock_says_when_the_kept_state_was_saved_and_what_was_being_created(
    stlv, home, pulumi, project, two_hours_ahead_of_utc
) -> None:
    home.fail("write", "state/", ConnectionError("network down"), once=True)
    pulumi.script = lambda stack: stack.save(
        "orders",
        creating=["shop-dev-emails", "invoices"],
        saved_at="2026-12-28T12:03:12.123456789Z",
    )
    stlv(*DEPLOY)
    [folder] = _work_folders(project)

    result = stlv("unlock", "dev")

    assert result.output.splitlines()[-5:] == [
        "✓ 'dev' unlocked. Its state was last saved at 2026-12-28 14:03:12.",
        f"  It was kept in .stelvio/{folder.name}, which can be deleted now.",
        "⚠ Was being created when the run stopped: emails (SQS Queue)",
        "⚠ Was being created when the run stopped: invoices (SQS Queue)",
        CHECK_AWS,
    ]


def test_unlock_shows_a_save_time_it_cannot_read_as_it_is(stlv, home) -> None:
    home.files[LOCK] = _lock_of_another_machine()
    home.files[STATE] = state_json("orders", saved_at="x[/nope]").encode()

    result = stlv("unlock", "dev", "--force")

    assert result.output.splitlines()[-1] == (
        "✓ 'dev' unlocked. Its state was last saved at x[/nope]."
    )


def test_unlock_that_cannot_read_the_state_keeps_the_lock_and_names_it_the_next_time(
    stlv, home
) -> None:
    home.files[LOCK] = _lock_of_another_machine()
    home.files[STATE] = state_json("orders", creating=["emails"]).encode()
    home.fail("read", STATE, ConnectionError("network down"), once=True)
    with raises(ConnectionError, match="network down"):
        stlv("unlock", "dev", "--force")

    result = stlv("unlock", "dev", "--force")

    assert "⚠ Was being created when the run stopped: emails (SQS Queue)" in result.output


def test_forced_unlock_says_the_same_of_the_state_in_storage(
    stlv, home, two_hours_ahead_of_utc
) -> None:
    home.files[LOCK] = _lock_of_another_machine()
    home.files[STATE] = state_json(
        "orders", creating=["emails"], saved_at="2026-12-28T12:03:12.123456789Z"
    ).encode()

    result = stlv("unlock", "dev", "--force")

    assert result.output.splitlines()[-3:] == [
        "✓ 'dev' unlocked. Its state was last saved at 2026-12-28 14:03:12.",
        "⚠ Was being created when the run stopped: emails (SQS Queue)",
        CHECK_AWS,
    ]


def test_unlock_asks_to_delete_nothing_when_the_state_holds_the_resource(stlv, home) -> None:
    home.files[LOCK] = _lock_of_another_machine()
    home.files[STATE] = state_json("orders", creating=["orders"]).encode()

    result = stlv("unlock", "dev", "--force")

    assert result.output.splitlines()[-3:] == [
        "✓ 'dev' unlocked.",
        "⚠ A second copy may exist: orders (SQS Queue)",
        "  Keep 'orders', the one Stelvio manages. If AWS has another, delete only that one.",
    ]


def test_unlock_says_to_keep_the_resource_that_the_state_already_holds(stlv, home) -> None:
    # Pulumi lists a creation under the URN of the live resource while it makes a replacement
    # before it deletes the old one, and it carries old entries on after a later deploy.
    state = json.loads(
        state_json(
            "orders", "invoices", "emails", creating=["orders", "orders", "invoices", "emails"]
        )
    )
    [_, orders, invoices, emails] = state["checkpoint"]["latest"]["resources"]
    orders["id"] = "https://sqs/shop-dev-orders-1a2b[/nope]"
    invoices["delete"] = True  # replaced: Pulumi deletes this one itself
    emails["pendingReplacement"] = True  # replaced: Pulumi has deleted this one
    home.files[LOCK] = _lock_of_another_machine()
    home.files[STATE] = json.dumps(state).encode()

    result = stlv("unlock", "dev", "--force")

    assert result.output.splitlines()[-6:] == [
        "✓ 'dev' unlocked.",
        "⚠ Was being created when the run stopped: invoices (SQS Queue)",
        "⚠ Was being created when the run stopped: emails (SQS Queue)",
        CHECK_AWS,
        "⚠ A second copy may exist: orders (SQS Queue)",
        "  Keep 'https://sqs/shop-dev-orders-1a2b[/nope]', the one Stelvio manages. "
        "If AWS has another, delete only that one.",
    ]


def test_unlock_does_not_warn_of_resources_that_were_being_changed_or_deleted(stlv, home) -> None:
    state = json.loads(state_json("orders", creating=["orders", "emails"]))
    updating, deleting = state["checkpoint"]["latest"]["pending_operations"]
    updating["type"], deleting["type"] = "updating", "deleting"
    home.files[LOCK] = _lock_of_another_machine()
    home.files[STATE] = json.dumps(state).encode()

    result = stlv("unlock", "dev", "--force")

    assert result.output.splitlines()[-1] == "✓ 'dev' unlocked."


# --- Update records ---


@mark.parametrize(
    ("command", "recorded_as"),
    [
        param(DEPLOY, "deploy", id="deploy"),
        param(DEV, "dev-mode", id="dev"),
        param(REFRESH, "refresh", id="refresh"),
        param(DESTROY, "destroy", id="destroy"),
        param(STATE_RM, "state-remove", id="state-rm"),
        param(STATE_REPAIR, "state-repair", id="state-repair"),
    ],
)
def test_each_run_that_locks_leaves_a_completed_record(command, recorded_as, stlv, home) -> None:
    home.files[STATE] = state_json("orders").encode()

    stlv(*command)

    [key] = keys(home.files, "update/shop/dev/")
    record = json.loads(home.files[key])
    assert isinstance(record.pop("time_started"), str)
    assert isinstance(record.pop("time_completed"), str)
    assert record == {
        "id": key.removeprefix("update/shop/dev/").removesuffix(".json"),
        "command": recorded_as,
        "run_id": None,
        "errors": None,
    }


def test_record_is_open_during_the_run_and_ends_with_its_error(stlv, home, pulumi) -> None:
    during = []

    def script(stack: FakeStack) -> None:
        [key] = keys(home.files, "update/shop/dev/")
        during.append(json.loads(home.files[key]))
        raise _pulumi_fails("creating Queue 'emails' failed")

    pulumi.script = script

    stlv(*DEPLOY)

    [record] = during
    assert (record["time_completed"], record["errors"]) == (None, None)
    [key] = keys(home.files, "update/shop/dev/")
    [error] = json.loads(home.files[key])["errors"]
    assert "creating Queue 'emails' failed" in error


# --- Snapshots ---


@mark.parametrize(
    ("command", "snapshots"),
    [
        param(DEPLOY, [["emails"]], id="deploy"),
        param(DEV, [["emails"]], id="dev"),
        param(REFRESH, [], id="refresh"),
    ],
)
def test_deploys_leave_a_snapshot_of_the_new_state(command, snapshots, stlv, home, pulumi) -> None:
    home.files[STATE] = state_json("orders").encode()
    pulumi.script = lambda stack: stack.save("emails")

    stlv(*command)

    snapshot_keys = keys(home.files, "snapshot/")
    assert [resource_names(home.files[key]) for key in snapshot_keys] == snapshots
    assert snapshot_keys == keys(home.files, "snapshot/shop/dev/")


@mark.parametrize(
    ("left", "snapshots"),
    [
        param((), ["snapshot/shop/prod/1.json"], id="all-destroyed"),
        param(
            ("orders",),
            ["snapshot/shop/dev/1.json", "snapshot/shop/prod/1.json"],
            id="one-left",
        ),
    ],
)
def test_destroy_deletes_the_snapshots_once_nothing_is_left(
    left, snapshots, stlv, home, pulumi
) -> None:
    home.files[STATE] = state_json("orders", "emails").encode()
    home.files["snapshot/shop/dev/1.json"] = b"{}"
    home.files["snapshot/shop/prod/1.json"] = b"{}"
    pulumi.script = lambda stack: stack.save(*left)

    stlv(*DESTROY)

    assert keys(home.files, "snapshot/") == snapshots


# --- Saves in the background, while Pulumi runs ---


def _uploaded_states(home: FakeHome) -> list[list[str]]:
    return [resource_names(data) for key, data in home.uploads if key == STATE]


def _let_the_background_save_run() -> None:
    # A save that must not happen leaves nothing to wait for. Too short a pause can only hide
    # a bug, never fail a correct run.
    time.sleep(0.2)


@mark.parametrize("command", [DEPLOY, DEV, REFRESH, DESTROY], ids=lambda c: c[0])
def test_state_is_saved_while_pulumi_still_runs(command, stlv, home, pulumi) -> None:
    home.files[STATE] = state_json("orders").encode()

    def script(stack: FakeStack) -> None:
        stack.save("orders", "emails")
        stack.finish("emails")
        home.wait_until(lambda: _uploaded_states(home) == [["orders", "emails"]])

    pulumi.script = script

    assert stlv(*command).exit_code == 0


def test_failed_resource_starts_a_save_too(stlv, home, pulumi) -> None:
    def script(stack: FakeStack) -> None:
        stack.save("orders")
        stack.fail("emails")
        home.wait_until(lambda: _uploaded_states(home) == [["orders"]])

    pulumi.script = script

    assert stlv(*DEPLOY).exit_code == 0


def test_unchanged_state_is_not_saved_again_in_the_background(stlv, home, pulumi) -> None:
    during = []

    def script(stack: FakeStack) -> None:
        stack.save("orders")
        stack.finish("orders")
        home.wait_until(lambda: _uploaded_states(home) == [["orders"]])
        stack.finish("orders")
        _let_the_background_save_run()
        during.extend(_uploaded_states(home))

    pulumi.script = script

    stlv(*DEPLOY)

    assert during == [["orders"]]


def test_half_written_state_is_not_saved_in_the_background(stlv, home, pulumi) -> None:
    def script(stack: FakeStack) -> None:
        stack.state_file.write_text(state_json("orders")[:-10])
        stack.finish("orders")
        _let_the_background_save_run()
        assert keys(home.files, "state/") == []
        stack.save("orders")
        stack.finish("orders")
        home.wait_until(lambda: _uploaded_states(home) == [["orders"]])

    pulumi.script = script

    assert stlv(*DEPLOY).exit_code == 0


def test_background_save_uploads_the_state_it_checked(stlv, home, pulumi) -> None:
    def script(stack: FakeStack) -> None:
        stack.save("orders")
        half = '{"version": 3, "check'
        home.just_before("write", STATE, lambda: stack.state_file.write_text(half))
        stack.finish("orders")
        home.wait_until(lambda: STATE in home.files)
        assert home.files[STATE] == state_json("orders").encode()
        stack.save("orders")

    pulumi.script = script

    assert stlv(*DEPLOY).exit_code == 0


def test_creation_in_progress_is_saved_before_any_resource_finishes(stlv, home, pulumi) -> None:
    """Takes the 5 s of the timer: no command can set it."""

    def script(stack: FakeStack) -> None:
        stack.save(creating=["orders"])
        home.wait_until(lambda: STATE in home.files, timeout=10)

    pulumi.script = script

    assert stlv(*DEPLOY).exit_code == 0


def test_failed_background_save_is_tried_again_and_does_not_stop_the_deploy(
    stlv, home, pulumi
) -> None:
    home.fail("write", "state/", ConnectionError("network down"), once=True)

    def script(stack: FakeStack) -> None:
        stack.save("orders")
        stack.finish("orders")
        home.wait_until(lambda: home.failed_uploads == [STATE])
        stack.finish("orders")
        home.wait_until(lambda: _uploaded_states(home) == [["orders"]])

    pulumi.script = script

    assert stlv(*DEPLOY).exit_code == 0


def test_slow_background_save_never_replaces_the_last_one(stlv, home, pulumi) -> None:
    def script(stack: FakeStack) -> None:
        stack.save("orders")
        home.slow_down_next_write(2.5)  # a run once waited 2 s for it
        stack.finish("orders")
        home.wait_until(lambda: home.slow_write_started)
        stack.save("orders", "emails")

    pulumi.script = script

    stlv(*DEPLOY)
    home.wait_until(lambda: ["orders"] in _uploaded_states(home))

    assert resource_names(home.files[STATE]) == ["orders", "emails"]


# --- Ctrl-C while Pulumi runs ---


def _ctrl_c() -> None:
    signal.raise_signal(signal.SIGINT)


@mark.parametrize("command", [DEPLOY, DEV, REFRESH, DESTROY], ids=lambda c: c[0])
def test_first_ctrl_c_waits_for_pulumi_then_saves_and_unlocks(
    command, stlv, home, pulumi, project
) -> None:
    home.files[STATE] = state_json("orders").encode()

    def script(stack: FakeStack) -> None:
        _ctrl_c()
        stack.save("orders", "emails")  # the resource in progress finishes
        raise _pulumi_fails("update canceled")

    pulumi.script = script

    result = stlv(*command)

    assert result.exit_code == 1
    assert (
        "Stopping: waiting for the resources in progress, then saving the state. "
        "Press Ctrl+C again to quit at once."
    ) in result.output.splitlines()
    assert resource_names(home.files[STATE]) == ["orders", "emails"]
    assert LOCK not in home.files
    assert _work_folders(project) == []


def test_state_is_still_saved_in_the_background_after_the_first_ctrl_c(stlv, home, pulumi) -> None:
    def script(stack: FakeStack) -> None:
        _ctrl_c()
        stack.save("orders")
        stack.finish("orders")
        home.wait_until(lambda: _uploaded_states(home) == [["orders"]])

    pulumi.script = script

    assert stlv(*DEPLOY).exit_code == 0


def test_first_ctrl_c_while_waiting_for_a_background_save_still_saves(stlv, home, pulumi) -> None:
    def script(stack: FakeStack) -> None:
        stack.save("orders")
        with _ctrl_c_in_the_wait_for_a_background_save(home, stack):
            stack.save("orders", "emails")

    pulumi.script = script

    result = stlv(*DEPLOY)

    assert result.exit_code == 0
    assert "Stopping: waiting" in result.output
    assert resource_names(home.files[STATE]) == ["orders", "emails"]
    assert LOCK not in home.files


@mark.parametrize("command", [DEPLOY, REFRESH, DESTROY], ids=lambda c: c[0])
def test_first_ctrl_c_leaves_machine_output_parseable(command, stlv, home, pulumi) -> None:
    home.files[STATE] = state_json("orders").encode()

    def script(_stack: FakeStack) -> None:
        _ctrl_c()
        raise _pulumi_fails("update canceled")

    pulumi.script = script

    assert json.loads(stlv(*command, "--json").stdout)["status"] == "failed"


def test_dev_does_not_start_its_server_after_a_ctrl_c_that_pulumi_missed(
    stlv, home, pulumi, project
) -> None:
    def script(stack: FakeStack) -> None:
        stack.save("orders")
        _ctrl_c()

    pulumi.script = script

    result = stlv(*DEV)

    assert result.exit_code == 1
    import_cli_commands_module().run_bridge_server.assert_not_called()
    assert resource_names(home.files[STATE]) == ["orders"]
    assert LOCK not in home.files
    assert _work_folders(project) == []


@mark.parametrize("command", [DEPLOY, DEV, REFRESH, DESTROY], ids=lambda c: c[0])
def test_second_ctrl_c_quits_and_keeps_the_state_and_the_lock(
    command, stlv, home, pulumi, project
) -> None:
    home.files[STATE] = state_json("orders").encode()

    def script(stack: FakeStack) -> None:
        stack.save("orders", "emails")
        _ctrl_c()
        _ctrl_c()

    pulumi.script = script

    result = stlv(*command)

    assert result.exit_code == 1
    assert resource_names(home.files[STATE]) == ["orders"]
    [folder] = _work_folders(project)
    assert _kept_state(folder) == ["orders", "emails"]
    assert json.loads(home.files[LOCK])["update_id"] == folder.name
    [reason, kept, advice] = result.output.splitlines()[-3:]
    assert f"'{command[0]}' was stopped before the state of 'dev' was saved to S3" in reason
    assert f".stelvio/{folder.name}" in kept
    # No deploy behind it: `unlock` may name a resource to check in AWS first.
    assert advice.endswith(": stlv unlock dev")


@fixture
def ctrl_c_ignored():
    before = signal.signal(signal.SIGINT, signal.SIG_IGN)
    yield
    signal.signal(signal.SIGINT, before)


def test_run_that_was_started_to_ignore_ctrl_c_goes_on_ignoring_it(
    ctrl_c_ignored, stlv, home, pulumi
) -> None:
    """A script starts `stlv deploy dev --yes &` that way."""

    def script(stack: FakeStack) -> None:
        _ctrl_c()
        _ctrl_c()
        stack.save("orders")

    pulumi.script = script

    result = stlv(*DEPLOY)

    assert result.exit_code == 0
    assert "Stopping" not in result.output
    assert resource_names(home.files[STATE]) == ["orders"]
    assert LOCK not in home.files


def test_second_ctrl_c_does_not_wait_for_a_background_save(stlv, home, pulumi) -> None:
    def script(stack: FakeStack) -> None:
        stack.save("orders")
        home.slow_down_next_write(4)
        stack.finish("orders")
        home.wait_until(lambda: home.slow_write_started)
        _ctrl_c()
        _ctrl_c()

    pulumi.script = script

    stlv(*DEPLOY)

    assert _uploaded_states(home) == []


def test_ctrl_c_during_the_last_save_quits_and_keeps_the_state(
    stlv, home, pulumi, project
) -> None:
    home.just_before("write", STATE, _ctrl_c)
    pulumi.script = lambda stack: stack.save("orders")

    result = stlv(*DEPLOY)

    assert result.exit_code == 1
    assert STATE not in home.files
    assert LOCK in home.files
    [folder] = _work_folders(project)
    assert _kept_state(folder) == ["orders"]


def test_ctrl_c_works_as_before_after_a_run_that_it_ended(stlv, pulumi) -> None:
    before = signal.getsignal(signal.SIGINT)

    def script(_stack: FakeStack) -> None:
        _ctrl_c()
        _ctrl_c()

    pulumi.script = script

    stlv(*DEPLOY)

    assert signal.getsignal(signal.SIGINT) is before


@mark.parametrize("presses", [0, 2], ids=["failed-last-save", "second-ctrl-c"])
def test_run_that_keeps_its_state_gives_the_terminal_its_cursor_back(
    presses, stlv, home, pulumi, monkeypatch
) -> None:
    monkeypatch.setenv("FORCE_COLOR", "1")  # the live display draws only on a terminal
    home.fail("write", "state/", ConnectionError("network down"))

    def script(stack: FakeStack) -> None:
        for _ in range(presses):
            _ctrl_c()
        stack.summarize()

    pulumi.script = script

    output = stlv(*DEPLOY).output

    hide, show = "\x1b[?25l", "\x1b[?25h"
    assert hide in output
    assert output.rfind(show) > output.rfind(hide)


# --- What the first run in an account or environment sets up ---


@mark.parametrize(
    ("bootstrap", "storage"),
    [
        param(None, "created-bucket", id="none"),
        param({"version": 1, "state": "old-bucket"}, "created-bucket", id="old"),
        param({"version": 2, "state": "my-bucket"}, "my-bucket", id="current"),
    ],
)
def test_bootstrap_names_the_storage(bootstrap, storage, stlv, home) -> None:
    if bootstrap:
        home.params["/stlv/bootstrap"] = json.dumps(bootstrap)

    stlv(*DEPLOY)

    assert home.storage == storage
    assert json.loads(home.params["/stlv/bootstrap"]) == {"version": 2, "state": storage}


def test_passphrase_is_made_once_and_reused(stlv, home, pulumi) -> None:
    stlv(*DEPLOY)
    created = home.params[PASSPHRASE]
    stlv(*DEPLOY)

    assert len(created) >= 32
    assert pulumi.passphrases == [created, created]
    assert home.params[PASSPHRASE] == created


def test_run_that_loses_the_race_for_the_passphrase_uses_the_winners(stlv, home, pulumi) -> None:
    home.just_before("write", PASSPHRASE, lambda: home.params.update({PASSPHRASE: "winner"}))

    stlv(*DEPLOY)

    assert home.params[PASSPHRASE] == "winner"
    assert pulumi.passphrases == ["winner"]

"""Command execution context and state management for Stelvio CLI operations.

This module provides CommandRun, a context manager that handles the full lifecycle
of CLI operations: loading the app, managing state (pull/push to S3), locking,
and partial push for crash recovery.

From when Pulumi starts until the last push works, the newest state is only in the work folder.
A run that ends in between keeps the folder and the lock, and `stlv unlock` pushes that state.

Command Behavior Summary:
    +--------------+------+------------+---------------------+
    | Command      | Lock | Push State | Snapshot            |
    +--------------+------+------------+---------------------+
    | diff         | NO   | NO         | NO                  |
    | deploy       | YES  | YES        | CREATE              |
    | refresh      | YES  | YES        | NO                  |
    | destroy      | YES  | YES        | DELETE (if empty)   |
    | outputs      | NO   | NO         | NO                  |
    | unlock       | N/A  | KEPT STATE | NO                  |
    | state list   | NO   | NO         | NO                  |
    | state rm     | YES  | YES        | NO                  |
    | state repair | YES  | YES        | NO                  |
    +--------------+------+------------+---------------------+

Partial Push Architecture:
    During deploy/destroy/refresh, state is continuously pushed to S3 to prevent
    data loss on crash. Uses event-driven + timer fallback approach:

    Main Thread                    Background Thread
    -----------                    -----------------
    start_partial_push() ────────► _partial_push_loop()
                                        │
    stack.up/destroy/refresh           wait(trigger OR 5s)
         │                              │
    resource completes ──────────► trigger_push()
         │                              │
    stop_partial_push() ─────────► exit loop
         │
    push_state() ◄─── final push; if it fails, the folder and the lock stay

    Ctrl-C while Pulumi runs: the first one changes nothing here, Pulumi stops by itself and the
    final push follows. The second ends the run without it.

    Safety: JSON validation, temp file copy (race fix), hash deduplication.
"""

import contextlib
import hashlib
import json
import logging
import os
import re
import secrets
import shutil
import signal
import socket
import sys
import tempfile
import threading
from dataclasses import dataclass
from datetime import UTC, datetime
from importlib import import_module
from pathlib import Path
from typing import TYPE_CHECKING, Self

if TYPE_CHECKING:
    from collections.abc import Callable
    from types import FrameType

    from stelvio.rich_deployment_handler import RichDeploymentHandler

from pulumi.automation import (
    EngineEvent,
    LocalWorkspaceOptions,
    ProjectBackend,
    ProjectSettings,
    PulumiCommand,
    Stack,
    StackSettings,
    create_or_select_stack,
    fully_qualified_stack_name,
)
from semver import VersionInfo

from stelvio.app import StelvioApp
from stelvio.aws.home import AwsHome
from stelvio.config import StelvioAppConfig
from stelvio.context import AppContext, _ContextStore, context
from stelvio.exceptions import (
    StateLockedError,
    StateNotSavedError,
    StelvioValidationError,
    UnlockStoppedError,
)
from stelvio.home import Home
from stelvio.project import get_dot_stelvio_dir, get_project_root, get_user_env
from stelvio.provider import ProviderStore, aws_default_tags
from stelvio.pulumi import get_stelvio_config_dir
from stelvio.state_ops import last_saved_at, resources_being_created

logger = logging.getLogger(__name__)

BOOTSTRAP_PARAM = "/stlv/bootstrap"
PASSPHRASE_PARAM = "/stlv/passphrase/{app}/{env}"  # noqa: S105  # SSM parameter name, not a secret
STATE_KEY = "state/{app}/{env}.json"
LOCK_KEY = "lock/{app}/{env}.json"
SNAPSHOT_KEY = "snapshot/{app}/{env}/{update_id}.json"
UPDATE_KEY = "update/{app}/{env}/{update_id}.json"

# TODO: Event Log Storage (not implemented)
#
# We may want to store Pulumi events to S3 for debugging failed deploys.
# Pulumi Automation API doesn't expose the event log file - it creates a temp
# file internally and deletes it after operations.
#
# Options if we revisit:
# 1. Serialize on_event callback: Write each EngineEvent to file using recursive
#    __dict__ serialization. Upload to eventlog/{app}/{env}/{update_id}.json
# 2. Switch to Pulumi CLI instead of Automation API: Run e.g. `pulumi up --event-log <path>`
#    via subprocess and tail event log file for structured events.

CURRENT_BOOTSTRAP_VERSION = 2
_PRELOADED_APP_CONFIGS: dict[str, tuple[StelvioApp, StelvioAppConfig]] = {}


def _generate_update_id() -> str:
    timestamp = datetime.now(UTC).strftime("%Y%m%d%H%M%S")
    random_suffix = secrets.token_hex(4)  # 8 hex chars
    return f"{timestamp}-{random_suffix}"


def _init_storage(home: Home) -> str:
    bootstrap_str = home.read_param(BOOTSTRAP_PARAM)
    bootstrap = json.loads(bootstrap_str) if bootstrap_str else None
    if bootstrap and bootstrap["version"] == CURRENT_BOOTSTRAP_VERSION:
        return home.init_storage(bootstrap["state"])

    # No or old bootstrap
    storage_name = home.init_storage()
    bootstrap = {"version": CURRENT_BOOTSTRAP_VERSION, "state": storage_name}
    home.write_param(BOOTSTRAP_PARAM, json.dumps(bootstrap))
    return storage_name


def _get_or_create_passphrase(home: Home, app: str, env: str) -> str:
    param_name = PASSPHRASE_PARAM.format(app=app, env=env)
    while not (passphrase := home.read_param(param_name)):
        created = secrets.token_urlsafe(32)
        if home.create_secret_param(
            param_name,
            created,
            "DO NOT DELETE! YOU WILL NOT BE ABLE TO RECOVER STATE OF ENVIRONMENT!",
        ):
            return created
        # Another run was faster: read its passphrase, the one its state is encrypted with.
    return passphrase


def _setup_app_home_storage(
    env: str, dev_mode: bool = False, *, check_names: bool = False
) -> tuple[Home, AppContext]:
    """Load app and initialize home storage."""
    _load_stlv_app(env, dev_mode, check_names=check_names)
    ctx = context()
    if ctx.home == "aws":
        home: Home = AwsHome(ctx.aws.profile, ProviderStore.region())
    else:
        raise ValueError(f"Unknown home type: {ctx.home}")
    _init_storage(home)
    return home, ctx


def get_environment_confirmation_info(env: str) -> tuple[str, bool]:
    """Return app name and whether the environment is a configured shared environment.
    Deploy and dev call it before their prompt, so it checks both names too."""
    app, config = _load_app_config(env)
    _check_names(app._name, env)  # noqa: SLF001
    _validate_environment(config, env)
    _PRELOADED_APP_CONFIGS[env] = (app, config)
    return app._name, env in config.environments  # noqa: SLF001


def _invalid_environment_message(env: str, username: str | None, environments: list[str]) -> str:
    personal_env_message = (
        f"Use your username '{username}' for a personal environment."
        if username
        else "Set your personal environment first or use a configured shared environment."
    )
    if environments:
        shared_env_message = (
            f"Configured shared environments: {', '.join(repr(name) for name in environments)}."
        )
    else:
        shared_env_message = (
            "No shared environments are configured. "
            "Set `environments=[...]` in `StelvioAppConfig(...)` "
            "to allow named shared environments."
        )
    return f"Invalid environment '{env}'. {personal_env_message} {shared_env_message}"


@dataclass(frozen=True)
class Unlocked:
    """What the next run goes on from."""

    app_name: str
    saved_from: str | None  # the folder whose kept state it saved to storage
    last_saved_at: str | None  # ISO time; None without a state
    # URNs AWS may hold unknown to the state -> id of the live one the state holds, if any
    being_created: dict[str, str | None]


def unlock(env: str, *, force: bool = False) -> Unlocked | None:
    """Save the state an interrupted run kept in its work folder, then release its lock.
    Returns None if there is no lock.

    Without the folder, or when its state can't be read, it stops: storage may lack resources
    that the kept state knows. `force` goes on from the state in storage."""
    home, ctx = _setup_app_home_storage(env)
    lock = _read_json(home, LOCK_KEY.format(app=ctx.name, env=env))
    if lock is None:
        # A folder may still be here, but newer runs may have changed the state since.
        return None

    # Resolved below the root, so that an id from storage can't lead out of `.stelvio`.
    workdir = get_dot_stelvio_dir() / Path("/", lock["update_id"]).resolve().name
    saved = _save_kept_state(home, ctx.name, env, workdir, lock, force=force)
    # Before the lock goes: if this read fails, the next `unlock` still names what to check.
    state = _read_json(home, STATE_KEY.format(app=ctx.name, env=env)) or {}

    update_key = UPDATE_KEY.format(app=ctx.name, env=env, update_id=lock["update_id"])
    update = _read_json(home, update_key)
    # A run that failed only at its unlock has completed its record.
    if update and not update["time_completed"]:
        update["time_completed"] = datetime.now(UTC).isoformat()
        update["errors"] = ["Unlocked - operation did not complete"]
        with tempfile.TemporaryDirectory() as tmpdir:
            update_path = Path(tmpdir) / "update.json"
            update_path.write_text(json.dumps(update))
            home.write_file(update_key, update_path)

    home.delete_file(LOCK_KEY.format(app=ctx.name, env=env))
    return Unlocked(
        app_name=ctx.name,
        saved_from=_relative(workdir) if saved else None,
        last_saved_at=last_saved_at(state),
        being_created=resources_being_created(state),
    )


def _save_kept_state(  # noqa: PLR0913
    home: Home, app: str, env: str, workdir: Path, lock: dict, *, force: bool
) -> bool:
    """Returns False when there is nothing to save, or nothing to read and `force` is set."""
    if not workdir.exists():
        if force:
            return False
        where = _where(lock) or " somewhere else"
        raise UnlockStoppedError(
            f"The state of '{env}' may be on another machine\n"
            f"  '{_typed_command(lock['command'])}' ran{where}, and its folder\n"
            f"  {_relative(workdir)} is not here.\n"
            f"  Run 'stlv unlock {env}' there. If that machine is gone: "
            f"stlv unlock {env} --force"
        )
    state_path = _state_path(workdir, app, env)
    if not state_path.exists():
        # A run makes this folder before it locks, so with it, the run stopped before it read
        # the state.
        if force or state_path.parent.exists():
            return False
        raise UnlockStoppedError(
            f"No state in {_relative(workdir)}: its hidden folder .pulumi is missing\n"
            f"  If you copied the folder here, copy it again with its hidden files.\n"
            f"  To go on from the last state saved to S3 instead: stlv unlock {env} --force"
        )
    try:
        json.loads(state_path.read_bytes())
    except ValueError as e:
        if force:
            return False
        raise UnlockStoppedError(
            f"The state kept in {_relative(workdir)} is not valid JSON: {e}\n"
            f"  To go on from the last state saved to S3 instead: stlv unlock {env} --force"
        ) from e
    try:
        home.write_file(STATE_KEY.format(app=app, env=env), state_path)
    except Exception as e:
        raise StateNotSavedError(
            f"Could not save the state of '{env}' to S3: {e}", env=env, folder=_relative(workdir)
        ) from e
    return True


def _read_json(home: Home, key: str) -> dict | None:
    with tempfile.TemporaryDirectory() as tmpdir:
        path = Path(tmpdir) / "file.json"
        return json.loads(path.read_bytes()) if home.read_file(key, path) else None


def _state_path(workdir: Path, app: str, env: str) -> Path:
    """Where Pulumi keeps the state in a work folder."""
    return workdir / ".pulumi" / "stacks" / app / f"{env}.json"


def _relative(workdir: Path) -> str:
    return str(workdir.relative_to(get_project_root()))


def _where(lock: dict) -> str:
    """Where the run that holds the lock works; a lock of an older CLI doesn't say."""
    return f" on {lock['machine']} in {lock['project_path']}" if "machine" in lock else ""


def _typed_command(lock_as: str) -> str:
    """The command as the user types it. Older CLIs show what the lock holds, so that stays."""
    typed = {"dev-mode": "dev", "state-remove": "state rm", "state-repair": "state repair"}
    return typed.get(lock_as, lock_as)


def _load_stlv_app(env: str, dev_mode: bool, *, check_names: bool = False) -> None:
    preloaded = _PRELOADED_APP_CONFIGS.pop(env, None)
    app, config = preloaded if preloaded is not None else _load_app_config(env)
    project_name = app._name  # noqa: SLF001

    # Context can change across sequential runs in long-lived processes.
    # Reset provider cache so region/profile/tags always match active context.
    ProviderStore.reset()
    _ContextStore.set(
        AppContext(
            name=project_name,
            env=env,
            aws=config.aws,
            dns=config.dns,
            tags=config.tags,
            home=config.home,
            customize=config.customize,
            dev_mode=dev_mode,
        )
    )
    if check_names:
        _check_names(project_name, env)
    _validate_environment(config, env)


def _load_app_config(env: str) -> tuple[StelvioApp, StelvioAppConfig]:
    logger.debug("CWD %s", Path.cwd())
    logger.debug("SYS PATH %s", sys.path)

    original_sys_path = list(sys.path)
    project_root = get_project_root()
    logger.debug("PROJECT ROOT: %s", project_root)
    if project_root not in sys.path:
        sys.path.insert(0, str(project_root))
    try:
        import_module("stlv_app")
    finally:
        sys.path = original_sys_path

    app = StelvioApp.get_instance()
    logger.debug("Getting project configuration for environment: %s", env)
    config = app._execute_user_config_func(env)  # noqa: SLF001
    return app, config


def _check_names(app_name: str, env: str) -> None:
    """Deploy, diff and dev only. Both names lead every AWS name, and one a service rejects
    fails mid-deploy, after other resources exist. Destroy, refresh and the state commands
    load a stack under any name, so one deployed before this rule can still be removed."""
    # The name is the stack: a renamed app or env deploys a new one and leaves the old one
    # running.
    destroy_first = " Destroy a deployed stack under this name before you rename it."
    # DocumentDB identifiers must start with a letter and reject `--` and a trailing `-` (the
    # prefix adds its own `-` after the name).
    if not re.fullmatch(r"[A-Za-z][A-Za-z0-9]*(-[A-Za-z0-9]+)*", app_name):
        raise StelvioValidationError(
            f"Invalid app name '{app_name}': use only letters, digits and single '-' "
            f"between them, starting with a letter.{destroy_first}"
        )
    if not re.fullmatch(r"[A-Za-z0-9]+(-[A-Za-z0-9]+)*", env):
        hint = (
            " Your personal environment is set in .stelvio/userenv. Destroy a deployed stack "
            "under it before you change it."
            if env == get_user_env()
            else destroy_first
        )
        raise StelvioValidationError(
            f"Invalid environment name '{env}': use only letters, digits and single '-' "
            f"between them.{hint}"
        )


def _validate_environment(config: StelvioAppConfig, env: str) -> None:
    username = get_user_env()
    if not config.is_valid_environment(env, username):
        raise StelvioValidationError(
            _invalid_environment_message(env, username, config.environments)
        )


def _create_stack(ctx: AppContext, passphrase: str, workdir: Path) -> Stack:
    stack_name = fully_qualified_stack_name("organization", ctx.name, ctx.env)
    logger.debug("Fully qualified stack name: %s", stack_name)
    backend = ProjectBackend(f"file://{workdir}")
    project_settings = ProjectSettings(name=ctx.name, runtime="python", backend=backend)
    logger.debug("Setting up workspace")
    env_vars = {
        "PULUMI_CONFIG_PASSPHRASE": passphrase,
        "AWS_REGION": ProviderStore.region(),
        # With it on in the user's shell, Pulumi writes `<env>.json.gz` and no state file we know.
        "PULUMI_SELF_MANAGED_STATE_GZIP": "false",
    }
    if profile := ctx.aws.profile:
        env_vars["AWS_PROFILE"] = profile
    opts = LocalWorkspaceOptions(
        pulumi_command=PulumiCommand(str(get_stelvio_config_dir()), VersionInfo(3, 170, 0)),
        env_vars=env_vars,
        project_settings=project_settings,
        # Raw Pulumi resources in @app.run use the default provider; this tags them like ours
        # and keeps them on it (a transform onto our provider would change each one in state).
        # A JSON string, not a dict: PyYAML writes a tag value like 1234e56 unquoted and
        # Pulumi's YAML 1.2 reads it back as a number.
        # TF_AWS_DEFAULT_TAGS_* env vars don't work: pulumi-aws reads tags from config only.
        stack_settings={
            stack_name: StackSettings(
                config={"aws:defaultTags": json.dumps({"tags": aws_default_tags(ctx)})}
            )
        },
        # pulumi_home if set is where pulumi installs plugins; otherwise it goes to ~/.pulumi
        pulumi_home=str(get_stelvio_config_dir() / ".pulumi"),
    )
    logger.debug("Creating stack")
    stack = create_or_select_stack(
        stack_name=stack_name,
        project_name=ctx.name,
        program=StelvioApp.get_instance()._get_pulumi_program_func(),  # noqa: SLF001
        opts=opts,
    )
    logger.debug("Successfully initialized stack")
    return stack


class CommandRun:
    def __init__(
        self,
        env: str,
        lock_as: str | None = None,
        *,
        state_only: bool = False,
        dev_mode: bool = False,
        check_names: bool = False,
    ) -> None:
        self.env = env
        self.dev_mode = dev_mode
        self._lock_as = lock_as
        self._state_only = state_only
        self._check_names = check_names
        self._locked = False
        # A lock of ours may be in storage. The folder stays with it: `stlv unlock` needs it here.
        self._maybe_locked = False
        self._home: Home | None = None
        self._app_name: str | None = None
        self._workdir: Path | None = None
        self._update_id: str | None = None
        self._stack: Stack | None = None
        self._push_thread: threading.Thread | None = None
        self._push_stop: threading.Event | None = None
        self._push_trigger: threading.Event | None = None
        self._last_pushed_hash: str | None = None
        self._had_state: bool = False
        # From when Pulumi starts until the last save works. The folder and the lock stay while
        # it is true.
        self._unsaved = False
        # Why the Pulumi operation failed: reported too if the run ends with unsaved state.
        self.operation_error: Exception | None = None
        self._ctrl_c_count = 0
        self._previous_ctrl_c_handler: Callable | int | None = None
        self._display: RichDeploymentHandler | None = None

    def __enter__(self) -> Self:
        # 1. Load app, 2. Create home, 3. Init storage
        self._home, ctx = _setup_app_home_storage(
            self.env, self.dev_mode, check_names=self._check_names
        )
        self._app_name = ctx.name

        # 4. Get or create passphrase
        passphrase = _get_or_create_passphrase(self._home, self._app_name, self.env)
        # 5. Generate update ID and create workdir
        self._update_id = _generate_update_id()
        self._workdir = get_dot_stelvio_dir() / self._update_id
        # With the folder of the state file: `unlock` takes a missing one for a broken copy.
        self._state_path.parent.mkdir(parents=True, exist_ok=True)
        # If anything fails after workdir creation, we need to clean up manually
        # because __exit__ only runs if __enter__ completes successfully
        try:
            # 6. Lock if needed
            if self._lock_as:
                self._lock()
            # 7. Pull state (save whether state existed on S3)
            self._had_state = self._pull()
            # 8. Create Pulumi stack (skip for state_only mode)
            if not self._state_only:
                self._stack = _create_stack(ctx, passphrase, self._workdir)
        except BaseException:  # Ctrl-C too: nothing changed yet, so the lock must not stay
            self._clean_up()
            raise
        return self

    def __exit__(self, exc_type: object, exc_val: BaseException | None, exc_tb: object) -> bool:
        if self._unsaved:
            if self._display:
                self._display.stop_display()
            if isinstance(exc_val, StateNotSavedError):
                return False
            # No `&& stlv deploy` in these two: a creation may be cut off, and `stlv unlock` names
            # what to check in AWS before the next deploy.
            command = _typed_command(self._lock_as)
            if isinstance(exc_val, KeyboardInterrupt):
                raise self._not_saved(
                    f"'{command}' was stopped before the state of '{self.env}' was saved to S3",
                    interrupted=True,
                ) from exc_val
            raise self._not_saved(
                f"'{command}' stopped before the state of '{self.env}' "
                f"was saved to S3: {type(exc_val).__name__}: {exc_val}"
            ) from exc_val
        self._clean_up()
        return False

    def _clean_up(self) -> None:
        """Unlock, then delete the work folder. When the unlock fails the folder stays, so that
        `stlv unlock` finds it."""
        self._unlock()
        if not self._maybe_locked and not os.environ.get("STLV_NO_CLEANUP"):
            shutil.rmtree(self._workdir)

    @property
    def stack(self) -> Stack:
        return self._stack

    @property
    def app_name(self) -> str:
        return self._app_name

    @property
    def has_deployed(self) -> bool:
        """True if state existed on S3 when pulled."""
        return self._had_state

    @property
    def interrupted(self) -> bool:
        """True if Ctrl-C was pressed while Pulumi ran."""
        return self._ctrl_c_count > 0

    def load_state(self) -> dict | None:
        """Load and return state data. Returns None if no state file."""
        if self._state_path.exists():
            return json.loads(self._state_path.read_text())
        return None

    def push_state(self, state: dict | None = None) -> None:
        """Push state to S3.

        Args:
            state: If provided, push this dict. Otherwise push existing Pulumi state file.
        """
        key = STATE_KEY.format(app=self._app_name, env=self.env)
        if state is not None:
            # Pulumi's file changes last: `stlv unlock` pushes that one, and must not apply a
            # change the user saw fail.
            changed_path = self._workdir / "changed_state.json"
            changed_path.write_text(json.dumps(state, indent=2))
            self._home.write_file(key, changed_path)
            changed_path.replace(self._state_path)
            return
        try:
            self._home.write_file(key, self._state_path)
        except Exception as e:
            raise self._not_saved(
                f"Could not save the state of '{self.env}' to S3: {e}",
                run_again=_typed_command(self._lock_as),
            ) from e
        self._unsaved = False

    def _not_saved(
        self,
        reason: str,
        *,
        run_again: str | None = None,
        interrupted: bool = False,
    ) -> StateNotSavedError:
        return StateNotSavedError(
            reason,
            run_again=run_again,
            env=self.env,
            folder=_relative(self._workdir),
            operation_error=str(self.operation_error) if self.operation_error else None,
            interrupted=interrupted,
        )

    def create_state_snapshot(self) -> None:
        """Create snapshot of current state."""
        key = SNAPSHOT_KEY.format(app=self._app_name, env=self.env, update_id=self._update_id)
        self._home.write_file(key, self._state_path)

    def delete_snapshots(self) -> None:
        """Delete all snapshots for this app/env."""
        prefix = f"snapshot/{self._app_name}/{self.env}/"
        self._home.delete_prefix(prefix)

    def start_partial_push(self, interval: float = 5.0) -> None:
        """Start background thread that pushes state periodically.

        Pushes immediately when trigger_push() is called (event-driven), or after
        `interval` seconds if no events. Uses hash-based change detection to skip
        redundant pushes. This prevents data loss during long deploys.

        Called right before Pulumi starts, so from here on the state counts as unsaved, and the
        first Ctrl-C no longer ends the run.
        """
        if self._push_thread is not None:
            return  # Already running

        self._previous_ctrl_c_handler = signal.getsignal(signal.SIGINT)
        # A script's `&` starts a command with Ctrl-C ignored: it is meant for something else.
        if self._previous_ctrl_c_handler != signal.SIG_IGN:
            signal.signal(signal.SIGINT, self._on_ctrl_c)
        self._unsaved = True

        self._push_stop = threading.Event()
        self._push_trigger = threading.Event()
        self._push_thread = threading.Thread(
            target=self._partial_push_loop, args=(interval,), daemon=True
        )
        self._push_thread.start()

    def trigger_push(self) -> None:
        """Signal background thread to push soon. Called when a resource completes."""
        if self._push_trigger:
            self._push_trigger.set()

    def _on_ctrl_c(self, _signum: int, _frame: "FrameType | None") -> None:
        """The first Ctrl-C lets the run save its state, the second ends it.

        It isn't passed on to Pulumi: in a terminal Pulumi gets it too, and stops hard when it
        counts two."""
        self._ctrl_c_count += 1
        if self._ctrl_c_count > 1:
            raise KeyboardInterrupt
        # stderr: stdout may be JSON.
        # With `2>&1 | tee log` Ctrl-C ends `tee` too, and the state must be saved all the same.
        with contextlib.suppress(OSError):
            sys.stderr.write(
                "Stopping: waiting for the resources in progress, then saving the state. "
                "Press Ctrl+C again to quit at once.\n"
            )
            sys.stderr.flush()

    def stop_partial_push(self) -> None:
        """Stop the partial push thread, and wait for a push in progress: it holds older state
        and must not land after the final one. From here on one Ctrl-C ends the run."""
        if self._push_stop:
            self._push_stop.set()
        if self._push_trigger:
            self._push_trigger.set()  # Wake thread so it can see stop signal
        try:
            # After a second Ctrl-C no final push follows.
            if self._push_thread and self._ctrl_c_count <= 1:
                self._push_thread.join()
        finally:
            self._push_thread = None
            signal.signal(signal.SIGINT, self._previous_ctrl_c_handler)

    def _partial_push_loop(self, interval: float) -> None:
        """Push state when triggered or after interval timeout."""
        while not self._push_stop.is_set():
            # Wait for trigger (event-driven) or timeout (timer fallback)
            triggered = self._push_trigger.wait(timeout=interval)

            if self._push_stop.is_set():
                break

            if triggered:
                self._push_trigger.clear()
                logger.debug("Partial push: triggered by event")
            else:
                logger.debug("Partial push: timer fired (no events for %.1fs)", interval)

            self._push_if_changed()

    def _push_if_changed(self) -> None:
        """Push state only if hash differs from last push.

        Safety measures:
        - Validates JSON before pushing (catches partial/corrupted reads)
        - Copies to temp file before upload (avoids race with Pulumi writes)
        - Catches all exceptions (partial push failure shouldn't crash deploy)
        - Uses hash to avoid redundant pushes
        """
        try:
            if not self._state_path.exists():
                return

            data = self._state_path.read_bytes()

            # Validate JSON before pushing - catches partial writes from Pulumi
            try:
                json.loads(data)
            except json.JSONDecodeError:
                logger.debug("State file not valid JSON yet - skipping partial push")
                return

            current_hash = hashlib.sha256(data).hexdigest()
            if current_hash != self._last_pushed_hash:
                logger.debug("Partial push: state changed, uploading")
                # Copy to temp file to avoid race with Pulumi modifying state mid-upload
                temp_path = self._workdir / "state_push_temp.json"
                temp_path.write_bytes(data)
                key = STATE_KEY.format(app=self._app_name, env=self.env)
                self._home.write_file(key, temp_path)
                self._last_pushed_hash = current_hash
        except Exception:
            # Partial push failure is non-fatal - log and continue
            logger.warning("Partial push failed", exc_info=True)

    def event_handler(
        self, *, display: "RichDeploymentHandler | None" = None
    ) -> "Callable[[EngineEvent], None]":
        """Create event handler for Pulumi operations.

        Forwards events to the display handler for UI updates. If partial push
        is active, also triggers push when resources complete.
        """
        self._display = display

        def handler(event: EngineEvent) -> None:
            if display:
                display.handle_event(event)
            if event.res_outputs_event or event.res_op_failed_event:
                self.trigger_push()

        return handler

    def _pull(self) -> bool:
        """Pull state from Home to workdir. Returns True if state existed."""
        key = STATE_KEY.format(app=self._app_name, env=self.env)
        return self._home.read_file(key, self._state_path)

    def _lock(self) -> None:
        """Acquire lock. Raises StateLocked if already locked."""
        key = LOCK_KEY.format(app=self._app_name, env=self.env)

        lock_info = {
            "created": datetime.now(UTC).isoformat(),
            "update_id": self._update_id,
            "command": self._lock_as,
            "run_id": os.environ.get("STLV_RUN_ID"),  # CI integration
            "machine": socket.gethostname(),
            "project_path": str(get_project_root()),
        }
        lock_path = self._workdir / "lock.json"
        lock_path.write_text(json.dumps(lock_info))
        try:
            holder = self._write_lock(key, lock_path)
        except BaseException:
            # The write may have reached storage before it failed or Ctrl-C came. This check can
            # fail too.
            self._maybe_locked = True
            written = self._read_lock()
            self._maybe_locked = False
            self._locked = written is not None and written["update_id"] == self._update_id
            raise
        if holder:
            raise StateLockedError(
                command=_typed_command(holder["command"]),
                created=holder["created"],
                update_id=holder["update_id"],
                env=self.env,
                where=_where(holder),
            )
        self._locked = True

        # Create update record (audit trail)
        self._create_update()

    def _write_lock(self, key: str, lock_path: Path) -> dict | None:
        """Write our lock if there is none. Returns the lock of the run that holds it instead."""
        while not self._home.create_file(key, lock_path):
            # No lock any more: it was released since, so try again.
            if existing := self._read_lock():
                # Ours: the client resent the request after the first one had landed.
                return None if existing["update_id"] == self._update_id else existing
        return None

    def _read_lock(self) -> dict | None:
        return _read_json(self._home, LOCK_KEY.format(app=self._app_name, env=self.env))

    def _create_update(self) -> None:
        """Create update record when operation starts."""
        update_info = {
            "id": self._update_id,
            "command": self._lock_as,
            "run_id": os.environ.get("STLV_RUN_ID"),  # CI integration
            "time_started": datetime.now(UTC).isoformat(),
            "time_completed": None,
            "errors": None,
        }
        update_path = self._workdir / "update.json"
        update_path.write_text(json.dumps(update_info))
        key = UPDATE_KEY.format(app=self._app_name, env=self.env, update_id=self._update_id)
        self._home.write_file(key, update_path)

    def complete_update(self, *, errors: list[str] | None = None) -> None:
        """Mark update as completed (call at end of successful operation)."""
        if not self._locked:
            return

        # Read current update record
        key = UPDATE_KEY.format(app=self._app_name, env=self.env, update_id=self._update_id)
        update_path = self._workdir / "update.json"
        self._home.read_file(key, update_path)
        update_info = json.loads(update_path.read_text())

        # Update with completion info
        update_info["time_completed"] = datetime.now(UTC).isoformat()
        update_info["errors"] = errors

        update_path.write_text(json.dumps(update_info))
        self._home.write_file(key, update_path)

    def _unlock(self) -> None:
        """Release lock."""
        if self._locked:
            key = LOCK_KEY.format(app=self._app_name, env=self.env)
            self._home.delete_file(key)
            self._locked = False

    @property
    def _state_path(self) -> Path:
        return _state_path(self._workdir, self._app_name, self.env)

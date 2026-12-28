"""The two outside systems of a `stlv` run, in memory: the state storage and Pulumi."""

import itertools
import json
import os
import threading
import time
from collections.abc import Callable, Iterable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from types import SimpleNamespace
from typing import Literal

from pulumi.automation import LocalWorkspaceOptions, OpType
from pulumi.automation.events import (
    EngineEvent,
    ResOpFailedEvent,
    ResOutputsEvent,
    StepEventMetadata,
    StepEventStateMetadata,
    SummaryEvent,
)

_TYPE = "aws:sqs/queue:Queue"


def _urn(name: str) -> str:
    return f"urn:pulumi:dev::shop::{_TYPE}::{name}"


def state_json(*names: str, creating: Iterable[str] = (), saved_at: str | None = None) -> str:
    """A state file as Pulumi writes it, holding one queue per name, and an unfinished creation
    per name in `creating`."""
    stack = {
        "urn": "urn:pulumi:dev::shop::pulumi:pulumi:Stack::shop-dev",
        "type": "pulumi:pulumi:Stack",
    }
    queues = [
        {"urn": _urn(name), "type": _TYPE, "id": name, "parent": stack["urn"]} for name in names
    ]
    latest: dict = {"resources": [stack, *queues]}
    if creating:
        latest["pending_operations"] = [
            {"type": "creating", "resource": {"urn": _urn(name), "type": _TYPE}}
            for name in creating
        ]
    if saved_at:
        latest["manifest"] = {"time": saved_at}
    return json.dumps({"version": 3, "checkpoint": {"latest": latest}})


def resource_names(state: str | bytes) -> list[str]:
    resources = json.loads(state)["checkpoint"]["latest"]["resources"]
    return [r["urn"].split("::")[-1] for r in resources if r["type"] != "pulumi:pulumi:Stack"]


@dataclass(frozen=True)
class _Failure:
    operation: str
    prefix: str
    error: BaseException
    once: bool
    after: bool

    def matches(self, operation: str, key: str) -> bool:
        return self.operation == operation and key.startswith(self.prefix)


class FakeHome:
    """A `Home` that outlives a run, as the bucket and the parameters do."""

    def __init__(self) -> None:
        self.params: dict[str, str] = {}
        self.files: dict[str, bytes] = {}
        self.storage: str | None = None
        self.uploads: list[tuple[str, bytes]] = []
        self.failed_uploads: list[str] = []
        self._failures: list[_Failure] = []
        self._next_write_takes = 0.0
        self.slow_write_started = False
        self._before: dict[tuple[str, str], Callable[[], None]] = {}
        self._changed = threading.Condition()

    def fail(
        self,
        operation: Literal["read", "write", "delete"],
        prefix: str,
        error: BaseException,
        *,
        once: bool = False,
        after: bool = False,
    ) -> None:
        """Raise `error` for keys under `prefix`; with `after`, once storage has done the work."""
        self._failures.append(_Failure(operation, prefix, error, once, after))

    def just_before(
        self, operation: Literal["read", "write"], key: str, action: Callable[[], None]
    ) -> None:
        """Run `action` once, between the run's last step and this one: another machine's move."""
        self._before[operation, key] = action

    def slow_down_next_write(self, seconds: float) -> None:
        self._next_write_takes = seconds

    @contextmanager
    def _operation(self, operation: str, key: str) -> Iterator[None]:
        self._before.pop((operation, key), lambda: None)()
        with self._changed:
            found = [f for f in self._failures if f.matches(operation, key)]
            if found and found[0].once:
                self._failures.remove(found[0])
            try:
                if found and not found[0].after:
                    if operation == "write":
                        self.failed_uploads.append(key)
                    raise found[0].error
                yield
                if found:
                    raise found[0].error
            finally:
                self._changed.notify_all()

    def wait_until(self, condition: Callable[[], bool], *, timeout: float = 4) -> None:
        """Block until an upload makes `condition` true. The default limit is below the 5 s timer
        of the background save, so only a save that an event started counts."""
        with self._changed:
            assert self._changed.wait_for(condition, timeout=timeout), (
                f"never happened; uploads so far: {[key for key, _ in self.uploads]}"
            )

    def read_param(self, name: str) -> str | None:
        return self.params.get(name)

    def write_param(self, name: str, value: str) -> None:
        self.params[name] = value

    def create_secret_param(self, name: str, value: str, description: str) -> bool:
        with self._operation("write", name):
            if name in self.params:
                return False
            self.params[name] = value
            return True

    def init_storage(self, name: str | None = None) -> str:
        self.storage = name or "created-bucket"
        return self.storage

    def read_file(self, key: str, local_path: Path) -> bool:
        with self._operation("read", key):
            if key not in self.files:
                return False
            local_path.parent.mkdir(parents=True, exist_ok=True)
            local_path.write_bytes(self.files[key])
            return True

    def write_file(self, key: str, local_path: Path) -> None:
        # Pulumi may still write the file, so what counts is its content when the upload reads it.
        self._before.pop(("write", key), lambda: None)()
        data = local_path.read_bytes()
        seconds, self._next_write_takes = self._next_write_takes, 0.0
        if seconds:
            with self._changed:
                self.slow_write_started = True
                self._changed.notify_all()
            time.sleep(seconds)
        with self._operation("write", key):
            self.files[key] = data
            self.uploads.append((key, data))

    def create_file(self, key: str, local_path: Path) -> bool:
        with self._operation("write", key):
            if key in self.files:
                return False
            self.files[key] = local_path.read_bytes()
            self.uploads.append((key, self.files[key]))
            return True

    def delete_file(self, key: str) -> None:
        with self._operation("delete", key):
            self.files.pop(key, None)

    def delete_prefix(self, prefix: str) -> None:
        for key in [key for key in self.files if key.startswith(prefix)]:
            del self.files[key]


class FakeStack:
    """A Pulumi stack on the file backend, whose operations run the script of the test."""

    def __init__(self, state_file: Path, script: "Callable[[FakeStack], None]") -> None:
        self.state_file = state_file
        self._script = script
        self._on_event: Callable[[EngineEvent], None] | None = None
        self._sequence = itertools.count(1)
        if not state_file.exists():
            state_file.parent.mkdir(parents=True, exist_ok=True)
            state_file.write_text(state_json())

    @property
    def work_folder(self) -> Path:
        return self.state_file.parents[3]

    @property
    def resources(self) -> list[str]:
        return resource_names(self.state_file.read_text())

    def save(self, *names: str, creating: Iterable[str] = (), saved_at: str | None = None) -> None:
        """Write the state file, as Pulumi does while it works."""
        self.state_file.write_text(state_json(*names, creating=creating, saved_at=saved_at))

    def finish(self, name: str) -> None:
        """Send the event of a finished resource."""
        state = StepEventStateMetadata(
            type=_TYPE, urn=_urn(name), id=name, parent="", provider="", inputs={}, outputs={}
        )
        metadata = StepEventMetadata(
            op=OpType.CREATE, urn=_urn(name), type=_TYPE, provider="", new=state
        )
        event = ResOutputsEvent(metadata=metadata)
        self._on_event(EngineEvent(next(self._sequence), 1000, res_outputs_event=event))

    def fail(self, name: str) -> None:
        """Send the event of a resource that could not be created."""
        metadata = StepEventMetadata(op=OpType.CREATE, urn=_urn(name), type=_TYPE, provider="")
        event = ResOpFailedEvent(metadata=metadata, status=1, steps=1)
        self._on_event(EngineEvent(next(self._sequence), 1000, res_op_failed_event=event))

    def summarize(self) -> None:
        """Send the event that ends an operation."""
        summary = SummaryEvent(
            maybe_corrupt=False, duration_seconds=1, resource_changes={}, policy_packs={}
        )
        self._on_event(EngineEvent(next(self._sequence), 1000, summary_event=summary))

    def _run(self, on_event: Callable[[EngineEvent], None]) -> None:
        self._on_event = on_event
        self._script(self)

    up = refresh = destroy = preview = _run

    def outputs(self) -> dict:
        return {}

    def export_stack(self) -> SimpleNamespace:
        latest = json.loads(self.state_file.read_text())["checkpoint"]["latest"]
        return SimpleNamespace(deployment=latest)


class FakePulumi:
    """Pulumi's `create_or_select_stack`. A test sets `script`, what the next operation does."""

    def __init__(self) -> None:
        self.script: Callable[[FakeStack], None] = lambda _stack: None
        self.passphrases: list[str] = []

    def create_or_select_stack(
        self, *, stack_name: str, project_name: str, opts: LocalWorkspaceOptions, **_: object
    ) -> FakeStack:
        self.passphrases.append(opts.env_vars["PULUMI_CONFIG_PASSPHRASE"])
        workdir = Path(opts.project_settings.backend.url.removeprefix("file://"))
        env = stack_name.split("/")[-1]
        state_file = workdir / ".pulumi" / "stacks" / project_name / f"{env}.json"
        if (os.environ | opts.env_vars).get("PULUMI_SELF_MANAGED_STATE_GZIP") == "true":
            state_file = state_file.with_suffix(".json.gz")
        return FakeStack(state_file, lambda stack: self.script(stack))


def keys(files: Iterable[str], prefix: str) -> list[str]:
    return sorted(key for key in files if key.startswith(prefix))

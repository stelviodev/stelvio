"""The two outside systems of a `stlv` run, in memory: the state storage and Pulumi."""

import itertools
import json
import threading
from collections.abc import Callable, Iterable
from pathlib import Path
from types import SimpleNamespace

from pulumi.automation import LocalWorkspaceOptions, OpType
from pulumi.automation.events import (
    EngineEvent,
    ResOutputsEvent,
    StepEventMetadata,
    StepEventStateMetadata,
)

_TYPE = "aws:sqs/queue:Queue"


def _urn(name: str) -> str:
    return f"urn:pulumi:dev::shop::{_TYPE}::{name}"


def state_json(*names: str) -> str:
    """A state file as Pulumi writes it, holding one queue per name."""
    stack = {
        "urn": "urn:pulumi:dev::shop::pulumi:pulumi:Stack::shop-dev",
        "type": "pulumi:pulumi:Stack",
    }
    queues = [
        {"urn": _urn(name), "type": _TYPE, "id": name, "parent": stack["urn"]} for name in names
    ]
    return json.dumps({"version": 3, "checkpoint": {"latest": {"resources": [stack, *queues]}}})


def resource_names(state: str | bytes) -> list[str]:
    resources = json.loads(state)["checkpoint"]["latest"]["resources"]
    return [r["urn"].split("::")[-1] for r in resources if r["type"] != "pulumi:pulumi:Stack"]


class FakeHome:
    """A `Home` that outlives a run, as the bucket and the parameters do."""

    def __init__(self) -> None:
        self.params: dict[str, str] = {}
        self.files: dict[str, bytes] = {}
        self.storage: str | None = None
        self.uploads: list[tuple[str, bytes]] = []
        self.failed_uploads: list[str] = []
        self._failures: list[tuple[str, Exception]] = []
        self._next_failures: list[tuple[str, Exception]] = []
        self._changed = threading.Condition()

    def fail_writes(self, prefix: str, error: Exception) -> None:
        self._failures.append((prefix, error))

    def fail_next_write(self, prefix: str, error: Exception) -> None:
        self._next_failures.append((prefix, error))

    def wait_until(self, condition: Callable[[], bool]) -> None:
        """Block until an upload makes `condition` true. The limit is below the 5 s timer of the
        background save, so only a save that an event started counts."""
        with self._changed:
            assert self._changed.wait_for(condition, timeout=4), (
                f"never happened; uploads so far: {[key for key, _ in self.uploads]}"
            )

    def read_param(self, name: str) -> str | None:
        return self.params.get(name)

    def write_param(
        self, name: str, value: str, description: str = "", *, secure: bool = False
    ) -> None:
        self.params[name] = value

    def init_storage(self, name: str | None = None) -> str:
        self.storage = name or "created-bucket"
        return self.storage

    def read_file(self, key: str, local_path: Path) -> bool:
        if key not in self.files:
            return False
        local_path.parent.mkdir(parents=True, exist_ok=True)
        local_path.write_bytes(self.files[key])
        return True

    def write_file(self, key: str, local_path: Path) -> None:
        with self._changed:
            try:
                for failure in [*self._next_failures, *self._failures]:
                    prefix, error = failure
                    if key.startswith(prefix):
                        if failure in self._next_failures:
                            self._next_failures.remove(failure)
                        self.failed_uploads.append(key)
                        raise error
                self.files[key] = local_path.read_bytes()
                self.uploads.append((key, self.files[key]))
            finally:
                self._changed.notify_all()

    def delete_file(self, key: str) -> None:
        self.files.pop(key, None)

    def file_exists(self, key: str) -> bool:
        return key in self.files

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
            state_file.parent.mkdir(parents=True)
            state_file.write_text(state_json())

    @property
    def work_folder(self) -> Path:
        return self.state_file.parents[3]

    @property
    def resources(self) -> list[str]:
        return resource_names(self.state_file.read_text())

    def save(self, *names: str) -> None:
        """Write the state file, as Pulumi does while it works."""
        self.state_file.write_text(state_json(*names))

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
        return FakeStack(state_file, lambda stack: self.script(stack))


def keys(files: Iterable[str], prefix: str) -> list[str]:
    return sorted(key for key in files if key.startswith(prefix))

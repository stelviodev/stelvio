"""Files an app loads itself: `StelvioApp(modules=...)` and imports inside `@app.run`."""

import re
import sys
from pathlib import Path

import pulumi
from pytest import fixture, mark, raises

from stelvio.app import StelvioApp
from stelvio.command_run import _load_app_config
from stelvio.exceptions import StelvioValidationError
from stelvio.project import get_project_root
from tests.aws.pulumi_mocks import TP, R


@fixture
def project(monkeypatch, tmp_path):
    # A folder named `build` above the project must not count as one inside it
    root = tmp_path / "build"
    root.mkdir()
    monkeypatch.chdir(root)
    get_project_root.cache_clear()
    yield root
    for name in list(sys.modules):
        if name.partition(".")[0] in {"stlv_app", "infra", "services", "settings"}:
            del sys.modules[name]
    StelvioApp._StelvioApp__instance = None  # type: ignore[attr-defined]
    get_project_root.cache_clear()


def _write(project: Path, files: dict[str, str]) -> None:
    for name, text in files.items():
        path = project / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text)


def _queue(name: str) -> str:
    return f"from stelvio.aws.queue import Queue\nQueue('{name}')\n"


@pulumi.runtime.test
def _run_program():
    # Below CommandRun: that needs an AWS home and the Pulumi CLI
    app, _ = _load_app_config("test")
    app._get_pulumi_program_func()()


@mark.parametrize(
    ("modules", "queues"),
    [
        (["infra/**/*.py"], ["package", "tables", "users"]),
        (["infra/*.py"], ["package", "tables"]),
        (["infra/*"], ["package", "tables"]),
        (["infra/tables.py"], ["package", "tables"]),
        (["services/*/infra/*.py"], ["orders"]),
        (["**/*.py"], ["orders", "package", "tables", "users"]),
        (["infra.storage.users"], ["package", "users"]),
        (["infra"], ["package"]),
        (
            ["infra.tables", "services/*/infra/*.py", "infra.storage.users"],
            ["orders", "package", "tables", "users"],
        ),
    ],
    ids=str,
)
def test_modules_deploys_what_the_named_files_create(pulumi_mocks, project, modules, queues):
    _write(
        project,
        {
            "stlv_app.py": (
                "from stelvio.app import StelvioApp\n"
                f"app = StelvioApp('shop', modules={modules})\n"
                "app.run(lambda: None)\n"
            ),
            "__init__.py": "",
            "__main__.py": _queue("entry-point"),
            "infra/__init__.py": _queue("package"),
            "infra/tables.py": _queue("tables"),
            "infra/regions.json": "{}",
            "infra/storage/users.py": _queue("users"),
            "infra/not-a-module.py": _queue("not-a-module"),
            "services/orders/infra/queues.py": _queue("orders"),
            "build/infra/tables.py": _queue("build-copy"),
            "dist/infra/tables.py": _queue("dist-copy"),
            "node_modules/infra/tables.py": _queue("node-modules-copy"),
            ".hidden/infra/tables.py": _queue("hidden-copy"),
        },
    )

    _run_program()

    assert sorted(q.name for q in pulumi_mocks.created(R.QUEUE)) == [TP + q for q in queues]


# The second one matches a file, but no import can name it.
@mark.parametrize("pattern", ["infrastructure/**/*.py", "infra/user-*.py"])
def test_modules_pattern_that_loads_nothing_raises(pulumi_mocks, project, pattern):
    _write(
        project,
        {
            "stlv_app.py": (
                "from stelvio.app import StelvioApp\n"
                f"app = StelvioApp('shop', modules=['{pattern}'])\n"
                "app.run(lambda: None)\n"
            ),
            "infra/user-tables.py": _queue("users"),
        },
    )

    with raises(StelvioValidationError, match=re.escape(f"'{pattern}' matches no Python module")):
        _run_program()


def test_modules_absolute_pattern_raises(pulumi_mocks, project):
    _write(
        project,
        {
            "stlv_app.py": (
                "from stelvio.app import StelvioApp\n"
                "app = StelvioApp('shop', modules=['/infra/*.py'])\n"
                "app.run(lambda: None)\n"
            ),
        },
    )

    with raises(StelvioValidationError, match=re.escape("Invalid modules pattern '/infra/*.py'")):
        _run_program()


def test_modules_file_named_like_an_imported_python_module_raises(pulumi_mocks, project):
    _write(
        project,
        {
            "stlv_app.py": (
                "from stelvio.app import StelvioApp\n"
                "app = StelvioApp('shop', modules=['*.py'])\n"
                "app.run(lambda: None)\n"
            ),
            "queue.py": _queue("orders"),
        },
    )

    with raises(StelvioValidationError, match=r"queue\.py, but importing 'queue' gives"):
        _run_program()


def test_config_function_can_import_project_files(project):
    _write(
        project,
        {
            "stlv_app.py": (
                "from stelvio.app import StelvioApp\n"
                "app = StelvioApp('shop')\n"
                "@app.config\n"
                "def config(env):\n"
                "    from settings import CONFIG\n"
                "    return CONFIG\n"
            ),
            "settings.py": (
                "from stelvio.config import StelvioAppConfig\n"
                "CONFIG = StelvioAppConfig(environments=['prod'])\n"
            ),
        },
    )

    _, config = _load_app_config("prod")

    assert config.environments == ["prod"]


def test_run_function_can_import_project_files(pulumi_mocks, project):
    _write(
        project,
        {
            "stlv_app.py": (
                "from stelvio.app import StelvioApp\n"
                "app = StelvioApp('shop')\n"
                "@app.run\n"
                "def run():\n"
                "    from infra import tables\n"
            ),
            "infra/tables.py": _queue("tables"),
        },
    )

    _run_program()

    assert [q.name for q in pulumi_mocks.created(R.QUEUE)] == [TP + "tables"]
    # Left there, a dev mode handler could import project files its Lambda doesn't have.
    assert str(project) not in sys.path

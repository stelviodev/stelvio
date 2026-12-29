import logging
from collections.abc import Callable
from importlib import import_module
from pathlib import Path
from typing import Any, ClassVar, final

from stelvio.component import Component, ComponentRegistry
from stelvio.config import StelvioAppConfig
from stelvio.exceptions import StelvioValidationError
from stelvio.link import LinkConfig

from .project import get_project_root, project_root_on_sys_path

logger = logging.getLogger(__name__)


type StelvioConfigFn = Callable[[str], StelvioAppConfig]


@final
class StelvioApp:
    __instance: ClassVar["StelvioApp | None"] = None

    def __init__(
        self,
        name: str,
        modules: list[str] | None = None,
        link_configs: dict[type[Component], Callable[[Any], LinkConfig]] | None = None,
    ):
        if StelvioApp.__instance is not None:
            raise RuntimeError("StelvioApp has already been instantiated.")
        self._name = name
        self._modules = modules or []
        self._config_func = None
        self._run_func = None
        self._app_config: StelvioAppConfig | None = None
        if link_configs:
            for component_type, fn in link_configs.items():
                self.set_user_link_for(component_type, fn)
        if StelvioApp.__instance:
            raise RuntimeError("StelvioApp instance already exists. Only one is allowed.")
        StelvioApp.__instance = self

    @classmethod
    def get_instance(cls) -> "StelvioApp":
        if cls.__instance is None:
            raise RuntimeError(
                "StelvioApp has not been instantiated. Ensure 'app = StelvioApp(...)' is called "
                "in your stlv_app.py."
            )
        return cls.__instance

    def config(self, func: StelvioConfigFn) -> StelvioConfigFn:
        if self._config_func:
            raise RuntimeError("Config function already registered.")
        self._config_func = func
        logger.debug("Config function '%s' registered for app '%s'.", func.__name__, self._name)
        return func

    def run(self, func: Callable[[], None]) -> Callable[[], None]:
        if self._run_func:
            raise RuntimeError("Run function already registered.")
        self._run_func = func
        logger.debug("Run function '%s' registered for app '%s'.", func.__name__, self._name)
        return func

    def _execute_user_config_func(self, env: str) -> StelvioAppConfig:
        if not self._config_func:
            self._app_config = StelvioAppConfig()
            return self._app_config
        self._app_config = self._config_func(env)
        if self._app_config is None or not isinstance(self._app_config, StelvioAppConfig):
            raise ValueError("@app.config function must return an instance of StelvioAppConfig.")
        return self._app_config

    def _get_pulumi_program_func(self) -> Callable[[], None]:
        if not self._run_func:
            raise RuntimeError("No @StelvioApp.run function defined.")

        def run() -> None:
            with project_root_on_sys_path():
                self._run_func()
                self.drive()

        return run

    @staticmethod
    def set_user_link_for[T: Component](
        component_type: type[T], func: Callable[[T], LinkConfig]
    ) -> None:
        """Register a user-defined link creator that overrides defaults"""
        ComponentRegistry.register_user_link_creator(component_type, func)

    def drive(self) -> None:
        if self._modules:
            self._load_modules(self._modules)
        # Brm brm, vroooom through those infrastructure deployments
        # like an Alfa Romeo through those Stelvio hairpins
        for i in ComponentRegistry.all_instances():
            _ = i.resources

    def _load_modules(self, modules: list[str]) -> None:
        for pattern in modules:
            if not any(c in pattern for c in "/*?[]"):
                import_module(pattern)
                continue

            files = _glob_module_files(pattern)
            if not files:
                raise StelvioValidationError(
                    f"modules pattern '{pattern}' matches no Python module in "
                    f"{get_project_root()}. A pattern starts at the project root, for example "
                    "'infra/**/*.py', and each folder and file name it matches must be a valid "
                    "Python name. Stelvio skips build, dist, node_modules and hidden folders."
                )
            for name, file in files.items():
                module = import_module(name)
                loaded = getattr(module, "__file__", None) or "a built-in module"
                # `queue.py` at the root: Python returns its own, already imported `queue`
                if Path(loaded).resolve() != file.resolve():
                    raise StelvioValidationError(
                        f"modules pattern '{pattern}' matches {file}, but importing '{name}' "
                        f"gives {loaded}. Rename the file."
                    )


def _glob_module_files(pattern: str) -> dict[str, Path]:
    # `__main__.py` is a program's entry point, and the name `__main__` is the running `stlv`
    exclude = {"__pycache__", "build", "dist", "node_modules", "__main__.py"}
    root = get_project_root()
    try:
        matches = sorted(root.glob(pattern))
    except (ValueError, NotImplementedError) as e:
        raise StelvioValidationError(
            f"Invalid modules pattern '{pattern}': {e}. A pattern is relative to the project "
            "root, for example 'infra/**/*.py'."
        ) from e
    files = {}
    for file in matches:
        path = file.relative_to(root)
        if path.suffix != ".py" or exclude.intersection(path.parts):
            continue
        # `infra.__init__` would run the package's file a second time, after `infra`
        parts = path.parent.parts if path.name == "__init__.py" else path.with_suffix("").parts
        if parts and all(part.isidentifier() for part in parts):
            files[".".join(parts)] = file
    return files

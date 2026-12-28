class StelvioProjectError(Exception):
    """Raised when no Stelvio project is found in the current or parent directories."""


class StelvioValidationError(Exception):
    """Raised for user-correctable Stelvio configuration or environment errors."""


class StateLockedError(Exception):
    """Raised when trying to acquire a lock on state that's already locked."""

    def __init__(self, command: str, created: str, update_id: str, env: str, where: str = ""):
        self.command = command
        self.created = created
        self.update_id = update_id
        self.env = env
        # " on <machine> in <project folder>"; empty for a lock of an older CLI.
        self.where = where
        super().__init__(
            f"Environment '{env}' is locked by '{command}' since {created}{where}. "
            f"If it is no longer running, run 'stlv unlock {env}' in the project folder "
            "it ran in."
        )


class UnlockStoppedError(Exception):
    """Raised when an unlock would lose state that an interrupted run kept."""


class StateNotSavedError(Exception):
    """Raised when a run ends while the newest state is only in its work folder. The folder and
    the lock stay: AWS may hold resources that the state in S3 does not know."""

    def __init__(  # noqa: PLR0913
        self,
        reason: str,
        *,
        env: str,
        folder: str,
        command: str | None = None,
        operation_error: str | None = None,
        interrupted: bool = False,
    ):
        # The run's own failure, so that machine output can report both.
        self.operation_error = operation_error
        run_again = f" && stlv {command} {env}" if command else ""
        next_step = "Next," if interrupted else "Fix the cause, then"
        super().__init__(
            f"{reason}\n"
            f"  It is kept in {folder}, and '{env}' stays locked.\n"
            f"  {next_step} on this machine: stlv unlock {env}{run_again}"
        )

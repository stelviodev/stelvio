class StelvioProjectError(Exception):
    """Raised when no Stelvio project is found in the current or parent directories."""


class StelvioValidationError(Exception):
    """Raised for user-correctable Stelvio configuration or environment errors."""


class StateLockedError(Exception):
    """Raised when trying to acquire a lock on state that's already locked."""

    def __init__(self, command: str, created: str, update_id: str, env: str):
        self.command = command
        self.created = created
        self.update_id = update_id
        self.env = env
        super().__init__(
            f"Environment locked by '{command}' since {created}. "
            f"Run 'stlv unlock {env}' to force unlock."
        )


class StateNotSavedError(Exception):
    """Raised when a run ends while the newest state is only in its work folder. The folder and
    the lock stay: AWS may hold resources that the state in S3 does not know."""

    def __init__(
        self, reason: str, *, command: str, env: str, folder: str, operation_error: str | None
    ):
        # The run's own failure, so that machine output can report both.
        self.operation_error = operation_error
        super().__init__(
            f"{reason}\n"
            f"  It is kept in {folder}, and '{env}' stays locked.\n"
            f"  Fix the cause, then on this machine: "
            f"stlv unlock {env} && stlv {command} {env}"
        )

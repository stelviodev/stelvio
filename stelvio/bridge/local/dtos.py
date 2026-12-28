from dataclasses import dataclass
from typing import final


@final
@dataclass(frozen=True)
class BridgeInvocationResult:
    success_result: object  # what the handler returned, as JSON data; None is a result too
    # None means success. SystemExit from a handler is reported, not obeyed
    error_result: BaseException | None
    request_path: str
    request_method: str
    process_time_local: float
    status_code: int  # -1 when the handler returned none
    handler_name: str | None = None

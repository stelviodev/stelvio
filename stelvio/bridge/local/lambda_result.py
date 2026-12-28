"""What a deployed Lambda answers for a handler's result, for `stlv dev`.

Stands in for awslambdaric's marshaller, for the reason in `lambda_context.py`.
"""

import json
import math
from decimal import Decimal

# Past this Python refuses to write an int (`sys.get_int_max_str_digits()`), and `int()` of a
# Decimal like 1e10000000 blocks for minutes
_MAX_INT_DIGITS = 4300

# Lambda's own errorType for a result it can't write as JSON; the caller sees this name
_MarshalError = type("Runtime.MarshalError", (Exception,), {})


def as_lambda_json(returned: object) -> object:
    """What the caller of a deployed Lambda gets for this handler result, as JSON data."""
    try:
        # Lambda sends bytes on as they are. Dev can send JSON only, so they must hold JSON
        text = returned.decode() if isinstance(returned, bytes) else json.dumps(_plain(returned))
        return json.loads(text)
    except Exception as e:
        limit = (
            "dev mode can return bytes only when they hold JSON: "
            if isinstance(returned, bytes)
            else ""
        )
        raise _MarshalError(f"Unable to marshal response: {limit}{e}") from e


def _plain(value: object, parents: tuple[int, ...] = ()) -> object:
    """`value` with what Lambda's encoder writes and `json` doesn't, or writes differently,
    replaced: bytes, Decimals and what has an `_asdict()`, such as a namedtuple."""
    if isinstance(value, bytes):
        return value.decode()
    if isinstance(value, Decimal):
        return _number(value)
    is_record = callable(getattr(value, "_asdict", None))
    if not is_record and not isinstance(value, dict | list | tuple):
        return value
    if id(value) in parents:
        raise ValueError("Circular reference detected")
    parents = (*parents, id(value))
    if is_record:
        value = value._asdict()
    if isinstance(value, dict):
        return {
            key.decode() if isinstance(key, bytes) else key: _plain(item, parents)
            for key, item in value.items()
        }
    return [_plain(item, parents) for item in value]


def _number(value: Decimal) -> int | float:
    if value.is_nan():
        return math.nan
    # shortcut: a fraction keeps 17 digits and a number past 1e4300 becomes Infinity, Lambda
    # keeps all digits; needs a raw-JSON encoder
    if not value.is_finite() or value.adjusted() >= _MAX_INT_DIGITS:
        return float(value)
    return int(value) if value == value.to_integral_value() else float(value)

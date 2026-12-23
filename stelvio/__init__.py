# Must come before anything that imports pulumi
import stelvio._suppress_grpc  # noqa: F401  # isort: skip

from typing import Any

from pulumi import Input, export

from stelvio.context import context


def export_output(key: str, value: Input[Any]) -> None:
    """Export a value as a Pulumi stack output.

    Use this in your ``stlv_app.py`` to expose values after deploy::

        from stelvio import export_output

        api = RestApi("my-api")
        export_output("api_url", api.url)
    """
    export(key, value)


__all__ = ["context", "export_output"]

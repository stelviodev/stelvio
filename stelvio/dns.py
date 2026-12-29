from dataclasses import dataclass
from typing import TYPE_CHECKING, Any, Protocol, final

from pulumi import Input, Resource, ResourceOptions

from stelvio.context import context

if TYPE_CHECKING:
    from stelvio.component import Component


class DnsProviderNotConfiguredError(AttributeError):
    """Raised when DNS provider is not configured in the context."""


def require_dns_provider(domain: str, owner: "Component[Any, Any]") -> None:
    """Raise when the app has no DNS provider to put `domain` on.

    Called from `__init__`: once resources are created, components defined earlier may
    already be deploying.
    """
    if context().dns is None:
        raise DnsProviderNotConfiguredError(
            f"{type(owner).__name__} '{owner.name}' uses the domain '{domain}', but the app has "
            "no DNS provider. Set one in StelvioAppConfig, for example "
            "dns=Route53Dns(zone_id='...')."
        )


@final
@dataclass(frozen=True)
class Record:
    pulumi_resource: Resource
    name: Input[str]


class Dns(Protocol):
    def create_record(  # noqa: PLR0913
        self,
        resource_name: str,
        name: Input[str],
        record_type: Input[str],
        value: Input[str],
        ttl: int = 1,
        *,
        opts: ResourceOptions | None = None,
    ) -> Record:
        """
        Create a DNS record with the given name, type, and value.

        Forward `opts` to the Pulumi record so Stelvio can parent it under the component.
        """
        ...

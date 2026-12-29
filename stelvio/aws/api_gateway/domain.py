from __future__ import annotations

from dataclasses import dataclass
from typing import TYPE_CHECKING, Any, TypedDict, final

import pulumi_aws
from pulumi import Output

from stelvio import context
from stelvio.aws.acm import AcmValidatedDomain
from stelvio.aws.api_gateway.validators import validate_domain_name
from stelvio.component import Component
from stelvio.dns import Dns, DnsProviderNotConfiguredError, Record
from stelvio.provider import ProviderStore, aws_dns_suffix

if TYPE_CHECKING:
    import pulumi

    from stelvio.customize import ChildCustomization


def execute_api_host(api_id: str, region: str) -> str:
    return f"{api_id}.execute-api.{region}.{aws_dns_suffix(region)}"


def build_url(scheme: str, domain: str, path_segment: str | None = None) -> Output[str]:
    if path_segment:
        return Output.from_input(f"{scheme}://{domain}/{path_segment}")
    return Output.from_input(f"{scheme}://{domain}")


@final
@dataclass(frozen=True)
class ApiDomainResources:
    acm_domain: AcmValidatedDomain | None
    custom_domain: pulumi_aws.apigatewayv2.DomainName
    dns_record: Record


class ApiDomainCustomizationDict(TypedDict, total=False):
    certificate: ChildCustomization[pulumi_aws.acm.CertificateArgs | dict[str, Any]]
    domain: pulumi_aws.apigatewayv2.DomainNameArgs | dict[str, Any] | None
    dns_record: dict[str, Any] | None


@final
class ApiDomain(Component[ApiDomainResources, ApiDomainCustomizationDict]):
    """Standalone custom domain for API Gateway v2.

    Owns the ACM certificate (unless ``certificate_arn`` is provided), the
    apigatewayv2 DomainName resource, and the public DNS record. Multiple APIs
    can share one ApiDomain using distinct api_mapping_key values.
    """

    _domain_name: str
    _certificate_arn: str | None
    _registered_mappings: dict[str | None, Component[Any, Any]]

    def __init__(  # noqa: PLR0913
        self,
        name: str,
        *,
        domain_name: str,
        certificate_arn: str | None = None,
        tags: dict[str, str] | None = None,
        customize: ApiDomainCustomizationDict | None = None,
        parent: pulumi.Resource | None = None,
    ) -> None:
        super().__init__(
            ProviderStore.aws(),
            "stelvio:aws:ApiDomain",
            name,
            tags=tags,
            customize=customize,
            parent=parent,
        )
        validate_domain_name(domain_name)
        if certificate_arn is not None and (customize or {}).get("certificate") is not None:
            raise ValueError(
                "Cannot specify both 'certificate_arn' and customize['certificate']. "
                "Use 'certificate_arn' for an existing ACM certificate, or "
                "customize['certificate'] to configure certificate creation."
            )
        self._domain_name = domain_name
        self._certificate_arn = certificate_arn
        self._registered_mappings = {}

    @property
    def domain_name(self) -> str:
        return self._domain_name

    @property
    def arn(self) -> pulumi.Output[str]:
        return self.resources.custom_domain.arn

    @property
    def target_domain_name(self) -> pulumi.Output[str]:
        return self.resources.custom_domain.domain_name_configuration.apply(
            lambda cfg: cfg["target_domain_name"]
        )

    def register_mapping(self, api: Component[Any, Any], mapping_key: str | None) -> None:
        """Register an API's mapping key. Raises on a duplicate key or a mix AWS refuses."""
        # https://docs.aws.amazon.com/apigateway/latest/developerguide/websocket-api-mappings.html
        for other in self._registered_mappings.values():
            if type(other) is not type(api):
                raise ValueError(
                    f"{type(api).__name__} '{api.name}' can't use the domain "
                    f"'{self._domain_name}': {type(other).__name__} '{other.name}' already uses "
                    "it, and AWS doesn't allow HTTP and WebSocket APIs on one domain. "
                    "Give one of them a different domain."
                )
        if mapping_key in self._registered_mappings:
            existing = self._registered_mappings[mapping_key].name
            key_str = repr(mapping_key) if mapping_key else "(root)"
            raise ValueError(
                f"Duplicate api_mapping_key {key_str} for domain '{self._domain_name}': "
                f"already registered by API '{existing}', "
                f"cannot also register API '{api.name}'"
            )
        self._registered_mappings[mapping_key] = api

    def _create_resources(self) -> ApiDomainResources:
        dns = context().dns
        if dns is None:
            raise DnsProviderNotConfiguredError(
                "DNS provider is not configured. "
                "Please set up a DNS provider to use custom domains."
            )

        acm_domain: AcmValidatedDomain | None = None
        if self._certificate_arn is not None:
            certificate_arn = self._certificate_arn
            domain_opts = self._resource_opts()
        else:
            # 1. Create ACM certificate + DNS validation record
            acm_domain = AcmValidatedDomain(
                f"{self.name}-cert",
                self._domain_name,
                tags=self._tags,
                customize={
                    "certificate": (self._customize or {}).get("certificate"),
                    "cert_validation": None,
                },
                parent=self,
            )
            certificate_arn = acm_domain.resources.cert_validation.certificate_arn
            domain_opts = self._resource_opts(depends_on=[acm_domain.resources.cert_validation])

        # 2. Create API Gateway v2 DomainName resource
        domain_name_configuration = {
            "certificate_arn": certificate_arn,
            "endpoint_type": "REGIONAL",
            "security_policy": "TLS_1_2",
        }
        custom_domain = pulumi_aws.apigatewayv2.DomainName(
            context().prefix(f"{self.name}-domain"),
            **self._customizer(
                "domain",
                {
                    "domain_name": self._domain_name,
                    # a certificate the user passed must beat an app-wide customize dict
                    "domain_name_configuration": domain_name_configuration
                    if self._certificate_arn is not None
                    else None,
                },
                {"domain_name_configuration": domain_name_configuration},
                inject_tags=True,
            ),
            opts=domain_opts,
        )

        # 3. Point DNS at the API Gateway regional domain (CNAME).
        dns_record = self._create_dns_record(dns, custom_domain)

        return ApiDomainResources(
            acm_domain=acm_domain,
            custom_domain=custom_domain,
            dns_record=dns_record,
        )

    def _create_dns_record(
        self,
        dns: Dns,
        custom_domain: pulumi_aws.apigatewayv2.DomainName,
    ) -> Record:
        resource_name = context().prefix(f"{self.name}-dns-record")
        target = custom_domain.domain_name_configuration.apply(
            lambda cfg: cfg["target_domain_name"]
        )
        return dns.create_record(
            resource_name=resource_name,
            name=self._domain_name,
            **self._customizer(
                "dns_record",
                {},
                {
                    "record_type": "CNAME",
                    "value": target,
                    "ttl": 300,
                },
            ),
            opts=self._resource_opts(),
        )

"""DNS providers: they forward ResourceOptions, and which record a custom domain gets."""

from __future__ import annotations

from dataclasses import dataclass

import pulumi
from pytest import fixture, mark, param, raises

from stelvio.aws.acm import AcmValidatedDomain
from stelvio.aws.cloudfront import Router
from stelvio.aws.dns import Route53Dns
from stelvio.aws.s3 import Bucket
from stelvio.cloudflare.dns import CloudflareDns
from stelvio.component import Component
from stelvio.provider import ProviderStore

from .conftest import assert_urn, set_dns
from .pulumi_mocks import TP, R, provider_urn, tid


@dataclass(frozen=True)
class _DnsParentResources:
    pass


class _DnsParent(Component[_DnsParentResources, dict]):
    def __init__(self, name: str):
        super().__init__(ProviderStore.aws(), "stelvio:test:DnsParent", name)

    def _create_resources(self) -> _DnsParentResources:
        return _DnsParentResources()


class LegacyDns:
    def create_record(self, resource_name, name, record_type, value, ttl=1):
        raise AssertionError("create_record should not be reached")


@fixture
def mock_dns():
    return LegacyDns()


@pulumi.runtime.test
def test_route53_create_record_forwards_opts_parent(pulumi_mocks):
    parent = _DnsParent("route53-parent")
    dns = Route53Dns(zone_id="Z1234567890")
    record = dns.create_record(
        "route53-alias",
        name="api.example.com",
        record_type="CNAME",
        value="target.example.com",
        ttl=300,
        opts=parent._resource_opts(),
    )

    def check(urn: str):
        assert_urn(urn, "stelvio:test:DnsParent", R.ROUTE53_RECORD, "route53-alias")
        pulumi_mocks.assert_res(
            "route53-alias",
            R.ROUTE53_RECORD,
            {
                "name": "api.example.com",
                "type": "CNAME",
                "records": ["target.example.com"],
                "ttl": 300,
                "zoneId": "Z1234567890",
            },
            prefixed=False,
        )

    return record.pulumi_resource.urn.apply(check)


@pulumi.runtime.test
def test_cloudflare_create_record_forwards_opts_parent(pulumi_mocks):
    parent = _DnsParent("cf-parent")
    dns = CloudflareDns(zone_id="cf-zone-id")
    record = dns.create_record(
        "cf-alias",
        name="api.example.com",
        record_type="CNAME",
        value="target.example.com",
        ttl=300,
        opts=parent._resource_opts(),
    )

    def check(urn: str):
        assert_urn(urn, "stelvio:test:DnsParent", R.CLOUDFLARE_RECORD, "cf-alias")
        pulumi_mocks.assert_res(
            "cf-alias",
            R.CLOUDFLARE_RECORD,
            {
                "name": "api.example.com",
                "type": "CNAME",
                "content": "target.example.com",
                "ttl": 300.0,
                "zoneId": "cf-zone-id",
            },
            prefixed=False,
        )

    return record.pulumi_resource.urn.apply(check)


@pulumi.runtime.test
def test_dns_adapter_without_opts_raises_type_error(pulumi_mocks, app_context_with_dns):
    acm = AcmValidatedDomain("break-cert", domain_name="api.example.com")
    with raises(TypeError, match="opts"):
        _ = acm.resources


def _deploy_router(domain: str, **kwargs) -> None:
    router = Router("site", custom_domain=domain, **kwargs)
    router.route("/", Bucket("files"))

    @pulumi.runtime.test
    def deploy():
        return router.resources

    deploy()


def _deny_zone_lookups(monkeypatch, pulumi_mocks) -> None:
    answer = pulumi_mocks.call

    def call(args):
        if args.token == "aws:route53/getRecords:getRecords":  # noqa: S105
            raise PermissionError("AccessDenied: route53:ListResourceRecordSets on Z-EXAMPLE")
        return answer(args)

    monkeypatch.setattr(pulumi_mocks, "call", call)


@mark.parametrize(
    ("zone_id", "domain", "existing"),
    [
        param(lambda: "Z-EXAMPLE", "example.com", [], id="root"),
        param(lambda: "Z-EXAMPLE", "example.com", [("example.com", "A")], id="redeploy"),
        param(lambda: "Z-EXAMPLE", "Example.com.", [], id="case-and-trailing-dot"),
        # An app that makes its own zone has the ID only as an Output.
        param(
            lambda: pulumi.Output.from_input("Z-EXAMPLE"), "example.com", [], id="output-zone-id"
        ),
    ],
)
def test_root_domain_gets_an_alias_record(
    pulumi_mocks, example_com_zone, zone_id, domain, existing
):
    pulumi_mocks.zone_records = existing
    set_dns(Route53Dns(zone_id=zone_id()))

    _deploy_router(domain)

    pulumi_mocks.assert_res(
        "site-cloudfront-record",
        R.ROUTE53_RECORD,
        {
            "zoneId": "Z-EXAMPLE",
            "name": domain,
            "type": "A",
            "aliases": [
                {
                    "name": f"{tid(TP + 'site')}.cloudfront.net",
                    "zoneId": "Z-CLOUDFRONT",
                    "evaluateTargetHealth": False,
                }
            ],
        },
    )
    pulumi_mocks.assert_res_counts(
        {
            R.BUCKET: 1,
            R.BUCKET_PUBLIC_ACCESS_BLOCK: 1,
            R.BUCKET_POLICY: 1,
            R.ORIGIN_ACCESS_CONTROL: 1,
            R.DISTRIBUTION: 1,
            R.CERTIFICATE: 1,
            R.CERTIFICATE_VALIDATION: 1,
            R.ROUTE53_RECORD: 2,  # the certificate's validation and the alias
        }
    )


@mark.parametrize(
    "existing",
    [param([], id="first-deploy"), param([("www.example.com", "CNAME")], id="redeploy")],
)
def test_subdomain_keeps_its_cname(pulumi_mocks, example_com_zone, existing):
    pulumi_mocks.zone_records = existing

    _deploy_router("www.example.com", customize={"record": {"ttl": 300}})

    record = pulumi_mocks.assert_res(
        "site-cloudfront-record",
        R.ROUTE53_RECORD,
        {
            "zoneId": "Z-EXAMPLE",
            "name": "www.example.com",
            "type": "CNAME",
            "records": [f"{tid(TP + 'site')}.cloudfront.net"],
            "ttl": 300,
        },
    )
    assert record.provider == provider_urn("stelvio-aws")


def test_subdomain_customized_without_a_ttl_gets_the_default(pulumi_mocks, example_com_zone):
    _deploy_router(
        "www.example.com",
        customize={"record": lambda props: {"record_type": "CNAME", "value": props["value"]}},
    )

    pulumi_mocks.assert_res(
        "site-cloudfront-record",
        R.ROUTE53_RECORD,
        {
            "zoneId": "Z-EXAMPLE",
            "name": "www.example.com",
            "type": "CNAME",
            "records": [f"{tid(TP + 'site')}.cloudfront.net"],
            "ttl": 1,
        },
    )


@pulumi.runtime.test
def test_route53_endpoint_record_is_parented_to_its_component(pulumi_mocks, example_com_zone):
    router = Router("site", custom_domain="www.example.com")
    router.route("/", Bucket("files"))

    def check(urn: str):
        assert_urn(urn, "stelvio:aws:Router", R.ROUTE53_RECORD, TP + "site-cloudfront-record")

    return router.resources.record.pulumi_resource.urn.apply(check)


def test_customized_plain_a_record_needs_no_zone_lookup(
    pulumi_mocks, example_com_zone, monkeypatch
):
    _deny_zone_lookups(monkeypatch, pulumi_mocks)

    _deploy_router(
        "example.com",
        customize={"record": {"record_type": "A", "value": "192.0.2.1", "ttl": 60}},
    )

    pulumi_mocks.assert_res(
        "site-cloudfront-record",
        R.ROUTE53_RECORD,
        {
            "zoneId": "Z-EXAMPLE",
            "name": "example.com",
            "type": "A",
            "records": ["192.0.2.1"],
            "ttl": 60,
        },
    )


def test_failed_zone_lookup_stops_the_deploy(pulumi_mocks, example_com_zone, monkeypatch):
    # A CNAME as fallback would be refused over a deployed alias and leave the stack stuck.
    _deny_zone_lookups(monkeypatch, pulumi_mocks)

    with raises(Exception, match="ListResourceRecordSets on Z-EXAMPLE"):
        _deploy_router("example.com")

    assert pulumi_mocks.created(R.ROUTE53_RECORD, TP + "site-cloudfront-record") == []


def test_route53_subclass_decides_its_own_root_record(pulumi_mocks, example_com_zone):
    class AliasDns(Route53Dns):
        def create_record(  # noqa: PLR0913
            self, resource_name, name, record_type, value, ttl=1, *, opts=None
        ):
            return super().create_record(resource_name, name, "A", "192.0.2.1", 77, opts=opts)

    set_dns(AliasDns(zone_id="Z-EXAMPLE"))

    _deploy_router("example.com")

    pulumi_mocks.assert_res(
        "site-cloudfront-record",
        R.ROUTE53_RECORD,
        {
            "zoneId": "Z-EXAMPLE",
            "name": "example.com",
            "type": "A",
            "records": ["192.0.2.1"],
            "ttl": 77,
        },
    )


def test_own_adapter_gets_the_customized_record_arguments_untouched(pulumi_mocks):
    calls = {}

    class OwnDns(CloudflareDns):
        def create_record(self, *args, proxied=False, opts=None, **record):
            calls[record["resource_name"]] = {"args": args, "proxied": proxied, **record}
            return super().create_record(*args, **record, opts=opts)

    set_dns(OwnDns(zone_id="cf-zone"))

    # A callable that leaves ttl out leaves it to the adapter.
    _deploy_router(
        "www.example.com",
        customize={
            "record": lambda props: {
                "record_type": props["record_type"],
                "value": "target.example.net",
                "proxied": True,
            }
        },
    )

    assert calls[TP + "site-cloudfront-record"] == {
        "args": (),
        "proxied": True,
        "resource_name": TP + "site-cloudfront-record",
        "name": "www.example.com",
        "record_type": "CNAME",
        "value": "target.example.net",
    }


def test_route53_rejects_an_unknown_record_argument(pulumi_mocks, example_com_zone):
    with raises(TypeError, match="proxied"):
        _deploy_router("example.com", customize={"record": {"proxied": True}})

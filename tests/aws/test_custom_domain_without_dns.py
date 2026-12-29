import re

from pytest import mark, raises

from stelvio.aws.acm import AcmValidatedDomain
from stelvio.aws.api_gateway import ApiDomain, HttpApi, RestApi, WebsocketApi
from stelvio.aws.appsync import AppSync
from stelvio.aws.cloudfront import CloudFrontDistribution, Router
from stelvio.aws.cognito import UserPool
from stelvio.aws.s3 import Bucket, S3StaticWebsite
from stelvio.dns import DnsProviderNotConfiguredError

SCHEMA = "type Query { ok: Boolean }"
CERTIFICATE_ARN = "arn:aws:acm:us-east-1:123456789012:certificate/existing"


@mark.parametrize(
    ("kind", "make"),
    [
        ("S3StaticWebsite", lambda d: S3StaticWebsite("web", custom_domain=d)),
        (
            "CloudFrontDistribution",
            lambda d: CloudFrontDistribution("web", bucket=Bucket("b"), custom_domain=d),
        ),
        ("Router", lambda d: Router("web", custom_domain=d)),
        ("RestApi", lambda d: RestApi("web", domain_name=d)),
        ("HttpApi", lambda d: HttpApi("web", domain_name=d)),
        ("WebsocketApi", lambda d: WebsocketApi("web", domain_name=d)),
        # Its own certificate still needs a DNS record.
        (
            "ApiDomain",
            lambda d: ApiDomain("web", domain_name=d, certificate_arn=CERTIFICATE_ARN),
        ),
        ("AppSync", lambda d: AppSync("web", schema=SCHEMA, auth="iam", domain_name=d)),
        ("UserPool", lambda d: UserPool("web", usernames=["email"], domain=d)),
        ("AcmValidatedDomain", lambda d: AcmValidatedDomain("web", domain_name=d)),
    ],
)
def test_a_custom_domain_without_a_dns_provider_raises_when_defined(kind, make):
    """At creation, components defined earlier could already be deploying."""
    with raises(
        DnsProviderNotConfiguredError,
        match="^"
        + re.escape(
            f"{kind} 'web' uses the domain 'app.example.com', but the app has no DNS provider. "
            "Set one in StelvioAppConfig, for example dns=Route53Dns(zone_id='...')."
        )
        + "$",
    ):
        make("app.example.com")

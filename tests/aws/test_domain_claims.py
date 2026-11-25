import re

from pytest import mark, raises

from stelvio.aws.api_gateway import ApiDomain, HttpApi, RestApi, WebsocketApi
from stelvio.aws.appsync import AppSync
from stelvio.aws.cloudfront import CloudFrontDistribution, Router
from stelvio.aws.cognito import UserPool
from stelvio.aws.s3 import Bucket, S3StaticWebsite

SCHEMA = "type Query { ok: Boolean }"


def test_an_api_on_a_router_domain_raises_whatever_the_case_or_trailing_dot():
    """CloudFront would fail mid-deploy with CNAMEAlreadyExists, after the certificates."""
    Router("web", custom_domain="app.example.com")

    with raises(
        ValueError,
        match="^"
        + re.escape(
            "Domain 'App.Example.com.' is already used by Router 'web'; RestApi 'api' can't use "
            "it too."
        )
        + "$",
    ):
        RestApi("api", domain_name="App.Example.com.")


@mark.parametrize(
    ("kind", "make"),
    [
        ("S3StaticWebsite", lambda d: S3StaticWebsite("other", custom_domain=d)),
        (
            "CloudFrontDistribution",
            lambda d: CloudFrontDistribution("other", bucket=Bucket("b"), custom_domain=d),
        ),
        ("HttpApi", lambda d: HttpApi("other", domain_name=d)),
        ("WebsocketApi", lambda d: WebsocketApi("other", domain_name=d)),
        ("ApiDomain", lambda d: ApiDomain("other", domain_name=d)),
        ("AppSync", lambda d: AppSync("other", schema=SCHEMA, auth="iam", domain_name=d)),
        ("UserPool", lambda d: UserPool("other", usernames=["email"], domain=d)),
    ],
)
def test_every_domain_owner_raises_on_a_domain_already_used(kind, make):
    Router("web", custom_domain="app.example.com")

    with raises(
        ValueError,
        match="^"
        + re.escape(
            f"Domain 'app.example.com' is already used by Router 'web'; {kind} 'other' can't "
            "use it too."
        )
        + "$",
    ):
        make("app.example.com")


def test_two_apis_an_api_domain_can_serve_on_one_domain_get_the_api_domain_hint():
    HttpApi("users", domain_name="api.example.com")

    with raises(
        ValueError,
        match="^"
        + re.escape(
            "Domain 'api.example.com' is already used by HttpApi 'users'; WebsocketApi 'chat' "
            "can't use it too. To serve several APIs on one domain, pass one ApiDomain to each."
        )
        + "$",
    ):
        WebsocketApi("chat", domain_name="api.example.com")

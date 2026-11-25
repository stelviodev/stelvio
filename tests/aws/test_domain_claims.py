import re

from pytest import raises

from stelvio.aws.api_gateway import RestApi
from stelvio.aws.cloudfront import Router


def test_an_api_on_a_router_domain_raises_whatever_the_case_or_trailing_dot():
    """CloudFront would fail mid-deploy with CNAMEAlreadyExists, after the certificates."""
    Router("web", custom_domain="app.example.com")

    with raises(
        ValueError,
        match="^"
        + re.escape(
            "Domain 'App.Example.com.' is already used by Router 'web'; RestApi 'api' can't use "
            "it too. To serve several APIs on one domain, pass one ApiDomain to each."
        )
        + "$",
    ):
        RestApi("api", domain_name="App.Example.com.")

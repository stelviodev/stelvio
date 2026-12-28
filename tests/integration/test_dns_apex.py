import json
import time

from pytest import mark

from stelvio.aws.api_gateway import HttpApi
from stelvio.aws.dns import Route53Dns

from .assert_helpers import http_request
from .export_helpers import export_http_api

pytestmark = mark.integration_dns

# A new domain can take a minute or two until every resolver on the way finds it.
_DNS_TIMEOUT = 180
_DNS_INTERVAL = 10


def _get_once_it_resolves(url: str) -> tuple[int, str]:
    deadline = time.monotonic() + _DNS_TIMEOUT
    while True:
        try:
            return http_request(url)
        except OSError:
            if time.monotonic() > deadline:
                raise
            time.sleep(_DNS_INTERVAL)


def test_http_api_answers_at_the_root_of_its_zone(root_zone, stelvio_env, project_dir):
    domain, zone_id = root_zone

    def infra():
        api = HttpApi("site", domain_name=domain)
        api.route("GET", "/hello", "handlers/echo.main")
        export_http_api(api)

    outputs = stelvio_env.deploy(infra, dns=Route53Dns(zone_id=zone_id))

    assert outputs["http_api_site_url"] == f"https://{domain}"
    status, body = _get_once_it_resolves(f"https://{domain}/hello")
    assert status == 200
    assert json.loads(body)["rawPath"] == "/hello"

    stelvio_env.deploy(infra, dns=Route53Dns(zone_id=zone_id))

    assert set(stelvio_env.resource_changes) == {"same"}

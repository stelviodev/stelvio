"""AWS-specific test fixtures shared across aws test modules."""

import re
from dataclasses import replace

import pulumi
import pytest

from stelvio.aws.dns import Route53Dns
from stelvio.component import ComponentRegistry, check_app_wide_customize
from stelvio.config import AwsConfig
from stelvio.context import AppContext, _ContextStore, context
from stelvio.provider import ProviderStore

from .pulumi_mocks import TP, MockDns


def set_app_and_env_names(name: str, env: str) -> None:
    """Swap the app and env names of the current AppContext, the rest unchanged."""
    ctx = context()
    _ContextStore.clear()
    _ContextStore.set(replace(ctx, name=name, env=env))


def set_dns(dns) -> None:
    """Swap the DNS provider of the current AppContext, the rest unchanged."""
    ctx = context()
    _ContextStore.clear()
    _ContextStore.set(replace(ctx, dns=dns))


def create_app_context_with_global_customize(customize: dict) -> None:
    """Helper to set up AppContext with global customization."""
    check_app_wide_customize(customize)  # same check a real StelvioAppConfig runs
    _ContextStore.clear()
    _ContextStore.set(
        AppContext(
            name="test",
            env="test",
            aws=AwsConfig(profile="default", region="us-east-1"),
            home="aws",
            customize=customize,
        )
    )


@pytest.fixture
def registered_outputs(monkeypatch) -> dict[pulumi.ComponentResource, dict]:
    """What each component passed to `register_outputs`, keyed by the component."""
    registered: dict[pulumi.ComponentResource, dict] = {}
    original = pulumi.ComponentResource.register_outputs

    def capture(self, outputs):
        registered[self] = outputs
        return original(self, outputs)

    monkeypatch.setattr(pulumi.ComponentResource, "register_outputs", capture)
    return registered


@pytest.fixture
def mock_dns():
    """Provide a MockDns instance for tests that need DNS."""
    return MockDns()


@pytest.fixture
def example_com_zone(pulumi_mocks) -> str:
    """The app's DNS is the Route 53 zone `example.com`; the value is the zone's ID."""
    pulumi_mocks.hosted_zones["Z-EXAMPLE"] = "example.com"
    set_dns(Route53Dns(zone_id="Z-EXAMPLE"))
    return "Z-EXAMPLE"


@pytest.fixture
def app_context_with_dns(mock_dns):
    """App context with DNS provider configured in us-east-1."""
    _ContextStore.clear()
    ProviderStore.reset()
    _ContextStore.set(
        AppContext(
            name="test",
            env="test",
            aws=AwsConfig(profile="default", region="us-east-1"),
            home="aws",
            dns=mock_dns,
        )
    )
    yield mock_dns
    _ContextStore.clear()


@pytest.fixture
def app_context_with_dns_eu_west(mock_dns):
    """App context with DNS provider configured in eu-west-1."""
    _ContextStore.clear()
    ProviderStore.reset()
    _ContextStore.set(
        AppContext(
            name="test",
            env="test",
            aws=AwsConfig(profile="default", region="eu-west-1"),
            home="aws",
            dns=mock_dns,
        )
    )
    yield mock_dns
    _ContextStore.clear()


@pytest.fixture
def app_context_without_dns():
    """App context without DNS provider configured in us-east-1."""
    _ContextStore.clear()
    ProviderStore.reset()
    _ContextStore.set(
        AppContext(
            name="test",
            env="test",
            aws=AwsConfig(profile="default", region="us-east-1"),
            home="aws",
            dns=None,
        )
    )
    yield
    _ContextStore.clear()


@pytest.fixture
def component_registry():
    """Provide a clean ComponentRegistry for tests."""
    ComponentRegistry._instances.clear()
    ComponentRegistry._registered_names.clear()
    yield ComponentRegistry
    ComponentRegistry._instances.clear()
    ComponentRegistry._registered_names.clear()


def assert_urn(urn: str, parent_type: str, child_type: str, name: str) -> None:
    assert urn == f"urn:pulumi:stack::project::{parent_type}${child_type}::{name}"


def assert_hash_truncated(name: str, length: int, suffix: str = "") -> None:
    """A name that overflowed its limit: prefixed, cut to exactly `length`, 7-hex hash tail
    before the `suffix`."""
    assert len(name) == length
    assert name.startswith(TP)
    assert re.fullmatch(rf".+-[0-9a-f]{{7}}{re.escape(suffix)}", name)


def spy_old_names(monkeypatch, component_cls) -> list[str]:
    """Collect the ``old_name`` each ``_resource_opts`` call passes on ``component_cls``.

    The mocks never see aliases, so the seam is the call that adds them.
    """
    seen: list[str] = []
    original = component_cls._resource_opts

    def spy(self, **kwargs):
        if kwargs.get("old_name"):
            seen.append(kwargs["old_name"])
        return original(self, **kwargs)

    monkeypatch.setattr(component_cls, "_resource_opts", spy)
    return seen

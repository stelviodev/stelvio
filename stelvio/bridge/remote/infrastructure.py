import time
from dataclasses import dataclass
from datetime import UTC, datetime
from functools import cache
from typing import final

import boto3
from botocore.exceptions import BotoCoreError, ClientError
from pulumi import AssetArchive, FileArchive, FileAsset, log

from stelvio.aws._packaging.dependencies import RequirementsSpec, get_or_install_dependencies
from stelvio.exceptions import StelvioValidationError
from stelvio.project import get_project_root, get_stelvio_lib_root

_STUB_REQUIREMENTS = "websockets>=15.0.1"
_STUB_CACHE_SUBDIR = "bridge_stub"

_DAY = 24 * 60 * 60
_KEY_LIFETIME = 365 * _DAY  # the longest AppSync allows
_RENEW_KEY_BEFORE = 30 * _DAY


def _create_lambda_bridge_archive(runtime: str, architecture: str) -> AssetArchive:
    lib_root = get_stelvio_lib_root()
    bridge_stub_path = lib_root / "bridge" / "remote" / "stub"
    bridge_root = lib_root / "bridge"

    if not (bridge_stub_path.exists() and bridge_stub_path.is_dir()):
        raise RuntimeError("Could not create Stelvio Tunnel Lambda archive.")

    # Install dependencies (websockets) and include them in the archive
    requirements_source = RequirementsSpec(content=_STUB_REQUIREMENTS, path_from_root=None)
    cache_dir = get_or_install_dependencies(
        requirements_source=requirements_source,
        runtime=runtime,
        architecture=architecture,
        project_root=get_project_root(),
        cache_subdirectory=_STUB_CACHE_SUBDIR,
        log_context="Bridge Stub",
    )

    assets = {
        "stlv_function_stub.py": FileAsset(str(bridge_stub_path / "function_stub.py")),
        "stlv_chunking.py": FileAsset(str(bridge_root / "_chunking.py")),
        # Include installed dependencies from cache
        "": FileArchive(str(cache_dir)),
    }
    return AssetArchive(assets)


@final
@dataclass(frozen=True)
class AppSyncResource:
    """AppSync Event API resource details."""

    api_id: str
    http_endpoint: str
    realtime_endpoint: str
    api_key: str


@cache
def discover_or_create_appsync(*, region: str, profile: str | None = None) -> AppSyncResource:
    """
    Discover AppSync Event API by name, or create if doesn't exist.

    Lists all APIs, finds by name, creates if needed.
    No storage - always fresh discovery.
    """
    session = boto3.Session(profile_name=profile, region_name=region)
    client = session.client("appsync")

    # Check if AppSync API exists
    return find_or_create_appsync_api(client)


def find_or_create_appsync_api(client: boto3.client) -> AppSyncResource:
    """Find existing AppSync API by name or create new one."""
    api_name = "stelvio"

    # List all APIs and find by name
    paginator = client.get_paginator("list_apis")
    for page in paginator.paginate():
        for api in page.get("apis", []):
            if api["name"] == api_name:
                # Get full API details (list_apis doesn't include dns field)
                api_details = client.get_api(apiId=api["apiId"])
                full_api = api_details["api"]

                return AppSyncResource(
                    api_id=full_api["apiId"],
                    http_endpoint=full_api["dns"]["HTTP"],
                    realtime_endpoint=full_api["dns"]["REALTIME"],
                    api_key=_find_or_create_api_key(client, api["apiId"]),
                )

    # Not found - create it
    return create_appsync_api(client, api_name)


def _find_or_create_api_key(client: boto3.client, api_id: str) -> str:
    """ID of a key that works, renewed when it is close to expiry or already expired."""
    keys = client.list_api_keys(apiId=api_id)["apiKeys"]
    if not keys:  # AWS deletes a key 60 days after it expires
        return _create_api_key(client, api_id)

    key_id, expires = keys[0]["id"], keys[0]["expires"]
    now = int(time.time())
    if expires - now >= _RENEW_KEY_BEFORE:
        return key_id

    try:
        # Extended, not replaced: every deployed stub, in any app, holds this key's ID.
        client.update_api_key(apiId=api_id, id=key_id, expires=now + _KEY_LIFETIME)
    except (BotoCoreError, ClientError) as e:
        expired = expires <= now
        day = datetime.fromtimestamp(expires, UTC).date()
        # The ID is the secret, and some errors print the request URL, which holds it.
        reason = str(e).replace(key_id, "<key>")
        message = (
            f"The key of the AppSync API 'stelvio', which stlv dev uses, "
            f"{'expired' if expired else 'expires'} on {day} and could not be renewed. "
            f"If access was denied, run stlv dev with credentials that allow "
            f"appsync:UpdateApiKey; otherwise run it again. AWS error: {reason}"
        )
        if expired:
            raise StelvioValidationError(message) from e
        log.warn(message)
    return key_id


def _create_api_key(client: boto3.client, api_id: str) -> str:
    response = client.create_api_key(apiId=api_id, expires=int(time.time()) + _KEY_LIFETIME)
    return response["apiKey"]["id"]


def create_appsync_api(client: boto3.client, api_name: str) -> AppSyncResource:
    """Create new AppSync Event API."""

    # Create API
    api_response = client.create_api(
        name=api_name,
        eventConfig={
            "authProviders": [{"authType": "API_KEY"}, {"authType": "AWS_IAM"}],
            "connectionAuthModes": [{"authType": "API_KEY"}],
            "defaultPublishAuthModes": [{"authType": "API_KEY"}],
            "defaultSubscribeAuthModes": [{"authType": "API_KEY"}],
        },
    )

    api_id = api_response["api"]["apiId"]
    http_endpoint = api_response["api"]["dns"]["HTTP"]
    realtime_endpoint = api_response["api"]["dns"]["REALTIME"]

    # Create channel namespace
    client.create_channel_namespace(
        apiId=api_id,
        name="stelvio",
        subscribeAuthModes=[{"authType": "API_KEY"}],
        publishAuthModes=[{"authType": "API_KEY"}],
    )

    return AppSyncResource(
        api_id=api_id,
        http_endpoint=http_endpoint,
        realtime_endpoint=realtime_endpoint,
        api_key=_create_api_key(client, api_id),
    )

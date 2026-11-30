"""Shared fixtures.

Storage tests run against moto's *server mode* on a loopback port with a custom
endpoint URL and path-style addressing - the same client code path used for
OpenStack Swift's S3 API (real HTTP, SigV4, no AWS hostnames).
"""

from __future__ import annotations

import os
import socket
import uuid
from collections.abc import Iterator
from typing import Any

import boto3
import pytest
from botocore.config import Config

# Sandboxes / CI often route traffic through an HTTP proxy; the moto server is on loopback.
for _var in ("NO_PROXY", "no_proxy"):
    os.environ[_var] = "127.0.0.1,localhost"

from mcp_bucket_manage.config import Settings  # noqa: E402
from mcp_bucket_manage.storage import Storage  # noqa: E402

ACCESS_KEY = "testing-access"
SECRET_KEY = "testing-secret"


def _free_port() -> int:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


@pytest.fixture(scope="session")
def moto_endpoint() -> Iterator[str]:
    from moto.server import ThreadedMotoServer

    port = _free_port()
    server = ThreadedMotoServer(ip_address="127.0.0.1", port=port, verbose=False)
    server.start()
    try:
        yield f"http://127.0.0.1:{port}"
    finally:
        server.stop()


@pytest.fixture
def make_settings(moto_endpoint: str):
    def factory(**overrides: Any) -> Settings:
        values: dict[str, Any] = {
            "access_key": ACCESS_KEY,
            "secret_key": SECRET_KEY,
            "endpoint_url": moto_endpoint,
            "addressing_style": "path",
            "region": "us-east-1",
        }
        values.update(overrides)
        return Settings(**values)

    return factory


@pytest.fixture
def admin(moto_endpoint: str):
    """Raw boto3 client for seeding / inspecting, independent of the code under test."""
    return boto3.client(
        "s3",
        endpoint_url=moto_endpoint,
        aws_access_key_id=ACCESS_KEY,
        aws_secret_access_key=SECRET_KEY,
        region_name="us-east-1",
        config=Config(
            s3={"addressing_style": "path"},
            request_checksum_calculation="when_required",
            response_checksum_validation="when_required",
        ),
    )


@pytest.fixture
def make_bucket(admin):
    def factory() -> str:
        name = f"test-{uuid.uuid4().hex[:12]}"
        admin.create_bucket(Bucket=name)
        return name

    return factory


@pytest.fixture
def bucket(make_bucket) -> str:
    return make_bucket()


@pytest.fixture
def storage(make_settings, bucket: str) -> Storage:
    return Storage(make_settings(bucket=bucket))


@pytest.fixture
def anyio_backend() -> str:
    return "asyncio"


def all_keys(admin, bucket: str, prefix: str = "") -> list[str]:
    keys: list[str] = []
    for page in admin.get_paginator("list_objects_v2").paginate(Bucket=bucket, Prefix=prefix):
        keys.extend(o["Key"] for o in page.get("Contents", []))
    return sorted(keys)

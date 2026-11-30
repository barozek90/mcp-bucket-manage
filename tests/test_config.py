from __future__ import annotations

from pathlib import Path

import pytest

from mcp_bucket_manage.config import ConfigError, Settings


def test_defaults_for_plain_aws():
    s = Settings.from_env({})
    assert s.endpoint_url is None
    assert s.addressing_style == "auto"
    assert s.region == "us-east-1"
    assert s.bucket is None
    assert not s.credentials_configured
    assert not s.read_only
    assert s.verify is None


def test_swift_style_configuration():
    s = Settings.from_env(
        {
            "AWS_ACCESS_KEY_ID": "abcdef123456",
            "AWS_SECRET_ACCESS_KEY": "supersecret",
            "S3_ENDPOINT_URL": "https://swift.example.com:8080",
            "AWS_DEFAULT_REGION": "RegionOne",
            "S3_BUCKET": "data",
            "S3_CA_BUNDLE": "/etc/ssl/internal-ca.pem",
        }
    )
    assert s.credentials_configured
    assert s.endpoint_url == "https://swift.example.com:8080"
    assert s.addressing_style == "path"  # default flips to path-style with a custom endpoint
    assert s.region == "RegionOne"
    assert s.bucket == "data"
    assert s.verify == "/etc/ssl/internal-ca.pem"


def test_endpoint_fallback_chain():
    assert Settings.from_env({"AWS_ENDPOINT_URL_S3": "http://a"}).endpoint_url == "http://a"
    assert Settings.from_env({"AWS_ENDPOINT_URL": "http://b"}).endpoint_url == "http://b"
    both = {"S3_ENDPOINT_URL": "http://s3", "AWS_ENDPOINT_URL": "http://b"}
    assert Settings.from_env(both).endpoint_url == "http://s3"


def test_region_precedence_and_blank_values_ignored():
    env = {"S3_REGION": "  ", "AWS_REGION": "eu-west-1", "AWS_DEFAULT_REGION": "us-west-2"}
    assert Settings.from_env(env).region == "eu-west-1"


def test_explicit_addressing_style_wins():
    s = Settings.from_env({"S3_ENDPOINT_URL": "http://x", "S3_ADDRESSING_STYLE": "virtual"})
    assert s.addressing_style == "virtual"


def test_invalid_values_fail_fast():
    with pytest.raises(ConfigError, match="S3_ADDRESSING_STYLE"):
        Settings.from_env({"S3_ADDRESSING_STYLE": "bogus"})
    with pytest.raises(ConfigError, match="S3_READ_ONLY"):
        Settings.from_env({"S3_READ_ONLY": "maybe"})
    with pytest.raises(ConfigError, match="S3_MAX_READ_BYTES"):
        Settings.from_env({"S3_MAX_READ_BYTES": "abc"})
    with pytest.raises(ConfigError, match="greater than 0"):
        Settings.from_env({"S3_MAX_READ_BYTES": "0"})


def test_flags_and_tls():
    assert Settings.from_env({"S3_READ_ONLY": "TRUE"}).read_only is True
    assert Settings.from_env({"S3_VERIFY_SSL": "false", "S3_CA_BUNDLE": "/x"}).verify is False
    assert Settings.from_env({"AWS_CA_BUNDLE": "/y"}).verify == "/y"


def test_local_root_is_resolved(tmp_path: Path):
    assert Settings.from_env({"S3_LOCAL_ROOT": str(tmp_path)}).local_root == tmp_path.resolve()


def test_secrets_are_not_exposed():
    s = Settings.from_env({"AWS_ACCESS_KEY_ID": "AKIA1234567890", "AWS_SECRET_ACCESS_KEY": "hunter2-secret"})
    assert s.masked_access_key == "AKIA…"
    text = repr(s)
    assert "hunter2-secret" not in text
    assert "AKIA1234567890" not in text

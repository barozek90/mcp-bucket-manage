"""Runtime configuration, read exclusively from environment variables.

Credentials are never read from files or tool arguments. For OpenStack Swift
(S3 API / ``s3api`` middleware) use the ``access`` and ``secret`` values printed
by ``openstack ec2 credentials create`` as ``AWS_ACCESS_KEY_ID`` /
``AWS_SECRET_ACCESS_KEY`` and point ``S3_ENDPOINT_URL`` at the Swift proxy.
"""

from __future__ import annotations

import os
from collections.abc import Mapping
from dataclasses import dataclass, field
from pathlib import Path

DEFAULT_MAX_READ_BYTES = 1024 * 1024
DEFAULT_REGION = "us-east-1"

_TRUE = {"1", "true", "yes", "on"}
_FALSE = {"0", "false", "no", "off"}
_ADDRESSING_STYLES = {"auto", "path", "virtual"}


class ConfigError(ValueError):
    """Invalid configuration value (raised at startup, fail fast)."""


def _first(env: Mapping[str, str], *names: str) -> str | None:
    """Return the first non-empty value among ``names``."""
    for name in names:
        value = env.get(name)
        if value is not None and value.strip():
            return value.strip()
    return None


def _flag(env: Mapping[str, str], name: str, default: bool) -> bool:
    raw = _first(env, name)
    if raw is None:
        return default
    lowered = raw.lower()
    if lowered in _TRUE:
        return True
    if lowered in _FALSE:
        return False
    raise ConfigError(f"{name} must be a boolean (true/false), got {raw!r}")


@dataclass(frozen=True)
class Settings:
    access_key: str | None = field(default=None, repr=False)
    secret_key: str | None = field(default=None, repr=False)
    session_token: str | None = field(default=None, repr=False)
    endpoint_url: str | None = None
    region: str = DEFAULT_REGION
    bucket: str | None = None
    addressing_style: str = "auto"
    # False = do not verify TLS; str = CA bundle path; None = botocore default.
    verify: bool | str | None = None
    read_only: bool = False
    local_root: Path | None = None
    max_read_bytes: int = DEFAULT_MAX_READ_BYTES

    @classmethod
    def from_env(cls, env: Mapping[str, str] | None = None) -> Settings:
        env = os.environ if env is None else env

        endpoint = _first(env, "S3_ENDPOINT_URL", "AWS_ENDPOINT_URL_S3", "AWS_ENDPOINT_URL")

        style = (_first(env, "S3_ADDRESSING_STYLE") or ("path" if endpoint else "auto")).lower()
        if style not in _ADDRESSING_STYLES:
            raise ConfigError(
                f"S3_ADDRESSING_STYLE must be one of {sorted(_ADDRESSING_STYLES)}, got {style!r}"
            )

        verify: bool | str | None
        if not _flag(env, "S3_VERIFY_SSL", True):
            verify = False
        else:
            verify = _first(env, "S3_CA_BUNDLE", "AWS_CA_BUNDLE")

        max_read = DEFAULT_MAX_READ_BYTES
        raw_max = _first(env, "S3_MAX_READ_BYTES")
        if raw_max is not None:
            try:
                max_read = int(raw_max)
            except ValueError:
                raise ConfigError(f"S3_MAX_READ_BYTES must be an integer, got {raw_max!r}") from None
            if max_read <= 0:
                raise ConfigError("S3_MAX_READ_BYTES must be greater than 0")

        raw_root = _first(env, "S3_LOCAL_ROOT")
        local_root = Path(os.path.expanduser(raw_root)).resolve() if raw_root else None

        return cls(
            access_key=_first(env, "AWS_ACCESS_KEY_ID", "S3_ACCESS_KEY"),
            secret_key=_first(env, "AWS_SECRET_ACCESS_KEY", "S3_SECRET_KEY"),
            session_token=_first(env, "AWS_SESSION_TOKEN"),
            endpoint_url=endpoint,
            region=_first(env, "S3_REGION", "AWS_REGION", "AWS_DEFAULT_REGION") or DEFAULT_REGION,
            bucket=_first(env, "S3_BUCKET"),
            addressing_style=style,
            verify=verify,
            read_only=_flag(env, "S3_READ_ONLY", False),
            local_root=local_root,
            max_read_bytes=max_read,
        )

    @property
    def credentials_configured(self) -> bool:
        return bool(self.access_key and self.secret_key)

    @property
    def masked_access_key(self) -> str | None:
        if not self.access_key:
            return None
        return self.access_key[:4] + "…" if len(self.access_key) > 4 else "***"

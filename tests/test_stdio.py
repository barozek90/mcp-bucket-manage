"""End-to-end: launch the server as a real subprocess over stdio, the way an MCP client / uvx does."""

from __future__ import annotations

import os
import subprocess
import sys

import pytest
from mcp import Client, StdioServerParameters

from conftest import ACCESS_KEY, SECRET_KEY, all_keys
from mcp_bucket_manage import __version__


def server_env(moto_endpoint: str, bucket: str | None, **extra: str) -> dict[str, str]:
    env = {
        "PATH": os.environ.get("PATH", ""),
        "NO_PROXY": "127.0.0.1,localhost",
        "AWS_ACCESS_KEY_ID": ACCESS_KEY,
        "AWS_SECRET_ACCESS_KEY": SECRET_KEY,
        "S3_ENDPOINT_URL": moto_endpoint,
    }
    if bucket:
        env["S3_BUCKET"] = bucket
    env.update(extra)
    return env


@pytest.mark.anyio
async def test_stdio_server_reads_credentials_from_environment(moto_endpoint, bucket, admin):
    params = StdioServerParameters(
        command=sys.executable, args=["-m", "mcp_bucket_manage"], env=server_env(moto_endpoint, bucket)
    )
    async with Client(params) as client:
        info = (await client.call_tool("server_info", {})).structured_content
        assert info["current_bucket"] == bucket
        assert info["addressing_style"] == "path"  # derived from the custom endpoint
        assert info["credentials_configured"] is True

        await client.call_tool("create_folder", {"path": "from/stdio"})
        r = await client.call_tool("write_object", {"key": "from/stdio/hello.txt", "content": "hi"})
        assert not r.is_error
    assert all_keys(admin, bucket) == ["from/stdio/", "from/stdio/hello.txt"]


def test_version_flag():
    out = subprocess.run(
        [sys.executable, "-m", "mcp_bucket_manage", "--version"], capture_output=True, text=True, timeout=60
    )
    assert out.returncode == 0
    assert __version__ in out.stdout


def test_invalid_configuration_exits_cleanly_on_stderr():
    env = {"PATH": os.environ.get("PATH", ""), "S3_ADDRESSING_STYLE": "bogus"}
    out = subprocess.run(
        [sys.executable, "-m", "mcp_bucket_manage"], capture_output=True, text=True, timeout=60, env=env, input=""
    )
    assert out.returncode == 2
    assert "S3_ADDRESSING_STYLE" in out.stderr
    assert out.stdout == ""  # stdout is reserved for the MCP protocol

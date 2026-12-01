"""MCP-level tests: a real client talking to the server in-process."""

from __future__ import annotations

import pytest
from mcp import Client

from conftest import all_keys
from mcp_bucket_manage.config import Settings
from mcp_bucket_manage.server import create_server

pytestmark = pytest.mark.anyio

EXPECTED_TOOLS = {
    "server_info", "list_buckets", "get_current_bucket", "set_current_bucket",
    "list_objects", "find_objects", "stat_object", "folder_stats",
    "create_folder", "delete_folder", "copy_folder", "move_folder",
    "read_object", "write_object", "upload_file", "download_file",
    "upload_folder", "download_folder", "copy_object", "move_object",
    "delete_object", "delete_objects", "presign_url",
}  # fmt: skip


@pytest.fixture
def server(make_settings, bucket):
    return create_server(make_settings(bucket=bucket))


def text_of(result) -> str:
    return " ".join(getattr(c, "text", "") for c in result.content)


async def test_tool_catalogue_and_annotations(server):
    async with Client(server) as client:
        tools = {t.name: t for t in (await client.list_tools()).tools}

    assert set(tools) == EXPECTED_TOOLS
    for name in ("list_objects", "read_object", "stat_object", "find_objects", "folder_stats", "list_buckets"):
        assert tools[name].annotations.read_only_hint is True, name
    for name in ("delete_folder", "delete_object", "delete_objects", "move_folder", "move_object"):
        assert tools[name].annotations.destructive_hint is True, name
    assert tools["create_folder"].annotations.read_only_hint is False
    assert tools["create_folder"].annotations.destructive_hint is False
    # every tool has a description for the model
    assert all(t.description for t in tools.values())
    # `bucket` override is optional everywhere it appears
    schema = tools["list_objects"].input_schema
    assert "bucket" in schema["properties"] and "bucket" not in schema.get("required", [])


async def test_folder_lifecycle_through_mcp(server, admin, bucket):
    async with Client(server) as client:
        r = await client.call_tool("create_folder", {"path": "projects/alpha"})
        assert not r.is_error and r.structured_content["created"] is True

        r = await client.call_tool("write_object", {"key": "projects/alpha/readme.md", "content": "# Alpha"})
        assert not r.is_error and r.structured_content["size"] == 7

        r = await client.call_tool("list_objects", {"prefix": "projects"})
        assert r.structured_content["folders"] == ["projects/alpha/"]

        r = await client.call_tool("list_objects", {"prefix": "projects/alpha"})
        assert [f["key"] for f in r.structured_content["files"]] == ["projects/alpha/readme.md"]

        r = await client.call_tool("read_object", {"key": "projects/alpha/readme.md"})
        assert r.structured_content["content"] == "# Alpha"

        r = await client.call_tool("move_folder", {"src": "projects/alpha", "dst": "archive/alpha"})
        assert r.structured_content["moved"] is True
        assert all_keys(admin, bucket) == ["archive/alpha/", "archive/alpha/readme.md"]

        r = await client.call_tool("delete_folder", {"prefix": "archive", "recursive": True})
        assert r.structured_content["deleted"] == 2
    assert all_keys(admin, bucket) == []


async def test_storage_errors_reach_the_model(server, admin, bucket):
    """In mcp v2 only ToolError text is shown to the model; anything else is a generic crash message."""
    admin.put_object(Bucket=bucket, Key="full/file.txt", Body=b"x")
    async with Client(server) as client:
        r = await client.call_tool("delete_folder", {"prefix": "full"})
        assert r.is_error
        assert "recursive=true" in text_of(r)
        assert all_keys(admin, bucket) == ["full/file.txt"]  # untouched

        r = await client.call_tool("stat_object", {"key": "missing.txt"})
        assert r.is_error and "not found" in text_of(r)

        r = await client.call_tool("list_objects", {"prefix": "../etc"})
        assert r.is_error and "'..'" in text_of(r)


async def test_invalid_arguments_are_rejected(server):
    async with Client(server) as client:
        r = await client.call_tool("list_objects", {"limit": 0})
        assert r.is_error
        r = await client.call_tool("write_object", {"key": "a", "content": "b", "encoding": "rot13"})
        assert r.is_error


async def test_read_only_server(make_settings, bucket):
    server = create_server(make_settings(bucket=bucket, read_only=True))
    async with Client(server) as client:
        r = await client.call_tool("create_folder", {"path": "nope"})
        assert r.is_error and "read-only" in text_of(r)
        assert (await client.call_tool("list_objects", {})).is_error is False
        info = (await client.call_tool("server_info", {})).structured_content
        assert info["read_only"] is True


async def test_missing_credentials_give_actionable_error():
    server = create_server(Settings(bucket="whatever"))  # no keys; must fail before any network call
    async with Client(server) as client:
        info = (await client.call_tool("server_info", {})).structured_content
        assert info["credentials_configured"] is False
        r = await client.call_tool("list_objects", {})
        assert r.is_error
        assert "AWS_ACCESS_KEY_ID" in text_of(r) and "ec2 credentials create" in text_of(r)


async def test_switching_bucket_via_tool(make_settings, make_bucket, admin):
    first, second = make_bucket(), make_bucket()
    server = create_server(make_settings(bucket=first))
    async with Client(server) as client:
        await client.call_tool("write_object", {"key": "one.txt", "content": "1"})
        r = await client.call_tool("set_current_bucket", {"bucket": second})
        assert r.structured_content["current_bucket"] == second
        await client.call_tool("write_object", {"key": "two.txt", "content": "2"})
        r = await client.call_tool("get_current_bucket", {})
        assert r.structured_content["current_bucket"] == second
    assert all_keys(admin, first) == ["one.txt"]
    assert all_keys(admin, second) == ["two.txt"]

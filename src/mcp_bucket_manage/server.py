"""MCP server exposing bucket/folder/object operations for S3 and Swift (S3 API)."""

from __future__ import annotations

import argparse
import sys
from typing import Annotated, Any, Literal

from mcp.server.mcpserver import MCPServer
from mcp.types import ToolAnnotations
from pydantic import Field

from . import __version__
from .config import ConfigError, Settings
from .storage import Storage

INSTRUCTIONS = """\
Manage objects in an S3-compatible bucket (AWS S3 or OpenStack Swift via its S3 API).

- Work happens in the *current bucket* (initially S3_BUCKET). Use get_current_bucket /
  set_current_bucket to inspect or switch it; every tool also accepts an explicit `bucket`.
- There are no real directories: a folder is a key prefix ending in '/'. create_folder writes a
  zero-byte marker so an empty folder exists; folders with files exist implicitly.
- Paths are relative to the bucket root; a leading '/' is ignored and '..' is rejected.
- Writes never overwrite unless overwrite=true. delete_folder needs recursive=true for non-empty folders.
- If the server runs in read-only mode (S3_READ_ONLY=true) every modifying tool fails.
- Call server_info first if something fails: it shows the endpoint, region and whether credentials are set.
"""

BucketArg = Annotated[str | None, Field(description="Bucket name. Defaults to the current bucket.")]
DstBucketArg = Annotated[
    str | None, Field(description="Destination bucket. Defaults to the source bucket (copy/move within one bucket).")
]
OverwriteArg = Annotated[bool, Field(description="Replace existing destination objects instead of failing.")]

# Hints for MCP clients (they may auto-approve read-only tools and prompt for destructive ones).
READ = ToolAnnotations(readOnlyHint=True, openWorldHint=True)
WRITE = ToolAnnotations(readOnlyHint=False, destructiveHint=False, openWorldHint=True)
LOCAL_WRITE = ToolAnnotations(readOnlyHint=False, destructiveHint=False, idempotentHint=False, openWorldHint=True)
DESTRUCTIVE = ToolAnnotations(readOnlyHint=False, destructiveHint=True, idempotentHint=True, openWorldHint=True)
SESSION = ToolAnnotations(readOnlyHint=True, idempotentHint=True, openWorldHint=True)


def create_server(settings: Settings | None = None, storage: Storage | None = None) -> MCPServer:
    """Build the MCP server. ``settings`` default to the process environment."""
    settings = settings or Settings.from_env()
    store = storage or Storage(settings)
    server = MCPServer("mcp-bucket-manage", version=__version__, instructions=INSTRUCTIONS)

    # ------------------------------------------------------------ bucket / session

    @server.tool(annotations=READ)
    def server_info() -> dict[str, Any]:
        """Show the active configuration: endpoint, region, current bucket, read-only flag, whether credentials
        are configured (the secret is never shown)."""
        return store.info()

    @server.tool(annotations=READ)
    def list_buckets() -> dict[str, Any]:
        """List the buckets visible to the configured credentials."""
        return store.list_buckets()

    @server.tool(annotations=READ)
    def get_current_bucket() -> dict[str, Any]:
        """Return the bucket that tools operate on when no `bucket` argument is given."""
        return store.get_current_bucket()

    @server.tool(annotations=SESSION)
    def set_current_bucket(bucket: Annotated[str, Field(description="Bucket to switch to.")]) -> dict[str, Any]:
        """Switch the current bucket (verified to be accessible first). Affects only this server session."""
        return store.set_current_bucket(bucket)

    # ------------------------------------------------------------------ browsing

    @server.tool(annotations=READ)
    def list_objects(
        prefix: Annotated[str, Field(description="Folder to list, e.g. 'reports/2024'. Empty = bucket root.")] = "",
        recursive: Annotated[bool, Field(description="List everything below the folder, not just one level.")] = False,
        limit: Annotated[int, Field(ge=1, le=1000, description="Max entries per page.")] = 200,
        next_token: Annotated[str | None, Field(description="`next_token` from a truncated previous result.")] = None,
        bucket: BucketArg = None,
    ) -> dict[str, Any]:
        """List the sub-folders and files in a folder of the current bucket (one page; follow `next_token`
        while `is_truncated` is true)."""
        return store.list_objects(prefix, recursive, limit, next_token, bucket)

    @server.tool(annotations=READ)
    def find_objects(
        pattern: Annotated[
            str, Field(description="Glob. Without '/' it matches file names ('*.csv'); with '/' the path under `prefix`.")
        ],
        prefix: Annotated[str, Field(description="Folder to search recursively. Empty = whole bucket.")] = "",
        limit: Annotated[int, Field(ge=1, le=5000)] = 200,
        bucket: BucketArg = None,
    ) -> dict[str, Any]:
        """Find files by glob pattern below a folder."""
        return store.find_objects(pattern, prefix, limit, bucket)

    @server.tool(annotations=READ)
    def stat_object(key: str, bucket: BucketArg = None) -> dict[str, Any]:
        """Get size, type, last-modified, ETag and metadata of one file."""
        return store.stat_object(key, bucket)

    @server.tool(annotations=READ)
    def folder_stats(
        prefix: Annotated[str, Field(description="Folder to measure. Empty = whole bucket.")] = "",
        bucket: BucketArg = None,
    ) -> dict[str, Any]:
        """Count files and sum their size below a folder (recursive)."""
        return store.folder_stats(prefix, bucket)

    # ------------------------------------------------------------------- folders

    @server.tool(annotations=WRITE)
    def create_folder(
        path: Annotated[str, Field(description="Folder to create, e.g. 'reports/2025'.")], bucket: BucketArg = None
    ) -> dict[str, Any]:
        """Create a (possibly empty) folder in the bucket. Idempotent: reports `already_exists` if present."""
        return store.create_folder(path, bucket)

    @server.tool(annotations=DESTRUCTIVE)
    def delete_folder(
        prefix: Annotated[str, Field(description="Folder to delete (the bucket root is refused).")],
        recursive: Annotated[bool, Field(description="Required to delete a folder that contains files.")] = False,
        bucket: BucketArg = None,
    ) -> dict[str, Any]:
        """Delete a folder. Without `recursive` only an empty folder is deleted; with it, everything below the
        folder is permanently removed. Check `failed` in the result for objects that could not be deleted."""
        return store.delete_folder(prefix, recursive, bucket)

    @server.tool(annotations=WRITE)
    def copy_folder(
        src: str,
        dst: str,
        overwrite: OverwriteArg = False,
        bucket: BucketArg = None,
        dst_bucket: DstBucketArg = None,
    ) -> dict[str, Any]:
        """Copy a folder and everything below it to a new folder path (optionally into another bucket).
        Nothing is copied if a destination object already exists, unless overwrite=true."""
        return store.copy_folder(src, dst, overwrite, bucket, dst_bucket)

    @server.tool(annotations=DESTRUCTIVE)
    def move_folder(
        src: str,
        dst: str,
        overwrite: OverwriteArg = False,
        bucket: BucketArg = None,
        dst_bucket: DstBucketArg = None,
    ) -> dict[str, Any]:
        """Move/rename a folder: copy everything to `dst`, then delete the source (only after all copies succeed)."""
        return store.move_folder(src, dst, overwrite, bucket, dst_bucket)

    # --------------------------------------------------------------------- files

    @server.tool(annotations=READ)
    def read_object(
        key: str,
        max_bytes: Annotated[int | None, Field(ge=1, description="Read at most this many bytes.")] = None,
        bucket: BucketArg = None,
    ) -> dict[str, Any]:
        """Read a file's content. UTF-8 files come back as text, anything else as base64 (`encoding` tells which).
        Large files are truncated (`truncated`=true); use download_file for the full content."""
        return store.read_object(key, max_bytes, bucket)

    @server.tool(annotations=WRITE)
    def write_object(
        key: str,
        content: Annotated[str, Field(description="File content: plain text, or base64 when encoding='base64'.")],
        encoding: Annotated[Literal["text", "base64"], Field(description="How `content` is encoded.")] = "text",
        content_type: Annotated[str | None, Field(description="MIME type. Guessed from the key if omitted.")] = None,
        overwrite: OverwriteArg = False,
        bucket: BucketArg = None,
    ) -> dict[str, Any]:
        """Create or replace a file from inline content (intermediate folders appear implicitly)."""
        return store.write_object(key, content, encoding, content_type, overwrite, bucket)

    @server.tool(annotations=LOCAL_WRITE)
    def upload_file(
        local_path: Annotated[str, Field(description="Path of a file on the machine running this server.")],
        key: Annotated[
            str, Field(description="Destination key. Empty or ending in '/' keeps the local file name.")
        ] = "",
        overwrite: OverwriteArg = False,
        bucket: BucketArg = None,
    ) -> dict[str, Any]:
        """Upload a local file (large files use multipart automatically)."""
        return store.upload_file(local_path, key, overwrite, bucket)

    @server.tool(annotations=LOCAL_WRITE)
    def download_file(
        key: str,
        local_path: Annotated[
            str, Field(description="Local destination file, or an existing directory / path ending in '/'.")
        ],
        overwrite: Annotated[bool, Field(description="Replace an existing local file.")] = False,
        bucket: BucketArg = None,
    ) -> dict[str, Any]:
        """Download a file to the machine running this server."""
        return store.download_file(key, local_path, overwrite, bucket)

    @server.tool(annotations=WRITE)
    def upload_folder(
        local_dir: Annotated[str, Field(description="Local directory to upload recursively (symlinks are skipped).")],
        prefix: Annotated[str, Field(description="Destination folder. Empty = bucket root.")] = "",
        overwrite: OverwriteArg = False,
        bucket: BucketArg = None,
    ) -> dict[str, Any]:
        """Upload a local directory tree; empty sub-directories become empty folders."""
        return store.upload_folder(local_dir, prefix, overwrite, bucket)

    @server.tool(annotations=LOCAL_WRITE)
    def download_folder(
        prefix: Annotated[str, Field(description="Folder to download. Empty = whole bucket.")],
        local_dir: Annotated[str, Field(description="Local directory to download into (created if missing).")],
        overwrite: Annotated[bool, Field(description="Replace existing local files.")] = False,
        bucket: BucketArg = None,
    ) -> dict[str, Any]:
        """Download a folder tree. Keys that would escape `local_dir` (e.g. containing '..') are skipped."""
        return store.download_folder(prefix, local_dir, overwrite, bucket)

    @server.tool(annotations=WRITE)
    def copy_object(
        src_key: str,
        dst_key: str,
        overwrite: OverwriteArg = False,
        bucket: BucketArg = None,
        dst_bucket: DstBucketArg = None,
    ) -> dict[str, Any]:
        """Copy one file (optionally into another bucket)."""
        return store.copy_object(src_key, dst_key, overwrite, bucket, dst_bucket)

    @server.tool(annotations=DESTRUCTIVE)
    def move_object(
        src_key: str,
        dst_key: str,
        overwrite: OverwriteArg = False,
        bucket: BucketArg = None,
        dst_bucket: DstBucketArg = None,
    ) -> dict[str, Any]:
        """Move/rename one file (copy, then delete the source)."""
        return store.move_object(src_key, dst_key, overwrite, bucket, dst_bucket)

    @server.tool(annotations=DESTRUCTIVE)
    def delete_object(key: str, bucket: BucketArg = None) -> dict[str, Any]:
        """Permanently delete one file (folders: use delete_folder)."""
        return store.delete_object(key, bucket)

    @server.tool(annotations=DESTRUCTIVE)
    def delete_objects(
        keys: Annotated[list[str], Field(min_length=1, description="File keys to delete.")], bucket: BucketArg = None
    ) -> dict[str, Any]:
        """Permanently delete several files at once. Check `failed` in the result."""
        return store.delete_objects(keys, bucket)

    @server.tool(annotations=READ)
    def presign_url(
        key: str,
        expires_in: Annotated[int, Field(ge=1, le=604800, description="Validity in seconds (max 7 days).")] = 3600,
        method: Annotated[Literal["get", "put"], Field(description="'get' to download, 'put' to upload.")] = "get",
        bucket: BucketArg = None,
    ) -> dict[str, Any]:
        """Create a time-limited URL for downloading (GET) or uploading (PUT) one file without credentials.
        Anyone holding the URL can use it until it expires."""
        return store.presign_url(key, expires_in, method, bucket)

    return server


def main() -> None:
    parser = argparse.ArgumentParser(
        prog="mcp-bucket-manage",
        description=(
            "MCP server (stdio) for S3 and OpenStack Swift (S3 API). Configured through environment variables: "
            "AWS_ACCESS_KEY_ID, AWS_SECRET_ACCESS_KEY, S3_ENDPOINT_URL, S3_BUCKET, AWS_DEFAULT_REGION, "
            "S3_ADDRESSING_STYLE, S3_CA_BUNDLE, S3_VERIFY_SSL, S3_READ_ONLY, S3_LOCAL_ROOT, S3_MAX_READ_BYTES."
        ),
    )
    parser.add_argument("--version", action="version", version=f"%(prog)s {__version__}")
    parser.parse_args()
    try:
        server = create_server()
    except ConfigError as exc:
        # stdout belongs to the MCP protocol; report problems on stderr.
        print(f"mcp-bucket-manage: configuration error: {exc}", file=sys.stderr)
        raise SystemExit(2) from exc
    server.run()  # stdio transport


if __name__ == "__main__":
    main()

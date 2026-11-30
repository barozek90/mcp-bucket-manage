"""Synchronous storage layer over boto3 for AWS S3 and Swift's S3 API.

All "folder" semantics live here. S3/Swift have no real directories: a folder is
a key prefix ending in ``/``; an *empty* folder is a zero-byte marker object
whose key is the prefix itself (what ``create_folder`` writes).

Everything public returns plain JSON-serialisable dicts and raises
:class:`StorageError` with a message that is safe to show to the user / LLM.
"""

from __future__ import annotations

import base64
import binascii
import fnmatch
import functools
import mimetypes
import os
from collections.abc import Callable, Iterator
from pathlib import Path, PurePosixPath
from typing import Any, TypeVar

import boto3
from boto3.exceptions import S3UploadFailedError
from botocore.config import Config
from botocore.exceptions import BotoCoreError, ClientError, NoCredentialsError, SSLError
from mcp.server.mcpserver.exceptions import ToolError

from . import __version__
from .config import Settings

_NOT_FOUND_CODES = {"404", "NoSuchKey", "NotFound"}
_MAX_PRESIGN_SECONDS = 7 * 24 * 3600

_F = TypeVar("_F", bound=Callable[..., Any])


class StorageError(ToolError):
    """An actionable problem (bad input, missing object, denied, ...).

    Subclasses the SDK's ``ToolError`` on purpose: in mcp v2 only ``ToolError`` messages
    reach the model; any other exception is reported as a generic "Error executing tool".
    """


# --------------------------------------------------------------------------- #
# Path / key helpers
# --------------------------------------------------------------------------- #


def _reject_dot_segments(value: str, original: str) -> None:
    if any(segment in {".", ".."} for segment in value.split("/")):
        raise StorageError(f"Path {original!r} must not contain '.' or '..' segments.")


def normalize_key(key: str | None) -> str:
    """Normalise an *object* key: no leading slash, never a folder."""
    value = (key or "").lstrip("/")
    if not value:
        raise StorageError("Object key must not be empty.")
    if value.endswith("/"):
        raise StorageError(f"{key!r} ends with '/', which denotes a folder; use the folder tools.")
    _reject_dot_segments(value, key or "")
    return value


def normalize_prefix(prefix: str | None, *, allow_root: bool = True, what: str = "Folder path") -> str:
    """Normalise a *folder* path: no leading slash, trailing slash (``""`` = bucket root)."""
    value = (prefix or "").lstrip("/")
    if not value:
        if not allow_root:
            raise StorageError(f"{what} must not be empty (the bucket root is not allowed here).")
        return ""
    _reject_dot_segments(value, prefix or "")
    return value.rstrip("/") + "/"


def safe_join(root: Path, relative: str) -> Path | None:
    """Join ``relative`` under ``root``; ``None`` if it would escape ``root``."""
    candidate = (root / relative.lstrip("/")).resolve()
    base = root.resolve()
    if candidate == base or not candidate.is_relative_to(base):
        return None
    return candidate


def _guess_type(key: str, default: str = "application/octet-stream") -> str:
    return mimetypes.guess_type(key)[0] or default


# --------------------------------------------------------------------------- #
# Error translation
# --------------------------------------------------------------------------- #

_HINTS = {
    "NoSuchBucket": "The bucket does not exist (check S3_BUCKET, set_current_bucket, list_buckets).",
    "NoSuchKey": "The object does not exist.",
    "404": "Not found (bucket or object does not exist).",
    "AccessDenied": "The credentials are not allowed to do this on this bucket.",
    "403": "Forbidden: the credentials are not allowed to do this (or the signature was rejected).",
    "InvalidAccessKeyId": (
        "Unknown access key for this endpoint. For Swift create keys with "
        "`openstack ec2 credentials create` and check S3_ENDPOINT_URL."
    ),
    "SignatureDoesNotMatch": (
        "Signature mismatch: check AWS_SECRET_ACCESS_KEY, the region (Swift s3api `location`), "
        "S3_ENDPOINT_URL and S3_ADDRESSING_STYLE."
    ),
    "AuthorizationHeaderMalformed": (
        "Region mismatch: set AWS_DEFAULT_REGION to the region the endpoint expects "
        "(for Swift: `location` in the s3api middleware config)."
    ),
    "InvalidBucketName": "Invalid bucket name.",
}


def describe_client_error(error: ClientError) -> str:
    err = error.response.get("Error", {})
    code = str(err.get("Code", "") or "")
    message = str(err.get("Message", "") or "")
    status = str(error.response.get("ResponseMetadata", {}).get("HTTPStatusCode", ""))
    head = f"{code or status or 'S3Error'}: {message}".rstrip(": ").strip()
    hint = _HINTS.get(code) or _HINTS.get(status)
    return f"{head} — {hint}" if hint else head


def _translated(fn: _F) -> _F:
    """Convert boto/OS errors raised by a public method into StorageError."""

    @functools.wraps(fn)
    def wrapper(*args: Any, **kwargs: Any) -> Any:
        try:
            return fn(*args, **kwargs)
        except StorageError:
            raise
        except ClientError as exc:
            raise StorageError(describe_client_error(exc)) from exc
        except S3UploadFailedError as exc:
            raise StorageError(f"Upload failed: {exc}") from exc
        except NoCredentialsError as exc:
            raise StorageError(
                "No credentials: set AWS_ACCESS_KEY_ID and AWS_SECRET_ACCESS_KEY."
            ) from exc
        except SSLError as exc:
            raise StorageError(
                f"TLS error: {exc}. Set S3_CA_BUNDLE to your CA file (or S3_VERIFY_SSL=false for tests only)."
            ) from exc
        except BotoCoreError as exc:
            raise StorageError(f"S3 client error: {exc}") from exc
        except OSError as exc:
            raise StorageError(f"Local file error: {exc}") from exc

    return wrapper  # type: ignore[return-value]


# --------------------------------------------------------------------------- #
# Storage
# --------------------------------------------------------------------------- #


class Storage:
    """Bucket/folder/object operations for one S3-compatible endpoint."""

    #: S3 DeleteObjects accepts at most 1000 keys per request.
    delete_batch_size = 1000

    def __init__(self, settings: Settings, client: Any | None = None) -> None:
        self.settings = settings
        self._client = client
        self._current_bucket = settings.bucket

    # ------------------------------------------------------------------ setup

    @property
    def client(self) -> Any:
        if self._client is None:
            self._client = self._build_client()
        return self._client

    def _build_client(self) -> Any:
        s = self.settings
        if not s.credentials_configured:
            raise StorageError(
                "Missing credentials: set AWS_ACCESS_KEY_ID and AWS_SECRET_ACCESS_KEY in the "
                "server's environment (for OpenStack Swift use the `access`/`secret` printed by "
                "`openstack ec2 credentials create`)."
            )
        config = Config(
            signature_version="s3v4",
            s3={"addressing_style": s.addressing_style},
            # boto3 >= 1.36 adds CRC32 checksums to every upload by default, which many
            # S3-compatible stores (Swift s3api, Ceph) reject. Only send them when required.
            request_checksum_calculation="when_required",
            response_checksum_validation="when_required",
            retries={"mode": "standard", "max_attempts": 3},
            user_agent_extra=f"mcp-bucket-manage/{__version__}",
        )
        return boto3.session.Session().client(
            "s3",
            aws_access_key_id=s.access_key,
            aws_secret_access_key=s.secret_key,
            aws_session_token=s.session_token,
            endpoint_url=s.endpoint_url,
            region_name=s.region,
            verify=s.verify,
            config=config,
        )

    # ---------------------------------------------------------------- guards

    def _require_writable(self) -> None:
        if self.settings.read_only:
            raise StorageError("The server runs in read-only mode (S3_READ_ONLY=true); write operations are disabled.")

    def _bucket(self, bucket: str | None) -> str:
        name = (bucket or self._current_bucket or "").strip()
        if not name:
            raise StorageError(
                "No bucket selected. Set S3_BUCKET, call set_current_bucket, or pass the `bucket` argument."
            )
        return name

    def _local_path(self, raw: str) -> Path:
        """Resolve a local path, enforcing S3_LOCAL_ROOT when configured."""
        if not raw or not raw.strip():
            raise StorageError("Local path must not be empty.")
        path = Path(os.path.expanduser(raw))
        root = self.settings.local_root
        if root is not None:
            if not path.is_absolute():
                path = root / path
            resolved = path.resolve()
            if not (resolved == root or resolved.is_relative_to(root)):
                raise StorageError(f"Local path {raw!r} is outside the allowed root (S3_LOCAL_ROOT={root}).")
            return resolved
        return path.resolve()

    # --------------------------------------------------------------- low level

    def _iter_objects(self, bucket: str, prefix: str) -> Iterator[dict[str, Any]]:
        paginator = self.client.get_paginator("list_objects_v2")
        for page in paginator.paginate(Bucket=bucket, Prefix=prefix):
            yield from page.get("Contents", [])

    def _exists(self, bucket: str, key: str) -> bool:
        try:
            self.client.head_object(Bucket=bucket, Key=key)
        except ClientError as exc:
            code = str(exc.response.get("Error", {}).get("Code", ""))
            status = str(exc.response.get("ResponseMetadata", {}).get("HTTPStatusCode", ""))
            if code in _NOT_FOUND_CODES or status == "404":
                return False
            raise
        return True

    def _copy(self, src_bucket: str, src_key: str, dst_bucket: str, dst_key: str) -> None:
        # Managed copy: single CopyObject, or multipart copy for objects > 5 GB.
        self.client.copy({"Bucket": src_bucket, "Key": src_key}, dst_bucket, dst_key)

    def _delete_keys(self, bucket: str, keys: list[str]) -> tuple[int, list[dict[str, Any]]]:
        """Delete ``keys`` in bulk; fall back to one-by-one if the backend rejects multi-delete."""
        deleted = 0
        failed: list[dict[str, Any]] = []
        bulk_ok = True
        for start in range(0, len(keys), self.delete_batch_size):
            chunk = keys[start : start + self.delete_batch_size]
            if bulk_ok:
                try:
                    response = self.client.delete_objects(
                        Bucket=bucket,
                        Delete={"Objects": [{"Key": k} for k in chunk], "Quiet": True},
                    )
                except ClientError:
                    # e.g. Swift/Ceph rejecting the checksum / Content-MD5 of the bulk request
                    # (DeleteObjects always carries a checksum). Don't retry bulk for the rest of this call.
                    bulk_ok = False
                else:
                    errors = response.get("Errors", []) or []
                    failed.extend(
                        {"key": e.get("Key"), "code": e.get("Code"), "message": e.get("Message")} for e in errors
                    )
                    deleted += len(chunk) - len(errors)
                    continue
            one_deleted, one_failed = self._delete_one_by_one(bucket, chunk)
            deleted += one_deleted
            failed.extend(one_failed)
        return deleted, failed

    def _delete_one_by_one(self, bucket: str, keys: list[str]) -> tuple[int, list[dict[str, Any]]]:
        deleted = 0
        failed: list[dict[str, Any]] = []
        for key in keys:
            try:
                self.client.delete_object(Bucket=bucket, Key=key)
                deleted += 1
            except ClientError as exc:
                err = exc.response.get("Error", {})
                failed.append({"key": key, "code": err.get("Code"), "message": err.get("Message")})
        return deleted, failed

    @staticmethod
    def _fmt(obj: dict[str, Any]) -> dict[str, Any]:
        modified = obj.get("LastModified")
        return {
            "key": obj["Key"],
            "size": obj.get("Size", 0),
            "last_modified": modified.isoformat() if hasattr(modified, "isoformat") else modified,
            "etag": str(obj.get("ETag", "")).strip('"'),
        }

    # ---------------------------------------------------------- bucket / session

    @_translated
    def info(self) -> dict[str, Any]:
        s = self.settings
        verify: Any = s.verify if s.verify is not None else "default"
        return {
            "version": __version__,
            "endpoint_url": s.endpoint_url or "AWS S3 (default)",
            "region": s.region,
            "addressing_style": s.addressing_style,
            "tls_verify": verify,
            "credentials_configured": s.credentials_configured,
            "access_key": s.masked_access_key,
            "current_bucket": self._current_bucket,
            "read_only": s.read_only,
            "local_root": str(s.local_root) if s.local_root else None,
            "max_read_bytes": s.max_read_bytes,
        }

    @_translated
    def list_buckets(self) -> dict[str, Any]:
        response = self.client.list_buckets()
        buckets = []
        for b in response.get("Buckets", []):
            created = b.get("CreationDate")
            buckets.append(
                {"name": b["Name"], "created": created.isoformat() if hasattr(created, "isoformat") else created}
            )
        return {"current_bucket": self._current_bucket, "buckets": buckets}

    def get_current_bucket(self) -> dict[str, Any]:
        return {"current_bucket": self._current_bucket}

    @_translated
    def set_current_bucket(self, bucket: str) -> dict[str, Any]:
        name = (bucket or "").strip()
        if not name:
            raise StorageError("Bucket name must not be empty.")
        self.client.head_bucket(Bucket=name)  # fail early on typos / no access
        self._current_bucket = name
        return {"current_bucket": name}

    # ------------------------------------------------------------- browsing

    @_translated
    def list_objects(
        self,
        prefix: str = "",
        recursive: bool = False,
        limit: int = 200,
        next_token: str | None = None,
        bucket: str | None = None,
    ) -> dict[str, Any]:
        b = self._bucket(bucket)
        p = normalize_prefix(prefix)
        params: dict[str, Any] = {"Bucket": b, "Prefix": p, "MaxKeys": max(1, min(int(limit), 1000))}
        if not recursive:
            params["Delimiter"] = "/"
        if next_token:
            params["ContinuationToken"] = next_token
        page = self.client.list_objects_v2(**params)

        folders = {cp["Prefix"] for cp in page.get("CommonPrefixes", [])}
        files = []
        for obj in page.get("Contents", []):
            key = obj["Key"]
            if key == p:
                continue  # the folder's own marker
            if key.endswith("/"):
                folders.add(key)  # nested empty-folder marker (recursive listing)
            else:
                files.append(self._fmt(obj))
        return {
            "bucket": b,
            "prefix": p,
            "recursive": recursive,
            "folders": sorted(folders),
            "files": files,
            "is_truncated": bool(page.get("IsTruncated")),
            "next_token": page.get("NextContinuationToken"),
        }

    @_translated
    def find_objects(
        self, pattern: str, prefix: str = "", limit: int = 200, bucket: str | None = None
    ) -> dict[str, Any]:
        if not pattern:
            raise StorageError("Pattern must not be empty (e.g. '*.csv' or 'reports/*2024*').")
        b = self._bucket(bucket)
        p = normalize_prefix(prefix)
        matches: list[dict[str, Any]] = []
        truncated = False
        for obj in self._iter_objects(b, p):
            key = obj["Key"]
            if key.endswith("/"):
                continue
            # A pattern without '/' matches the file name; with '/' it matches the path under `prefix`.
            target = key[len(p) :] if "/" in pattern else PurePosixPath(key).name
            if fnmatch.fnmatchcase(target, pattern):
                if len(matches) >= limit:
                    truncated = True
                    break
                matches.append(self._fmt(obj))
        return {"bucket": b, "prefix": p, "pattern": pattern, "files": matches, "truncated": truncated}

    @_translated
    def stat_object(self, key: str, bucket: str | None = None) -> dict[str, Any]:
        b = self._bucket(bucket)
        k = normalize_key(key)
        try:
            head = self.client.head_object(Bucket=b, Key=k)
        except ClientError as exc:
            if str(exc.response.get("Error", {}).get("Code", "")) in _NOT_FOUND_CODES:
                raise StorageError(f"Object {k!r} not found in bucket {b!r}.") from exc
            raise
        modified = head.get("LastModified")
        return {
            "bucket": b,
            "key": k,
            "size": head.get("ContentLength", 0),
            "content_type": head.get("ContentType"),
            "last_modified": modified.isoformat() if hasattr(modified, "isoformat") else modified,
            "etag": str(head.get("ETag", "")).strip('"'),
            "metadata": head.get("Metadata", {}),
        }

    @_translated
    def folder_stats(self, prefix: str = "", bucket: str | None = None) -> dict[str, Any]:
        b = self._bucket(bucket)
        p = normalize_prefix(prefix)
        files = 0
        markers = 0
        total = 0
        for obj in self._iter_objects(b, p):
            if obj["Key"].endswith("/"):
                markers += 1
            else:
                files += 1
                total += obj.get("Size", 0)
        return {"bucket": b, "prefix": p, "file_count": files, "folder_marker_count": markers, "total_size": total}

    # -------------------------------------------------------------- folders

    @_translated
    def create_folder(self, path: str, bucket: str | None = None) -> dict[str, Any]:
        self._require_writable()
        b = self._bucket(bucket)
        p = normalize_prefix(path, allow_root=False)
        if any(True for _ in self._first_keys(b, p)):
            return {"bucket": b, "folder": p, "created": False, "already_exists": True}
        self.client.put_object(Bucket=b, Key=p, Body=b"", ContentType="application/x-directory")
        return {"bucket": b, "folder": p, "created": True, "already_exists": False}

    def _first_keys(self, bucket: str, prefix: str) -> Iterator[str]:
        page = self.client.list_objects_v2(Bucket=bucket, Prefix=prefix, MaxKeys=1)
        for obj in page.get("Contents", []):
            yield obj["Key"]

    @_translated
    def delete_folder(self, prefix: str, recursive: bool = False, bucket: str | None = None) -> dict[str, Any]:
        self._require_writable()
        b = self._bucket(bucket)
        p = normalize_prefix(prefix, allow_root=False, what="Folder to delete")
        keys = [o["Key"] for o in self._iter_objects(b, p)]
        if not keys:
            return {"bucket": b, "folder": p, "found": False, "deleted": 0, "failed": []}
        if not recursive and set(keys) - {p}:
            raise StorageError(
                f"Folder {p!r} is not empty ({len([k for k in keys if k != p])} object(s)); "
                "pass recursive=true to delete it with all its contents."
            )
        deleted, failed = self._delete_keys(b, keys)
        return {"bucket": b, "folder": p, "found": True, "deleted": deleted, "failed": failed}

    def _transfer_folder(
        self,
        src: str,
        dst: str,
        *,
        overwrite: bool,
        bucket: str | None,
        dst_bucket: str | None,
        delete_source: bool,
    ) -> dict[str, Any]:
        self._require_writable()
        sb = self._bucket(bucket)
        db = (dst_bucket or "").strip() or sb
        sp = normalize_prefix(src, allow_root=False, what="Source folder")
        dp = normalize_prefix(dst, allow_root=False, what="Destination folder")
        if sb == db and (dp.startswith(sp) or sp.startswith(dp)):
            raise StorageError("Source and destination folders must not be nested inside each other (or equal).")

        src_keys = [o["Key"] for o in self._iter_objects(sb, sp)]
        if not src_keys:
            raise StorageError(f"Folder {sp!r} not found (or empty) in bucket {sb!r}.")
        mapping = [(k, dp + k[len(sp) :]) for k in src_keys]

        if not overwrite:
            existing = {o["Key"] for o in self._iter_objects(db, dp)}
            clashes = [d for _, d in mapping if d in existing]
            if clashes:
                raise StorageError(
                    f"{len(clashes)} destination object(s) already exist (e.g. {clashes[:3]}); "
                    "pass overwrite=true to replace them. Nothing was copied."
                )

        copied = 0
        for src_key, dst_key in mapping:
            try:
                self._copy(sb, src_key, db, dst_key)
            except ClientError as exc:
                tail = " No source objects were deleted." if delete_source else ""
                raise StorageError(
                    f"Copy of {src_key!r} failed after {copied}/{len(mapping)} object(s): "
                    f"{describe_client_error(exc)}.{tail}"
                ) from exc
            copied += 1

        result: dict[str, Any] = {
            "source_bucket": sb,
            "source": sp,
            "destination_bucket": db,
            "destination": dp,
            "copied": copied,
        }
        if delete_source:
            deleted, failed = self._delete_keys(sb, src_keys)
            result.update({"moved": not failed, "source_deleted": deleted, "failed": failed})
        return result

    @_translated
    def copy_folder(
        self, src: str, dst: str, overwrite: bool = False, bucket: str | None = None, dst_bucket: str | None = None
    ) -> dict[str, Any]:
        return self._transfer_folder(
            src, dst, overwrite=overwrite, bucket=bucket, dst_bucket=dst_bucket, delete_source=False
        )

    @_translated
    def move_folder(
        self, src: str, dst: str, overwrite: bool = False, bucket: str | None = None, dst_bucket: str | None = None
    ) -> dict[str, Any]:
        return self._transfer_folder(
            src, dst, overwrite=overwrite, bucket=bucket, dst_bucket=dst_bucket, delete_source=True
        )

    # ---------------------------------------------------------------- objects

    @_translated
    def read_object(self, key: str, max_bytes: int | None = None, bucket: str | None = None) -> dict[str, Any]:
        b = self._bucket(bucket)
        k = normalize_key(key)
        limit = self.settings.max_read_bytes
        if max_bytes is not None:
            limit = max(1, min(int(max_bytes), limit))
        try:
            head = self.client.head_object(Bucket=b, Key=k)
        except ClientError as exc:
            if str(exc.response.get("Error", {}).get("Code", "")) in _NOT_FOUND_CODES:
                raise StorageError(f"Object {k!r} not found in bucket {b!r}.") from exc
            raise
        size = int(head.get("ContentLength", 0))
        content_type = head.get("ContentType")
        truncated = size > limit
        if size == 0:
            data = b""
        else:
            kwargs: dict[str, Any] = {"Bucket": b, "Key": k}
            if truncated:
                kwargs["Range"] = f"bytes=0-{limit - 1}"
            data = self.client.get_object(**kwargs)["Body"].read()

        text = _decode_utf8(data, allow_partial_tail=truncated)
        result: dict[str, Any] = {
            "bucket": b,
            "key": k,
            "size": size,
            "content_type": content_type,
            "truncated": truncated,
            "returned_bytes": len(data),
        }
        if text is not None:
            result.update({"encoding": "text", "content": text})
        else:
            result.update({"encoding": "base64", "content": base64.b64encode(data).decode("ascii")})
        return result

    @_translated
    def write_object(
        self,
        key: str,
        content: str,
        encoding: str = "text",
        content_type: str | None = None,
        overwrite: bool = False,
        bucket: str | None = None,
    ) -> dict[str, Any]:
        self._require_writable()
        b = self._bucket(bucket)
        k = normalize_key(key)
        if encoding == "text":
            body = content.encode("utf-8")
            default_type = "text/plain; charset=utf-8"
        elif encoding == "base64":
            try:
                body = base64.b64decode(content, validate=True)
            except (binascii.Error, ValueError) as exc:
                raise StorageError(f"`content` is not valid base64: {exc}") from exc
            default_type = "application/octet-stream"
        else:
            raise StorageError("`encoding` must be 'text' or 'base64'.")
        if not overwrite and self._exists(b, k):
            raise StorageError(f"Object {k!r} already exists in bucket {b!r}; pass overwrite=true to replace it.")
        self.client.put_object(Bucket=b, Key=k, Body=body, ContentType=content_type or _guess_type(k, default_type))
        return {"bucket": b, "key": k, "size": len(body)}

    @_translated
    def delete_object(self, key: str, bucket: str | None = None) -> dict[str, Any]:
        self._require_writable()
        b = self._bucket(bucket)
        k = normalize_key(key)
        if not self._exists(b, k):
            return {"bucket": b, "key": k, "deleted": False, "reason": "not found"}
        self.client.delete_object(Bucket=b, Key=k)
        return {"bucket": b, "key": k, "deleted": True}

    @_translated
    def delete_objects(self, keys: list[str], bucket: str | None = None) -> dict[str, Any]:
        self._require_writable()
        b = self._bucket(bucket)
        normalized = list(dict.fromkeys(normalize_key(k) for k in keys))
        if not normalized:
            raise StorageError("`keys` must contain at least one object key.")
        deleted, failed = self._delete_keys(b, normalized)
        return {"bucket": b, "requested": len(normalized), "deleted": deleted, "failed": failed}

    def _transfer_object(
        self,
        src_key: str,
        dst_key: str,
        *,
        overwrite: bool,
        bucket: str | None,
        dst_bucket: str | None,
        delete_source: bool,
    ) -> dict[str, Any]:
        self._require_writable()
        sb = self._bucket(bucket)
        db = (dst_bucket or "").strip() or sb
        sk = normalize_key(src_key)
        dk = normalize_key(dst_key)
        if (sb, sk) == (db, dk):
            raise StorageError("Source and destination are the same object.")
        if not self._exists(sb, sk):
            raise StorageError(f"Object {sk!r} not found in bucket {sb!r}.")
        if not overwrite and self._exists(db, dk):
            raise StorageError(f"Object {dk!r} already exists in bucket {db!r}; pass overwrite=true to replace it.")
        self._copy(sb, sk, db, dk)
        if delete_source:
            self.client.delete_object(Bucket=sb, Key=sk)
        return {"source_bucket": sb, "source": sk, "destination_bucket": db, "destination": dk, "moved": delete_source}

    @_translated
    def copy_object(
        self, src_key: str, dst_key: str, overwrite: bool = False, bucket: str | None = None,
        dst_bucket: str | None = None,
    ) -> dict[str, Any]:
        return self._transfer_object(
            src_key, dst_key, overwrite=overwrite, bucket=bucket, dst_bucket=dst_bucket, delete_source=False
        )

    @_translated
    def move_object(
        self, src_key: str, dst_key: str, overwrite: bool = False, bucket: str | None = None,
        dst_bucket: str | None = None,
    ) -> dict[str, Any]:
        return self._transfer_object(
            src_key, dst_key, overwrite=overwrite, bucket=bucket, dst_bucket=dst_bucket, delete_source=True
        )

    @_translated
    def presign_url(
        self, key: str, expires_in: int = 3600, method: str = "get", bucket: str | None = None
    ) -> dict[str, Any]:
        method = method.lower()
        if method not in {"get", "put"}:
            raise StorageError("`method` must be 'get' or 'put'.")
        if method == "put":
            self._require_writable()  # a presigned PUT is a write capability
        b = self._bucket(bucket)
        k = normalize_key(key)
        seconds = max(1, min(int(expires_in), _MAX_PRESIGN_SECONDS))
        url = self.client.generate_presigned_url(
            "get_object" if method == "get" else "put_object",
            Params={"Bucket": b, "Key": k},
            ExpiresIn=seconds,
        )
        return {"bucket": b, "key": k, "method": method.upper(), "expires_in": seconds, "url": url}

    # ----------------------------------------------------- local file transfer

    @_translated
    def upload_file(
        self, local_path: str, key: str = "", overwrite: bool = False, bucket: str | None = None
    ) -> dict[str, Any]:
        self._require_writable()
        b = self._bucket(bucket)
        path = self._local_path(local_path)
        if not path.is_file():
            raise StorageError(f"Local file not found: {path}")
        if not key or key.endswith("/"):  # folder destination -> keep the file name
            k = normalize_key(normalize_prefix(key) + path.name)
        else:
            k = normalize_key(key)
        if not overwrite and self._exists(b, k):
            raise StorageError(f"Object {k!r} already exists in bucket {b!r}; pass overwrite=true to replace it.")
        self.client.upload_file(str(path), b, k, ExtraArgs={"ContentType": _guess_type(k)})
        return {"bucket": b, "key": k, "size": path.stat().st_size, "local_path": str(path)}

    @_translated
    def download_file(
        self, key: str, local_path: str, overwrite: bool = False, bucket: str | None = None
    ) -> dict[str, Any]:
        b = self._bucket(bucket)
        k = normalize_key(key)
        path = self._local_path(local_path)
        if path.is_dir() or local_path.endswith(("/", os.sep)):
            path = path / PurePosixPath(k).name
        if path.exists() and not overwrite:
            raise StorageError(f"Local file {path} already exists; pass overwrite=true to replace it.")
        if not self._exists(b, k):
            raise StorageError(f"Object {k!r} not found in bucket {b!r}.")
        path.parent.mkdir(parents=True, exist_ok=True)
        self.client.download_file(b, k, str(path))
        return {"bucket": b, "key": k, "local_path": str(path), "size": path.stat().st_size}

    @_translated
    def upload_folder(
        self, local_dir: str, prefix: str = "", overwrite: bool = False, bucket: str | None = None
    ) -> dict[str, Any]:
        self._require_writable()
        b = self._bucket(bucket)
        p = normalize_prefix(prefix)
        root = self._local_path(local_dir)
        if not root.is_dir():
            raise StorageError(f"Local directory not found: {root}")

        files: list[tuple[Path, str]] = []
        empty_dirs: list[str] = []
        skipped: list[str] = []
        for dirpath, dirnames, filenames in os.walk(root, followlinks=False):
            here = Path(dirpath)
            for name in list(dirnames):
                if (here / name).is_symlink():  # never follow symlinks out of the tree
                    skipped.append((here / name).relative_to(root).as_posix())
                    dirnames.remove(name)
            for name in filenames:
                file_path = here / name
                rel = file_path.relative_to(root).as_posix()
                if file_path.is_symlink() or not file_path.is_file():
                    skipped.append(rel)
                else:
                    files.append((file_path, p + rel))
            if here != root and not dirnames and not filenames:
                empty_dirs.append(p + here.relative_to(root).as_posix() + "/")

        if not overwrite:
            existing = {o["Key"] for o in self._iter_objects(b, p)}
            clashes = [k for _, k in files if k in existing]
            if clashes:
                raise StorageError(
                    f"{len(clashes)} object(s) already exist in the destination (e.g. {clashes[:3]}); "
                    "pass overwrite=true to replace them. Nothing was uploaded."
                )

        uploaded = 0
        total = 0
        for file_path, key in files:
            try:
                self.client.upload_file(str(file_path), b, key, ExtraArgs={"ContentType": _guess_type(key)})
            except (ClientError, S3UploadFailedError) as exc:
                raise StorageError(f"Upload of {key!r} failed after {uploaded}/{len(files)} file(s): {exc}") from exc
            uploaded += 1
            total += file_path.stat().st_size
        for marker in empty_dirs:
            self.client.put_object(Bucket=b, Key=marker, Body=b"", ContentType="application/x-directory")
        return {
            "bucket": b,
            "destination": p,
            "uploaded_files": uploaded,
            "created_empty_folders": len(empty_dirs),
            "total_bytes": total,
            "skipped": skipped[:20],
            "skipped_count": len(skipped),
        }

    @_translated
    def download_folder(
        self, prefix: str, local_dir: str, overwrite: bool = False, bucket: str | None = None
    ) -> dict[str, Any]:
        b = self._bucket(bucket)
        p = normalize_prefix(prefix)
        root = self._local_path(local_dir)
        objects = list(self._iter_objects(b, p))
        if not objects:
            raise StorageError(f"Folder {p!r} not found (or empty) in bucket {b!r}.")

        plan: list[tuple[str, Path, bool]] = []
        skipped: list[str] = []
        for obj in objects:
            key = obj["Key"]
            rel = key[len(p) :]
            if not rel:
                continue  # the folder's own marker
            target = safe_join(root, rel)
            if target is None:  # key like '../x' would escape the destination
                skipped.append(key)
                continue
            plan.append((key, target, key.endswith("/")))

        if not overwrite:
            clashes = [str(t) for _, t, is_dir in plan if not is_dir and t.exists()]
            if clashes:
                raise StorageError(
                    f"{len(clashes)} local file(s) already exist (e.g. {clashes[:3]}); "
                    "pass overwrite=true to replace them. Nothing was downloaded."
                )

        root.mkdir(parents=True, exist_ok=True)
        downloaded = 0
        total = 0
        folders = 0
        for key, target, is_dir in plan:
            if is_dir:
                target.mkdir(parents=True, exist_ok=True)
                folders += 1
                continue
            target.parent.mkdir(parents=True, exist_ok=True)
            self.client.download_file(b, key, str(target))
            downloaded += 1
            total += target.stat().st_size
        return {
            "bucket": b,
            "source": p,
            "local_dir": str(root),
            "downloaded_files": downloaded,
            "created_folders": folders,
            "total_bytes": total,
            "skipped_unsafe_keys": skipped[:20],
            "skipped_count": len(skipped),
        }


def _decode_utf8(data: bytes, *, allow_partial_tail: bool) -> str | None:
    """Decode as UTF-8, tolerating a multi-byte char cut by a range read; ``None`` if binary."""
    if b"\x00" in data:
        return None
    for trim in range(0, 4 if allow_partial_tail else 1):
        try:
            return (data[: len(data) - trim] if trim else data).decode("utf-8")
        except UnicodeDecodeError:
            continue
    return None

from __future__ import annotations

import base64
from pathlib import Path

import pytest
from botocore.exceptions import ClientError

from conftest import all_keys
from mcp_bucket_manage.storage import Storage, StorageError, normalize_key, normalize_prefix, safe_join


def put(admin, bucket: str, key: str, body: bytes = b"data") -> None:
    admin.put_object(Bucket=bucket, Key=key, Body=body)


# ------------------------------------------------------------------ path helpers


def test_normalize_prefix_and_key():
    assert normalize_prefix("") == ""
    assert normalize_prefix("/") == ""
    assert normalize_prefix("a/b") == "a/b/"
    assert normalize_prefix("/a/b//") == "a/b/"
    assert normalize_key("/a/b.txt") == "a/b.txt"
    for bad in ("a/../b", "..", "./x"):
        with pytest.raises(StorageError, match="segments"):
            normalize_prefix(bad)
        with pytest.raises(StorageError, match="segments"):
            normalize_key(bad)
    with pytest.raises(StorageError, match="folder"):
        normalize_key("a/b/")
    with pytest.raises(StorageError, match="empty"):
        normalize_key("")
    with pytest.raises(StorageError, match="empty"):
        normalize_prefix("", allow_root=False)


def test_safe_join_blocks_escapes(tmp_path: Path):
    assert safe_join(tmp_path, "a/b.txt") == (tmp_path / "a" / "b.txt").resolve()
    assert safe_join(tmp_path, "/abs/looking.txt") == (tmp_path / "abs" / "looking.txt").resolve()
    assert safe_join(tmp_path, "../evil.txt") is None
    assert safe_join(tmp_path, "a/../../evil.txt") is None
    assert safe_join(tmp_path, ".") is None


# ------------------------------------------------------------- listing / folders


def test_create_folder_and_list(storage: Storage):
    created = storage.create_folder("docs/2025")
    assert created["folder"] == "docs/2025/"
    assert created["created"] is True

    again = storage.create_folder("/docs/2025/")
    assert again["created"] is False
    assert again["already_exists"] is True

    assert storage.list_objects()["folders"] == ["docs/"]
    assert storage.list_objects("docs")["folders"] == ["docs/2025/"]
    inner = storage.list_objects("docs/2025")
    assert inner["folders"] == [] and inner["files"] == []  # the marker itself is hidden


def test_implicit_folder_counts_as_existing(storage: Storage, admin, bucket: str):
    put(admin, bucket, "implicit/file.txt")
    assert storage.create_folder("implicit")["already_exists"] is True
    assert "implicit/" not in all_keys(admin, bucket)  # no marker was added


def test_list_one_level_vs_recursive(storage: Storage, admin, bucket: str):
    put(admin, bucket, "root.txt")
    put(admin, bucket, "a/one.txt")
    put(admin, bucket, "a/b/two.txt")
    storage.create_folder("a/empty")

    top = storage.list_objects()
    assert [f["key"] for f in top["files"]] == ["root.txt"]
    assert top["folders"] == ["a/"]

    a = storage.list_objects("a")
    assert [f["key"] for f in a["files"]] == ["a/one.txt"]
    assert a["folders"] == ["a/b/", "a/empty/"]

    rec = storage.list_objects("a", recursive=True)
    assert sorted(f["key"] for f in rec["files"]) == ["a/b/two.txt", "a/one.txt"]
    assert "a/empty/" in rec["folders"]
    first = rec["files"][0]
    assert {"key", "size", "last_modified", "etag"} <= first.keys()


def test_list_pagination(storage: Storage):
    for i in range(5):
        storage.write_object(f"p/f{i}.txt", "x")
    seen: list[str] = []
    token = None
    pages = 0
    while True:
        page = storage.list_objects("p", limit=2, next_token=token)
        pages += 1
        seen += [f["key"] for f in page["files"]]
        if not page["is_truncated"]:
            break
        token = page["next_token"]
        assert token
    assert pages == 3
    assert seen == [f"p/f{i}.txt" for i in range(5)]


def test_find_objects_and_folder_stats(storage: Storage):
    storage.write_object("reports/2024/jan.csv", "aaaa")
    storage.write_object("reports/2024/feb.csv", "bb")
    storage.write_object("reports/notes.txt", "c")
    storage.create_folder("reports/empty")

    by_name = storage.find_objects("*.csv")
    assert sorted(f["key"] for f in by_name["files"]) == ["reports/2024/feb.csv", "reports/2024/jan.csv"]
    by_path = storage.find_objects("2024/*", prefix="reports")
    assert len(by_path["files"]) == 2
    assert storage.find_objects("*.csv", limit=1)["truncated"] is True
    with pytest.raises(StorageError, match="Pattern"):
        storage.find_objects("")

    stats = storage.folder_stats("reports")
    assert stats["file_count"] == 3
    assert stats["total_size"] == 7
    assert stats["folder_marker_count"] == 1


# -------------------------------------------------------------------- objects


def test_write_read_text_roundtrip(storage: Storage, admin, bucket: str):
    r = storage.write_object("notes/hello.txt", "zażółć gęślą jaźń")
    assert r["size"] == len("zażółć gęślą jaźń".encode())
    got = storage.read_object("notes/hello.txt")
    assert got["encoding"] == "text"
    assert got["content"] == "zażółć gęślą jaźń"
    assert got["truncated"] is False
    assert storage.stat_object("notes/hello.txt")["content_type"].startswith("text/plain")


def test_write_read_binary_base64(storage: Storage):
    blob = bytes(range(256))
    storage.write_object("bin/data.bin", base64.b64encode(blob).decode(), encoding="base64")
    got = storage.read_object("bin/data.bin")
    assert got["encoding"] == "base64"
    assert base64.b64decode(got["content"]) == blob
    with pytest.raises(StorageError, match="base64"):
        storage.write_object("bin/bad.bin", "!!not base64!!", encoding="base64")
    with pytest.raises(StorageError, match="encoding"):
        storage.write_object("bin/x", "a", encoding="rot13")


def test_read_truncates_without_splitting_utf8(storage: Storage):
    storage.write_object("big.txt", "ą" * 100)  # 200 bytes
    got = storage.read_object("big.txt", max_bytes=51)  # cuts a 2-byte char in half
    assert got["truncated"] is True
    assert got["encoding"] == "text"
    assert got["content"] == "ą" * 25
    assert got["size"] == 200


def test_read_empty_object_and_server_cap(make_settings, bucket: str, admin):
    put(admin, bucket, "empty.txt", b"")
    put(admin, bucket, "long.txt", b"x" * 50)
    capped = Storage(make_settings(bucket=bucket, max_read_bytes=10))
    assert capped.read_object("empty.txt")["content"] == ""
    got = capped.read_object("long.txt", max_bytes=1_000_000)  # cannot exceed the server cap
    assert got["returned_bytes"] == 10 and got["truncated"] is True


def test_overwrite_guard(storage: Storage):
    storage.write_object("a.txt", "one")
    with pytest.raises(StorageError, match="overwrite=true"):
        storage.write_object("a.txt", "two")
    assert storage.read_object("a.txt")["content"] == "one"
    storage.write_object("a.txt", "two", overwrite=True)
    assert storage.read_object("a.txt")["content"] == "two"


def test_not_found_messages(storage: Storage):
    with pytest.raises(StorageError, match="not found"):
        storage.stat_object("nope.txt")
    with pytest.raises(StorageError, match="not found"):
        storage.read_object("nope.txt")
    with pytest.raises(StorageError, match="not found"):
        storage.copy_object("nope.txt", "other.txt")


def test_copy_and_move_object(storage: Storage, admin, bucket: str):
    storage.write_object("src/a.txt", "payload")
    storage.copy_object("src/a.txt", "dst/a.txt")
    assert all_keys(admin, bucket) == ["dst/a.txt", "src/a.txt"]
    with pytest.raises(StorageError, match="already exists"):
        storage.copy_object("src/a.txt", "dst/a.txt")
    with pytest.raises(StorageError, match="same object"):
        storage.copy_object("src/a.txt", "/src/a.txt", overwrite=True)

    storage.move_object("src/a.txt", "moved/b.txt")
    assert all_keys(admin, bucket) == ["dst/a.txt", "moved/b.txt"]
    assert storage.read_object("moved/b.txt")["content"] == "payload"


def test_copy_object_across_buckets(storage: Storage, make_bucket, admin):
    other = make_bucket()
    storage.write_object("x.txt", "hi")
    storage.copy_object("x.txt", "y.txt", dst_bucket=other)
    assert all_keys(admin, other) == ["y.txt"]


def test_delete_object(storage: Storage, admin, bucket: str):
    storage.write_object("gone.txt", "x")
    assert storage.delete_object("gone.txt")["deleted"] is True
    again = storage.delete_object("gone.txt")
    assert again["deleted"] is False and again["reason"] == "not found"
    with pytest.raises(StorageError, match="folder"):
        storage.delete_object("some/folder/")
    assert all_keys(admin, bucket) == []


def test_delete_objects_bulk(storage: Storage, admin, bucket: str):
    for i in range(5):
        put(admin, bucket, f"k{i}")
    res = storage.delete_objects(["k0", "/k1", "k1", "k2"])
    assert res["requested"] == 3 and res["deleted"] == 3 and res["failed"] == []
    assert all_keys(admin, bucket) == ["k3", "k4"]
    with pytest.raises(StorageError, match="at least one"):
        storage.delete_objects([])


# -------------------------------------------------------------- folder deletion


def test_delete_folder_requires_recursive_when_not_empty(storage: Storage, admin, bucket: str):
    storage.create_folder("keep/sub")
    put(admin, bucket, "keep/file.txt")
    with pytest.raises(StorageError, match="recursive=true"):
        storage.delete_folder("keep")
    assert "keep/file.txt" in all_keys(admin, bucket)

    res = storage.delete_folder("keep", recursive=True)
    assert res["found"] is True and res["deleted"] == 2 and res["failed"] == []  # keep/sub/ marker + keep/file.txt
    assert all_keys(admin, bucket) == []


def test_delete_empty_folder_without_recursive(storage: Storage, admin, bucket: str):
    storage.create_folder("empty")
    assert storage.delete_folder("empty")["deleted"] == 1
    assert all_keys(admin, bucket) == []
    assert storage.delete_folder("empty")["found"] is False


def test_delete_folder_leaves_sibling_with_same_name_prefix(storage: Storage, admin, bucket: str):
    put(admin, bucket, "data/a.txt")
    put(admin, bucket, "data-backup/a.txt")
    storage.delete_folder("data", recursive=True)
    assert all_keys(admin, bucket) == ["data-backup/a.txt"]


def test_delete_folder_refuses_bucket_root(storage: Storage):
    for root in ("", "/", None):
        with pytest.raises(StorageError, match="root"):
            storage.delete_folder(root or "", recursive=True)


def test_bulk_delete_is_batched(storage: Storage, admin, bucket: str, monkeypatch: pytest.MonkeyPatch):
    for i in range(10):
        put(admin, bucket, f"batch/{i}")
    storage.delete_batch_size = 3
    calls: list[int] = []
    real = storage.client.delete_objects

    def spy(**kwargs):
        calls.append(len(kwargs["Delete"]["Objects"]))
        return real(**kwargs)

    monkeypatch.setattr(storage.client, "delete_objects", spy)
    res = storage.delete_folder("batch", recursive=True)
    assert calls == [3, 3, 3, 1]
    assert res["deleted"] == 10
    assert all_keys(admin, bucket) == []


def test_bulk_delete_falls_back_to_single_deletes(storage: Storage, admin, bucket: str, monkeypatch):
    """Swift/Ceph may reject DeleteObjects (checksum / Content-MD5); we must still delete."""
    for i in range(4):
        put(admin, bucket, f"f/{i}")

    bulk_calls: list[int] = []

    def reject(**_kwargs):
        bulk_calls.append(1)
        raise ClientError({"Error": {"Code": "MissingContentMD5", "Message": "nope"}}, "DeleteObjects")

    storage.delete_batch_size = 2  # two chunks, but bulk must only be attempted once per call
    monkeypatch.setattr(storage.client, "delete_objects", reject)
    res = storage.delete_folder("f", recursive=True)
    assert res["deleted"] == 4 and res["failed"] == []
    assert len(bulk_calls) == 1
    assert all_keys(admin, bucket) == []


def test_delete_reports_partial_failures(storage: Storage, admin, bucket: str, monkeypatch):
    for key in ("p/ok", "p/bad"):
        put(admin, bucket, key)

    def reject_bulk(**_kwargs):
        raise ClientError({"Error": {"Code": "NotImplemented", "Message": "x"}}, "DeleteObjects")

    real_delete = storage.client.delete_object

    def flaky(**kwargs):
        if kwargs["Key"] == "p/bad":
            raise ClientError({"Error": {"Code": "AccessDenied", "Message": "denied"}}, "DeleteObject")
        return real_delete(**kwargs)

    monkeypatch.setattr(storage.client, "delete_objects", reject_bulk)
    monkeypatch.setattr(storage.client, "delete_object", flaky)
    res = storage.delete_folder("p", recursive=True)
    assert res["deleted"] == 1
    assert res["failed"] == [{"key": "p/bad", "code": "AccessDenied", "message": "denied"}]


# ------------------------------------------------------------ folder copy / move


def test_copy_folder(storage: Storage, admin, bucket: str):
    put(admin, bucket, "src/a.txt", b"A")
    put(admin, bucket, "src/sub/b.txt", b"B")
    storage.create_folder("src/empty")

    res = storage.copy_folder("src", "dst")
    assert res["copied"] == 3  # a.txt, sub/b.txt and the empty/ marker
    assert all_keys(admin, bucket, "dst/") == ["dst/a.txt", "dst/empty/", "dst/sub/b.txt"]
    assert len(all_keys(admin, bucket, "src/")) == 3  # source untouched
    assert storage.read_object("dst/sub/b.txt")["content"] == "B"


def test_move_folder_is_rename(storage: Storage, admin, bucket: str):
    put(admin, bucket, "old/a.txt", b"A")
    put(admin, bucket, "old/deep/b.txt", b"B")
    res = storage.move_folder("old", "new/place")
    assert res["moved"] is True and res["copied"] == 2 and res["source_deleted"] == 2
    assert all_keys(admin, bucket) == ["new/place/a.txt", "new/place/deep/b.txt"]


def test_copy_folder_conflict_is_all_or_nothing(storage: Storage, admin, bucket: str):
    put(admin, bucket, "s/a.txt", b"new")
    put(admin, bucket, "s/b.txt", b"new")
    put(admin, bucket, "d/b.txt", b"existing")
    with pytest.raises(StorageError, match="already exist"):
        storage.copy_folder("s", "d")
    assert all_keys(admin, bucket, "d/") == ["d/b.txt"]  # nothing was copied
    assert storage.read_object("d/b.txt")["content"] == "existing"

    storage.copy_folder("s", "d", overwrite=True)
    assert storage.read_object("d/b.txt")["content"] == "new"


def test_folder_transfer_guards(storage: Storage, admin, bucket: str):
    put(admin, bucket, "a/b/x.txt")
    for src, dst in (("a", "a/inside"), ("a/b", "a"), ("a", "a")):
        with pytest.raises(StorageError, match="nested"):
            storage.move_folder(src, dst)
    with pytest.raises(StorageError, match="not found"):
        storage.copy_folder("missing", "elsewhere")
    with pytest.raises(StorageError, match="empty"):
        storage.copy_folder("", "elsewhere")
    assert all_keys(admin, bucket) == ["a/b/x.txt"]


def test_move_folder_across_buckets(storage: Storage, make_bucket, admin, bucket: str):
    other = make_bucket()
    put(admin, bucket, "m/a.txt")
    storage.move_folder("m", "m", dst_bucket=other)  # same path, different bucket is allowed
    assert all_keys(admin, bucket) == []
    assert all_keys(admin, other) == ["m/a.txt"]


# ---------------------------------------------------------------- local transfer


def test_upload_and_download_file(storage: Storage, tmp_path: Path, admin, bucket: str):
    src = tmp_path / "report.csv"
    src.write_text("a,b\n1,2\n")

    up = storage.upload_file(str(src), "data/")  # folder destination keeps the file name
    assert up["key"] == "data/report.csv"
    assert storage.stat_object("data/report.csv")["content_type"] == "text/csv"
    with pytest.raises(StorageError, match="already exists"):
        storage.upload_file(str(src), "data/report.csv")
    storage.upload_file(str(src), "data/report.csv", overwrite=True)

    dest = tmp_path / "out"
    dest.mkdir()
    down = storage.download_file("data/report.csv", str(dest))  # existing dir -> keep name
    assert Path(down["local_path"]).read_text() == "a,b\n1,2\n"
    with pytest.raises(StorageError, match="already exists"):
        storage.download_file("data/report.csv", str(dest / "report.csv"))
    storage.download_file("data/report.csv", str(tmp_path / "nested" / "copy.csv"))
    assert (tmp_path / "nested" / "copy.csv").exists()
    with pytest.raises(StorageError, match="not found"):
        storage.download_file("missing.csv", str(tmp_path / "x"))
    with pytest.raises(StorageError, match="Local file not found"):
        storage.upload_file(str(tmp_path / "nope.txt"), "x")


def test_upload_folder_and_download_folder(storage: Storage, tmp_path: Path, admin, bucket: str):
    tree = tmp_path / "tree"
    (tree / "sub" / "deeper").mkdir(parents=True)
    (tree / "empty_dir").mkdir()
    (tree / "top.txt").write_text("top")
    (tree / "sub" / "deeper" / "leaf.txt").write_text("leaf")
    outside = tmp_path / "outside.txt"
    outside.write_text("secret")
    (tree / "link.txt").symlink_to(outside)  # must not be followed

    res = storage.upload_folder(str(tree), "backup")
    assert res["uploaded_files"] == 2
    assert res["created_empty_folders"] == 1
    assert res["skipped"] == ["link.txt"]
    assert all_keys(admin, bucket) == ["backup/empty_dir/", "backup/sub/deeper/leaf.txt", "backup/top.txt"]

    with pytest.raises(StorageError, match="already exist"):
        storage.upload_folder(str(tree), "backup")

    restored = tmp_path / "restored"
    down = storage.download_folder("backup", str(restored))
    assert down["downloaded_files"] == 2
    assert (restored / "top.txt").read_text() == "top"
    assert (restored / "sub" / "deeper" / "leaf.txt").read_text() == "leaf"
    assert (restored / "empty_dir").is_dir()
    with pytest.raises(StorageError, match="already exist"):
        storage.download_folder("backup", str(restored))
    storage.download_folder("backup", str(restored), overwrite=True)


def test_download_folder_skips_keys_escaping_destination(storage: Storage, tmp_path: Path, monkeypatch):
    """Object keys are attacker-controlled; '../' must never write outside the target dir."""
    objects = [{"Key": "f/ok.txt", "Size": 1}, {"Key": "f/../evil.txt", "Size": 1}, {"Key": "f//abs.txt", "Size": 1}]
    monkeypatch.setattr(storage, "_iter_objects", lambda bucket, prefix: iter(objects))
    downloaded: list[str] = []
    monkeypatch.setattr(storage.client, "download_file", lambda b, key, path: (downloaded.append(path), Path(path).write_text("x")))

    target = tmp_path / "dest"
    res = storage.download_folder("f", str(target))
    assert res["skipped_unsafe_keys"] == ["f/../evil.txt"]
    assert sorted(Path(p).relative_to(target.resolve()).as_posix() for p in downloaded) == ["abs.txt", "ok.txt"]
    assert not (tmp_path / "evil.txt").exists()


def test_local_root_confines_local_paths(make_settings, bucket: str, tmp_path: Path):
    root = (tmp_path / "sandbox").resolve()
    root.mkdir()
    (root / "ok.txt").write_text("ok")
    outside = tmp_path / "outside.txt"
    outside.write_text("nope")
    st = Storage(make_settings(bucket=bucket, local_root=root))

    assert st.upload_file("ok.txt", "ok.txt")["size"] == 2  # relative -> inside the root
    for bad in (str(outside), "../outside.txt", "/etc/hostname"):
        with pytest.raises(StorageError, match="outside the allowed root"):
            st.upload_file(bad, "x.txt")
        with pytest.raises(StorageError, match="outside the allowed root"):
            st.download_file("ok.txt", bad)
    with pytest.raises(StorageError, match="outside the allowed root"):
        st.download_folder("", str(tmp_path))
    st.download_file("ok.txt", "copy.txt")
    assert (root / "copy.txt").read_text() == "ok"


# --------------------------------------------------------------- session / config


def test_read_only_mode_blocks_every_write(make_settings, bucket: str, admin, tmp_path: Path):
    put(admin, bucket, "a.txt")
    st = Storage(make_settings(bucket=bucket, read_only=True))
    local = tmp_path / "f.txt"
    local.write_text("x")
    calls = [
        lambda: st.create_folder("x"),
        lambda: st.delete_folder("x", recursive=True),
        lambda: st.copy_folder("a", "b"),
        lambda: st.move_folder("a", "b"),
        lambda: st.write_object("k", "v"),
        lambda: st.upload_file(str(local), "k"),
        lambda: st.upload_folder(str(tmp_path), "p"),
        lambda: st.copy_object("a.txt", "b.txt"),
        lambda: st.move_object("a.txt", "b.txt"),
        lambda: st.delete_object("a.txt"),
        lambda: st.delete_objects(["a.txt"]),
        lambda: st.presign_url("a.txt", method="put"),
    ]
    for call in calls:
        with pytest.raises(StorageError, match="read-only"):
            call()
    # reads keep working
    assert [f["key"] for f in st.list_objects()["files"]] == ["a.txt"]
    assert st.read_object("a.txt")["content"] == "data"
    assert st.presign_url("a.txt")["method"] == "GET"
    st.download_file("a.txt", str(tmp_path / "dl.txt"))
    assert all_keys(admin, bucket) == ["a.txt"]


def test_current_bucket_switching(make_settings, make_bucket, admin):
    first, second = make_bucket(), make_bucket()
    st = Storage(make_settings(bucket=first))
    st.write_object("in-first.txt", "1")
    assert st.get_current_bucket() == {"current_bucket": first}

    assert st.set_current_bucket(second)["current_bucket"] == second
    st.write_object("in-second.txt", "2")
    assert all_keys(admin, first) == ["in-first.txt"]
    assert all_keys(admin, second) == ["in-second.txt"]
    st.write_object("explicit.txt", "3", bucket=first)  # explicit bucket wins
    assert all_keys(admin, first) == ["explicit.txt", "in-first.txt"]

    with pytest.raises(StorageError, match="NoSuchBucket|404|does not exist|Not Found"):
        st.set_current_bucket("definitely-not-a-bucket")
    assert st.get_current_bucket()["current_bucket"] == second  # unchanged after a failed switch
    assert {b["name"] for b in st.list_buckets()["buckets"]} >= {first, second}


def test_no_bucket_selected_message(make_settings):
    st = Storage(make_settings(bucket=None))
    with pytest.raises(StorageError, match="No bucket selected"):
        st.list_objects()


def test_missing_credentials_message(make_settings):
    st = Storage(make_settings(access_key=None, secret_key=None, bucket="b"))
    with pytest.raises(StorageError, match="AWS_ACCESS_KEY_ID"):
        st.list_objects()
    info = st.info()  # info must work without credentials and never leak secrets
    assert info["credentials_configured"] is False
    assert "secret" not in " ".join(map(str, info.values())).lower()


def test_server_errors_are_translated_with_hints(make_settings):
    """Server errors become readable StorageErrors, not raw botocore exceptions."""
    st = Storage(make_settings(bucket="no-such-bucket-xyz"))
    with pytest.raises(StorageError) as info:
        st.list_objects()
    assert "NoSuchBucket" in str(info.value)
    assert "set_current_bucket" in str(info.value)  # hint for the LLM


def test_presign_url(storage: Storage, bucket: str):
    storage.write_object("share/me.txt", "hello")
    got = storage.presign_url("share/me.txt", expires_in=120)
    assert got["method"] == "GET" and got["expires_in"] == 120
    assert f"/{bucket}/share/me.txt" in got["url"]
    assert "X-Amz-Signature=" in got["url"]
    assert "X-Amz-Expires=120" in got["url"]
    assert storage.presign_url("share/me.txt", method="put")["method"] == "PUT"
    with pytest.raises(StorageError, match="method"):
        storage.presign_url("share/me.txt", method="delete")


def test_info_never_reveals_secret(storage: Storage):
    info = storage.info()
    assert info["current_bucket"] == storage.get_current_bucket()["current_bucket"]
    assert info["access_key"] == "test…"
    assert "testing-secret" not in str(info)

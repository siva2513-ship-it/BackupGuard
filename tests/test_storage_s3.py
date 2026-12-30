"""Tests for S3Store using moto (mock S3 - no AWS credentials needed)."""

from __future__ import annotations

import random
import threading
import time
from pathlib import Path

import boto3
from botocore.exceptions import (
    ClientError,
    ConnectTimeoutError,
    EndpointConnectionError,
    NoCredentialsError,
)
from moto import mock_aws
import pytest

import backupguard.storage_s3 as s3_module
from backupguard.storage import (
    InvalidObjectPath,
    SourceReadError,
    StoreError,
    StoreUnreachable,
    StorePermissionDenied,
    ObjectNotFound,
)
from backupguard.storage_s3 import S3Store


def _make_bucket(s3_client, bucket_name: str, region: str = "us-east-1"):
    """Create an S3 bucket with versioning enabled."""
    if region == "us-east-1":
        s3_client.create_bucket(Bucket=bucket_name)
    else:
        s3_client.create_bucket(
            Bucket=bucket_name,
            CreateBucketConfiguration={"LocationConstraint": region},
        )
    s3_client.put_bucket_versioning(
        Bucket=bucket_name, VersioningConfiguration={"Status": "Enabled"}
    )


@mock_aws
def test_s3_store_initialize_and_info():
    """S3Store can initialize and report info."""
    s3_client = boto3.client("s3", region_name="us-east-1")
    bucket = "test-backup-bucket"
    _make_bucket(s3_client, bucket)

    store = S3Store(bucket, "backups/test")
    info = store.info()

    assert info.reachable is True
    assert info.kind == "s3"
    assert info.store_id != ""
    assert info.root == "s3://test-backup-bucket/backups/test"


@mock_aws
def test_s3_store_put_and_head(tmp_path):
    """S3Store can put and head objects."""
    s3_client = boto3.client("s3", region_name="us-east-1")
    bucket = "test-backup-bucket-2"
    _make_bucket(s3_client, bucket)

    store = S3Store(bucket, "backups/test")

    # Create a local file to upload
    local_file = tmp_path / "hello.txt"
    local_file.write_bytes(b"hello world\n")

    # Upload
    obj = store.put("data/v000001/hello.txt", local_file)
    assert obj.path == "data/v000001/hello.txt"
    assert obj.size == 12
    assert obj.version_id is not None

    # Head
    head = store.head("data/v000001/hello.txt")
    assert head is not None
    assert head.size == 12
    assert head.version_id == obj.version_id


@mock_aws
def test_s3_store_put_never_overwrites(tmp_path):
    """S3Store.put never overwrites existing objects."""
    s3_client = boto3.client("s3", region_name="us-east-1")
    bucket = "test-backup-bucket-3"
    _make_bucket(s3_client, bucket)

    store = S3Store(bucket, "backups/test")

    local_file = tmp_path / "hello.txt"
    local_file.write_bytes(b"hello world\n")

    # First upload
    store.put("data/v000001/hello.txt", local_file)

    # Second upload to same key should fail
    local_file.write_bytes(b"goodbye world\n")
    try:
        store.put("data/v000001/hello.txt", local_file)
        assert False, "Should have raised StoreError"
    except StoreError as exc:
        assert "already exists" in str(exc)


@mock_aws
def test_s3_store_head_missing(tmp_path):
    """S3Store.head returns None for missing objects."""
    s3_client = boto3.client("s3", region_name="us-east-1")
    bucket = "test-backup-bucket-4"
    _make_bucket(s3_client, bucket)

    store = S3Store(bucket, "backups/test")

    assert store.head("data/v000001/nonexistent.txt") is None


@mock_aws
def test_s3_store_list(tmp_path):
    """S3Store.list returns objects under a prefix."""
    s3_client = boto3.client("s3", region_name="us-east-1")
    bucket = "test-backup-bucket-5"
    _make_bucket(s3_client, bucket)

    store = S3Store(bucket, "backups/test")

    # Upload multiple files
    for i in range(5):
        local_file = tmp_path / f"file{i}.txt"
        local_file.write_bytes(f"content {i}".encode())
        store.put(f"data/v000001/file{i}.txt", local_file)

    # List all objects
    objects = store.list("data/v000001/")
    assert len(objects) == 5

    # Verify each object
    paths = {o.path for o in objects}
    for i in range(5):
        assert f"data/v000001/file{i}.txt" in paths


@mock_aws
def test_s3_store_get_and_range(tmp_path):
    """S3Store.get and get_range work correctly."""
    s3_client = boto3.client("s3", region_name="us-east-1")
    bucket = "test-backup-bucket-6"
    _make_bucket(s3_client, bucket)

    store = S3Store(bucket, "backups/test")

    content = b"hello world this is a test file for get_range"
    local_file = tmp_path / "test.txt"
    local_file.write_bytes(content)

    store.put("data/v000001/test.txt", local_file)

    # Full read
    data = store.get("data/v000001/test.txt")
    assert data == content

    # Range read
    range_data = store.get_range("data/v000001/test.txt", offset=6, length=5)
    assert range_data == b"world"


@mock_aws
def test_s3_store_get_with_version_id(tmp_path):
    """S3Store.get can read a specific version when version_id is provided."""
    s3_client = boto3.client("s3", region_name="us-east-1")
    bucket = "test-backup-bucket-7"
    _make_bucket(s3_client, bucket)

    store = S3Store(bucket, "backups/test")

    local_file = tmp_path / "test.txt"
    local_file.write_bytes(b"first version")

    obj1 = store.put("data/v000001/test.txt", local_file)
    assert obj1.version_id is not None

    local_file.write_bytes(b"second version")
    obj2 = store.put("data/v000002/test.txt", local_file)
    assert obj2.version_id is not None
    assert obj2.version_id != obj1.version_id

    # Read first version
    data_v1 = store.get("data/v000001/test.txt", version_id=obj1.version_id)
    assert data_v1 == b"first version"

    # Read second version
    data_v2 = store.get("data/v000002/test.txt", version_id=obj2.version_id)
    assert data_v2 == b"second version"


@mock_aws
def test_s3_store_unreachable_bucket(tmp_path):
    """A nonexistent bucket is reported as unreachable, as for a local store."""
    bucket = "nonexistent-bucket-12345"

    store = S3Store(bucket, "backups/test")

    assert store.info().reachable is False


@mock_aws
def test_s3_store_versioning_required(tmp_path):
    """S3Store requires versioning on the bucket."""
    s3_client = boto3.client("s3", region_name="us-east-1")
    bucket = "test-backup-bucket-no-versioning"
    # Create bucket WITHOUT versioning
    s3_client.create_bucket(Bucket=bucket)

    store = S3Store(bucket, "backups/test")

    try:
        store.put("data/v000001/test.txt", tmp_path / "test.txt")
        assert False, "Should have raised StoreError"
    except StoreError as exc:
        assert "versioning enabled" in str(exc).lower()


@mock_aws
def test_s3_store_rejects_bad_path(tmp_path):
    """S3Store rejects invalid object paths."""
    s3_client = boto3.client("s3", region_name="us-east-1")
    bucket = "test-backup-bucket-7"
    _make_bucket(s3_client, bucket)

    store = S3Store(bucket, "backups/test")

    local_file = tmp_path / "test.txt"
    local_file.write_bytes(b"test")

    # Absolute path should be rejected
    try:
        store.put("/absolute/path.txt", local_file)
        assert False, "Should have raised StoreError"
    except StoreError:
        pass

    # Path traversal should be rejected
    try:
        store.put("../escape.txt", tmp_path / "test.txt")
        assert False, "Should have raised StoreError"
    except StoreError:
        pass


@mock_aws
def test_s3_store_rejects_empty_path(tmp_path):
    """S3Store rejects empty object path."""
    s3_client = boto3.client("s3", region_name="us-east-1")
    bucket = "test-backup-bucket-9"
    _make_bucket(s3_client, bucket)

    store = S3Store(bucket, "backups/test")

    local_file = tmp_path / "test.txt"
    local_file.write_bytes(b"test")

    try:
        store.put("", local_file)
        assert False, "Should have raised StoreError for empty path"
    except StoreError:
        pass


@mock_aws
def test_s3_store_rejects_drive_letter_path(tmp_path):
    """S3Store rejects Windows drive-letter paths."""
    s3_client = boto3.client("s3", region_name="us-east-1")
    bucket = "test-backup-bucket-10"
    _make_bucket(s3_client, bucket)

    store = S3Store(bucket, "backups/test")

    local_file = tmp_path / "test.txt"
    local_file.write_bytes(b"test")

    try:
        store.put("C:/Users/file.txt", local_file)
        assert False, "Should have raised StoreError"
    except StoreError:
        pass


# ------------------------------------------------------------------
# Same behaviour as LocalDirStore, and one status per kind of failure
# ------------------------------------------------------------------


@pytest.fixture
def filled(tmp_path: Path):
    """A store holding ``data/a.txt``, with the prefix the IAM policy allows."""
    with mock_aws():
        _make_bucket(boto3.client("s3", region_name="us-east-1"), "bucket-one")
        store = S3Store("bucket-one", "backups")
        (tmp_path / "source.txt").write_bytes(b"hello world")
        store.put("data/a.txt", tmp_path / "source.txt")
        yield store


def _raise(error: Exception):
    def call(*args, **kwargs):
        raise error

    return call


def _client_error(code: str, http_status: int) -> ClientError:
    return ClientError(
        {"Error": {"Code": code}, "ResponseMetadata": {"HTTPStatusCode": http_status}}, "Op"
    )


def _operations(store: S3Store, source: Path):
    return [
        lambda: store.put("data/new.txt", source),
        lambda: store.head("data/a.txt"),
        lambda: store.list("data/"),
        lambda: store.get("data/a.txt"),
        lambda: store.get_range("data/a.txt", 0, 5),
    ]


def _break_client(store: S3Store, monkeypatch, error: Exception) -> None:
    for name in ("head_bucket", "get_bucket_versioning", "head_object", "put_object",
                 "get_object", "list_object_versions"):
        monkeypatch.setattr(store._s3, name, _raise(error))
    paginator = type("Paginator", (), {"paginate": staticmethod(_raise(error))})
    monkeypatch.setattr(store._s3, "get_paginator", lambda name: paginator)


def test_path_starting_with_the_store_prefix_is_kept(filled: S3Store, tmp_path: Path):
    path = "backups/ds/data/v000001/a.txt"
    filled.put(path, tmp_path / "source.txt")
    assert [obj.path for obj in filled.list("backups/ds/")] == [path]
    assert filled.head("ds/data/v000001/a.txt") is None


@pytest.mark.parametrize("offset, length, expected", [(0, 0, b""), (50, 5, b""), (6, 99, b"world")])
def test_range_edges(filled: S3Store, offset: int, length: int, expected: bytes):
    assert filled.get_range("data/a.txt", offset, length) == expected


def test_bad_ranges_are_refused(filled: S3Store):
    for offset, length in ((-3, 5), (0, -1)):
        with pytest.raises(ValueError):
            filled.get_range("data/a.txt", offset, length)
    with pytest.raises(ObjectNotFound):
        filled.get_range("data/missing.txt", 0, 0)


@pytest.mark.parametrize(
    "path", ["", ".", "./a", "a//b", "a/", "/a", "../a", "a/../b", "..\\a", "C:/a", "a" * 1100]
)
def test_invalid_paths_are_refused_everywhere(filled: S3Store, tmp_path: Path, path: str):
    for operation in (
        lambda: filled.put(path, tmp_path / "source.txt"),
        lambda: filled.head(path),
        lambda: filled.get(path),
        lambda: filled.get_range(path, 0, 1),
    ):
        with pytest.raises(InvalidObjectPath):
            operation()


@pytest.mark.parametrize(
    "error, expected",
    [
        (_client_error("AccessDenied", 403), StorePermissionDenied),
        (_client_error("403", 403), StorePermissionDenied),
        (_client_error("ExpiredToken", 400), StorePermissionDenied),
        (NoCredentialsError(), StorePermissionDenied),
        (_client_error("NoSuchBucket", 404), StoreUnreachable),
        (_client_error("SlowDown", 503), StoreUnreachable),
        (_client_error("InternalError", 500), StoreUnreachable),
        (ConnectTimeoutError(endpoint_url="x"), StoreUnreachable),
        (EndpointConnectionError(endpoint_url="x"), StoreUnreachable),
    ],
)
def test_failures_have_the_right_status(filled, tmp_path, monkeypatch, error, expected):
    _break_client(filled, monkeypatch, error)
    for operation in _operations(filled, tmp_path / "source.txt"):
        with pytest.raises(expected):
            operation()
    if expected is StoreUnreachable:
        assert filled.info().reachable is False


def test_missing_bucket_is_never_a_missing_file(filled: S3Store, tmp_path: Path, monkeypatch):
    # A HEAD response has no body, so real S3 reports only "404" for both.
    _break_client(filled, monkeypatch, _client_error("404", 404))
    for operation in _operations(filled, tmp_path / "source.txt"):
        with pytest.raises(StoreUnreachable):
            operation()


def test_connection_lost_while_reading_the_body(filled: S3Store, monkeypatch):
    body = type("Body", (), {"read": _raise(ConnectTimeoutError(endpoint_url="x"))})()
    monkeypatch.setattr(filled._s3, "get_object", lambda **kwargs: {"Body": body})
    for operation in (lambda: filled.get("data/a.txt"), lambda: filled.get_range("data/a.txt", 0, 5)):
        with pytest.raises(StoreUnreachable):
            operation()


def test_missing_source_file(filled: S3Store, tmp_path: Path):
    with pytest.raises(SourceReadError):
        filled.put("data/new.txt", tmp_path / "missing.txt")


def test_upload_does_not_load_the_file_into_memory(filled: S3Store, tmp_path: Path, monkeypatch):
    bodies = []
    real_put = filled._s3.put_object

    def put_object(**kwargs):
        bodies.append(kwargs["Body"])
        return real_put(**kwargs)

    monkeypatch.setattr(filled._s3, "put_object", put_object)
    filled.put("data/new.txt", tmp_path / "source.txt")
    assert not isinstance(bodies[0], bytes)
    assert filled.get("data/new.txt") == b"hello world"


def test_object_created_after_the_check_is_not_overwritten(filled, tmp_path, monkeypatch):
    monkeypatch.setattr(filled, "head", lambda path: None)
    (tmp_path / "other.txt").write_bytes(b"other")
    with pytest.raises(StoreError, match="already exists"):
        filled.put("data/a.txt", tmp_path / "other.txt")
    assert filled.get("data/a.txt") == b"hello world"


def test_object_replaced_right_after_upload_is_reported(filled, tmp_path, monkeypatch):
    real_put = filled._s3.put_object

    def put_then_replace(**kwargs):
        response = real_put(**kwargs)
        real_put(Bucket=kwargs["Bucket"], Key=kwargs["Key"], Body=b"HELLO WORLD")
        return response

    monkeypatch.setattr(filled._s3, "put_object", put_then_replace)
    with pytest.raises(StoreError, match="upload not confirmed"):
        filled.put("data/new.txt", tmp_path / "source.txt")


def test_object_from_before_versioning_was_enabled(tmp_path: Path):
    with mock_aws():
        client = boto3.client("s3", region_name="us-east-1")
        client.create_bucket(Bucket="bucket-old")
        client.put_object(Bucket="bucket-old", Key="a.txt", Body=b"x")
        assert S3Store("bucket-old").head("a.txt").version_id == "null"


# Large files are uploaded in parts


@pytest.fixture
def in_parts(filled: S3Store, monkeypatch, tmp_path: Path) -> Path:
    """Make 5 MiB parts and return a file that needs four of them."""
    monkeypatch.setattr(s3_module, "MULTIPART_BYTES", 6 * 1024**2)
    monkeypatch.setattr(s3_module, "PART_BYTES", 5 * 1024**2)
    path = tmp_path / "large.bin"
    path.write_bytes(random.Random(1).randbytes(16 * 1024**2 + 7))
    return path


def _open_uploads(store: S3Store) -> list:
    return store._s3.list_multipart_uploads(Bucket=store.bucket).get("Uploads", [])


def test_large_file_is_uploaded_in_parts(filled: S3Store, in_parts: Path):
    sent = []
    filled.on_upload = sent.append
    stored = filled.put("data/large.bin", in_parts)
    assert sorted(sent) == [1024**2 + 7] + [5 * 1024**2] * 3
    assert stored.size == in_parts.stat().st_size and stored.version_id
    assert filled.get("data/large.bin") == in_parts.read_bytes()
    assert not _open_uploads(filled)


def test_parts_never_replace_an_object(filled: S3Store, in_parts: Path, monkeypatch):
    """The object may be created while the parts are on their way."""
    real_head = filled.head
    monkeypatch.setattr(filled, "head", lambda path: None)
    with pytest.raises(StoreError, match="already exists"):
        filled.put("data/a.txt", in_parts)
    assert filled.get("data/a.txt") == b"hello world"
    assert real_head("data/a.txt").size == 11
    assert not _open_uploads(filled)


@pytest.mark.parametrize("error", [
    ClientError({"Error": {"Code": "ExpiredToken"}}, "UploadPart"),
    EndpointConnectionError(endpoint_url="x"),
])
def test_failed_part_leaves_nothing_behind(filled: S3Store, in_parts: Path, monkeypatch, error):
    real = filled._s3.upload_part

    def upload_part(**kwargs):
        if kwargs["PartNumber"] == 3:
            raise error
        return real(**kwargs)

    monkeypatch.setattr(filled._s3, "upload_part", upload_part)
    with pytest.raises((StorePermissionDenied, StoreUnreachable)):
        filled.put("data/large.bin", in_parts)
    assert filled.head("data/large.bin") is None and not _open_uploads(filled)


def test_upload_in_parts_can_be_stopped(filled: S3Store, in_parts: Path):
    class Stop(BaseException):
        pass

    def stop(_sent: int) -> None:
        raise Stop

    filled.on_upload = stop
    with pytest.raises(Stop):
        filled.put("data/large.bin", in_parts)
    assert filled.head("data/large.bin") is None and not _open_uploads(filled)


def test_parts_in_memory_are_bounded(filled: S3Store, in_parts: Path, monkeypatch):
    real, now, most, lock = filled._s3.upload_part, 0, 0, threading.Lock()

    def upload_part(**kwargs):
        nonlocal now, most
        with lock:
            now += 1
            most = max(most, now)
        time.sleep(0.05)
        try:
            return real(**kwargs)
        finally:
            with lock:
                now -= 1

    monkeypatch.setattr(filled._s3, "upload_part", upload_part)
    filled.upload_threads = 2
    filled.put("data/large.bin", in_parts)
    assert most == 2


def test_part_size_grows_with_the_file(filled: S3Store, in_parts: Path, monkeypatch):
    monkeypatch.setattr(s3_module, "MAX_PARTS", 2)
    sent = []
    filled.on_upload = sent.append
    filled.put("data/large.bin", in_parts)
    assert len(sent) == 2 and sum(sent) == in_parts.stat().st_size

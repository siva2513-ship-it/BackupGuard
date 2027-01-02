"""S3 storage backend for BackupGuard.

Implements the Store interface using Amazon S3 via boto3.

Requirements:
- S3 bucket must have versioning enabled
- IAM identity must have ListBucket, GetObject, PutObject permissions
- Cannot delete objects (SYS-04: never overwrite or delete backup objects)
- All objects stored under backups/{dataset_id}/ prefix
"""

from __future__ import annotations

import contextlib
import hashlib
import os
import re
import threading
from concurrent.futures import FIRST_COMPLETED, Future, ThreadPoolExecutor, wait
from contextlib import contextmanager
from pathlib import Path
from typing import Any, BinaryIO, Callable, Iterator, Optional

import boto3
from botocore.config import Config
from botocore.exceptions import (
    BotoCoreError,
    ClientError,
    ConnectionError as BotoConnectionError,
    CredentialRetrievalError,
    HTTPClientError,
    IncompleteReadError,
    NoCredentialsError,
    PartialCredentialsError,
)

from .storage import (
    BLOCK_SIZE,
    InvalidObjectPath,
    ObjectNotFound,
    ObjectTooLarge,
    SourceReadError,
    Store,
    StoreError,
    StoreInfo,
    StoreObject,
    StorePermissionDenied,
    StoreUnreachable,
    long_path,
)

MAX_KEY_BYTES = 1024  # S3 limit
MAX_PARTS = 10_000  # S3 limit for one object
MAX_UPLOAD_BYTES = MAX_PARTS * 5 * 1024**3  # S3 allows parts of up to 5 GiB
MULTIPART_BYTES = 64 * 1024**2  # larger files are uploaded in parts
PART_BYTES = 8 * 1024**2  # small, so an upload stops soon when asked to
UPLOAD_THREADS = 4  # so at most 4 parts are in memory

_BAD_CREDENTIALS = {"AccessDenied", "ExpiredToken", "InvalidToken", "InvalidAccessKeyId"}
_UNAVAILABLE = {"NoSuchBucket", "RequestTimeout", "SlowDown", "Throttling"}


class S3Store(Store):
    """Amazon S3 backup store.

    Stores backup objects under ``backups/{dataset_id}/`` prefix in an S3
    bucket with versioning enabled.

    Layout:
        s3://{bucket}/
            backups/{dataset_id}/
                data/v000003/{relative_path}   # versioned objects
                manifests/v000003.json          # signed manifests
    """

    kind = "s3"
    keeps_versions = True

    # Called with the number of bytes S3 has confirmed, from any thread. If it
    # raises, the upload stops and nothing is stored.
    on_upload: Optional[Callable[[int], None]] = None
    upload_threads = UPLOAD_THREADS

    def __init__(
        self, bucket: str, prefix: str = "", session: Optional[boto3.Session] = None
    ) -> None:
        self.bucket = bucket
        self.prefix = prefix.strip("/")
        with self._translate_errors(bucket):
            # The SDK would stop at the first bad checksum. BackupGuard compares
            # its own hashes instead, so it can name the damaged part.
            config = Config(response_checksum_validation="when_required")
            self._s3 = (session or boto3).client("s3", config=config)
        self._versioning_checked = False
        self._store_id: Optional[str] = None

    @property
    def store_id(self) -> Optional[str]:
        """A stable identifier derived from bucket+prefix."""
        if self._store_id is None:
            self._store_id = hashlib.sha256(
                f"{self.bucket}/{self.prefix}".encode("utf-8")
            ).hexdigest()
        return self._store_id

    # ------------------------------------------------------------------ Store API

    def initialize(self) -> StoreInfo:
        """Check that the bucket exists and keeps old versions."""
        info = self.info()
        if not info.reachable:
            raise StoreUnreachable(f"S3 bucket not available: {self.bucket}")
        self._require_versioning()
        return info

    def info(self) -> StoreInfo:
        """Return store identification and reachability."""
        try:
            with self._translate_errors(self.bucket):
                self._s3.head_bucket(Bucket=self.bucket)
            reachable = True
        except StoreUnreachable:
            reachable = False
        return StoreInfo(
            store_id=self.store_id or "",
            kind="s3",
            root=f"s3://{self.bucket}/{self.prefix}".rstrip("/"),
            reachable=reachable,
        )

    def put(self, relative_path: str, local_file: Path) -> StoreObject:
        """Upload ``local_file`` to ``relative_path`` in the S3 store.

        Never overwrites an existing object: if the target already exists,
        raise StoreError. The caller must choose a new versioned path. Large
        files are sent in parts, and the object appears only when all of them
        have arrived.
        """
        key = self._object_key(relative_path)
        self._require_versioning()
        if self.head(relative_path) is not None:
            raise StoreError(f"object already exists: {relative_path}")

        # IfNoneMatch="*" also refuses an object created since the check above.
        try:
            with open(long_path(Path(local_file)), "rb") as fh:
                size = os.fstat(fh.fileno()).st_size
                if size > MAX_UPLOAD_BYTES:
                    raise ObjectTooLarge(f"too large for S3: {relative_path}")
                with self._translate_errors(relative_path):
                    if size > MULTIPART_BYTES:
                        response = self._put_in_parts(key, fh, size)
                    else:
                        response = self._s3.put_object(
                            Bucket=self.bucket,
                            Key=key,
                            Body=fh,
                            ChecksumAlgorithm="SHA256",
                            IfNoneMatch="*",
                        )
                        self._report(size)
        except OSError as exc:
            raise SourceReadError(f"cannot read source {local_file}: {exc}") from exc

        stored = self.head(relative_path)
        if stored is None or (stored.size, stored.version_id) != (size, response.get("VersionId")):
            raise StoreError(f"upload not confirmed, the object differs: {relative_path}")
        return stored

    def head(self, relative_path: str) -> Optional[StoreObject]:
        """Return metadata for ``relative_path``, or ``None`` if absent."""
        key = self._object_key(relative_path)
        try:
            with self._translate_errors(relative_path):
                head = self._s3.head_object(Bucket=self.bucket, Key=key)
        except ObjectNotFound:
            return None
        return StoreObject(
            path=relative_path,
            size=head["ContentLength"],
            # Objects stored before versioning was enabled have no ID; listing
            # them gives "null".
            version_id=head.get("VersionId", "null"),
            last_modified=head["LastModified"],
        )

    def list(self, prefix: str = "") -> list[StoreObject]:
        """List objects under ``prefix`` (IsLatest versions only)."""
        root = f"{self.prefix}/" if self.prefix else ""
        objects: list[StoreObject] = []
        with self._translate_errors(prefix or self.bucket):
            paginator = self._s3.get_paginator("list_object_versions")
            for page in paginator.paginate(Bucket=self.bucket, Prefix=root + prefix):
                for version in page.get("Versions", []):
                    path = version["Key"][len(root) :]
                    if version.get("IsLatest") and path:
                        objects.append(
                            StoreObject(
                                path=path,
                                size=version["Size"],
                                version_id=version["VersionId"],
                                last_modified=version["LastModified"],
                            )
                        )
        return sorted(objects, key=lambda obj: obj.path)

    def get_range(
        self, relative_path: str, offset: int, length: int, version_id: Optional[str] = None
    ) -> bytes:
        """Read a byte range from ``relative_path`` (for L2 audits).

        Optionally reads a specific version via ``version_id``.
        """
        if offset < 0 or length < 0:
            raise ValueError(f"invalid range: offset={offset}, length={length}")
        if length == 0:
            # S3 ignores an empty range and would return the whole object.
            if self.head(relative_path) is None:
                raise ObjectNotFound(f"not found: {relative_path}")
            return b""
        try:
            return self._read(relative_path, version_id, Range=f"bytes={offset}-{offset + length - 1}")
        except StoreError as exc:
            cause = exc.__cause__
            if isinstance(cause, ClientError) and cause.response["Error"]["Code"] == "InvalidRange":
                return b""  # starts past the end, as when reading a local file
            raise

    def iter_blocks(self, relative_path: str, version_id: str) -> Iterator[bytes]:
        key = self._object_key(relative_path)
        with self._translate_errors(relative_path):
            response = self._s3.get_object(Bucket=self.bucket, Key=key, VersionId=version_id)
            with contextlib.closing(response["Body"]) as body:
                yield from body.iter_chunks(BLOCK_SIZE)

    def get(self, relative_path: str, version_id: Optional[str] = None) -> bytes:
        """Read the entire object (for restore).

        Optionally reads a specific version via ``version_id``.
        """
        return self._read(relative_path, version_id)

    # ------------------------------------------------------------------ Helpers

    def _report(self, sent: int) -> None:
        if self.on_upload:
            self.on_upload(sent)

    def _put_in_parts(self, key: str, fh: BinaryIO, size: int) -> dict[str, Any]:
        """Upload an open file in parallel parts, without replacing an object."""
        target = {"Bucket": self.bucket, "Key": key}
        part_bytes = max(PART_BYTES, -(-size // MAX_PARTS))
        upload = self._s3.create_multipart_upload(**target, ChecksumAlgorithm="SHA256")
        target["UploadId"] = upload["UploadId"]
        stopped = threading.Event()

        def send(number: int, body: bytes) -> dict[str, Any]:
            if stopped.is_set():
                return {}
            part = self._s3.upload_part(
                **target, PartNumber=number, Body=body, ChecksumAlgorithm="SHA256"
            )
            self._report(len(body))
            return {
                "PartNumber": number, "ETag": part["ETag"], "ChecksumSHA256": part["ChecksumSHA256"]
            }

        parts: list[dict[str, Any]] = []
        try:
            with ThreadPoolExecutor(self.upload_threads) as pool:
                running: set[Future] = set()
                try:
                    number = 0
                    while body := fh.read(part_bytes):
                        number += 1
                        running.add(pool.submit(send, number, body))
                        if len(running) >= self.upload_threads:  # bounds the memory used
                            done, running = wait(running, return_when=FIRST_COMPLETED)
                            parts += [future.result() for future in done]
                    parts += [future.result() for future in running]
                except BaseException:
                    stopped.set()
                    raise
            parts.sort(key=lambda part: part["PartNumber"])
            return self._s3.complete_multipart_upload(
                **target, MultipartUpload={"Parts": parts}, IfNoneMatch="*"
            )
        except BaseException:
            # Not visible as an object, but S3 charges for the parts until they
            # are removed. This needs s3:AbortMultipartUpload.
            with contextlib.suppress(ClientError, BotoCoreError):
                self._s3.abort_multipart_upload(**target)
            raise

    def _read(self, relative_path: str, version_id: Optional[str], **options: Any) -> bytes:
        if version_id is not None:
            options["VersionId"] = version_id
        key = self._object_key(relative_path)
        with self._translate_errors(relative_path):
            # The connection can also fail while the body is being read.
            return self._s3.get_object(Bucket=self.bucket, Key=key, **options)["Body"].read()

    @contextmanager
    def _translate_errors(self, what: str) -> Iterator[None]:
        """Convert boto errors into the matching :class:`StoreError`."""
        try:
            yield
        except ClientError as exc:
            raise self._client_error(what, exc) from exc
        except (NoCredentialsError, PartialCredentialsError, CredentialRetrievalError) as exc:
            raise StorePermissionDenied(f"no usable AWS credentials: {exc}") from exc
        except (BotoConnectionError, HTTPClientError, IncompleteReadError) as exc:
            raise StoreUnreachable(f"cannot reach S3 bucket {self.bucket}: {exc}") from exc
        except BotoCoreError as exc:
            raise StoreError(f"S3 error: {what}: {exc}") from exc

    def _client_error(self, what: str, exc: ClientError) -> StoreError:
        """Return the error for a response from S3.

        The code is a name such as ``AccessDenied``, but only a number for HEAD
        requests, so the HTTP status is checked too.
        """
        code = exc.response.get("Error", {}).get("Code", "")
        http_status = exc.response.get("ResponseMetadata", {}).get("HTTPStatusCode", 0)
        if code in _BAD_CREDENTIALS or http_status in (401, 403):
            return StorePermissionDenied(f"access denied: {what}: {exc}")
        if code in _UNAVAILABLE or http_status >= 500:
            return StoreUnreachable(f"S3 bucket not available: {self.bucket}: {exc}")
        if code == "PreconditionFailed":
            return StoreError(f"object already exists: {what}")
        if http_status == 404:
            try:
                self._s3.head_bucket(Bucket=self.bucket)
            except (ClientError, BotoCoreError):
                return StoreUnreachable(f"S3 bucket not found: {self.bucket}")
            return ObjectNotFound(f"not found: {what}")
        return StoreError(f"S3 error: {what}: {exc}")

    def _object_key(self, relative_path: str) -> str:
        """Return the full S3 key, accepting only plain ``a/b/c`` paths."""
        parts = relative_path.replace("\\", "/").split("/")
        if any(part in ("", ".", "..") for part in parts) or re.match("[A-Za-z]:", relative_path):
            raise InvalidObjectPath(f"invalid object path: {relative_path!r}")
        key = f"{self.prefix}/{relative_path}" if self.prefix else relative_path
        if len(key.encode("utf-8", "surrogatepass")) > MAX_KEY_BYTES:
            raise InvalidObjectPath(f"path too long for S3: {relative_path!r}")
        return key

    def _require_versioning(self) -> None:
        """Verify S3 bucket versioning is enabled, once per store object."""
        if self._versioning_checked:
            return
        with self._translate_errors(self.bucket):
            versioning = self._s3.get_bucket_versioning(Bucket=self.bucket)
        if versioning.get("Status") != "Enabled":
            raise StoreError(
                f"S3 bucket {self.bucket} does not have versioning enabled. "
                "BackupGuard requires versioned buckets for data safety."
            )
        self._versioning_checked = True

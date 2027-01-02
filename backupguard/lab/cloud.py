"""The Lab's access to the user's own S3 bucket, with limits and an off switch.

Credentials are found by the AWS SDK in its usual places and stay there: they
are never read, kept, logged or shown here. The bucket is never created, and
its settings are never changed. Switching cloud operations off stops this
program from sending requests; it changes nothing in AWS.
"""

from __future__ import annotations

import json
import os
import re
import secrets
import threading
import time
from collections.abc import Callable
from dataclasses import asdict, dataclass, replace
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import boto3
from botocore.config import Config
from botocore.exceptions import BotoCoreError, ClientError, NoCredentialsError, ProfileNotFound

from ..storage import atomic_write_json
from ..storage_s3 import S3Store
from .sandbox import LabError

MIB = 1024**2
LAB_PREFIX = "backups/lab-"  # only experiments use dataset names that start like this
MAX_LISTED = 5000

OK, UNKNOWN, DENIED = "OK", "UNKNOWN", "PERMISSION_DENIED"
NOT_TESTED = "NOT_TESTED"

_BUCKET = re.compile(r"[a-z0-9][a-z0-9.-]{1,61}[a-z0-9]")
_REGION = re.compile(r"[a-z]{2}(-[a-z]+)+-\d")
_PROFILE = re.compile(r"[\w.@ -]{0,64}")


class CloudOff(LabError):
    """Cloud operations are switched off, not set up, or over a limit."""


@dataclass(frozen=True)
class CloudConfig:
    bucket: str = ""
    region: str = ""
    profile: str = ""  # empty: the SDK's default
    enabled: bool = True
    max_upload_mib: int = 1024  # one backup or experiment
    upload_threads: int = 4

    def __post_init__(self) -> None:
        if self.bucket and not _BUCKET.fullmatch(self.bucket):
            raise LabError("this is not a valid bucket name")
        if self.region and not _REGION.fullmatch(self.region):
            raise LabError("this is not a valid AWS region, such as ap-south-1")
        if not _PROFILE.fullmatch(self.profile):
            raise LabError("this is not a valid AWS profile name")
        if type(self.enabled) is not bool:
            raise LabError("enabled must be true or false")
        for name, highest in (("max_upload_mib", 1024 * 1024), ("upload_threads", 16)):
            value = getattr(self, name)
            if type(value) is not int or not 1 <= value <= highest:
                raise LabError(f"{name} must be 1 to {highest}")


class _Counts:
    def __init__(self) -> None:
        self.requests: dict[str, int] = {}
        self.retries = 0


class CountingS3Store(S3Store):
    """The real store as used by the web server itself, with its reads counted."""

    def __init__(self, bucket: str, session: boto3.Session, used: Callable[..., None]) -> None:
        super().__init__(bucket, session=session)
        self._used = used
        self.on_upload = lambda sent: used(uploaded=sent)
        self._s3.meta.events.register(
            "after-call.s3", lambda model, **_: used(requests={model.name: 1})
        )

    def _read(self, *args: Any, **kwargs: Any) -> bytes:
        data = super()._read(*args, **kwargs)
        self._used(downloaded=len(data))
        return data


class Cloud:
    """One bucket, its limits, and what this program has sent and received."""

    def __init__(self, folder: Path | None = None) -> None:
        self._folder = folder
        self._lock = threading.Lock()
        self._config = CloudConfig(**self._load("cloud.json"))
        self._usage = {"uploaded": 0, "downloaded": 0, "retries": 0, "requests": {},
                       "since": _now(), **self._load("cloud-usage.json")}
        self._saved = 0.0
        self.last_test: dict[str, Any] | None = None

    def _load(self, name: str) -> dict[str, Any]:
        try:
            return json.loads((self._folder / name).read_text(encoding="utf-8"))
        except (AttributeError, TypeError, FileNotFoundError):  # no folder: kept in memory
            return {}
        except ValueError as exc:
            raise LabError(f"{self._folder / name} is damaged; correct or delete it") from exc

    # Settings and limits

    @property
    def config(self) -> CloudConfig:
        return self._config

    def update(self, **changes: Any) -> CloudConfig:
        with self._lock:
            config = replace(self._config, **changes)
            if (config.bucket, config.region, config.profile) != (
                self._config.bucket, self._config.region, self._config.profile
            ):
                self.last_test = None  # it was about another bucket
            self._config = config
            if self._folder:
                atomic_write_json(self._folder / "cloud.json", asdict(config))
        return config

    @property
    def location(self) -> str:
        return f"s3://{self._config.bucket}"

    def require(self, upload_bytes: int = 0) -> None:
        """Raise unless cloud operations are on and this much may be uploaded."""
        config = self._config
        if not config.enabled:
            raise CloudOff("cloud operations are switched off; switch them on under Storage")
        if not config.bucket:
            raise CloudOff("no bucket is set; enter it under Storage")
        if upload_bytes > config.max_upload_mib * MIB:
            raise CloudOff(
                f"this would upload {upload_bytes / MIB:,.0f} MiB, and your limit is "
                f"{config.max_upload_mib:,} MiB; raise it under Storage if you want this"
            )

    # Access

    def _session(self) -> boto3.Session:
        try:
            return boto3.Session(
                profile_name=self._config.profile or None, region_name=self._config.region or None
            )
        except ProfileNotFound as exc:
            raise LabError("this AWS profile does not exist on this computer") from exc

    def store(self) -> CountingS3Store:
        self.require()
        return CountingS3Store(self._config.bucket, self._session(), self.used)

    def environment(self) -> dict[str, str]:
        """Return what the command needs to find the same bucket and credentials."""
        env = {k: v for k, v in os.environ.items() if k.upper().startswith("AWS_")}
        env["AWS_EC2_METADATA_DISABLED"] = "true"
        if self._config.profile:
            env["AWS_PROFILE"] = self._config.profile
        if self._config.region:
            env["AWS_DEFAULT_REGION"] = env["AWS_REGION"] = self._config.region
        return env

    # What was sent and received

    def used(
        self, uploaded: int = 0, downloaded: int = 0, retries: int = 0,
        requests: dict[str, int] | None = None,
    ) -> None:
        with self._lock:
            usage = self._usage
            usage["uploaded"] += uploaded
            usage["downloaded"] += downloaded
            usage["retries"] += retries
            for name, count in (requests or {}).items():
                usage["requests"][name] = usage["requests"].get(name, 0) + count
            due = time.monotonic() - self._saved > 2
            if due:
                self._saved = time.monotonic()
        if due:
            self.save_usage()

    def usage(self) -> dict[str, Any]:
        with self._lock:
            return {**self._usage, "requests": dict(sorted(self._usage["requests"].items()))}

    def save_usage(self) -> None:
        if self._folder:
            atomic_write_json(self._folder / "cloud-usage.json", self.usage())

    # Looking at the bucket. None of these requests changes or uploads anything.

    def test(self) -> dict[str, Any]:
        """Ask the bucket about itself. What may not be asked is shown as such."""
        self.require()
        name = self._config.bucket
        report: dict[str, Any] = {
            "tested": _now(), "bucket": name, "region": UNKNOWN, "connected": False,
            "versioning": UNKNOWN, "encryption": UNKNOWN, "public_access_block": UNKNOWN,
            "latency_ms": None, "problem": None, "last_success": None,
            "operations": {"ListBucket": UNKNOWN, "GetObject": UNKNOWN, "PutObject": NOT_TESTED},
        }
        previous = self.last_test
        report["last_success"] = previous["last_success"] if previous else None
        try:
            s3 = self._session().client("s3", config=Config(
                connect_timeout=5, read_timeout=10, retries={"total_max_attempts": 2},
            ))
            s3.meta.events.register(
                "after-call.s3", lambda model, **_: self.used(requests={model.name: 1})
            )
            s3.head_bucket(Bucket=name)  # opens the connection
            started = time.perf_counter()
            head = s3.head_bucket(Bucket=name)
            report["latency_ms"] = (time.perf_counter() - started) * 1000
            headers = head["ResponseMetadata"]["HTTPHeaders"]
            report["region"] = headers.get("x-amz-bucket-region", UNKNOWN)
            report["connected"], report["last_success"] = True, report["tested"]
        except (ClientError, BotoCoreError, LabError) as exc:
            report["problem"] = explain(exc)
            self.last_test = report
            return report

        def ask(call: Callable[[], Any], absent: dict[str, Any] | None = None) -> Any:
            try:
                return call()
            except ClientError as exc:
                code = exc.response.get("Error", {}).get("Code", "")
                if code in (absent or {}):
                    return absent[code]
                return DENIED if _is_denied(exc) else UNKNOWN
            except BotoCoreError:
                return UNKNOWN

        report["versioning"] = ask(
            lambda: s3.get_bucket_versioning(Bucket=name).get("Status", "Disabled")
        )
        report["encryption"] = ask(
            lambda: s3.get_bucket_encryption(Bucket=name)["ServerSideEncryptionConfiguration"]
            ["Rules"][0]["ApplyServerSideEncryptionByDefault"]["SSEAlgorithm"],
            {"ServerSideEncryptionConfigurationNotFoundError": "None"},
        )
        block = ask(
            lambda: s3.get_public_access_block(Bucket=name)["PublicAccessBlockConfiguration"],
            {"NoSuchPublicAccessBlockConfiguration": {}},
        )
        if isinstance(block, dict):
            on = sum(bool(v) for v in block.values())
            block = "Enabled" if on == 4 else f"Partly enabled ({on} of 4)" if on else "Disabled"
        report["public_access_block"] = block
        operations = report["operations"]
        operations["ListBucket"] = ask(
            lambda: s3.list_objects_v2(Bucket=name, Prefix="backups/", MaxKeys=1) and OK
        )
        # A name that does not exist: "not found" means that reading is allowed.
        # Without ListBucket, S3 answers "denied" for it either way.
        missing = f"backups/connection-test-{secrets.token_hex(8)}"
        operations["GetObject"] = ask(
            lambda: s3.head_object(Bucket=name, Key=missing) and OK, {"404": OK, "NoSuchKey": OK}
        )
        self.last_test = report
        return report

    def inventory(self) -> dict[str, Any]:
        """List what experiments have left in the bucket, by experiment."""
        store = self.store()
        found: dict[str, dict[str, Any]] = {}
        objects = store.list(LAB_PREFIX)
        for obj in objects:
            group = found.setdefault(obj.path.split("/")[1], {
                "objects": 0, "bytes": 0, "variants": 0, "newest": obj.last_modified, "keys": [],
            })
            group["objects"] += 1
            group["bytes"] += obj.size
            group["variants"] += "/variants/" in obj.path
            group["newest"] = max(group["newest"], obj.last_modified)
            if len(group["keys"]) < 50:
                group["keys"].append({"key": obj.path, "bytes": obj.size, "version": obj.version_id})
        try:
            uploads = store._s3.list_multipart_uploads(Bucket=store.bucket, Prefix=LAB_PREFIX)
            unfinished: int | str = len(uploads.get("Uploads", []))
        except ClientError as exc:
            unfinished = DENIED if _is_denied(exc) else UNKNOWN
        except BotoCoreError:
            unfinished = UNKNOWN
        return {
            "experiments": [
                {"dataset": name, **g, "newest": g["newest"].isoformat(timespec="seconds")}
                for name, g in sorted(found.items(), key=lambda i: i[1]["newest"], reverse=True)
            ],
            "objects": len(objects), "bytes": sum(o.size for o in objects),
            "unfinished_uploads": unfinished,
        }


def _is_denied(exc: ClientError) -> bool:
    status = exc.response.get("ResponseMetadata", {}).get("HTTPStatusCode")
    return status in (401, 403) or exc.response.get("Error", {}).get("Code") == "AccessDenied"


def explain(exc: Exception) -> str:
    """Say what went wrong in plain words, without account or key numbers."""
    if isinstance(exc, NoCredentialsError):
        return "No AWS credentials were found on this computer."
    if isinstance(exc, LabError):
        return str(exc)
    if isinstance(exc, ClientError):
        code = exc.response.get("Error", {}).get("Code", "")
        if code in ("404", "NoSuchBucket"):
            return "This bucket does not exist."
        if code in ("ExpiredToken", "RequestExpired"):
            return "The AWS credentials have expired."
        if code in ("InvalidAccessKeyId", "SignatureDoesNotMatch"):
            return "AWS does not accept these credentials."
        if _is_denied(exc):
            return f"{DENIED}: these credentials may not open this bucket."
        return hide_identity(f"AWS answered: {code}")
    return hide_identity(f"AWS cannot be reached: {type(exc).__name__}")


def hide_identity(text: str) -> str:
    """Remove access key ids and account numbers from an AWS message."""
    text = re.sub(r"\b(AKIA|ASIA)[A-Z0-9]{12,}\b", "<access key>", text)
    return re.sub(r"(?<=:)\d{12}(?=:)", "<account>", text)


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")

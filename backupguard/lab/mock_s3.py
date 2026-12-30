"""An S3 stand-in on this computer, for benchmarks that must not use AWS.

It is the moto library's server, listening on 127.0.0.1 only. The program is
the same as for real S3; only the address and the credentials are different.
Its times say nothing about AWS or the network, and it is always labelled.
"""

from __future__ import annotations

import logging
import os
import threading
from typing import Any

import boto3

from .cloud import Cloud
from .sandbox import LabError

BUCKET = "backupguard-mock"
REGION = "us-east-1"
KEY = "mock"  # moto accepts anything
_NOWHERE = os.path.join(os.sep, "backupguard-mock", "no-such-file")


class _MockSession(boto3.Session):
    def __init__(self, address: str) -> None:
        super().__init__(aws_access_key_id=KEY, aws_secret_access_key=KEY, region_name=REGION)
        self._address = address

    def client(self, *args: Any, **kwargs: Any) -> Any:
        return super().client(*args, endpoint_url=self._address, **kwargs)


class MockCloud(Cloud):
    """Used like ``Cloud``, but every request goes to the server on this computer."""

    def __init__(self) -> None:
        super().__init__()
        try:
            from moto.server import ThreadedMotoServer
        except ImportError as exc:
            raise LabError(
                'the mocked S3 needs: python -m pip install "moto[server]"'
            ) from exc
        logging.getLogger("werkzeug").setLevel(logging.ERROR)  # it logs every request
        self._server = ThreadedMotoServer("127.0.0.1", 0, verbose=False)
        self._server.start()
        self._address = "http://{}:{}".format(*self._server.get_host_and_port())
        self.update(bucket=BUCKET, region=REGION, max_upload_mib=64 * 1024)
        s3 = self._session().client("s3")
        s3.create_bucket(Bucket=BUCKET)
        s3.put_bucket_versioning(Bucket=BUCKET, VersioningConfiguration={"Status": "Enabled"})

    def _session(self) -> boto3.Session:
        return _MockSession(self._address)

    def environment(self) -> dict[str, str]:
        # Nothing of the user's AWS settings: the command cannot reach AWS by mistake.
        return {
            "AWS_ENDPOINT_URL": self._address, "AWS_ENDPOINT_URL_S3": self._address,
            "AWS_ACCESS_KEY_ID": KEY, "AWS_SECRET_ACCESS_KEY": KEY,
            "AWS_DEFAULT_REGION": REGION, "AWS_REGION": REGION,
            "AWS_CONFIG_FILE": _NOWHERE, "AWS_SHARED_CREDENTIALS_FILE": _NOWHERE,
            "AWS_EC2_METADATA_DISABLED": "true",
        }

    def close(self) -> None:
        """Stop the server; its objects are gone with it."""
        self._server.stop()


_starting = threading.Lock()  # moto keeps its objects per process, so one at a time


def start() -> MockCloud:
    with _starting:
        return MockCloud()

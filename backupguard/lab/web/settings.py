"""Settings of the Lab server, from ``LAB_...`` environment variables.

By default the page is for this computer only and needs no password. As soon as
another address or host name is allowed, a password is required, cookies are
sent over HTTPS only, and the size limits are lower.
"""

from __future__ import annotations

import os
from collections.abc import Mapping
from dataclasses import dataclass, field
from pathlib import Path

from ..dataset_generator import (
    MAX_FILE_SIZE,
    MAX_FILES,
    MAX_TOTAL_SIZE,
    MAX_UPLOAD_SIZE,
    MIB,
    DatasetSpec,
)
from ..sandbox import LabError
from ..workspace import default_workspace

LOCAL = {"localhost", "127.0.0.1"}
MIN_PASSWORD = 12


@dataclass(frozen=True)
class Settings:
    host: str = "127.0.0.1"
    port: int = 5000
    allowed_hosts: tuple[str, ...] = ("localhost", "127.0.0.1")
    password: str | None = field(default=None, repr=False)
    max_file_mib: int = MAX_FILE_SIZE // MIB
    max_total_mib: int = MAX_TOTAL_SIZE // MIB
    max_files: int = MAX_FILES
    max_upload_mib: int = MAX_UPLOAD_SIZE // MIB
    max_visitors: int = 5
    max_running: int = 2  # operations at the same time, for all visitors
    max_run_minutes: int = 30
    idle_minutes: int = 60
    root: Path | None = None  # where experiments are kept
    # The user's datasets, lasting backups and cloud access. Never on a public server.
    workspace: Path | None = None
    open_browser: bool = False

    def __post_init__(self) -> None:
        if self.public and self.workspace:
            raise LabError("the workspace is only for this computer, not for a public server")
        if self.public and len(self.password or "") < MIN_PASSWORD:
            raise LabError(
                f"set LAB_PASSWORD ({MIN_PASSWORD} characters or more) before the Lab can be "
                "opened from other computers"
            )
        limits = {
            "max_file_mib": MAX_FILE_SIZE // MIB,
            "max_total_mib": MAX_TOTAL_SIZE // MIB,
            "max_files": MAX_FILES,
            "max_upload_mib": MAX_UPLOAD_SIZE // MIB,
            "max_visitors": 100,
            "max_running": 16,
            "max_run_minutes": 24 * 60,
            "idle_minutes": 24 * 60,
            "port": 65535,
        }
        for name, highest in limits.items():
            if not 1 <= getattr(self, name) <= highest:
                raise LabError(f"LAB_{name.upper()} must be 1 to {highest}")

    def check(self, spec: DatasetSpec) -> None:
        """Raise if this server does not allow a dataset of this size."""
        files = spec.files()
        if max(size for _, size in files) > self.max_file_mib * MIB:
            raise LabError(f"files may be up to {self.max_file_mib} MiB here")
        if len(files) > self.max_files:
            raise LabError(f"a dataset may have up to {self.max_files} files here")
        if spec.total_size > self.max_total_mib * MIB:
            raise LabError(f"a dataset may be up to {self.max_total_mib} MiB here")

    @property
    def public(self) -> bool:
        return self.host not in LOCAL or not LOCAL.issuperset(self.allowed_hosts)

    @classmethod
    def from_environment(cls, env: Mapping[str, str] = os.environ) -> "Settings":
        values: dict = {}
        if hosts := env.get("LAB_ALLOWED_HOSTS"):
            values["allowed_hosts"] = tuple(h.strip().lower() for h in hosts.split(",") if h.strip())
            if any("*" in h for h in values["allowed_hosts"]):
                raise LabError("LAB_ALLOWED_HOSTS needs exact host names, without *")
        if env.get("LAB_HOST"):
            values["host"] = env["LAB_HOST"]
        if env.get("LAB_PASSWORD"):
            values["password"] = env["LAB_PASSWORD"]
        public = values.get("host", "127.0.0.1") not in LOCAL or not LOCAL.issuperset(
            values.get("allowed_hosts", ())
        )
        if public:  # a small hosted server, not a laptop
            values.update(max_file_mib=256, max_total_mib=256, max_files=1000, max_upload_mib=20,
                          max_running=1, max_run_minutes=5, idle_minutes=15)
        else:
            values.update(max_run_minutes=24 * 60, idle_minutes=24 * 60, open_browser=True,
                          workspace=Path(env.get("LAB_WORKSPACE") or default_workspace()))
            if env.get("LAB_NO_BROWSER"):
                values["open_browser"] = False
        for name in ("port", "max_file_mib", "max_total_mib", "max_files", "max_upload_mib",
                     "max_visitors", "max_running", "max_run_minutes", "idle_minutes"):
            if text := env.get(f"LAB_{name.upper()}"):
                try:
                    values[name] = int(text)
                except ValueError:
                    raise LabError(f"LAB_{name.upper()} must be a whole number") from None
        return cls(**values)

"""Runs the real BackupGuard commands on a sandbox and reads what they wrote.

The commands run in their own process, started in the sandbox folder, so their
``state/`` is the sandbox's. That process gets the sandbox's temporary key and
no AWS settings. Nothing here decides a status: results come from the audit
file that ``verify`` writes.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
import threading
import time
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from ..manifest import KeyStore, Manifest, ManifestStore
from .dataset_generator import Cancelled
from .sandbox import LabError, Sandbox

DATASET = "lab"
KEY_ID = "lab"
POLL_SECONDS = 0.05

Output = Callable[[str], None]


@dataclass(frozen=True)
class CommandResult:
    exit_code: int
    seconds: float


@dataclass(frozen=True)
class VerifyResult:
    exit_code: int
    seconds: float
    audit: dict[str, Any]  # exactly as written by ``verify``


def run_backup(box: Sandbox, cancel: threading.Event, output: Output) -> CommandResult:
    source, store = str(box.folder("source")), str(box.folder("store"))
    return _run(box, ["backup", source, store, "--dataset", DATASET], cancel, output)


def run_verify(box: Sandbox, cancel: threading.Event, output: Output) -> VerifyResult:
    """Run the full L3 check and return its audit."""
    audits = box.folder("state") / "audits" / DATASET
    before = set(audits.glob("*.json"))
    result = _run(box, ["verify", DATASET, "--level", "L3", "--strict"], cancel, output)
    new = set(audits.glob("*.json")) - before
    if len(new) != 1:
        raise LabError(f"verify wrote no audit (exit code {result.exit_code}); see the log")
    audit = json.loads(new.pop().read_text(encoding="utf-8"))
    return VerifyResult(result.exit_code, result.seconds, audit)


def read_manifest(box: Sandbox) -> Manifest:
    """Return the newest approved manifest, checking its signature and chain."""
    keys = KeyStore()
    keys.add_key(KEY_ID, box.key_b64)
    folder = box.folder("state") / "manifests" / DATASET
    return ManifestStore(folder, keys, DATASET).read_latest_manifest()


def _environment(box: Sandbox) -> dict[str, str]:
    env = {k: v for k, v in os.environ.items() if not k.upper().startswith(("AWS_", "HMAC_"))}
    nowhere = str(box.folder("tmp") / "none")
    tmp = str(box.folder("tmp"))
    env.update(
        HMAC_KEY_ID=KEY_ID,
        HMAC_KEY_B64=box.key_b64,
        AWS_SHARED_CREDENTIALS_FILE=nowhere,
        AWS_CONFIG_FILE=nowhere,
        AWS_EC2_METADATA_DISABLED="true",
        PYTHONPATH=str(Path(__file__).resolve().parents[2]),
        PYTHONSAFEPATH="1",  # never import modules from the sandbox
        PYTHONIOENCODING="utf-8",
        PYTHONUNBUFFERED="1",
        TMP=tmp, TEMP=tmp, TMPDIR=tmp,  # staging files are deleted with the sandbox
    )
    return env


def _run(
    box: Sandbox, arguments: list[str], cancel: threading.Event, output: Output
) -> CommandResult:
    if cancel.is_set():
        raise Cancelled("cancelled")
    started = time.perf_counter()
    process = subprocess.Popen(
        [sys.executable, "-m", "backupguard", *arguments],
        cwd=box.path,
        env=_environment(box),
        stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        encoding="utf-8",
        errors="replace",
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    )

    def forward() -> None:
        for line in process.stdout:
            output(line.rstrip())

    reader = threading.Thread(target=forward, daemon=True)
    reader.start()
    try:
        while process.poll() is None:
            if cancel.wait(POLL_SECONDS):
                raise Cancelled("cancelled")
    finally:
        if process.poll() is None:
            process.kill()
        process.wait()
        reader.join(timeout=5)
        process.stdout.close()
    return CommandResult(process.returncode, time.perf_counter() - started)

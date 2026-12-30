"""Runs the real BackupGuard commands on a sandbox and reads what they wrote.

The commands run through ``worker.py``, which only watches them, in their own
process. It starts in the sandbox folder, so their
``state/`` is the sandbox's. That process gets the sandbox's temporary key and
no AWS settings. Nothing here decides a status: results come from the audit
file that ``verify`` writes, or from its output if it stopped before that.
"""

from __future__ import annotations

import json
import os
import re
import subprocess
import sys
import threading
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from ..manifest import KeyStore, Manifest, ManifestStore
from ..status import ALL_STATUSES, INTERRUPTED
from .dataset_generator import Cancelled
from .progress import StepProgress
from .sandbox import LabError, Sandbox
from .worker import PREFIX

DATASET = "lab"
POLL_SECONDS = 0.05
STOP_SECONDS = 60  # for a cloud upload to end cleanly before it is killed
LOCAL, S3 = "local", "s3"

Output = Callable[[str], None]

_REPORT = re.compile(r"backupguard: ([A-Z_]+): (.*)")  # written by backup.report()


@dataclass(frozen=True)
class Target:
    """One replica: the store it is in, and the dataset name it has there.

    As SRS FR-01 describes, a second replica is the same source backed up as a
    second dataset, with its own signed manifests and its own check.
    """

    kind: str  # LOCAL or S3
    dataset: str
    location: str
    # For S3: how the command finds the credentials. Never logged or shown.
    environment: dict[str, str] = field(default_factory=dict, repr=False)
    upload_threads: int | None = None


def local_target(box: Sandbox) -> Target:
    return Target(LOCAL, DATASET, str(box.folder("store")))


@dataclass(frozen=True)
class CommandResult:
    exit_code: int
    seconds: float


@dataclass(frozen=True)
class VerifyResult:
    exit_code: int
    seconds: float
    audit: dict[str, Any] | None  # exactly as written by ``verify``
    # From the audit. If verify stopped before writing one: the status it
    # printed, or INTERRUPTED if the process was killed.
    findings: list[dict[str, Any]]


def run_backup(
    box: Sandbox,
    cancel: threading.Event,
    output: Output,
    progress: StepProgress | None = None,
    target: Target | None = None,
) -> CommandResult:
    target = target or local_target(box)
    command = ["backup", str(box.source), target.location, "--dataset", target.dataset]
    return _run(box, command, cancel, output, progress=progress, target=target)


def run_verify(
    box: Sandbox,
    cancel: threading.Event,
    output: Output,
    simulate: tuple[str, str] | None = None,
    progress: StepProgress | None = None,
    target: Target | None = None,
    cloud_fault: dict[str, Any] | None = None,
) -> VerifyResult:
    """Run the full L3 check and return what it reported.

    ``simulate`` is a fault from ``worker.py`` and the file it affects, and
    ``cloud_fault`` one from ``cloud_store.py``. They change what the storage
    does. The verifier is not told.
    """
    target = target or local_target(box)
    audits = box.folder("state") / "audits" / target.dataset
    before = set(audits.glob("*.json"))
    lines: list[str] = []

    def keep(line: str) -> None:
        lines.append(line)
        output(line)

    command = ["verify", target.dataset, "--level", "L3", "--strict"]
    result = _run(box, command, cancel, keep, simulate, progress, target, cloud_fault)
    code = result.exit_code
    new = set(audits.glob("*.json")) - before
    if len(new) > 1:
        raise LabError("verify wrote more than one audit")
    if new:
        audit = json.loads(new.pop().read_text(encoding="utf-8"))
        if audit["exit_code"] != code:
            raise LabError(f"verify ended with {code} but its audit says {audit['exit_code']}")
        return VerifyResult(code, result.seconds, audit, audit["findings"])
    if code in (2, 3):
        for line in lines:
            match = _REPORT.match(line)
            if match and match.group(1) in ALL_STATUSES:
                finding = {"status": match.group(1), "file": None, "reason": match.group(2)}
                return VerifyResult(code, result.seconds, None, [finding])
    if code not in (0, 1, 2, 3):
        reason = "the check was killed before it finished, so it reported nothing"
        finding = {"status": INTERRUPTED, "file": None, "reason": reason}
        return VerifyResult(code, result.seconds, None, [finding])
    raise LabError(f"verify wrote no audit (exit code {code}); see the log")


def read_manifest(box: Sandbox, dataset: str = DATASET) -> Manifest:
    """Return the newest approved manifest, checking its signature and chain."""
    keys = KeyStore()
    keys.add_key(box.key_id, box.key_b64)
    folder = box.folder("state") / "manifests" / dataset
    return ManifestStore(folder, keys, dataset).read_latest_manifest()


def _environment(box: Sandbox, target: Target | None = None) -> dict[str, str]:
    env = {k: v for k, v in os.environ.items() if not k.upper().startswith(("AWS_", "HMAC_", "LAB_"))}
    nowhere = str(box.folder("tmp") / "none")
    tmp = str(box.folder("tmp"))
    env.update(
        HMAC_KEY_ID=box.key_id,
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
    if target and target.kind == S3:
        for name in ("AWS_SHARED_CREDENTIALS_FILE", "AWS_CONFIG_FILE"):
            del env[name]
        env.update(target.environment)
    return env


def _options(
    box: Sandbox, target: Target | None, cloud_fault: dict[str, Any] | None
) -> dict[str, Any]:
    options: dict[str, Any] = {}
    if box.external and box.external.only is not None:
        options["only"] = list(box.external.only)
    if target and target.kind == S3:
        options.update(stoppable=True, upload_threads=target.upload_threads)
    if cloud_fault:
        options["cloud_fault"] = cloud_fault
    return options


def _run(
    box: Sandbox,
    arguments: list[str],
    cancel: threading.Event,
    output: Output,
    simulate: tuple[str, str] | None = None,
    progress: StepProgress | None = None,
    target: Target | None = None,
    cloud_fault: dict[str, Any] | None = None,
) -> CommandResult:
    if cancel.is_set():
        raise Cancelled("cancelled")
    options = ["--simulate", *simulate] if simulate else []
    chosen = _options(box, target, cloud_fault)
    if chosen:
        path = box.folder("tmp") / "options.json"
        path.write_text(json.dumps(chosen), encoding="utf-8")
        options += ["--options", str(path)]
    stoppable = "stoppable" in chosen
    started = time.perf_counter()
    process = subprocess.Popen(
        [sys.executable, "-m", "backupguard.lab.worker", *options, *arguments],
        cwd=box.path,
        env=_environment(box, target),
        stdin=subprocess.PIPE if stoppable else subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        encoding="utf-8",
        errors="replace",
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    )

    def forward() -> None:
        for line in process.stdout:
            if not line.startswith(PREFIX):
                output(line.rstrip())
            elif progress:
                progress.report(json.loads(line[len(PREFIX):]))

    reader = threading.Thread(target=forward, daemon=True)
    reader.start()
    try:
        while process.poll() is None:
            if cancel.wait(POLL_SECONDS):
                if stoppable:  # it then removes the parts of an unfinished upload
                    process.stdin.close()
                    try:
                        process.wait(STOP_SECONDS)
                    except subprocess.TimeoutExpired:
                        pass
                raise Cancelled("cancelled")
            if progress:
                progress.sample(process.pid)
    finally:
        if process.poll() is None:
            process.kill()
        process.wait()
        reader.join(timeout=5)
        process.stdout.close()
        if process.stdin:
            process.stdin.close()
        if progress:
            progress.end()
    return CommandResult(process.returncode, time.perf_counter() - started)

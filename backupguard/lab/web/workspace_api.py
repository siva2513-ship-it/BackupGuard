"""The user's datasets, their backups, the cloud settings and the monitor."""

import json
from typing import Any, Literal

from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import JSONResponse, Response
from pydantic import BaseModel, ConfigDict
from starlette.concurrency import run_in_threadpool
from starlette.requests import ClientDisconnect

from .. import picker
from ..cloud import MIB, Cloud
from ..dataset_generator import DEFAULT_SEED, DatasetSpec
from ..experiment import MODES
from ..monitor import Monitor
from ..sandbox import LabError
from ..uploads import Uploads, WrongOffset
from ..verification_adapter import S3
from ..workspace import Workspace
from .chunks import kept_chunk, kept_map, kept_sizes
from .settings import Settings
from .visitors import Visitor

MAX_ROWS = 500


class NeedsConfirmation(LabError):
    """Nothing is sent to the cloud before the user has seen how much it is."""

    def __init__(self, estimate: dict[str, Any]) -> None:
        super().__init__("confirm the cloud transfer first")
        self.estimate = estimate


def confirm_cloud(cloud: Cloud | None, size: int, reads: int, confirmed: bool, what: str) -> None:
    """Raise unless this upload is allowed, and confirmed by the user."""
    if cloud is None:
        raise LabError("cloud storage is not available here")
    cloud.require(size)
    if not confirmed:
        raise NeedsConfirmation({
            "what": what, "bucket": cloud.config.bucket, "region": cloud.config.region,
            "upload_bytes": size, "download_bytes": reads * size,
            "limit_bytes": cloud.config.max_upload_mib * MIB,
        })


class _Body(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)


class PickBody(_Body):
    kind: Literal["folder", "files"]


class UploadFile(_Body):
    path: str
    size: int


class UploadBody(_Body):
    name: str = ""
    files: list[UploadFile]


class SyntheticBody(_Body):
    kind: str
    size: int = MIB
    count: int = 1
    seed: int = DEFAULT_SEED
    name: str = ""


class ProtectBody(_Body):
    mode: str
    confirmed: bool = False


class CheckBody(_Body):
    replica: Literal["local", "s3"] | None = None


class CloudBody(_Body):
    bucket: str | None = None
    region: str | None = None
    profile: str | None = None
    enabled: bool | None = None
    max_upload_mib: int | None = None
    upload_threads: int | None = None


def add_workspace_api(
    app: FastAPI, Reader: Any, Editor: Any, settings: Settings, workspace: Workspace, monitor: Monitor
) -> None:
    cloud, uploads = workspace.cloud, workspace.uploads

    @app.exception_handler(NeedsConfirmation)
    def needs_confirmation(_request: Request, exc: NeedsConfirmation) -> JSONResponse:
        return JSONResponse({"detail": str(exc), "estimate": exc.estimate}, 428)

    @app.exception_handler(WrongOffset)
    def wrong_offset(_request: Request, exc: WrongOffset) -> JSONResponse:
        return JSONResponse({"detail": str(exc), "received": exc.received}, 409)

    # Datasets

    @app.get("/api/library")
    def library(_visitor: Reader) -> dict[str, Any]:
        return {"datasets": workspace.datasets()}

    @app.post("/api/library/pick")
    def pick(body: PickBody, _visitor: Editor) -> dict[str, Any]:
        source = picker.ask(body.kind)
        return {"dataset": workspace.add(source, body.kind) if source else None}

    @app.post("/api/library/generate", status_code=202)
    def generate(body: SyntheticBody, visitor: Editor) -> dict[str, bool]:
        spec = DatasetSpec(body.kind, body.size, body.count, body.seed)
        settings.check(spec)
        visitor.start_job(visitor.library, {"action": "generate", "spec": spec, "name": body.name})
        return {"ok": True}

    @app.get("/api/library/job")
    def job(visitor: Reader) -> dict[str, Any]:
        return visitor.library.live()

    @app.post("/api/library/cancel")
    def cancel(visitor: Editor) -> dict[str, bool]:
        return {"ok": visitor.library.cancel()}

    @app.post("/api/library/{dataset}/remove")
    def remove(dataset: str, visitor: Editor) -> dict[str, bool]:
        if visitor.busy:
            raise LabError("wait until the running operation has ended")
        workspace.remove(dataset)
        return {"ok": True}

    @app.get("/api/library/{dataset}/files")
    def files(dataset: str, _visitor: Reader) -> dict[str, Any]:
        return workspace.listing(dataset)

    @app.get("/api/library/{dataset}/file")
    def one_file(dataset: str, name: str, _visitor: Reader) -> dict[str, Any]:
        return workspace.describe(dataset, name)

    @app.post("/api/library/{dataset}/backup", status_code=202)
    def back_up(dataset: str, body: ProtectBody, visitor: Editor) -> dict[str, bool]:
        entry = workspace.get(dataset)
        if S3 in MODES.get(body.mode, ()):
            # Each new object is read back once to confirm it.
            confirm_cloud(cloud, entry["bytes"], 1, body.confirmed, f"Back up {entry['name']} to S3")
        visitor.start_job(
            visitor.library, {"action": "backup", "dataset": dataset, "mode": body.mode})
        return {"ok": True}

    @app.post("/api/library/{dataset}/verify", status_code=202)
    def verify(dataset: str, body: CheckBody, visitor: Editor) -> dict[str, bool]:
        visitor.start_job(
            visitor.library, {"action": "verify", "dataset": dataset, "replica": body.replica})
        return {"ok": True}

    # Manifests and audits

    @app.get("/api/library/{dataset}/manifests/{kind}")
    def manifests(dataset: str, kind: Literal["local", "s3"], _visitor: Reader) -> dict[str, Any]:
        return {"versions": workspace.versions(dataset, kind)}

    @app.get("/api/library/{dataset}/manifests/{kind}/{version}")
    def manifest(
        dataset: str, kind: Literal["local", "s3"], version: int, _visitor: Reader
    ) -> Response:
        found = next(
            (m for m in workspace.chain(dataset, kind) if m.manifest_version == version), None)
        if found is None:
            raise HTTPException(404, "no such version")
        return Response(json.dumps(found.to_dict()), media_type="application/json")

    @app.get("/api/library/{dataset}/chunks/{kind}")
    def chunks(dataset: str, kind: Literal["local", "s3"], _visitor: Reader) -> dict[str, Any]:
        return kept_map(workspace, dataset, kind)

    @app.get("/api/library/{dataset}/chunk-sizes/{kind}")
    def sizes(dataset: str, kind: Literal["local", "s3"], _visitor: Reader) -> dict[str, Any]:
        return kept_sizes(workspace, dataset, kind)

    @app.get("/api/library/{dataset}/chunks/{kind}/{number}")
    def one_chunk(
        dataset: str, kind: Literal["local", "s3"], number: int, _visitor: Reader
    ) -> dict[str, Any]:
        return kept_chunk(workspace, dataset, kind, number)

    @app.get("/api/audits")
    def audits(_visitor: Reader) -> dict[str, Any]:
        found = [
            {**audit, "name": dataset["name"]}
            for dataset in workspace.datasets() for replica in dataset["replicas"]
            for audit in workspace.audits(dataset["id"], replica["kind"])
        ]
        found.sort(key=lambda a: a["started"], reverse=True)
        return {"audits": found[:MAX_ROWS], "total": len(found)}

    @app.get("/api/library/{dataset}/audits/{kind}/{audit_id}")
    def audit(dataset: str, kind: str, audit_id: str, _visitor: Reader) -> dict[str, Any]:
        return workspace.audit(dataset, kind, audit_id)

    # Overview, log and monitor

    @app.get("/api/overview")
    def overview(_visitor: Reader) -> dict[str, Any]:
        return workspace.overview()

    @app.get("/api/activity")
    def activity(_visitor: Reader) -> dict[str, Any]:
        return {"events": workspace.activity.newest()}

    @app.get("/api/monitor")
    def resources(visitor: Reader, after: float = 0.0) -> dict[str, Any]:
        progress = visitor.library.progress or visitor.experiment.progress
        return {**monitor.report(after), "step": progress.snapshot() if progress else None}

    # Uploads

    @app.get("/api/uploads")
    def unfinished(_visitor: Reader) -> dict[str, Any]:
        return {"uploads": uploads.unfinished()}

    @app.post("/api/uploads")
    def start_upload(body: UploadBody, _visitor: Editor) -> dict[str, Any]:
        return uploads.start(body.name, [(f.path, f.size) for f in body.files])

    @app.post("/api/uploads/{upload_id}/files/{number}")
    async def write_piece(
        upload_id: str, number: int, offset: int, request: Request, _visitor: Editor
    ) -> dict[str, int]:
        try:
            return {"received": await uploads.write(upload_id, number, offset, request.stream())}
        except ClientDisconnect:  # paused or closed; what arrived is kept
            raise HTTPException(400, "the upload was interrupted") from None

    @app.post("/api/uploads/{upload_id}/finish")
    async def finish(upload_id: str, _visitor: Editor) -> dict[str, str]:
        return {"dataset": await run_in_threadpool(workspace.finish_upload, upload_id)}

    @app.post("/api/uploads/{upload_id}/discard")
    async def discard(upload_id: str, _visitor: Editor) -> dict[str, bool]:
        await run_in_threadpool(uploads.discard, upload_id)
        return {"ok": True}

    # Cloud

    def describe_cloud() -> dict[str, Any]:
        config = cloud.config
        return {
            "bucket": config.bucket, "region": config.region, "profile": config.profile,
            "enabled": config.enabled, "max_upload_mib": config.max_upload_mib,
            "upload_threads": config.upload_threads, "usage": cloud.usage(), "test": cloud.last_test,
        }

    @app.get("/api/cloud")
    def cloud_state(_visitor: Reader) -> dict[str, Any]:
        return describe_cloud()

    @app.post("/api/cloud/settings")
    def cloud_settings(body: CloudBody, visitor: Editor) -> dict[str, Any]:
        if visitor.busy:
            raise LabError("wait until the running operation has ended")
        changes = body.model_dump(exclude_none=True)
        cloud.update(**changes)
        workspace.activity.add("cloud", "INFO", f"settings changed: {', '.join(sorted(changes))}")
        return describe_cloud()

    @app.post("/api/cloud/test")
    def cloud_test(_visitor: Editor) -> dict[str, Any]:
        report = cloud.test()
        workspace.activity.add(
            "cloud", "SUCCESS" if report["connected"] else "ERROR",
            f"connection test: {report['problem'] or 'connected'}")
        return describe_cloud()

    @app.get("/api/cloud/inventory")
    def inventory(_visitor: Reader) -> dict[str, Any]:
        return cloud.inventory()

    @app.post("/api/cloud/stop")
    def stop(_visitor: Editor) -> dict[str, Any]:
        """Switch cloud operations off and cancel those that are running."""
        cloud.update(enabled=False)
        stopped = app.state.visitors.stop_cloud()
        workspace.activity.add("cloud", "WARNING", f"emergency stop; {stopped} operations cancelled")
        return {**describe_cloud(), "stopped": stopped}

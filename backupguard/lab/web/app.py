"""The Lab's web server: pages, API, login and limits.

No request can name a path: files are chosen by their number in a list, and
everything happens in the visitor's own sandbox. Every change needs the token
from the page, so another website cannot trigger it.
"""

# No "from __future__ import annotations" here: FastAPI could not find the
# dependencies that are defined inside create_app().

import asyncio
import hmac
import json
import re
import tempfile
import time
from collections import deque
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Annotated, Any, Literal
from urllib.parse import urlsplit

from fastapi import Depends, FastAPI, Header, HTTPException, Request
from fastapi.responses import (
    JSONResponse,
    PlainTextResponse,
    RedirectResponse,
    Response,
    StreamingResponse,
)
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates
from pydantic import BaseModel, ConfigDict
from starlette.concurrency import run_in_threadpool
from starlette.middleware.trustedhost import TrustedHostMiddleware

from ..dataset_generator import DEFAULT_SEED, MIB, SINGLE_SIZES, DatasetSpec
from .. import scaling
from ..benchmark import MAX_TRIALS, Plan, as_csv, environment
from ..cloud import Cloud
from ..cloud_store import STORED_FAULT
from ..edge_cases import CASES, find
from ..experiment import MODES, InvalidAction
from ..fault_injector import CLOUD_ONLY, IN_CLOUD, MAX_QUANTITY, SILENT, SIMULATED, VISIBLE, FaultSpec
from ..monitor import Monitor
from ..sandbox import LabError, delete_abandoned
from ..scaling import KINDS, Sweep
from ..scoring import EXPECTED
from ..stress import WORKLOADS, custom
from ..uploads import MAX_PIECE
from ..verification_adapter import S3
from ..workspace import Workspace
from .chunks import chunk, chunk_map, chunk_sizes
from .content_api import add_content_api
from .settings import Settings
from .views import compare, edge_cases, faults, file_name, hide_path, snapshot, status, stress
from .visitors import ServerBusy, Visitor, Visitors
from .workspace_api import add_workspace_api, confirm_cloud

HERE = Path(__file__).parent
MAX_BODY = 16 * 1024
MAX_FILE_LIST = 32 * 1024**2  # the names of the files to upload
_PIECE = re.compile(r"/api/uploads/[0-9a-f]{16}/files/\d+")
MAX_STREAMS = 4  # open pages per visitor
POLL_SECONDS = 0.25
HEARTBEAT_SECONDS = 15
MAX_FAILED_LOGINS = 10  # per minute, from everyone together

# Every page: (address, name, template, icon). The first two groups and the last
# need the workspace, which a public server does not have.
NAVIGATION = {
    "Workspace": [
        ("/", "Overview", "overview.html", "grid"),
        ("/datasets", "Datasets", "datasets.html", "folder"),
        ("/backups", "Backups", "backups.html", "layers"),
        ("/storage", "Storage Connections", "storage.html", "cloud"),
    ],
    "Verification": [
        ("/verification", "Verification Center", "verification.html", "shield"),
        ("/chunks", "Chunk Explorer", "chunks.html", "blocks"),
        ("/audits", "Audit History", "audits.html", "clock"),
        ("/manifests", "Manifest Explorer", "manifests.html", "file"),
    ],
    "Experimentation": [
        ("/lab", "BackupGuard Lab", "experiment.html", "flask"),
        ("/faults", "Fault Injection", "faults.html", "bolt"),
        ("/edge-cases", "Edge Cases", "edge_cases.html", "check"),
        ("/stress", "Stress Testing", "stress.html", "gauge"),
        ("/benchmarks", "Benchmarks", "benchmark.html", "bars"),
    ],
    "System": [
        ("/activity", "Activity Logs", "activity.html", "list"),
        ("/monitor", "Resource Monitor", "monitor.html", "pulse"),
        ("/settings", "Settings", "settings.html", "gear"),
    ],
}
PUBLIC_PAGES = {"/lab", "/chunks", "/faults", "/edge-cases", "/stress", "/benchmarks"}

SECURITY_HEADERS = {
    "content-security-policy": "default-src 'self'; img-src 'self' data: blob:; media-src 'self'; "
    "frame-src 'self'; object-src 'none'; "
    "base-uri 'none'; form-action 'self'; frame-ancestors 'none'",
    "x-content-type-options": "nosniff",
    "referrer-policy": "same-origin",
}


class _Body(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)


class GenerateBody(_Body):
    kind: str
    size: int = MIB
    count: int = 1
    seed: int = DEFAULT_SEED


class LoadBody(_Body):
    dataset: str


class BackupBody(_Body):
    mode: str = "local"
    confirmed: bool = False


class InjectBody(_Body):
    replica: str | None = None
    method: str = "read"
    confirmed: bool = False
    fault: str
    position: float = 50.0
    quantity: int = 1
    seed: int = DEFAULT_SEED
    file_number: int | None = None


class CaseBody(_Body):
    number: int | None = None  # None: every case


class StressBody(GenerateBody):
    workload: str  # the id of a workload, or "custom" with the fields above
    kind: str = "many"


class BenchmarkBody(_Body):
    trials: int = 30
    mix: str = "all"
    dataset: str = "mixed"
    seed: int = DEFAULT_SEED
    storage: str = "local"
    confirmed: bool = False


class SweepBody(_Body):
    kind: str
    storage: str = "local"
    confirmed: bool = False


class LoginBody(_Body):
    password: str


class _Guard:
    """Adds security headers and refuses large or unmeasured request bodies."""

    def __init__(self, app: Any) -> None:
        self.app = app

    async def __call__(self, scope, receive, send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return
        headers = dict(scope["headers"])

        async def send_with_headers(message) -> None:
            if message["type"] == "http.response.start":
                # Previews bring their own, stricter ones.
                extra = {} if scope["path"].startswith("/api/content/") else dict(SECURITY_HEADERS)
                if not scope["path"].startswith("/static/"):
                    extra["cache-control"] = "no-store"
                message["headers"] = [
                    *message["headers"], *((k.encode(), v.encode()) for k, v in extra.items())
                ]
            await send(message)

        # These two count their own bytes.
        if scope["path"] != "/api/upload" and not _PIECE.fullmatch(scope["path"]):
            length = headers.get(b"content-length", b"0")
            limit = MAX_FILE_LIST if scope["path"] == "/api/uploads" else MAX_BODY
            if b"transfer-encoding" in headers or not length.isdigit() or int(length) > limit:
                response = JSONResponse({"detail": "request is too large"}, 413)
                await response(scope, receive, send_with_headers)
                return
        await self.app(scope, receive, send_with_headers)


def create_app(settings: Settings) -> FastAPI:
    cloud = Cloud(settings.workspace) if settings.workspace else None
    workspace = Workspace(settings.workspace, cloud) if cloud else None
    monitor = Monitor()
    visitors = Visitors(settings, workspace)
    navigation = {
        title: [p for p in pages if workspace or p[0] in PUBLIC_PAGES]
        for title, pages in NAVIGATION.items()
    }
    navigation = {title: pages for title, pages in navigation.items() if pages}
    templates = Jinja2Templates(HERE / "templates")
    cookie = "__Host-lab" if settings.public else "lab"
    failed_logins: deque[float] = deque(maxlen=MAX_FAILED_LOGINS)

    @asynccontextmanager
    async def lifespan(app: FastAPI) -> AsyncIterator[None]:
        await run_in_threadpool(delete_abandoned, settings.root)
        monitor.start()

        async def tidy() -> None:
            while True:
                await asyncio.sleep(30)
                await run_in_threadpool(visitors.remove_idle)

        task = asyncio.create_task(tidy())
        yield
        task.cancel()
        await run_in_threadpool(visitors.remove_all)
        await run_in_threadpool(monitor.stop)
        if workspace:
            workspace.close()

    app = FastAPI(lifespan=lifespan, docs_url=None, redoc_url=None, openapi_url=None)
    app.state.visitors, app.state.workspace = visitors, workspace
    app.add_middleware(TrustedHostMiddleware, allowed_hosts=list(settings.allowed_hosts))
    app.add_middleware(_Guard)
    app.mount("/static", StaticFiles(directory=HERE / "static"), name="static")

    # Who is asking

    def reader(request: Request) -> Visitor:
        visitor = visitors.get(request.cookies.get(cookie))
        if visitor is None:
            raise HTTPException(401, "your session has ended; reload the page")
        return visitor

    def same_site(request: Request) -> None:
        origin = request.headers.get("origin")
        if origin is not None and urlsplit(origin).netloc != request.headers.get("host"):
            raise HTTPException(403, "request from another website")

    def editor(
        request: Request,
        visitor: Annotated[Visitor, Depends(reader)],
        x_lab_token: Annotated[str, Header()] = "",
    ) -> Visitor:
        same_site(request)
        if not hmac.compare_digest(x_lab_token.encode(), visitor.token.encode()):
            raise HTTPException(403, "reload the page and try again")
        return visitor

    Reader = Annotated[Visitor, Depends(reader)]
    Editor = Annotated[Visitor, Depends(editor)]

    def set_cookie(response: Response, visitor_id: str) -> None:
        response.set_cookie(
            cookie, visitor_id, httponly=True, secure=settings.public, samesite="lax", path="/"
        )

    @app.exception_handler(LabError)
    def lab_error(_request: Request, exc: LabError) -> JSONResponse:
        code = 409 if isinstance(exc, InvalidAction) else 503 if isinstance(exc, ServerBusy) else 400
        return JSONResponse({"detail": str(exc)}, code)

    # Pages

    def page(request: Request) -> Response:
        path = request.url.path
        visitor_id = request.cookies.get(cookie)
        visitor = visitors.get(visitor_id)
        if visitor is None:
            if settings.password is not None:
                return RedirectResponse("/login", 303)
            visitor_id, visitor = visitors.add()
        _, title, template, _ = next(p for g in navigation.values() for p in g if p[0] == path)
        context = {
            "navigation": navigation, "path": path, "title": title, "token": visitor.token,
            "login": settings.password is not None, "workspace": workspace is not None,
        }
        if path == "/benchmarks":
            context.update(max_trials=MAX_TRIALS, seed=DEFAULT_SEED, kinds=KINDS)
        elif path == "/settings":
            context.update(settings=settings, max_piece=MAX_PIECE // MIB)
        elif path in ("/lab", "/faults", "/stress", "/datasets"):
            largest = min(settings.max_file_mib, settings.max_total_mib)
            context.update(
                sizes=[s // MIB for s in SINGLE_SIZES if s // MIB <= largest],
                largest=largest,
                max_total=settings.max_total_mib,
                max_files=settings.max_files,
                max_upload=settings.max_upload_mib,
                max_quantity=MAX_QUANTITY,
                expected=EXPECTED,
                in_cloud=IN_CLOUD,
                seed=DEFAULT_SEED,
                faults=[
                    ("Silent: size and time stay the same", SILENT),
                    ("Visible: a real change to the files", VISIBLE),
                    ("Simulated: happens during the check", SIMULATED),
                    ("Control", CLOUD_ONLY),
                ],
            )
        response = templates.TemplateResponse(request, template, context)
        set_cookie(response, visitor_id)
        return response

    for group in navigation.values():
        for address, *_ in group:
            app.get(address)(page)
    if workspace is None:
        app.get("/")(lambda: RedirectResponse("/lab", 303))

    @app.get("/login")
    def login_page(request: Request) -> Response:
        if settings.password is None or visitors.get(request.cookies.get(cookie)):
            return RedirectResponse("/", 303)
        return templates.TemplateResponse(request, "login.html", {})

    @app.post("/login")
    def login(body: LoginBody, request: Request) -> Response:
        same_site(request)
        if settings.password is None:
            raise HTTPException(404)
        now = time.monotonic()
        if len(failed_logins) == MAX_FAILED_LOGINS and now - failed_logins[0] < 60:
            raise HTTPException(429, "too many wrong passwords; wait a minute")
        if not hmac.compare_digest(body.password.encode(), settings.password.encode()):
            failed_logins.append(now)
            raise HTTPException(403, "wrong password")
        visitor_id, _ = visitors.add()
        response = JSONResponse({"ok": True})
        set_cookie(response, visitor_id)
        return response

    @app.post("/logout")
    def logout(request: Request, _visitor: Editor) -> Response:
        visitors.remove(request.cookies[cookie])
        response = JSONResponse({"ok": True})
        response.delete_cookie(cookie, secure=settings.public, httponly=True, samesite="lax")
        return response

    @app.get("/health")
    def health() -> dict[str, bool]:
        return {"ok": True}

    # Actions: they start the work and return at once

    @app.post("/api/generate", status_code=202)
    def generate(body: GenerateBody, visitor: Editor) -> dict[str, bool]:
        spec = DatasetSpec(body.kind, body.size, body.count, body.seed)
        settings.check(spec)
        visitor.start("generate", lambda: visitor.experiment.generate(spec))
        return {"ok": True}

    @app.post("/api/upload", status_code=202)
    async def upload(request: Request, visitor: Editor, name: str = "") -> dict[str, bool]:
        if "generate" not in visitor.allowed():
            raise InvalidAction("reset the experiment before uploading a file")
        limit = settings.max_upload_mib * MIB
        copy = tempfile.TemporaryFile()  # deleted when closed
        try:
            size = 0
            async for block in request.stream():
                size += len(block)
                if size > limit:
                    raise HTTPException(413, f"uploads may be up to {settings.max_upload_mib} MiB")
                await run_in_threadpool(copy.write, block)
            copy.seek(0)

            def save() -> None:
                with copy:
                    visitor.experiment.upload(name, copy)

            visitor.start("generate", save)
        except BaseException:
            copy.close()
            raise
        return {"ok": True}

    @app.post("/api/load", status_code=202)
    def load(body: LoadBody, visitor: Editor) -> dict[str, bool]:
        if workspace is None:
            raise HTTPException(404)
        entry, source = workspace.get(body.dataset), workspace.source(body.dataset)
        description = {k: entry[k] for k in ("id", "name", "kind", "files", "bytes")}
        visitor.start(
            "generate", lambda: visitor.experiment.load(source, entry["bytes"], description))
        return {"ok": True}

    @app.post("/api/backup", status_code=202)
    def backup(visitor: Editor, body: BackupBody = BackupBody()) -> dict[str, bool]:
        exp = visitor.experiment
        if S3 in MODES.get(body.mode, ()) and "backup" in visitor.allowed():
            # The new objects are read back, then checked once clean and once damaged.
            confirm_cloud(cloud, exp.source_size(), 3, body.confirmed, "Back up this experiment to S3")
        visitor.start("backup", lambda: exp.create_backup(body.mode))
        return {"ok": True}

    @app.post("/api/inject", status_code=202)
    def inject(body: InjectBody, visitor: Editor) -> dict[str, bool]:
        file = file_name(visitor.experiment, body.file_number)
        spec = FaultSpec(body.fault, body.position, body.quantity, body.seed, file, body.replica,
                         body.method)
        if body.replica == S3 and body.method == STORED_FAULT and visitor.experiment.manifest:
            files = visitor.experiment.manifest.files
            size = files[file].size if file else max(f.size for f in files.values())
            confirm_cloud(cloud, size, 1, body.confirmed, "Upload a damaged variant to S3")
        visitor.start("inject", lambda: visitor.experiment.inject_fault(spec))
        return {"ok": True}

    @app.post("/api/timestamps", status_code=202)
    def check_timestamps(visitor: Editor) -> dict[str, bool]:
        visitor.start("timestamps", visitor.experiment.check_timestamps)
        return {"ok": True}

    @app.post("/api/verify", status_code=202)
    def verify(visitor: Editor) -> dict[str, bool]:
        visitor.start("verify", visitor.experiment.verify)
        return {"ok": True}

    @app.post("/api/cancel")
    def cancel(visitor: Editor) -> dict[str, bool]:
        return {"ok": visitor.experiment.cancel()}

    @app.post("/api/reset")
    def reset(visitor: Editor) -> dict[str, bool]:
        visitor.reset()
        return {"ok": True}

    @app.post("/api/edge-cases/run", status_code=202)
    def run_edge_cases(body: CaseBody, visitor: Editor) -> dict[str, bool]:
        every = [case.number for case in CASES if case.implemented]
        visitor.start_job(visitor.suite, every if body.number is None else [body.number])
        return {"ok": True}

    @app.post("/api/edge-cases/cancel")
    def cancel_edge_cases(visitor: Editor) -> dict[str, bool]:
        return {"ok": visitor.suite.cancel()}

    @app.post("/api/stress/run", status_code=202)
    def run_stress(body: StressBody, visitor: Editor) -> dict[str, bool]:
        if body.workload == "custom":
            workload = custom(DatasetSpec(body.kind, body.size, body.count, body.seed))
        else:
            workload = next((w for w in WORKLOADS if w.id == body.workload), None)
            if workload is None:
                raise LabError("no such workload")
        settings.check(workload.dataset)
        visitor.start_job(visitor.stress, workload)
        return {"ok": True}

    @app.post("/api/stress/cancel")
    def cancel_stress(visitor: Editor) -> dict[str, bool]:
        return {"ok": visitor.stress.cancel()}

    @app.post("/api/benchmark/run", status_code=202)
    def run_benchmark(body: BenchmarkBody, visitor: Editor) -> dict[str, bool]:
        plan = Plan(body.trials, body.mix, body.dataset, body.seed, body.storage)
        if plan.storage == S3:
            confirm_cloud(cloud, plan.upload_bytes, 4, body.confirmed,
                          f"Run {plan.trials} benchmark trials with your S3 bucket")
        visitor.start_job(visitor.benchmark, plan)
        return {"ok": True}

    @app.post("/api/scaling/run", status_code=202)
    def run_scaling(body: SweepBody, visitor: Editor) -> dict[str, bool]:
        sweep = Sweep(body.kind, body.storage)
        for _, _, dataset in sweep.points():
            settings.check(dataset)
        if sweep.upload_bytes:
            confirm_cloud(cloud, sweep.upload_bytes, 3, body.confirmed,
                          "Measure with your S3 bucket")
        visitor.start_job(visitor.scaling, sweep)
        return {"ok": True}

    @app.post("/api/scaling/cancel")
    def cancel_scaling(visitor: Editor) -> dict[str, bool]:
        return {"ok": visitor.scaling.cancel()}

    @app.get("/api/scaling")
    def scaling_report(visitor: Reader) -> dict[str, Any]:
        return {"busy": visitor.busy, **visitor.scaling.report()}

    @app.get("/api/scaling/export")
    def export_scaling(visitor: Reader, format: Literal["json", "csv"] = "json") -> Response:
        results = visitor.scaling.results
        if not results:
            raise InvalidAction("there is no measurement to export yet")
        name = {"content-disposition": f'attachment; filename="backupguard-scaling.{format}"'}
        if format == "csv":
            return Response(scaling.as_csv(results), 200, name, "text/csv")
        return Response(json.dumps(results, indent=2), 200, name, "application/json")

    @app.post("/api/benchmark/cancel")
    def cancel_benchmark(visitor: Editor) -> dict[str, bool]:
        return {"ok": visitor.benchmark.cancel()}

    # Results

    @app.get("/api/stress")
    def stress_runs(visitor: Reader) -> dict[str, Any]:
        return stress(visitor, settings)

    @app.get("/api/benchmark")
    def benchmark(visitor: Reader) -> dict[str, Any]:
        busy = visitor.busy
        return {"busy": busy, "report": visitor.benchmark.report()}

    @app.get("/api/benchmark/export")
    def export_benchmark(visitor: Reader, format: Literal["json", "csv"] = "json") -> Response:
        report = visitor.benchmark.export()
        if report is None or not report["finished_trials"]:
            raise InvalidAction("there is no benchmark to export yet")
        name = f'attachment; filename="backupguard-benchmark.{format}"'
        if format == "csv":
            return Response(as_csv(report), 200, {"content-disposition": name}, "text/csv")
        text = json.dumps(report, indent=2)
        return Response(text, 200, {"content-disposition": name}, "application/json")

    @app.get("/api/edge-cases")
    def all_edge_cases(visitor: Reader) -> dict[str, Any]:
        return edge_cases(visitor)

    @app.get("/api/edge-cases/{number}/evidence")
    def evidence(visitor: Reader, number: int, download: bool = False) -> Response:
        case, result = find(number), visitor.suite.result(number)
        if result is None:
            raise InvalidAction(f"{case.id} has no result yet")
        name = f"{case.id}-evidence.json"
        headers = {"content-disposition": f'attachment; filename="{name}"'} if download else {}
        return Response(json.dumps(result.evidence, indent=2), 200, headers, "application/json")

    @app.get("/api/state")
    def state(visitor: Reader) -> dict[str, Any]:
        return snapshot(visitor)

    @app.get("/api/status")
    def status_line(visitor: Reader) -> dict[str, Any]:
        return status(visitor, settings, workspace, monitor)

    @app.get("/api/faults")
    def possible_faults(visitor: Reader) -> dict[str, Any]:
        return faults(visitor.experiment)

    @app.get("/api/files")
    def experiment_files(visitor: Reader) -> dict[str, Any]:
        manifest = visitor.experiment.manifest
        files = sorted(manifest.files.values(), key=lambda f: f.path) if manifest else []
        return {"files": [[f.path, f.size, len(f.chunks)] for f in files]}

    @app.get("/api/compare")
    def compare_file(
        visitor: Reader, file_number: int | None = None, replica: str | None = None
    ) -> dict[str, Any]:
        return compare(visitor, file_number, replica)

    @app.get("/api/chunks")
    def chunks(visitor: Reader, replica: str | None = None) -> dict[str, Any]:
        return chunk_map(visitor, replica)

    @app.get("/api/chunk-sizes")
    def sizes_of_chunks(visitor: Reader, replica: str | None = None) -> dict[str, Any]:
        return chunk_sizes(visitor, replica)

    @app.get("/api/chunks/{number}")
    def one_chunk(visitor: Reader, number: int, replica: str | None = None) -> dict[str, Any]:
        return chunk(visitor, number, replica)

    @app.get("/api/export")
    def export_experiment(visitor: Reader) -> Response:
        """Everything known about this experiment, for the jury to keep."""
        text = json.dumps({**snapshot(visitor), "environment": environment()}, indent=2)
        name = 'attachment; filename="backupguard-experiment.json"'
        return Response(text, 200, {"content-disposition": name}, "application/json")

    @app.get("/api/log")
    def download_log(visitor: Reader) -> Response:
        exp = visitor.experiment
        lines = [f"{e.time} {e.level:7} {hide_path(exp, e.message)}\n" for e in list(exp.events)]
        headers = {"content-disposition": 'attachment; filename="backupguard-lab.txt"'}
        return PlainTextResponse("".join(lines), headers=headers)

    @app.get("/api/events")
    async def events(visitor: Reader) -> StreamingResponse:
        """Send the state and the log to the page whenever they change."""
        if visitor.streams >= MAX_STREAMS:
            raise HTTPException(429, "too many open pages")

        async def stream() -> AsyncIterator[str]:
            visitor.streams += 1
            try:
                shown = log = measured = None
                sent, last = 0, time.monotonic()
                while not visitor.closed:
                    current = visitor.experiment.events
                    if current is not log:  # a new list after every reset
                        log, sent = current, 0
                        yield _event("clear", {})
                    new = log[sent:]
                    if new:
                        sent += len(new)
                        exp = visitor.experiment
                        yield _event(
                            "log", [[e.time, e.level, hide_path(exp, e.message)] for e in new]
                        )
                    text = _event("state", await run_in_threadpool(snapshot, visitor))
                    if text != shown:
                        shown = text
                        yield text
                        last = time.monotonic()
                    elif time.monotonic() - last > HEARTBEAT_SECONDS:
                        yield ": still here\n\n"
                        last = time.monotonic()
                    progress = visitor.experiment.progress
                    text = _event("progress", progress.snapshot() if progress else None)
                    if text != measured:  # it stays the same when the step has ended
                        measured = text
                        yield text
                    await asyncio.sleep(POLL_SECONDS)
                yield _event("ended", {})
            finally:
                visitor.streams -= 1

        return StreamingResponse(
            stream(), media_type="text/event-stream", headers={"x-accel-buffering": "no"}
        )

    add_content_api(app, Reader, workspace)
    if workspace:
        add_workspace_api(app, Reader, Editor, settings, workspace, monitor)
    return app


def _event(name: str, data: Any) -> str:
    return f"event: {name}\ndata: {json.dumps(data)}\n\n"

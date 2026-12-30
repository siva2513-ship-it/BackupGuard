"""The user's datasets, uploads, lasting backups, and the pages' API for them."""

import base64
import io
import json
import os
import threading
import time
import zipfile

import pytest
import uvicorn
from test_lab_cloud import BUCKET, SECRET, _versions, aws, server  # noqa: F401 (fixtures)
from test_lab_web import Client

from backupguard.lab import picker
from backupguard.lab.cloud import Cloud
from backupguard.lab.monitor import Monitor
from backupguard.lab.sandbox import LabError, Source
from backupguard.lab.uploads import safe_names
from backupguard.lab.web.app import create_app
from backupguard.lab.web.settings import Settings
from backupguard.lab.workspace import Workspace, WorkspaceJob

KIB, MIB = 1024, 1024**2
PNG = base64.b64decode("iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR42mNk+M9QDwADhgGAWjR9awAAAABJRU5ErkJggg==")


@pytest.fixture
def files(tmp_path):
    folder = tmp_path / "Holiday photos"
    (folder / "sub").mkdir(parents=True)
    (folder / "a.png").write_bytes(PNG)
    (folder / "sub" / "big.bin").write_bytes(os.urandom(2 * MIB))
    (folder / "page.html").write_bytes(b"<script>alert(1)</script>")
    (folder / "notes.txt").write_bytes("hello తెలుగు".encode())
    with zipfile.ZipFile(folder / "pack.zip", "w") as archive:
        archive.writestr("inside.txt", "x" * 1000)
    return folder


@pytest.fixture
def workspace(tmp_path):
    folder = tmp_path / "ws"
    workspace = Workspace(folder, Cloud(folder))
    yield workspace
    workspace.close()


def _run(workspace, **work):
    job = WorkspaceJob(workspace)
    job.prepare(work)
    job.run()
    return job.current


# Lasting backups


def test_backup_and_check_of_own_files(workspace, files):
    before = {p: (p.read_bytes(), p.stat().st_mtime_ns) for p in files.rglob("*") if p.is_file()}
    dataset = workspace.add(Source(files), "folder")
    assert workspace.overview()["replicas"] == [] and dataset.startswith("holiday-photos-")
    done = _run(workspace, action="backup", dataset=dataset, mode="local")
    assert done["state"] == "DONE", done
    assert workspace.datasets()[0]["replicas"][0]["health"] == "NOT_CHECKED"
    assert workspace.overview()["statuses"] == {"NOT_CHECKED": 5}
    assert _run(workspace, action="verify", dataset=dataset)["message"] == "local: 5 VERIFIED"
    shown = workspace.overview()
    size = sum(p.stat().st_size for p in before)
    assert (shown["files"], shown["verified_files"], shown["failures"]) == (5, 5, 0)
    assert shown["protected_bytes"] == size == shown["replicas"][0]["stored_bytes"]
    assert shown["last_success"]["bytes_read"] == size and shown["statuses"] == {"VERIFIED": 5}
    assert before == {p: (p.read_bytes(), p.stat().st_mtime_ns) for p in files.rglob("*") if p.is_file()}


def test_real_damage_is_reported(workspace, files):
    dataset = workspace.add(Source(files), "folder")
    _run(workspace, action="backup", dataset=dataset, mode="local")
    (copy,) = workspace.folder.glob("store/backups/*/data/v000001/sub/big.bin")
    st = copy.stat()
    with open(copy, "r+b") as f:
        f.seek(1000)
        old = f.read(1)
        f.seek(1000)
        f.write(bytes([old[0] ^ 1]))
    os.utime(copy, ns=(st.st_atime_ns, st.st_mtime_ns))
    done = _run(workspace, action="verify", dataset=dataset)
    assert done["message"].startswith("PROBLEMS FOUND") and "1 CORRUPTED" in done["message"]
    shown = workspace.overview()
    assert shown["failures"] == 1 and shown["replicas"][0]["health"] == "PROBLEMS_FOUND"
    assert shown["last_success"] is None
    rows = {r["name"]: r["local"] for r in workspace.listing(dataset)["files"]}
    assert rows["sub/big.bin"] == "CORRUPTED" and rows["a.png"] == "VERIFIED"
    history = workspace.describe(dataset, "sub/big.bin")["replicas"][0]["history"]
    assert history[0]["chunk_id"] == "0" and history[0]["status"] == "CORRUPTED"


def test_versions(workspace, files):
    dataset = workspace.add(Source(files), "folder")
    _run(workspace, action="backup", dataset=dataset, mode="local")
    (files / "notes.txt").write_bytes(b"changed")
    (files / "new.txt").write_bytes(b"new")
    (files / "a.png").unlink()
    _run(workspace, action="backup", dataset=dataset, mode="local")
    new, old = workspace.versions(dataset, "local")
    assert (new["version"], new["added"], new["changed"], new["removed"]) == (2, 1, 1, 1)
    assert new["previous"] == old["hash"] and old["previous"] is None
    assert len(workspace.describe(dataset, "notes.txt")["replicas"][0]["versions"]) == 2


def test_only_the_chosen_files(workspace, files):
    dataset = workspace.add(Source(files, ("a.png", "notes.txt")), "files", "Two")
    _run(workspace, action="backup", dataset=dataset, mode="local")
    assert _run(workspace, action="verify", dataset=dataset)["message"] == "local: 2 VERIFIED"


def test_two_replicas(workspace, files, aws):  # noqa: F811
    workspace.cloud.update(bucket=BUCKET, region="ap-south-1")
    dataset = workspace.add(Source(files), "folder")
    assert _run(workspace, action="backup", dataset=dataset, mode="both")["state"] == "DONE"
    done = _run(workspace, action="verify", dataset=dataset)
    assert done["message"] == "local: 5 VERIFIED; s3: 5 VERIFIED"
    keys = {key for key, _, _ in _versions(aws)}
    assert keys and all(key.startswith(f"backups/{dataset}-cloud/") for key in keys)
    row = workspace.listing(dataset)["files"][0]
    assert (row["local"], row["s3"]) == ("VERIFIED", "VERIFIED")
    assert workspace.open(dataset, "a.png", "s3").read(0, 999) == PNG
    # Another bucket is never used in place of the first one.
    workspace.cloud.update(bucket="another-bucket")
    assert workspace.target(dataset, "s3").location == f"s3://{BUCKET}"
    with pytest.raises(LabError, match="another bucket"):
        workspace.open(dataset, "a.png", "s3")


def test_backups_are_never_deleted(workspace, files):
    dataset = workspace.add(Source(files), "folder")
    _run(workspace, action="backup", dataset=dataset, mode="local")
    with pytest.raises(LabError, match="never deletes backups"):
        workspace.remove(dataset)
    other = workspace.add(Source(files), "folder")
    workspace.remove(other)
    assert (files / "a.png").exists() and [d["id"] for d in workspace.datasets()] == [dataset]


def test_everything_is_kept_after_a_restart(tmp_path, files):
    folder = tmp_path / "ws"
    first = Workspace(folder, Cloud(folder))
    dataset = first.add(Source(files), "folder")
    _run(first, action="backup", dataset=dataset, mode="local")
    with pytest.raises(LabError, match="already running"):
        Workspace(folder, Cloud(folder))
    first.close()
    again = Workspace(folder, Cloud(folder))
    assert _run(again, action="verify", dataset=dataset)["message"] == "local: 5 VERIFIED"
    assert any("added Holiday photos" in e["message"] for e in again.activity.newest())
    again.close()


def test_own_data_and_empty_folders_are_refused(workspace, tmp_path):
    (tmp_path / "empty").mkdir()
    for folder in (workspace.folder, workspace.folder / "store", tmp_path, tmp_path / "empty",
                   tmp_path / "missing"):
        with pytest.raises(LabError):
            workspace.add(Source(folder), "folder")


def test_names_never_look_like_experiments(workspace, files):
    for name in ("Lab", "lab-1", "LAB files"):
        assert not workspace.add(Source(files), "folder", name).startswith("lab")


def test_generated_dataset(workspace):
    from backupguard.lab.dataset_generator import DatasetSpec
    done = _run(workspace, action="generate", spec=DatasetSpec("many", size=KIB, count=20))
    assert done["state"] == "DONE" and workspace.datasets()[0]["files"] == 20
    folder = workspace.source(done["dataset"]).folder
    workspace.remove(done["dataset"])
    assert not folder.exists()


# Choosing files


def test_the_choice_becomes_a_source(tmp_path):
    for name in ("a", "b"):
        (tmp_path / name).write_bytes(b"1")
    assert picker.to_source([]) is None
    assert picker.to_source([str(tmp_path)]) == Source(tmp_path)
    chosen = picker.to_source([str(tmp_path / "b"), str(tmp_path / "a")])
    assert chosen == Source(tmp_path, ("a", "b"))


@pytest.mark.parametrize("names, safe", [
    (["a/b.txt"], ["a/b.txt"]),
    (["../../etc/passwd", "/abs", "C:\\x\\y.txt"], ["etc/passwd", "abs", "C_/x/y.txt"]),
    (["a.txt", "A.txt", "a.txt"], ["a.txt", "A (2).txt", "a (3).txt"]),
    (["CON", "nul.txt", "x. ", "a<b>|?.txt"], ["_CON", "_nul.txt", "x", "a_b___.txt"]),
    (["", "..", "./."], ["file", "file (2)", "file (3)"]),
    ([".env", ".env"], [".env", ".env (2)"]),
])
def test_uploaded_names_are_made_safe(names, safe):
    assert safe_names(names) == safe


# The server


@pytest.fixture
def start(tmp_path):
    servers = []

    def run(**settings):
        app = create_app(Settings(root=tmp_path / "lab", workspace=tmp_path / "ws", **settings))
        web = uvicorn.Server(uvicorn.Config(app, port=0, log_level="warning", timeout_graceful_shutdown=1))
        thread = threading.Thread(target=web.run)
        thread.start()
        while not web.started:
            assert thread.is_alive()
            time.sleep(0.01)

        def stop():
            web.should_exit = True
            thread.join(20)
            assert not thread.is_alive()

        servers.append(stop)
        port = web.servers[0].sockets[0].getsockname()[1]
        client = Client(f"http://127.0.0.1:{port}").open()
        client.workspace, client.stop = app.state.workspace, stop
        return client

    yield run
    for stop in servers:
        stop()


@pytest.fixture
def client(start):
    return start()


def _job(client, state="DONE"):
    deadline = time.monotonic() + 60
    while time.monotonic() < deadline:
        live = client.get("/api/library/job").json()
        if live["current"] and not live["running"] and not client.get("/api/state").json()["running_job"]:
            assert live["current"]["state"] == state, live["current"]
            return live
        time.sleep(0.05)
    raise AssertionError("timed out")


def _upload(client, contents, name="Mine", pieces=2):
    body = {"name": name, "files": [{"path": p, "size": len(d)} for p, d in contents.items()]}
    upload = client.post("/api/uploads", body).json()
    for number, data in enumerate(contents.values()):
        step = max(1, -(-len(data) // pieces))
        for offset in range(0, len(data), step):
            r = client.request("POST", f"/api/uploads/{upload['id']}/files/{number}?offset={offset}",
                               data=data[offset:offset + step])
            assert r.status_code == 200, r.text
    return upload["id"]


def _in_library(client, contents):
    upload = _upload(client, contents)
    r = client.post(f"/api/uploads/{upload}/finish", {})
    assert r.status_code == 200, r.text
    return r.json()["dataset"]


def test_upload_backup_and_check(client):
    contents = {"trip/a.png": PNG, "trip/sub/b.bin": os.urandom(3 * MIB), "empty": b""}
    dataset = _in_library(client, contents)
    folder = client.workspace.source(dataset).folder
    assert {p.relative_to(folder).as_posix(): p.read_bytes()
            for p in folder.rglob("*") if p.is_file()} == contents
    assert client.post(f"/api/library/{dataset}/backup", {"mode": "local"}).status_code == 202
    _job(client)
    client.post(f"/api/library/{dataset}/verify", {})
    assert _job(client)["current"]["message"] == "local: 3 VERIFIED"
    assert client.get("/api/overview").json()["verified_files"] == 3
    assert len(client.get("/api/audits").json()["audits"]) == 1


def test_interrupted_upload_goes_on_after_a_restart(start):
    client = start()
    data = os.urandom(MIB)
    upload = client.post("/api/uploads", {"files": [{"path": "a.bin", "size": MIB}]}).json()["id"]
    url = f"/api/uploads/{upload}/files/0?offset="
    assert client.request("POST", url + "0", data=data[:600_000]).json() == {"received": 600_000}
    assert client.post(f"/api/uploads/{upload}/finish", {}).status_code == 400
    client.stop()
    client = start()
    (left,) = client.get("/api/uploads").json()["uploads"]
    assert left["files"][0]["received"] == 600_000
    wrong = client.request("POST", url + "0", data=data)
    assert wrong.status_code == 409 and wrong.json()["received"] == 600_000
    client.request("POST", url + "600000", data=data[600_000:])
    dataset = client.post(f"/api/uploads/{upload}/finish", {}).json()["dataset"]
    assert (client.workspace.source(dataset).folder / "a.bin").read_bytes() == data


def test_bad_uploads_are_refused(client):
    upload = client.post("/api/uploads", {"files": [{"path": "a", "size": 10}]}).json()["id"]
    url = f"/api/uploads/{upload}/files/"
    assert client.request("POST", url + "0?offset=0", data=b"x" * 11).status_code == 400
    assert client.request("POST", url + "1?offset=0", data=b"x").status_code == 400
    assert client.request("POST", "/api/uploads/../files/0?offset=0", data=b"x").status_code in (404, 405)
    assert client.post("/api/uploads", {"files": []}).status_code == 400
    assert client.post("/api/uploads", {"files": [{"path": "a", "size": 2**60}]}).status_code == 400
    assert client.post(f"/api/uploads/{upload}/discard", {}).status_code == 200
    assert client.get("/api/uploads").json() == {"uploads": []}
    token, client.token = client.token, "wrong"
    assert client.post("/api/uploads", {"files": [{"path": "a", "size": 1}]}).status_code == 403
    client.token = token


CONTENTS = {"a.png": PNG, "page.html": b"<script>alert(1)</script>", "t.txt": b"hello",
            "x.svg": b"<svg onload='alert(1)'/>", "n.csv": b"a,b\n1,2\n", "b.bin": bytes(range(256)) * 40}


def test_previews_are_safe(client):
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w") as archive:
        archive.writestr("inside.txt", "x" * 1000)
    dataset = _in_library(client, {**CONTENTS, "p.zip": buffer.getvalue(), "bad.zip": b"PK\x03\x04junk"})
    where = f"&dataset={dataset}"
    kinds = {n: client.get(f"/api/preview/original?name={n}{where}").json()["kind"]
             for n in (*CONTENTS, "p.zip")}
    assert kinds == {"a.png": "image", "page.html": "text", "t.txt": "text", "x.svg": "text",
                     "n.csv": "csv", "b.bin": "binary", "p.zip": "archive"}
    image = client.get(f"/api/content/original?name=a.png{where}")
    assert image.content == PNG and image.headers["content-type"] == "image/png"
    assert image.headers["x-content-type-options"] == "nosniff"
    assert "default-src 'none'" in image.headers["content-security-policy"]
    for name in ("page.html", "x.svg", "b.bin"):  # never sent as a page
        assert client.get(f"/api/content/original?name={name}{where}").status_code == 415
    part = client.get(f"/api/content/original?name=a.png{where}", headers={"Range": "bytes=10-19"})
    assert part.status_code == 206 and part.content == PNG[10:20]
    assert part.headers["content-range"] == f"bytes 10-19/{len(PNG)}"
    last = client.get(f"/api/content/original?name=a.png{where}", headers={"Range": "bytes=-5"})
    assert last.content == PNG[-5:]
    bad = client.get(f"/api/content/original?name=a.png{where}", headers={"Range": "bytes=9999-"})
    assert bad.status_code == 416
    listed = client.get(f"/api/archive/original?name=p.zip{where}").json()
    assert listed["entries"][0]["name"] == "inside.txt" and listed["unpacked"] == 1000
    assert "damaged" in client.get(f"/api/archive/original?name=bad.zip{where}").json()["detail"]
    for name in ("../../library.json", "..%2f..%2f.env", "C:%5CWindows%5Cwin.ini", "/etc/passwd"):
        r = client.get(f"/api/text/original?name={name}{where}")
        assert r.status_code == 400, name


def test_bytes_and_differences_in_an_experiment(client):
    dataset = _in_library(client, {"b.bin": os.urandom(3 * MIB)})
    client.do("load", {"dataset": dataset})
    client.do("backup", {"mode": "local"})
    fault = client.do("inject", {"fault": "random_bits", "quantity": 3, "seed": 5})["fault"]
    offsets = [c["offset"] for c in fault["changes"]]
    found, start = [], 0
    while (hit := client.get(f"/api/difference/local?name=b.bin&start={start}").json())["found"] is not None:
        found.append(hit["found"])
        start = hit["found"] + 1
    assert found == offsets and hit["finished"]
    back = client.get(f"/api/difference/local?name=b.bin&start={3 * MIB}&direction=previous").json()
    assert back["found"] == offsets[-1]
    shown = client.get(f"/api/bytes/local?name=b.bin&offset={offsets[0] // 16 * 16}&length=16").json()
    a, b = (base64.b64decode(shown[k]["data"]) for k in ("original", "copy"))
    assert sum(x != y for x, y in zip(a, b)) >= 1 and len(shown["chunks"]) >= 1
    assert client.get("/api/bytes/local?name=b.bin&length=99999").status_code == 400
    sizes = client.get("/api/chunk-sizes").json()
    assert sum(sizes["lengths"]) == 3 * MIB and sizes["files"][0]["file"] == "b.bin"


def test_faults_that_do_not_fit_are_named(client):
    client.do("generate", {"kind": "single", "size": KIB})
    client.do("backup", {"mode": "local"})
    (way,) = client.get("/api/faults").json()["ways"]
    assert way["replica"] == "local" and set(way["refused"]) == {"healthy_copy"}


# The cloud through the server


def test_cloud_needs_confirmation(client, aws):  # noqa: F811
    assert client.post("/api/cloud/settings", {"bucket": BUCKET, "region": "ap-south-1"}).status_code == 200
    client.do("generate", {"kind": "many", "size": 100 * KIB, "count": 2})
    asked = client.post("/api/backup", {"mode": "s3"})
    assert asked.status_code == 428 and not _versions(aws)
    estimate = asked.json()["estimate"]
    assert estimate["upload_bytes"] == 200 * KIB and estimate["download_bytes"] == 600 * KIB
    ready = client.do("backup", {"mode": "s3", "confirmed": True})
    assert ready["replicas"] == ["s3"] and ready["bucket"] == f"s3://{BUCKET}"
    before = _versions(aws)
    body = {"fault": "bit_flip", "replica": "s3", "method": "stored"}
    assert client.post("/api/inject", body).status_code == 428 and _versions(aws) == before
    client.do("inject", {**body, "confirmed": True})
    done = client.do("verify")
    assert done["result"]["score"]["observed"] == ["CONTENT_MISMATCH"]
    compared = client.get("/api/compare").json()["stored"]
    assert compared["expected_version"] != compared["observed_version"]
    assert client.get("/api/cloud/inventory").json()["objects"] == 4


def test_emergency_stop(client, aws):  # noqa: F811
    client.post("/api/cloud/settings", {"bucket": BUCKET, "region": "ap-south-1"})
    client.do("generate", {"kind": "single", "size": 200 * MIB})
    assert client.post("/api/backup", {"mode": "s3", "confirmed": True}).status_code == 202
    deadline = time.monotonic() + 40
    while client.get("/api/monitor").json()["step"]["cloud"]["uploaded"] == 0:
        assert time.monotonic() < deadline
        time.sleep(0.05)
    stopped = client.post("/api/cloud/stop").json()
    assert stopped["stopped"] == 1 and stopped["enabled"] is False
    assert client.wait()["state"] == "CANCELLED"
    assert not _versions(aws) and not aws.list_multipart_uploads(Bucket=BUCKET).get("Uploads")
    client.post("/api/reset")
    client.do("generate", {"kind": "single", "size": KIB})
    refused = client.post("/api/backup", {"mode": "s3", "confirmed": True})
    assert refused.status_code == 400 and "switched off" in refused.json()["detail"]


def test_no_answer_contains_a_secret(client, aws, files):  # noqa: F811
    client.post("/api/cloud/settings", {"bucket": BUCKET, "region": "ap-south-1"})
    client.post("/api/cloud/test")
    dataset = client.workspace.add(Source(files), "folder")
    client.post(f"/api/library/{dataset}/backup", {"mode": "both", "confirmed": True})
    _job(client)
    client.post(f"/api/library/{dataset}/verify", {})
    _job(client)
    _, signing_key = client.workspace._key
    paths = ["/api/library", "/api/overview", "/api/activity", "/api/cloud", "/api/audits", "/api/state",
             "/api/library/job", "/api/monitor", "/api/cloud/inventory", "/api/export",
             f"/api/library/{dataset}/files", f"/api/library/{dataset}/manifests/s3",
             f"/api/library/{dataset}/manifests/s3/1", f"/api/library/{dataset}/file?name=a.png"]
    for path in paths:
        r = client.get(path)
        assert r.status_code == 200, (path, r.text)
        for secret in (SECRET, "test-key-id", signing_key):
            assert secret not in r.text, path
    kept = b"".join(p.read_bytes() for p in client.workspace.folder.rglob("*")
                    if p.is_file() and p.name not in (".env", "in-use.lock"))
    for secret in (SECRET, "test-key-id", signing_key):
        assert secret.encode() not in kept


def test_status_line_and_kept_chunks(client, files):
    line = client.get("/api/status").json()
    assert line["dataset"] is None and line["jobs"] == [] and line["cloud"]["connected"] is None
    dataset = client.workspace.add(Source(files), "folder")
    client.post(f"/api/library/{dataset}/backup", {"mode": "local"})
    _job(client)
    path = f"/api/library/{dataset}"
    before = client.get(f"{path}/chunks/local").json()
    assert before["checked"] is None and [s for s, _ in before["runs"]] == ["pending"]
    assert client.get(f"{path}/chunks/local/0").json()["actual_sha256"] is None
    client.post(f"{path}/verify", {})
    _job(client)
    after = client.get(f"{path}/chunks/local").json()
    assert after["checked"] and [s for s, _ in after["runs"]] == ["matched"]
    sizes = client.get(f"{path}/chunk-sizes/local").json()
    assert len(sizes["lengths"]) == after["total"] and after["injected"] == []
    one = client.get(f"{path}/chunks/local/0").json()
    assert one["actual_sha256"] == one["expected_sha256"] and one["file_status"] == "VERIFIED"
    assert client.get(f"{path}/chunks/s3").status_code == 400
    assert client.get(f"{path}/chunks/local/999999").status_code == 400
    assert client.get("/api/status").json()["notices"]


def test_a_public_server_has_no_workspace(tmp_path):
    with pytest.raises(LabError):
        Settings(allowed_hosts=("lab.example",), password="x" * 12, workspace=tmp_path)
    hosted = Settings.from_environment({"LAB_ALLOWED_HOSTS": "lab.example", "LAB_PASSWORD": "x" * 12})
    assert hosted.workspace is None and not hosted.open_browser
    local = Settings.from_environment({"LAB_WORKSPACE": str(tmp_path)})
    assert local.port == 5000 and local.host == "127.0.0.1" and local.workspace == tmp_path


# The monitor


def test_monitor_measures_this_program():
    monitor = Monitor(pause=0.2)
    monitor.start()
    ballast, deadline = bytearray(b"1") * (150 * MIB), time.monotonic() + 1.5
    while time.monotonic() < deadline:
        sum(range(10_000))
    monitor.stop()
    samples = monitor.report()["samples"]
    assert len(samples) >= 4 and len(ballast)
    assert max(s["app_memory"] for s in samples) > 150 * MIB
    assert 0 < max(s["app_cpu"] for s in samples) <= 110
    assert monitor.report(samples[-1]["time"])["samples"] == []

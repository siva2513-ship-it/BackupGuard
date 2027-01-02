"""The Lab server: a real server is started, and real requests are sent."""

import json
import threading
import time
from pathlib import Path

import pytest
import requests
import uvicorn

from backupguard.lab import verification_adapter as engine
from backupguard.lab.fault_injector import FAULTS
from backupguard.lab.sandbox import LabError
from backupguard.lab.experiment import State
from backupguard.lab.progress import StepProgress
from backupguard.lab.web import app as app_module
from backupguard.lab.web.app import create_app
from backupguard.lab.web.settings import Settings

PASSWORD = "correct horse battery"
MIB = 1024**2


class Client:
    """A browser: keeps the cookie and the token of its page."""

    def __init__(self, url, cookie="lab"):
        self.url, self.cookie = url, cookie
        self.id = self.token = None

    def request(self, method, path, **kwargs):
        headers = kwargs.pop("headers", {})
        if self.id:
            headers = {"Cookie": f"{self.cookie}={self.id}", **headers}
        if method == "POST" and self.token:
            headers = {"X-Lab-Token": self.token, **headers}
        r = requests.request(method, self.url + path, headers=headers, timeout=30,
                             allow_redirects=False, **kwargs)
        self.id = r.cookies.get(self.cookie) or self.id
        return r

    def get(self, path, **kwargs):
        return self.request("GET", path, **kwargs)

    def post(self, path, body=None, **kwargs):
        return self.request("POST", path, json=body, **kwargs)

    def open(self):
        r = self.get("/lab")
        assert r.status_code == 200, r.text
        self.token = r.text.split('name="lab-token" content="')[1].split('"')[0]
        return self

    def state(self):
        return self.get("/api/state").json()

    def do(self, action, body=None, until=None):
        r = self.post(f"/api/{action}", body)
        assert r.status_code == 202, r.text
        return self.wait(until)

    def wait(self, until=None):
        deadline = time.monotonic() + 30
        while time.monotonic() < deadline:
            state = self.state()
            settled = state["allowed"] and state["allowed"] != ["cancel"]
            if state["state"] == until or (until is None and settled):
                return state
            time.sleep(0.03)
        raise AssertionError(f"timed out in {state}")


@pytest.fixture
def serve(tmp_path):
    servers = []

    def start(**settings):
        app = create_app(Settings(root=tmp_path / "lab", **settings))
        config = uvicorn.Config(app, port=0, log_level="warning", timeout_graceful_shutdown=1)
        server = uvicorn.Server(config)
        thread = threading.Thread(target=server.run)
        thread.start()
        servers.append((server, thread))
        while not server.started:
            assert thread.is_alive()
            time.sleep(0.01)
        return f"http://127.0.0.1:{server.servers[0].sockets[0].getsockname()[1]}", app

    yield start
    for server, thread in servers:
        server.should_exit = True
        thread.join(20)
        assert not thread.is_alive()
    assert not list((tmp_path / "lab").iterdir())  # every experiment was deleted


@pytest.fixture
def client(serve):
    return Client(serve()[0]).open()


def _experiment(client, **dataset):
    client.do("generate", {"kind": "mixed", "count": 6, **dataset})
    return client.do("backup")


# The whole experiment


def test_whole_experiment(client):
    assert client.state()["allowed"] == ["generate"]
    ready = _experiment(client)
    assert ready["state"] == "BACKUP_READY" and ready["backup"]["files"] == 6
    big = ready["files"].index("part-00/synthetic-00005.bin")
    injected = client.do("inject", {"fault": "bit_flip", "position": 73, "file_number": big})
    fault = injected["fault"]
    assert injected["state"] == "FAULT_INJECTED" and injected["result"] is None
    assert fault["changes"][0]["offset"] == int(5 * MIB * 0.73) and fault["time_unchanged"]
    assert fault["modified_before"] == fault["modified_after"]

    # Before L3 has run, nothing gives the answer away.
    before = client.get("/api/compare").json()
    assert before["file"] == "part-00/synthetic-00005.bin"
    assert before["stored"]["l3"] == ["UNVERIFIED"] and before["stored"]["sha256"] is None
    assert before["source"]["sha256"] == before["manifest"]["sha256"]

    done = client.do("verify")
    assert done["state"] == "COMPLETED" and done["allowed"] == ["reset", "timestamps"]
    result = done["result"]
    assert [b["verdict"] for b in result["baselines"]] == ["no problem found"] * 2
    assert [b["outcome"] for b in result["baselines"]] == ["missed"] * 2
    assert result["l3"]["counts"] == {"CORRUPTED": 1, "VERIFIED": 5}
    assert result["score"]["correct"] and result["score"]["located"]
    after = client.get("/api/compare").json()
    assert after["stored"]["l3"] == ["CORRUPTED"]
    assert after["stored"]["sha256"] != after["manifest"]["sha256"]
    assert after["manifest"]["trust"] == "authenticated"
    healthy = client.get("/api/compare?file_number=0").json()
    assert healthy["stored"]["l3"] == ["VERIFIED"]

    assert "CORRUPTED" in client.get("/api/log").text
    assert client.post("/api/reset").json() == {"ok": True}
    assert client.state()["state"] == "IDLE" and client.state()["fault"] is None


@pytest.mark.parametrize("fault, stored, trust", [
    ("missing", ["MISSING"], "authenticated"), ("source_deleted", ["VERIFIED"], "authenticated"),
    ("wrong_key", None, "failed"), ("unreachable", ["no result"], "not checked"),
    ("interrupted", ["no result"], "not checked"),
])
def test_compare_copes_with_every_kind_of_damage(client, fault, stored, trust):
    _experiment(client)
    client.do("inject", {"fault": fault})
    done = client.do("verify")
    assert done["result"]["score"]["correct"]
    shown = client.get("/api/compare").json()
    assert shown["manifest"]["trust"] == trust
    assert stored is None or shown["stored"]["l3"] == stored
    if fault == "source_deleted":
        assert shown["source"] == {"found": False, "l3": ["SOURCE_DELETED"]}


def test_uploaded_file(client):
    r = client.request("POST", "/api/upload?name=../../notes.txt", data=b"hello" * 100)
    assert r.status_code == 202
    assert client.wait()["dataset"] == {"kind": "upload"}
    assert client.do("backup")["files"] == ["upload-0001.txt"]


def test_events_send_state_and_log(client):
    messages = []

    def listen():
        r = client.get("/api/events", stream=True)
        name = None
        for line in r.iter_lines(decode_unicode=True):
            if line.startswith("event: "):
                name = line[7:]
            elif line.startswith("data: "):
                messages.append((name, json.loads(line[6:])))
                if name == "state" and messages[-1][1]["state"] == "DATASET_READY":
                    r.close()
                    return

    thread = threading.Thread(target=listen)
    thread.start()
    client.do("generate", {"kind": "single", "size": 1000})
    thread.join(20)
    assert not thread.is_alive()
    assert messages[0] == ("clear", {})
    assert any(n == "log" and d[0][1] == "SUCCESS" for n, d in messages)


def test_impossible_fault_explains_itself_and_can_be_changed(client):
    client.do("generate", {"kind": "single", "size": 0})
    client.do("backup")
    state = client.do("inject", {"fault": "bit_flip"})
    assert state["state"] == "BACKUP_READY" and "needs a file" in state["message"]
    assert client.do("inject", {"fault": "missing"})["message"] is None


def test_state_and_allowed_actions_belong_together(serve):
    """A step that ends while the page is being told must not mix the two."""
    url, app = serve()
    client = Client(url).open()
    client.do("generate", {"kind": "single", "size": 1000})
    visitor = app.state.visitors.get(client.id)
    real = visitor.allowed

    def step_ends_first():
        visitor.experiment.state = State.DATASET_READY
        return real()

    visitor.experiment.state = State.BACKING_UP
    visitor.allowed = step_ends_first
    shown = client.state()
    assert (shown["state"], "backup" in shown["allowed"]) == ("DATASET_READY", True)


def test_running_operation_can_be_cancelled(client, monkeypatch):
    real = engine.subprocess.Popen
    monkeypatch.setattr(engine.subprocess, "Popen", lambda command, **kwargs: real(
        [command[0], "-c", "import time; time.sleep(60)"], **kwargs))
    client.do("generate", {"kind": "single", "size": 1000})
    running = client.do("backup", until="BACKING_UP")
    assert running["allowed"] == ["cancel"]
    assert client.post("/api/reset").status_code == 409
    assert client.get("/api/compare").status_code == 409
    assert client.post("/api/cancel").json() == {"ok": True}
    assert client.wait()["state"] == "CANCELLED"
    assert client.post("/api/reset").status_code == 200


def test_too_long_an_operation_is_stopped(serve, monkeypatch):
    url, app = serve()
    client = Client(url).open()
    client.do("generate", {"kind": "single", "size": 1000})
    app.state.visitors.get(client.id)._limit = 0.3
    real = engine.subprocess.Popen
    monkeypatch.setattr(engine.subprocess, "Popen", lambda command, **kwargs: real(
        [command[0], "-c", "import time; time.sleep(60)"], **kwargs))
    assert client.do("backup", until="CANCELLED")


# Refusals


def test_actions_out_of_order_are_refused(client):
    for path, body in (("backup", None), ("verify", None), ("inject", {"fault": "bit_flip"})):
        r = client.post(f"/api/{path}", body)
        assert r.status_code == 409 and "IDLE" in r.json()["detail"]
    assert client.get("/api/compare").status_code == 409


@pytest.mark.parametrize("path, body", [
    ("generate", {"kind": "video"}), ("generate", {"kind": "single", "size": -1}),
    ("generate", {"kind": "single", "size": "1"}), ("generate", {"kind": "single", "size": 1.5}),
    ("generate", {"kind": "many", "count": 10**9}), ("generate", {"kind": "single", "path": "C:/"}),
    ("generate", {"kind": "many", "size": 3 * MIB, "count": 5}), ("generate", {}), ("generate", None),
    ("generate", {"kind": "single", "size": 11 * MIB}),
])
def test_bad_datasets_are_refused(serve, path, body):
    client = Client(serve(max_file_mib=10, max_total_mib=12)[0]).open()
    assert client.post(f"/api/{path}", body).status_code in (400, 422)
    assert client.state()["state"] == "IDLE"


def test_a_file_to_damage_cannot_be_named(client):
    _experiment(client)
    for body in ({"fault": "missing", "file": "C:/Windows/win.ini"}, {"fault": "missing", "file_number": 6},
                 {"fault": "missing", "file_number": -1}, {"fault": "missing", "file_number": "../x"},
                 {"fault": "format"}, {"fault": "bit_flip", "position": 101}):
        assert client.post("/api/inject", body).status_code in (400, 422), body
    assert client.get("/api/compare?file_number=99").status_code == 400
    assert client.get("/api/compare?file_number=../x").status_code == 422
    assert client.state()["state"] == "BACKUP_READY"


def test_large_requests_are_refused(serve):
    client = Client(serve(max_upload_mib=1)[0]).open()
    assert client.post("/api/generate", {"kind": "x" * 20000}).status_code == 413
    chunked = client.request("POST", "/api/generate", data=iter([b"{}"]))
    assert chunked.status_code == 413
    assert client.request("POST", "/api/upload?name=a", data=b"x" * (MIB + 1)).status_code == 413
    assert client.request("POST", "/api/upload", data=iter([b"x" * MIB, b"x"])).status_code == 413
    assert client.state()["state"] == "IDLE"
    assert client.request("POST", "/api/upload", data=b"x" * MIB).status_code == 202


def test_changes_need_the_token_of_the_page(client):
    token = client.token
    for headers in ({"X-Lab-Token": "wrong"}, {"X-Lab-Token": ""},
                    {"X-Lab-Token": token, "Origin": "https://evil.example"}):
        for path in ("generate", "upload", "backup", "inject", "verify", "cancel", "reset"):
            r = client.post(f"/api/{path}", {"kind": "single", "fault": "missing"}, headers=headers)
            assert r.status_code == 403, (path, headers)
    assert client.state()["state"] == "IDLE"


def test_other_host_names_are_refused(client):
    assert client.get("/", headers={"Host": "evil.example"}).status_code == 400


def test_visitors_cannot_see_each_other(serve):
    url, _ = serve()
    one, two = Client(url).open(), Client(url).open()
    _experiment(one)
    assert two.state()["state"] == "IDLE" and two.get("/api/log").text == ""
    stolen = two.post("/api/reset", headers={"Cookie": f"lab={one.id}"})  # with two's token
    assert stolen.status_code == 403 and one.state()["state"] == "BACKUP_READY"


def test_api_needs_a_session(serve):
    nobody = Client(serve()[0])
    for path in ("state", "events", "compare", "log", "chunks", "chunks/0"):
        assert nobody.get(f"/api/{path}").status_code == 401
    assert nobody.post("/api/reset").status_code == 401
    assert nobody.get("/health").json() == {"ok": True}
    assert nobody.get("/docs").status_code == nobody.get("/openapi.json").status_code == 404


# Login


def _log_in(url, password=PASSWORD):
    client = Client(url)
    return client, client.post("/login", {"password": password})


def test_login(serve):
    url, _ = serve(password=PASSWORD)
    nobody = Client(url)
    for path in app_module.PUBLIC_PAGES:
        r = nobody.get(path)
        assert r.status_code == 303 and r.headers["location"] == "/login"
    assert nobody.get("/api/state").status_code == 401
    assert _log_in(url, "wrong")[1].status_code == 403
    client, r = _log_in(url)
    assert r.status_code == 200 and "HttpOnly" in r.headers["set-cookie"]
    client.open()
    assert client.state()["state"] == "IDLE"
    assert client.post("/logout").status_code == 200
    assert client.get("/api/state").status_code == 401


def test_guessing_is_slowed_down(serve):
    url, _ = serve(password=PASSWORD)
    codes = [_log_in(url, f"guess {n}")[1].status_code for n in range(12)]
    assert codes == [403] * 10 + [429] * 2
    assert _log_in(url)[1].status_code == 429  # even the right one, for a minute


def test_public_server_uses_https_only_cookies(serve):
    url, _ = serve(password=PASSWORD, allowed_hosts=("127.0.0.1", "lab.example"))
    cookie = _log_in(url)[1].headers["set-cookie"]
    assert cookie.startswith("__Host-lab=") and "Secure" in cookie and "HttpOnly" in cookie


# Limits


def test_places_are_limited_and_freed(serve, monkeypatch):
    url, app = serve(max_visitors=2)
    one, two = Client(url).open(), Client(url).open()
    assert Client(url).get("/lab").status_code == 503
    _experiment(one)
    monkeypatch.setattr("backupguard.lab.web.visitors.UNUSED_SECONDS", 0)
    time.sleep(0.02)
    Client(url).open()  # takes the place of the visitor who did nothing
    assert two.get("/api/state").status_code == 401 and one.state()["state"] == "BACKUP_READY"


def test_idle_visitors_are_removed_with_their_files(serve, tmp_path):
    url, app = serve()
    client = Client(url).open()
    _experiment(client)
    visitors = app.state.visitors
    visitors.remove_idle()
    assert client.state()["state"] == "BACKUP_READY"
    visitors.get(client.id).last_seen -= 61 * 60
    visitors.remove_idle()
    assert client.get("/api/state").status_code == 401
    assert not list((tmp_path / "lab").iterdir())


def test_operations_at_the_same_time_are_limited(serve, monkeypatch):
    url, _ = serve(max_running=1)
    one, two = Client(url).open(), Client(url).open()
    one.do("generate", {"kind": "single", "size": 1000})
    real = engine.subprocess.Popen
    with monkeypatch.context() as m:
        m.setattr(engine.subprocess, "Popen", lambda command, **kwargs: real(
            [command[0], "-c", "import time; time.sleep(60)"], **kwargs))
        one.do("backup", until="BACKING_UP")
        r = two.post("/api/generate", {"kind": "single", "size": 1000})
        assert r.status_code == 503 and "busy" in r.json()["detail"]
        one.post("/api/cancel")
        one.wait()
    assert two.do("generate", {"kind": "single", "size": 1000})["state"] == "DATASET_READY"


@pytest.mark.parametrize("env", [
    {"LAB_HOST": "0.0.0.0"}, {"LAB_ALLOWED_HOSTS": "lab.example"},
    {"LAB_HOST": "0.0.0.0", "LAB_PASSWORD": "short"},
    {"LAB_ALLOWED_HOSTS": "*", "LAB_PASSWORD": PASSWORD}, {"LAB_PORT": "abc"},
    {"LAB_MAX_FILE_MIB": "0"}, {"LAB_MAX_FILE_MIB": "999999"},
])
def test_unsafe_settings_do_not_start(env):
    with pytest.raises(LabError):
        Settings.from_environment(env)


def test_settings():
    local = Settings.from_environment({})
    assert local.host == "127.0.0.1" and not local.public and local.max_file_mib == 65536
    hosted = Settings.from_environment(
        {"LAB_ALLOWED_HOSTS": "lab.example", "LAB_PASSWORD": PASSWORD, "LAB_MAX_FILES": "50"})
    assert hosted.public and hosted.max_file_mib == 256 and hosted.max_files == 50
    assert PASSWORD not in repr(hosted)


# Pages


def test_pages(client):
    page = client.get("/lab").text
    for fault in FAULTS:
        assert f'value="{fault}"' in page
    assert "Run custom test" in client.get("/stress").text
    assert "L1 and L2: NOT IMPLEMENTED" in client.get("/benchmarks").text


def test_pages_work_without_internet_and_without_inline_code(client):
    r = client.get("/lab")
    assert "default-src 'self'" in r.headers["content-security-policy"]
    assert "http://" not in r.text and "https://" not in r.text and "style=" not in r.text
    static = Path(app_module.__file__).parent / "static"
    for path in static.rglob("*"):
        if path.is_file():
            name = path.relative_to(static).as_posix()
            assert client.get(f"/static/{name}").status_code == 200
    assert client.get("/static/../app.py").status_code == 404
    assert client.get("/static/%2e%2e/app.py").status_code == 404


@pytest.mark.parametrize("fault, outcomes", [
    (None, ["correctly healthy"] * 2), ("truncate", ["missed", "detected"]),
    ("unreachable", ["inconclusive"] * 2), ("permission_denied", [None] * 2),
])
def test_timestamp_checks_are_compared_with_the_truth(client, fault, outcomes):
    _experiment(client)
    if fault:
        client.do("inject", {"fault": fault})
    assert [b["outcome"] for b in client.do("verify")["result"]["baselines"]] == outcomes


# Chunk map


def _states(client):
    shown = client.get("/api/chunks").json()
    states = [state for state, count in shown["runs"] for _ in range(count)]
    assert len(states) == shown["total"]
    return shown, states


def test_chunk_map_follows_l3(client):
    assert client.get("/api/chunks").status_code == 409  # no backup yet
    _experiment(client)
    shown, states = _states(client)
    assert set(states) == {"pending"} and shown["injected"] == []
    assert shown["files"] == 5  # the empty file has no chunks

    client.do("inject", {"fault": "chunk_boundary", "file_number": 5, "position": 0})
    shown, states = _states(client)
    first = shown["injected"][0]
    assert set(states) == {"pending"} and shown["injected"] == [first, first + 1]
    before = client.get(f"/api/chunks/{first}").json()
    assert before["state"] == "pending" and before["injected"] is True
    assert before["actual_sha256"] is None and before["file_status"] is None

    client.do("verify")
    shown, states = _states(client)
    assert [n for n, s in enumerate(states) if s == "mismatch"] == [first, first + 1]
    assert states.count("matched") == len(states) - 2
    for number, state in enumerate(states):
        c = client.get(f"/api/chunks/{number}").json()
        assert c["state"] == state
        assert (c["actual_sha256"] == c["expected_sha256"]) == (state == "matched")
        assert c["last_byte"] - c["first_byte"] + 1 == c["length"]
    damaged = client.get(f"/api/chunks/{first}").json()
    assert (damaged["file"], damaged["chunk"]) == ("part-00/synthetic-00005.bin", 0)
    assert damaged["file_status"] == "CORRUPTED"


@pytest.mark.parametrize("fault, unable, mismatch", [
    # Chunks L3 did not compare are never shown as matched.
    ("missing", "file", False), ("permission_denied", "file", False), ("stale", "file", False),
    ("unreachable", "all", False), ("interrupted", "all", False),
    ("truncate", None, True), ("append", None, False), (None, None, False),
])
def test_chunks_l3_could_not_compare(client, fault, unable, mismatch):
    ready = _experiment(client)
    big = ready["files"].index("part-00/synthetic-00005.bin")
    if fault:
        client.do("inject", {"fault": fault, "file_number": big})
    client.do("verify")
    shown, states = _states(client)
    chunks = [client.get(f"/api/chunks/{n}").json() for n in range(shown["total"])]
    of_file = [c["state"] for c in chunks if c["file"] == "part-00/synthetic-00005.bin"]
    others = [c["state"] for c in chunks if c["file"] != "part-00/synthetic-00005.bin"]
    assert set(others) == {"unable" if unable == "all" else "matched"}
    if unable:
        assert set(of_file) == {"unable"}
    else:
        assert set(of_file) == ({"matched", "mismatch"} if mismatch else {"matched"})


def test_unknown_chunks_are_refused(client):
    _experiment(client)
    total = client.get("/api/chunks").json()["total"]
    for number in (-1, total):
        assert client.get(f"/api/chunks/{number}").status_code == 400
    assert client.get("/api/chunks/x").status_code == 422


def test_no_secret_reaches_the_page(serve):
    url, app = serve(password=PASSWORD)
    client, _ = _log_in(url)
    client.open()
    _experiment(client)
    client.do("inject", {"fault": "bit_flip"})
    client.do("verify")
    box = app.state.visitors.get(client.id).experiment.box
    key, folder = box.key_b64, box.path.parent.name
    assert "<sandbox>" in client.get("/api/log").text
    stream = client.get("/api/events", stream=True)
    live = b"".join(line for line, _ in zip(stream.iter_lines(), range(9))).decode()
    stream.close()
    assert "<sandbox>" in live and str(box.path.parent) not in live.replace("\\\\", "\\")
    for path in ("/", "/api/state", "/api/compare", "/api/log"):
        text = client.get(path).text
        assert key not in text and PASSWORD not in text
        assert f"{folder}/exp-" not in text.replace("\\\\", "/").replace("\\", "/")


def test_the_password_is_not_given_to_the_commands(serve, monkeypatch):
    monkeypatch.setenv("LAB_PASSWORD", PASSWORD)
    url, app = serve()
    client = Client(url).open()
    client.do("generate", {"kind": "single", "size": 10})
    env = engine._environment(app.state.visitors.get(client.id).experiment.box)
    assert PASSWORD not in env.values()


# Live progress


def test_chunks_follow_l3_while_it_runs(serve):
    """Colours come only from what L3 has read and decided so far."""
    url, app = serve()
    client = Client(url).open()
    _experiment(client)
    exp = app.state.visitors.get(client.id).experiment
    entry = exp.manifest.files["part-00/synthetic-00005.bin"]
    key = entry.replicas[0]["key"]
    total = client.get("/api/chunks").json()["total"]
    first = next(n for n in range(total)
                 if client.get(f"/api/chunks/{n}").json()["file"] == entry.path)
    exp.state = State.VERIFYING
    try:
        # The clean control of the backup is not the check shown here.
        assert exp.progress.step == "clean_control" and exp.progress.findings
        assert set(_states(client)[1]) == {"pending"}

        exp.progress = exp.checks["local"] = StepProgress("verify", 100, 6)
        rest = {"phase": "stored", "phases": {}, "uploaded": 0, "downloaded": 0, "requests": {},
                "retries": 0}
        exp.progress.report({**rest, "bytes": 1, "files": 0, "findings": [],
                             "offsets": {key: entry.chunks[1]["offset"] + 1}})
        states = _states(client)[1]
        assert [n for n, s in enumerate(states) if s == "reading"] == [first, first + 1]
        assert states.count("pending") == total - 2
        shown = client.get(f"/api/chunks/{first}").json()
        assert shown["actual_sha256"] is None and shown["file_status"] is None

        finding = {"file": entry.path, "key": key, "status": "CORRUPTED", "chunk_id": "1",
                   "observed_version_id": "1"}
        exp.progress.report({**rest, "bytes": 2, "files": 1, "findings": [finding], "offsets": {}})
        states = _states(client)[1]
        assert states[first:first + 2] == ["matched", "mismatch"]
        assert client.get(f"/api/chunks/{first}").json()["file_status"] == "CORRUPTED"

        exp.progress.report({**rest, "bytes": 3, "files": 1, "findings": [], "offsets": {
            e.replicas[0]["key"]: e.size for e in exp.manifest.files.values()}})
        assert "reading" in _states(client)[1]
        exp.state = State.CANCELLED  # what was decided stays, the rest was not checked
        states = _states(client)[1]
        assert "reading" not in states and "pending" in states and states.count("mismatch") == 1
    finally:
        exp.state = State.CANCELLED


def test_progress_is_sent_while_a_step_runs(client):
    seen = []

    def listen():
        r = client.get("/api/events", stream=True)
        name = None
        for line in r.iter_lines(decode_unicode=True):
            if line.startswith("event: "):
                name = line[7:]
            elif line.startswith("data: ") and name == "progress":
                seen.append(json.loads(line[6:]))
                if seen[-1] and seen[-1]["step"] == "verify" and not seen[-1]["running"]:
                    r.close()
                    return

    client.do("generate", {"kind": "single", "size": 300 * MIB})
    client.do("backup")
    thread = threading.Thread(target=listen)
    thread.start()
    state = client.do("verify")
    thread.join(20)
    assert not thread.is_alive()
    check = [p for p in seen if p["step"] == "verify"]
    done = [p["done_bytes"] for p in check]
    assert done == sorted(done) and done[-1] == check[-1]["total_bytes"] == 600 * MIB
    assert any(0 < n < 600 * MIB for n in done)
    assert check[-1]["peak_memory"] > MIB
    assert set(state["usage"]) == {"generate", "backup", "clean_control", "verify"}


# Edge cases


def _cases(client):
    return client.get("/api/edge-cases").json()


def _wait_for_cases(client):
    deadline = time.monotonic() + 60
    while _cases(client)["busy"]:
        assert time.monotonic() < deadline
        time.sleep(0.05)
    return {c["number"]: c for c in _cases(client)["cases"]}


def test_edge_case_page_and_one_case(client):
    page = client.get("/edge-cases").text
    assert "Run all tests" in page and "NOT IMPLEMENTED" not in page.split("<main")[0]
    before = {c["number"]: c for c in _cases(client)["cases"]}
    assert len(before) == 30
    assert [before[n]["state"] for n in (1, 28, 29, 30)] == ["NOT RUN"] * 2 + ["NOT IMPLEMENTED"] * 2
    assert client.get("/api/edge-cases/6/evidence").status_code == 409

    assert client.post("/api/edge-cases/run", {"number": 6}).status_code == 202
    # One thing at a time for each visitor, on both pages.
    assert client.post("/api/edge-cases/run", {"number": 7}).status_code == 409
    assert client.post("/api/generate", {"kind": "single", "size": 1}).status_code == 409
    assert client.state()["running_job"] == "edge cases" and client.state()["allowed"] == []

    after = _wait_for_cases(client)
    assert (after[6]["state"], after[6]["actual"]) == ("PASSED", ["CORRUPTED"])
    assert all(after[n]["state"] == before[n]["state"] for n in after if n != 6)
    shown = client.get("/api/edge-cases/6/evidence")
    assert shown.json()["damage"]["fault"] == "bit_flip" and "content-disposition" not in shown.headers
    saved = client.get("/api/edge-cases/6/evidence?download=true")
    assert "EC-06-evidence.json" in saved.headers["content-disposition"]
    assert client.do("generate", {"kind": "single", "size": 1})["state"] == "DATASET_READY"


def test_all_edge_cases_can_be_cancelled(client):
    assert client.post("/api/edge-cases/run", {}).status_code == 202
    states = [c["state"] for c in _cases(client)["cases"]]
    assert states.count("WAITING") >= 26 and states.count("NOT IMPLEMENTED") == 2
    assert client.post("/api/edge-cases/cancel").json() == {"ok": True}
    states = [c["state"] for c in _wait_for_cases(client).values()]
    assert "WAITING" not in states and states.count("NOT RUN") >= 26
    assert client.post("/api/edge-cases/cancel").json() == {"ok": False}


@pytest.mark.parametrize("number, code", [(0, 400), (31, 400), (29, 400), ("6", 422), (True, 422)])
def test_bad_edge_cases_are_refused(client, number, code):
    for _ in range(3):  # a refusal must not use up a place on the server
        assert client.post("/api/edge-cases/run", {"number": number}).status_code == code
    assert client.post("/api/edge-cases/run", {"number": 1}).status_code == 202
    assert _wait_for_cases(client)[1]["state"] == "PASSED"
    assert client.post("/api/edge-cases/run", {"number": number}).status_code == code
    assert _cases(client)["running"] is False


def test_edge_cases_need_the_token_and_a_free_place(serve):
    url, _ = serve(max_running=1)
    first, second = Client(url).open(), Client(url).open()
    token, first.token = first.token, None
    for path in ("run", "cancel"):
        assert first.post(f"/api/edge-cases/{path}", {}).status_code == 403
    first.token = token
    assert first.post("/api/edge-cases/run", {}).status_code == 202
    assert second.post("/api/edge-cases/run", {"number": 1}).status_code == 503
    assert {c["state"] for c in _cases(second)["cases"]} == {"NOT RUN", "NOT IMPLEMENTED"}
    assert second.state()["running_job"] is None
    first.post("/api/edge-cases/cancel")
    _wait_for_cases(first)
    assert second.post("/api/edge-cases/run", {"number": 1}).status_code == 202
    assert _wait_for_cases(second)[1]["state"] == "PASSED"


# Stress tests and benchmark


def _finish(client, path):
    deadline = time.monotonic() + 60
    while client.get(path).json()["busy"]:
        assert time.monotonic() < deadline
        time.sleep(0.05)
    return client.get(path).json()


def test_stress_page(client):
    ready = client.get("/api/stress").json()
    assert len(ready["workloads"]) == 6 and ready["runs"] == [] and ready["live"] is None
    body = {"workload": "custom", "kind": "many", "size": 300 * 1024, "count": 200}
    assert client.post("/api/stress/run", body).status_code == 202
    during = client.get("/api/stress").json()
    assert during["running"] and during["live"]["name"] == "Custom: 200 files of 300 KiB"
    # One thing at a time for each visitor, on every page.
    assert client.state()["running_job"] == "stress test"
    assert client.post("/api/benchmark/run", {}).status_code == 409
    assert client.post("/api/edge-cases/run", {}).status_code == 409
    (run,) = _finish(client, "/api/stress")["runs"]
    assert (run["state"], run["files"]) == ("PASSED", 200)
    assert client.state()["running_job"] is None


@pytest.mark.parametrize("body", [
    {"workload": "../x"}, {"workload": "custom", "kind": "single", "size": 0},
    {"workload": "custom", "kind": "x"}, {"workload": "custom", "size": 9 * 1024 * MIB},
    {"workload": "files-1000"}, {"workload": "custom", "size": 1, "count": 11},
])
def test_stress_tests_keep_to_the_limits(serve, body):
    client = Client(serve(max_files=10, max_file_mib=50, max_total_mib=50)[0]).open()
    assert client.post("/api/stress/run", body).status_code == 400
    shown = client.get("/api/stress").json()
    assert not shown["busy"] and shown["runs"] == []
    assert all(w["problem"] for w in shown["workloads"])


def test_benchmark_page(client):
    assert client.get("/api/benchmark").json() == {"busy": False, "report": None}
    assert client.get("/api/benchmark/export").status_code == 409
    assert client.post("/api/benchmark/run", {"trials": 5}).status_code == 202
    report = _finish(client, "/api/benchmark")["report"]
    assert report["complete"] and "trials" not in report
    assert report["methods"]["l3"]["detection_rate"] == 1
    saved = client.get("/api/benchmark/export?format=json")
    assert len(saved.json()["trials"]) == 5 and saved.json()["plan"]["seed"] == 42
    table = client.get("/api/benchmark/export?format=csv")
    assert table.headers["content-type"].startswith("text/csv") and table.text.count("\n") == 16
    assert "attachment" in table.headers["content-disposition"]
    assert client.get("/api/benchmark/export?format=exe").status_code == 422


@pytest.mark.parametrize("body, code", [
    ({"trials": 101}, 400), ({"trials": 0}, 400), ({"mix": "x"}, 400), ({"trials": "9"}, 422),
    ({"command": "rm"}, 422),
])
def test_bad_benchmarks_are_refused(client, body, code):
    assert client.post("/api/benchmark/run", body).status_code == code
    assert client.get("/api/benchmark").json()["report"] is None


def test_jobs_need_the_token_and_can_be_cancelled(client):
    token, client.token = client.token, None
    for path, body in (("stress/run", {"workload": "files-100"}), ("stress/cancel", None),
                       ("benchmark/run", {}), ("benchmark/cancel", None)):
        assert client.post(f"/api/{path}", body).status_code == 403
    assert client.state()["running_job"] is None
    client.token = token
    for page, body in (("stress", {"workload": "files-1000"}), ("benchmark", {"trials": 100})):
        assert client.post(f"/api/{page}/run", body).status_code == 202
        assert client.post(f"/api/{page}/cancel").json() == {"ok": True}
        shown = _finish(client, f"/api/{page}")
        assert client.post(f"/api/{page}/cancel").json() == {"ok": False}
    assert shown["report"]["cancelled"]
    assert client.get("/api/stress").json()["runs"][0]["state"] == "CANCELLED"

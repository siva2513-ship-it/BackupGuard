"""The Lab with S3. A local server plays S3; nothing here can reach AWS."""

import json
import os
import threading
import time

import boto3
import pytest
import requests
from moto.server import ThreadedMotoServer

from backupguard.lab.cloud import Cloud, CloudConfig, CloudOff, hide_identity
from backupguard.lab.cloud_store import apply_edits
from backupguard.lab.content import Content, next_difference, previous_difference
from backupguard.lab.dataset_generator import KIB, MIB, Cancelled, DatasetSpec
from backupguard.lab.experiment import Experiment, State
from backupguard.lab.fault_injector import CLOUD_ONLY, IN_CLOUD, FaultSpec, NotPossible
from backupguard.lab.sandbox import LabError, Source

BUCKET = "lab-test-bucket"
BIG = "part-00/synthetic-00001.bin"
SECRET = "test-secret-access-key"


@pytest.fixture(scope="module")
def server():
    server = ThreadedMotoServer("127.0.0.1", 0, verbose=False)
    server.start()
    yield "http://{}:{}".format(*server.get_host_and_port())
    server.stop()


@pytest.fixture
def aws(server, monkeypatch, tmp_path):
    """An empty bucket on the local server, and no way to find real credentials."""
    for name in [n for n in os.environ if n.startswith("AWS_")]:
        monkeypatch.delenv(name)
    for name, value in {
        "AWS_ENDPOINT_URL": server, "AWS_ACCESS_KEY_ID": "test-key-id",
        "AWS_SECRET_ACCESS_KEY": SECRET, "AWS_CONFIG_FILE": str(tmp_path / "none"),
        "AWS_SHARED_CREDENTIALS_FILE": str(tmp_path / "none"),
    }.items():
        monkeypatch.setenv(name, value)
    requests.post(f"{server}/moto-api/reset", timeout=10)
    client = boto3.client("s3", region_name="ap-south-1")
    client.create_bucket(Bucket=BUCKET, CreateBucketConfiguration={"LocationConstraint": "ap-south-1"})
    client.put_bucket_versioning(Bucket=BUCKET, VersioningConfiguration={"Status": "Enabled"})
    return client


@pytest.fixture
def cloud(aws, tmp_path):
    folder = tmp_path / "workspace"
    folder.mkdir()
    cloud = Cloud(folder)
    cloud.update(bucket=BUCKET, region="ap-south-1")
    return cloud


@pytest.fixture
def exp(cloud, tmp_path):
    exp = Experiment(tmp_path / "lab", cloud)
    yield exp
    if exp.box:
        exp.box.lock.release()


def _versions(aws):
    """Everything in the bucket: name, version, content hash."""
    listed = aws.list_object_versions(Bucket=BUCKET)
    assert not listed.get("DeleteMarkers")
    return {(v["Key"], v["VersionId"], v["ETag"]) for v in listed.get("Versions", [])}


def _ready(exp, mode="s3"):
    exp.generate(DatasetSpec("many", size=3 * MIB, count=2))
    exp.create_backup(mode)


def _statuses(replica):
    return {f["status"] for f in replica["l3"]["findings"]}


# Backing up and checking


def test_s3_backup_is_real_and_verified(exp, aws, cloud):
    _ready(exp)
    size = exp.backup_summary["bytes"]
    dataset = f"lab-{exp.box.experiment_id}"
    keys = {key for key, _, _ in _versions(aws)}
    assert keys == {f"backups/{dataset}/data/v000001/{f}" for f in exp.manifest.files} | {
        f"backups/{dataset}/manifests/v000001.json"}
    assert not list(exp.box.folder("store").iterdir())  # no silent local copy
    body = aws.get_object(Bucket=BUCKET, Key=f"backups/{dataset}/data/v000001/{BIG}")
    assert body["Body"].read() == (exp.box.folder("source") / BIG).read_bytes()
    assert exp.manifest.files[BIG].replicas[0]["version_id"] == body["VersionId"]

    result = exp.verify()
    (replica,) = result["replicas"]
    assert result["healthy"] and replica["kind"] == "s3" and _statuses(replica) == {"VERIFIED"}
    assert replica["location"] == f"s3://{BUCKET}" and replica["dataset"] == dataset
    used = replica["l3"]["cloud"]
    assert used["downloaded"] >= size == replica["l3"]["bytes_read"] and used["uploaded"] == 0
    assert used["requests"]["GetObject"] >= 2 and "PutObject" not in used["requests"]
    total = cloud.usage()
    assert total["uploaded"] >= size and total["downloaded"] >= 3 * size
    assert total["requests"]["PutObject"] == 3


def test_progress_shows_every_stage_of_a_backup(exp):
    _ready(exp)
    size = exp.backup_summary["bytes"]
    exp2 = exp.usage["backup_s3"]
    assert exp2["bytes"] == size and exp2["cloud"]["uploaded"] >= size


@pytest.mark.parametrize("fault, status, chunks", [
    ("bit_flip", "CORRUPTED", 1), ("first_byte", "CORRUPTED", 1), ("last_byte", "CORRUPTED", 1),
    ("chunk_boundary", "CORRUPTED", 2), ("whole_chunk", "CORRUPTED", 1),
])
def test_read_fault_leaves_the_bucket_alone(exp, aws, fault, status, chunks):
    _ready(exp)
    before = _versions(aws)
    record = exp.inject_fault(FaultSpec(fault, 40, file=BIG))
    assert record["replica"] == "s3" and record["method"] == "read"
    result = exp.verify()
    assert _versions(aws) == before
    assert result["score"]["correct"] and result["score"]["located"]
    assert result["score"]["observed"] == [status] and not result["healthy"]
    assert len(result["score"]["reported_chunks"]) == chunks
    assert [b["verdict"] for b in result["baselines"]] == ["no problem found"] * 2


@pytest.mark.parametrize("fault, located", [
    ("bit_flip", True), ("truncate", None), ("overwrite", None), ("append", None),
])
def test_stored_fault_uses_a_new_object(exp, aws, fault, located):
    _ready(exp)
    before = _versions(aws)
    record = exp.inject_fault(FaultSpec(fault, 40, file=BIG, method="stored"))
    after = _versions(aws)
    ((key, version, _),) = after - before
    assert before < after and "/variants/" in key and key == record["variant_key"]
    result = exp.verify()
    assert _versions(aws) == after
    score = result["score"]
    assert score["observed"] == ["CONTENT_MISMATCH"] and score["correct"]
    assert located is None or score["located"]
    (finding,) = [f for f in result["l3"]["findings"] if f["file"] == BIG and f["key"]]
    assert finding["observed_version_id"] == version != finding["expected_version_id"]
    assert "still in the bucket and intact" in finding["suggested_action"]
    # An upload is newer than its original, and only some faults change the size.
    assert result["baselines"][0]["verdict"] == "no problem found"
    assert (result["baselines"][1]["verdict"] == "problem found") == (fault != "bit_flip")


def test_healthy_copy_is_not_an_alarm(exp):
    _ready(exp)
    exp.inject_fault(FaultSpec("healthy_copy", file=BIG, method="stored"))
    result = exp.verify()
    assert result["score"]["outcome"] == "correctly healthy" and result["healthy"]


@pytest.mark.parametrize("fault", ["permission_denied", "interrupted"])
def test_simulated_cloud_faults(exp, fault):
    _ready(exp)
    exp.inject_fault(FaultSpec(fault, file=BIG))
    result = exp.verify()
    assert result["score"]["outcome"] == "inconclusive" and result["score"]["correct"]


# Two replicas


@pytest.mark.parametrize("damaged, healthy", [("local", "s3"), ("s3", "local")])
def test_each_replica_has_its_own_answer(exp, damaged, healthy):
    _ready(exp, "both")
    assert {t.kind for t in exp.targets} == {"local", "s3"}
    exp.inject_fault(FaultSpec("bit_flip", file=BIG, replica=damaged))
    result = exp.verify()
    by_kind = {r["kind"]: r for r in result["replicas"]}
    assert not result["healthy"] and result["replica"] == damaged
    assert by_kind[damaged]["score"]["outcome"] == "detected" and not by_kind[damaged]["healthy"]
    assert by_kind[healthy]["healthy"] and by_kind[healthy]["score"]["correct"]


def test_damaged_original_shows_in_both_replicas(exp):
    _ready(exp, "both")
    assert exp.inject_fault(FaultSpec("source_modified", file=BIG))["replica"] is None
    result = exp.verify()
    assert [r["score"]["observed"] for r in result["replicas"]] == [["OUTDATED"]] * 2


# What is refused


@pytest.mark.parametrize("fault", ["missing", "stale", "orphan", "manifest_tamper",
                                   "manifest_rollback", "unreachable"])
@pytest.mark.parametrize("method", ["read", "stored"])
def test_faults_that_would_change_the_bucket_are_refused(exp, aws, fault, method):
    exp.generate(DatasetSpec("single", size=KIB))
    exp.create_backup("s3")
    before = _versions(aws)
    with pytest.raises(NotPossible):
        exp.inject_fault(FaultSpec(fault, method=method))
    assert exp.state == State.BACKUP_READY and _versions(aws) == before


def test_cloud_failure_is_never_replaced_by_local_storage(exp, monkeypatch):
    exp.generate(DatasetSpec("single", size=KIB))
    exp.cloud.update(bucket="no-such-bucket-here")
    with pytest.raises(LabError):
        exp.create_backup("s3")
    assert exp.state == State.FAILED and not list(exp.box.folder("store").iterdir())


def test_switch_and_limit(exp, aws):
    exp.generate(DatasetSpec("single", size=2 * MIB))
    exp.cloud.update(enabled=False)
    with pytest.raises(CloudOff, match="switched off"):
        exp.create_backup("s3")
    assert not _versions(aws)


def test_upload_limit(exp, aws):
    exp.generate(DatasetSpec("single", size=2 * MIB))
    exp.cloud.update(max_upload_mib=1)
    with pytest.raises(CloudOff, match="your limit is 1 MiB"):
        exp.create_backup("s3")
    assert not _versions(aws)


def test_bucket_without_versioning_is_refused(exp, aws):
    aws.create_bucket(Bucket="plain-bucket", CreateBucketConfiguration={"LocationConstraint": "ap-south-1"})
    exp.generate(DatasetSpec("single", size=KIB))
    exp.cloud.update(bucket="plain-bucket")
    with pytest.raises(LabError):
        exp.create_backup("s3")
    assert any("versioning" in e.message for e in exp.events)
    assert not aws.list_object_versions(Bucket="plain-bucket").get("Versions")


def test_cancelled_upload_leaves_no_parts(exp, aws):
    exp.generate(DatasetSpec("single", size=200 * MIB))
    failed = []

    def run():
        try:
            exp.create_backup("s3")
        except Cancelled as exc:
            failed.append(exc)

    thread = threading.Thread(target=run)
    thread.start()
    deadline = time.monotonic() + 40
    while exp.progress.step != "backup_s3" or not exp.progress.cloud["uploaded"]:
        assert time.monotonic() < deadline and thread.is_alive()
        time.sleep(0.02)
    assert exp.cancel()
    thread.join(60)
    assert failed and exp.state == State.CANCELLED
    assert not _versions(aws)
    assert not aws.list_multipart_uploads(Bucket=BUCKET).get("Uploads")


# The user's own files


@pytest.fixture
def outside(tmp_path):
    folder = tmp_path / "my files"
    (folder / "sub").mkdir(parents=True)
    (folder / "photo.jpg").write_bytes(os.urandom(700 * KIB))
    (folder / "sub" / "notes.txt").write_bytes(b"hello")
    (folder / "private.txt").write_bytes(b"not chosen")
    return folder


def _look(folder):
    return {p: (p.read_bytes(), p.stat().st_mtime_ns) for p in folder.rglob("*") if p.is_file()}


@pytest.mark.parametrize("copied", [True, False])
@pytest.mark.parametrize("only", [None, ("photo.jpg",)])
def test_own_files_are_never_changed(exp, outside, monkeypatch, copied, only):
    if not copied:
        monkeypatch.setattr("backupguard.lab.experiment.COPY_BELOW", 0)
    before = _look(outside)
    exp.load(Source(outside, only), 700 * KIB + 15, {"kind": "folder"})
    exp.create_backup("both")
    assert set(exp.manifest.files) == (
        {"photo.jpg"} if only else {"photo.jpg", "sub/notes.txt", "private.txt"})
    if copied:
        exp.inject_fault(FaultSpec("source_modified", file="photo.jpg"))
    else:
        for fault in ("source_modified", "source_deleted", "unprotected", "stale", "manifest_rollback",
                      "source_changing"):
            with pytest.raises(NotPossible, match="your own files"):
                exp.inject_fault(FaultSpec(fault, replica="local"))
        exp.inject_fault(FaultSpec("bit_flip", file="photo.jpg", replica="local"))
    result = exp.verify()
    assert all(r["score"]["correct"] for r in result["replicas"])
    exp.reset()
    assert _look(outside) == before


# Secrets


def test_no_secret_is_written_anywhere(exp, tmp_path):
    _ready(exp)
    exp.verify()
    told = json.dumps([e.message for e in exp.events]) + repr(exp.targets) + json.dumps(exp.result)
    files = b"".join(p.read_bytes() for p in tmp_path.rglob("*") if p.is_file() and p.suffix != ".lock")
    for secret in (SECRET, "test-key-id", exp.box.key_b64):
        assert secret not in told and secret.encode() not in files


def test_identity_is_hidden():
    text = "User: arn:aws:iam::123456789012:user/x with AKIAABCDEFGHIJKLMNOP is not authorized"
    assert hide_identity(text) == "User: arn:aws:iam::<account>:user/x with <access key> is not authorized"


def test_local_steps_get_no_aws_settings(exp):
    from backupguard.lab import verification_adapter as engine
    exp.generate(DatasetSpec("single", size=KIB))
    env = engine._environment(exp.box, engine.local_target(exp.box))
    assert SECRET not in env.values() and not os.path.exists(env["AWS_SHARED_CREDENTIALS_FILE"])


# The connection test


def test_connection_report(cloud, aws):
    before = _versions(aws)
    report = cloud.test()
    assert report["connected"] and report["versioning"] == "Enabled" and report["problem"] is None
    assert report["latency_ms"] > 0 and report["last_success"] == report["tested"]
    assert report["operations"] == {"ListBucket": "OK", "GetObject": "OK", "PutObject": "NOT_TESTED"}
    assert _versions(aws) == before and "PutObject" not in cloud.usage()["requests"]


@pytest.mark.parametrize("operation, field", [
    ("GetBucketVersioning", "versioning"), ("GetBucketEncryption", "encryption"),
    ("GetPublicAccessBlock", "public_access_block"),
])
def test_denied_settings_are_shown_as_denied(cloud, monkeypatch, operation, field):
    from botocore.client import BaseClient
    from botocore.exceptions import ClientError
    real = BaseClient._make_api_call

    def call(self, name, kwargs):
        if name == operation:
            raise ClientError({"Error": {"Code": "AccessDenied"},
                               "ResponseMetadata": {"HTTPStatusCode": 403}}, name)
        return real(self, name, kwargs)

    monkeypatch.setattr(BaseClient, "_make_api_call", call)
    report = cloud.test()
    assert report["connected"] and report[field] == "PERMISSION_DENIED"


def test_connection_problems_are_explained(cloud, monkeypatch):
    cloud.update(bucket="no-such-bucket-here")
    assert cloud.test()["problem"] == "This bucket does not exist."
    monkeypatch.setenv("AWS_ENDPOINT_URL", "http://127.0.0.1:9")
    report = cloud.test()
    assert not report["connected"] and "cannot be reached" in report["problem"]
    for name in ("AWS_ACCESS_KEY_ID", "AWS_SECRET_ACCESS_KEY"):
        monkeypatch.delenv(name)
    assert "No AWS credentials" in cloud.test()["problem"]


def test_settings_are_kept_and_checked(cloud):
    cloud.update(max_upload_mib=5, enabled=False)
    again = Cloud(cloud._folder)
    assert again.config == cloud.config == CloudConfig(BUCKET, "ap-south-1", "", False, 5, 4)
    for bad in ({"bucket": "Bad_Name"}, {"region": "nowhere"}, {"max_upload_mib": 0},
                {"upload_threads": 99}, {"profile": "a\nb"}, {"enabled": 1}):
        with pytest.raises(LabError):
            cloud.update(**bad)


def test_inventory_lists_only_lab_objects(exp, aws, cloud):
    aws.put_object(Bucket=BUCKET, Key="backups/my-photos/data/v000001/a.jpg", Body=b"genuine")
    exp.generate(DatasetSpec("many", size=KIB, count=3))
    exp.create_backup("s3")
    exp.inject_fault(FaultSpec("bit_flip", method="stored"))
    listed = cloud.inventory()
    (group,) = listed["experiments"]
    assert group["dataset"] == f"lab-{exp.box.experiment_id}" and group["variants"] == 1
    assert group["objects"] == 5 == listed["objects"] and listed["unfinished_uploads"] == 0


# Reading and comparing bytes


def test_open_shows_what_the_verifier_sees(exp):
    _ready(exp, "both")
    record = exp.inject_fault(FaultSpec("bit_flip", 40, file=BIG, replica="s3"))
    original, local, remote = (exp.open(BIG, r) for r in (None, "local", "s3"))
    offset = record["changes"][0]["offset"]
    assert original.size == local.size == remote.size == 3 * MIB
    assert original.read(offset, 1) == local.read(offset, 1) != remote.read(offset, 1)
    assert next_difference(original, remote, 0, 3 * MIB, MIB)[0] == offset
    assert next_difference(original, local, 0, 3 * MIB, MIB) == (None, 3 * MIB)


def _bytes(data):
    return Content(len(data), lambda offset, length: data[offset:offset + length])


@pytest.mark.parametrize("block", [1, 3, 7, 64])
def test_differences_are_found_in_both_directions(block):
    left, right = bytes(100), bytearray(100)
    places = [0, 1, 40, 63, 64, 99]
    for n in places:
        right[n] = 1
    a, b = _bytes(left), _bytes(bytes(right))
    found, position = [], 0
    while (hit := next_difference(a, b, position, 1000, block)[0]) is not None:
        found.append(hit)
        position = hit + 1
    assert found == places
    found, position = [], 100
    while (hit := previous_difference(a, b, position, 1000, block)[0]) is not None:
        found.append(hit)
        position = hit
    assert found == places[::-1]


def test_a_shorter_copy_differs_where_it_ends():
    assert next_difference(_bytes(b"abcdef"), _bytes(b"abc"), 0, 100, 4)[0] == 3
    assert previous_difference(_bytes(b"abcdef"), _bytes(b"abc"), 99, 100, 4)[0] == 5
    assert next_difference(_bytes(bytes(100)), _bytes(bytes(100)), 0, 30, 8) == (None, 30)


def test_edits_are_applied_across_blocks():
    data, edits = bytes(range(20)), [(3, b"\xff\xfe\xfd\xfc")]
    whole = data[:3] + b"\xff\xfe\xfd\xfc" + data[7:]
    for block in range(1, 21):
        parts = [apply_edits(data[n:n + block], n, edits) for n in range(0, 20, block)]
        assert b"".join(parts) == whole

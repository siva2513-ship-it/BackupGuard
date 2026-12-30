"""Settings shared by every test."""

import os

import pytest


@pytest.fixture(autouse=True)
def no_real_aws(monkeypatch, tmp_path):
    """Never let a test use the AWS keys saved on this computer."""
    for name in [name for name in os.environ if name.startswith("AWS_")]:
        monkeypatch.delenv(name)
    monkeypatch.setenv("AWS_SHARED_CREDENTIALS_FILE", str(tmp_path / "no-credentials"))
    monkeypatch.setenv("AWS_CONFIG_FILE", str(tmp_path / "no-config"))
    monkeypatch.setenv("AWS_EC2_METADATA_DISABLED", "true")

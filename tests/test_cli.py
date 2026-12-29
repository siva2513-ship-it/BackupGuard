"""Tests for the command-line dispatcher."""

from __future__ import annotations

import sys
from types import ModuleType

import pytest

from backupguard.cli import main


def test_unbuilt_command_reports_cleanly(monkeypatch, capsys):
    # None in sys.modules makes the import fail even once the module exists.
    monkeypatch.setitem(sys.modules, "backupguard.benchmark", None)
    assert main(["benchmark"]) == 2
    assert "'benchmark' is not implemented yet" in capsys.readouterr().err


def test_command_result_is_returned(monkeypatch):
    module = ModuleType("backupguard.benchmark")
    module.run_benchmark = lambda args: args.seed
    monkeypatch.setitem(sys.modules, "backupguard.benchmark", module)
    assert main(["benchmark", "--seed", "7"]) == 7


def test_missing_dependency_is_not_hidden(monkeypatch):
    def run(args):
        raise ModuleNotFoundError("No module named 'boto3'", name="boto3")

    module = ModuleType("backupguard.benchmark")
    module.run_benchmark = run
    monkeypatch.setitem(sys.modules, "backupguard.benchmark", module)
    with pytest.raises(ModuleNotFoundError, match="boto3"):
        main(["benchmark"])


def test_help_is_ascii(capsys):
    """Help must print on consoles that cannot encode other characters."""
    with pytest.raises(SystemExit):
        main(["--help"])
    assert capsys.readouterr().out.isascii()

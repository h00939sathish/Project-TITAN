"""Shared fixtures for the operations test suite.

Runner entry points export metric snapshots and spool alerts on the way out, which is
exactly what a real process needs and exactly what a test suite should not leave behind
in the repository's ``logs/`` directory. Redirect both artifact roots per test so the
durable-write behaviour stays under test without polluting a developer's live spool.
"""

from __future__ import annotations

import os
from pathlib import Path

import pytest


@pytest.fixture(autouse=True)
def _isolate_observability_dirs(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    scratch = tmp_path / "_observability"
    monkeypatch.setenv("TITAN_METRICS_DIR", str(scratch / "metrics"))
    monkeypatch.setenv("TITAN_ALERT_DIR", str(scratch / "alerts"))
    monkeypatch.delenv("PROMETHEUS_PORT", raising=False)
    monkeypatch.delenv("PROMETHEUS_HOST", raising=False)
    monkeypatch.delenv("TITAN_PROMETHEUS_PORT", raising=False)
    monkeypatch.delenv("TITAN_ALERT_WEBHOOK_URL", raising=False)
    assert os.environ["TITAN_METRICS_DIR"].startswith(str(tmp_path))

"""Script/installer tests own a machine home in addition to HERMES_HOME."""
from pathlib import Path
import sys

import pytest


@pytest.fixture(autouse=True)
def _isolate_installer_machine_home(isolated_machine_home):
    """Use the shared opt-in boundary automatically for installer/script tests."""


@pytest.fixture(autouse=True)
def release_workflows(monkeypatch):
    """Use the pinned upstream graph on forks without the release controller."""
    workflow_jobs = sys.modules.get("scripts.releases.workflow_jobs")
    if workflow_jobs is None or (workflow_jobs.WORKFLOWS / workflow_jobs.ROOT).is_file():
        yield
        return
    fixtures = Path(__file__).resolve().parents[1] / "fixtures/upstream_release_workflows"
    monkeypatch.setattr(workflow_jobs, "WORKFLOWS", fixtures)
    workflow_jobs.jobs_of.cache_clear()
    workflow_jobs.root.cache_clear()
    try:
        yield
    finally:
        workflow_jobs.jobs_of.cache_clear()
        workflow_jobs.root.cache_clear()

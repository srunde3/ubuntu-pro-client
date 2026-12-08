"""A real behave job, seen and killed from another process.

Nothing about a job lives in the process that started it: its process holds
the job's lock, and its state is read off disk. So a second process -- a
restarted server, or the CLI -- sees the job running and can kill it, and
the first process sees the kill recorded.

``features/_version.feature``'s attached-version scenario is used because it
is cheap without a contract token: uv still starts behave, and the job lives
long enough to be killed.
"""

import json
import os
import subprocess
import sys
import time
from pathlib import Path

import pytest

from pro_e2e.jobs.adapters import LocalWorkspace
from pro_e2e.mcp.server import create_service
from tests.conftest import run_one

FEATURE = "features/_version.feature"
SCENARIO = "Attached show version in a ubuntu machine"

JOB_TIMEOUT_SECONDS = 600
SAMPLE_INTERVAL_SECONDS = 0.5

# Run in a separate interpreter: what a restarted server or the CLI would do.
OTHER_PROCESS = """
import json, os, sys
from pathlib import Path
from pro_e2e.jobs.adapters import LocalWorkspace
from pro_e2e.mcp.server import create_service

checkout = Path(os.environ["UBUNTU_PRO_CLIENT_REPO"])
service = create_service(LocalWorkspace(repo_root=checkout))
job_id = sys.argv[1]
before = service.job_status(job_id).state.value
killed = service.kill_job(job_id).killed
print(json.dumps({"before": before, "killed": killed}))
"""


@pytest.mark.e2e
@pytest.mark.long_running
def test_another_process_sees_a_running_job_and_kills_it(
    monkeypatch, tmp_path
):
    repo_root = Path(__file__).resolve().parents[4]
    monkeypatch.setenv("PRO_E2E_STATE_DIR", str(tmp_path / "state"))
    service = create_service(LocalWorkspace(repo_root=repo_root))

    started = run_one(
        service,
        FEATURE,
        SCENARIO,
        release="jammy",
        machine_type="lxd-container",
    )
    assert started.state == "running"

    other = subprocess.run(
        [sys.executable, "-c", OTHER_PROCESS, started.job_id],
        env=os.environ,
        capture_output=True,
        text=True,
        check=True,
    )
    seen = json.loads(other.stdout)

    deadline = time.monotonic() + JOB_TIMEOUT_SECONDS
    while service.job_status(started.job_id).state == "running":
        assert time.monotonic() < deadline, "the killed job did not stop"
        time.sleep(SAMPLE_INTERVAL_SECONDS)

    assert seen == {"before": "running", "killed": True}
    interrupted = service.job_status(started.job_id)
    assert (interrupted.state, interrupted.interruption) == (
        "interrupted",
        "killed",
    )


@pytest.mark.e2e
@pytest.mark.long_running
def test_two_jobs_on_one_lane_run_back_to_back_with_nobody_calling(
    monkeypatch, tmp_path
):
    repo_root = Path(__file__).resolve().parents[4]
    monkeypatch.setenv("PRO_E2E_STATE_DIR", str(tmp_path / "state"))
    service = create_service(LocalWorkspace(repo_root=repo_root))

    first = run_one(
        service,
        FEATURE,
        SCENARIO,
        release="jammy",
        machine_type="lxd-container",
    )
    second = run_one(
        service,
        FEATURE,
        SCENARIO,
        release="noble",
        machine_type="lxd-container",
    )
    assert (first.state, second.state) == ("running", "queued")

    # Only reads from here on, which never reconcile: the first job's own
    # process must start the second when it ends.
    deadline = time.monotonic() + 2 * JOB_TIMEOUT_SECONDS
    while service.job_status(second.job_id).state != "finished":
        assert time.monotonic() < deadline, "the queued job never ran"
        time.sleep(SAMPLE_INTERVAL_SECONDS)

    first_row = service.job_status(first.job_id, full=True)
    second_row = service.job_status(second.job_id, full=True)
    assert first_row.finished_at <= second_row.started_at

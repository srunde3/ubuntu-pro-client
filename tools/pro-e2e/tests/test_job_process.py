"""The job process: it runs a job's command and writes the job's result."""

import json
import signal
import sys
import threading
import time

from pro_e2e.behave.framework import BehaveFramework
from pro_e2e.behave.suite import no_reader
from pro_e2e.job_process import JobProcess
from pro_e2e.jobs.adapters import LocalJobResultStore
from pro_e2e.jobs.domain.jobs import Stopping
from pro_e2e.jobs.domain.results import ObservedInstance
from pro_e2e.jobs.messages import Instance, InstanceStatus, JobRequest, Outcome
from tests.conftest import FakeFramework

JOB_ID = "job"
ROW = Instance(id="features/a.feature:10", name="A -- @1.1 ubuntu release")
OTHER_ROW = Instance(
    id="features/a.feature:11", name="A -- @1.2 ubuntu release"
)


def queued(tmp_path, instances=(ROW,)):
    """A queued job's directory, with its request."""
    store = LocalJobResultStore(tmp_path)
    store.write_request(
        JOB_ID, JobRequest(job_id=JOB_ID, instances=list(instances))
    )
    store.write_targets(JOB_ID)
    return tmp_path / JOB_ID, store


def element(instance, status):
    feature, line = instance.id.rsplit(":", 1)
    return {
        "type": "scenario",
        "name": instance.name,
        "location": "{}:{}".format(feature, line),
        "status": status,
        "steps": [],
    }


def report_command(job_dir, elements, returncode=0):
    """A command that writes ``elements`` as behave's report, then exits."""
    report = json.dumps([{"name": "A", "elements": elements}])
    path = job_dir / "report.json"
    return [
        "sh",
        "-c",
        "printf '%s' \"$0\" > {}; exit {}".format(path, returncode),
        report,
    ]


def test_a_job_decides_its_unit_s_result_from_its_report(tmp_path):
    job_dir, store = queued(tmp_path)
    process = JobProcess(job_dir, BehaveFramework(no_reader))

    # behave also reports the other combo's row, skipped.
    process.run(
        report_command(
            job_dir, [element(ROW, "passed"), element(OTHER_ROW, "skipped")]
        )
    )

    result = store.read_result(JOB_ID)
    assert (result.outcome, result.returncode) == (Outcome.PASSED, 0)
    assert [i.id for i in result.instances] == [ROW.id]


def test_a_failure_to_read_the_result_is_an_error_result(tmp_path):
    job_dir, store = queued(tmp_path)
    process = JobProcess(job_dir, FakeFramework(error=ValueError("bad")))

    process.run(["sh", "-c", "exit 3"])

    result = store.read_result(JOB_ID)
    assert (result.outcome, result.returncode) == (Outcome.ERROR, 3)
    assert "ValueError('bad')" in result.reason


def test_a_kill_after_the_command_exits_changes_nothing(tmp_path):
    job_dir, store = queued(tmp_path)
    observed = [ObservedInstance(ROW.id, ROW.name, InstanceStatus.PASSED)]
    framework = FakeFramework(observed=observed)
    process = JobProcess(job_dir, framework)
    # The kill lands while the result is being decided.
    framework.on_observe = lambda: process.kill(signal.SIGTERM, None)

    process.run(["true"])

    result = store.read_result(JOB_ID)
    assert (result.killed, result.outcome) == (False, Outcome.PASSED)


def test_a_job_killed_before_it_starts_has_no_outcome(tmp_path):
    job_dir, store = queued(tmp_path)
    process = JobProcess(job_dir, FakeFramework())
    process.killed = True

    process.run(["true"])

    result = store.read_result(JOB_ID)
    assert (result.killed, result.outcome) == (True, None)
    assert result.reason == "killed before it started"


def test_a_command_that_cannot_start_is_an_error_result(tmp_path):
    job_dir, store = queued(tmp_path)
    process = JobProcess(job_dir, FakeFramework())

    missing = tmp_path / "no-such-command"

    process.run([str(missing)])

    result = store.read_result(JOB_ID)
    assert (result.outcome, result.returncode, result.reason) == (
        Outcome.ERROR,
        None,
        f"Could not start: [Errno 2] No such file or directory: '{missing}'",
    )


# A command that cannot be stopped politely: it ignores SIGINT.
IGNORES_SIGINT = """\
import signal, sys, time
from pathlib import Path

signal.signal(signal.SIGINT, signal.SIG_IGN)
Path(sys.argv[1]).touch()
time.sleep(10)
"""

# Records the signal it is asked to stop with, then exits.
RECORDS_ITS_SIGNAL = """\
import signal, sys, time
from pathlib import Path

started, received = Path(sys.argv[1]), Path(sys.argv[2])

def record(signum, frame):
    received.write_text(signal.Signals(signum).name)
    sys.exit(0)

for signum in (signal.SIGINT, signal.SIGTERM, signal.SIGUSR1):
    signal.signal(signum, record)
started.touch()
time.sleep(10)
"""

SHORT_GRACE_SECONDS = 0.2
# Longer than any command here runs: the grace period never ends.
UNREACHED_GRACE_SECONDS = 60.0


def kill_once_started(process, started):
    """Kill ``process`` from another thread once its command has started,
    as the job process's SIGTERM handler does while it waits."""

    def kill():
        deadline = time.monotonic() + 10
        while not started.exists() and time.monotonic() < deadline:
            time.sleep(0.01)
        process.kill(signal.SIGTERM, None)

    killer = threading.Thread(target=kill)
    killer.start()
    return killer


def test_a_command_still_running_after_the_grace_period_is_killed(tmp_path):
    job_dir, store = queued(tmp_path)
    stopping = Stopping(
        signal=signal.SIGINT, grace_seconds=SHORT_GRACE_SECONDS
    )
    process = JobProcess(job_dir, FakeFramework(stopping=stopping))
    started = tmp_path / "started"
    killer = kill_once_started(process, started)

    process.run([sys.executable, "-c", IGNORES_SIGINT, str(started)])

    killer.join()
    result = store.read_result(JOB_ID)
    assert (result.killed, result.outcome, result.returncode) == (
        True,
        None,
        -signal.SIGKILL,
    )


def test_a_command_is_asked_to_stop_with_the_framework_s_signal(tmp_path):
    job_dir, store = queued(tmp_path)
    # Not a signal a job process would choose on its own.
    stopping = Stopping(
        signal=signal.SIGUSR1, grace_seconds=UNREACHED_GRACE_SECONDS
    )
    process = JobProcess(job_dir, FakeFramework(stopping=stopping))
    started, received = tmp_path / "started", tmp_path / "received"
    killer = kill_once_started(process, started)

    process.run(
        [
            sys.executable,
            "-c",
            RECORDS_ITS_SIGNAL,
            str(started),
            str(received),
        ]
    )

    killer.join()
    assert received.read_text() == "SIGUSR1"
    assert store.read_result(JOB_ID).killed is True

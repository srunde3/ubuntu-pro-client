"""Shared fixtures/helpers for the test files in this directory.
"""

import json
import signal
from contextlib import contextmanager
from pathlib import Path

import pytest

import pro_e2e.mcp.server as server_module
from pro_e2e.behave.framework import BehaveFramework
from pro_e2e.behave.suite import SuiteReader, load_reader
from pro_e2e.campaign.domain.classify import JobStatus
from pro_e2e.campaign.domain.records import Failure as CampaignFailure
from pro_e2e.campaign.ports import QueueRefused
from pro_e2e.jobs.adapters import (
    LocalJobResultStore,
    LocalJobResultStoreFactory,
    LocalWorkspace,
)
from pro_e2e.jobs.domain import layout
from pro_e2e.jobs.domain.catalog import Catalog
from pro_e2e.jobs.domain.config import CheckoutConfig
from pro_e2e.jobs.domain.jobs import Invocation, Stopping
from pro_e2e.jobs.domain.logs import LogDigest
from pro_e2e.jobs.domain.pools import DEFAULT_MAX_JOBS
from pro_e2e.jobs.domain.results import killed_result
from pro_e2e.jobs.messages import Combo, JobResult, Outcome, RepoState
from pro_e2e.jobs.service import JobService

# The repository the tests run in. Its suite reader reads every feature
# file the tests read, including those of the small checkouts they build,
# as a server reads every checkout with the reader of the one it serves.
REPO_ROOT = Path(__file__).resolve().parents[3]


def repo_reader() -> SuiteReader:
    return load_reader(REPO_ROOT)


def behave_framework() -> BehaveFramework:
    """The behave adapter, reading with the repository's suite reader."""
    return BehaveFramework(repo_reader)


@pytest.fixture(autouse=True)
def private_state_dir(monkeypatch, tmp_path):
    """Every front-end reconciles; none may touch a real checkout's state.
    A test that needs its own state directory sets this again."""
    monkeypatch.setenv("PRO_E2E_STATE_DIR", str(tmp_path / "state"))


@pytest.fixture
def serve_checkout(monkeypatch):
    """Point the MCP server at another checkout, as starting it with
    ``--repo-root`` would."""

    def serve(repo_root: Path) -> None:
        workspace = LocalWorkspace(repo_root=repo_root.resolve())
        monkeypatch.setattr(server_module, "_workspace", workspace)
        monkeypatch.setattr(
            server_module, "_service", server_module.create_service(workspace)
        )

    return serve


@pytest.fixture(autouse=True)
def fresh_campaign_store(monkeypatch):
    """The server builds its campaign store on first use; each test gets
    its own, bound to that test's state directory."""
    monkeypatch.setattr(server_module, "_store", None)


# One scenario covering every pool, so a test can start a job on any of
# them. Its name and combos are what run_jobs must be given.
UNIT_SCENARIO = "Attach command"


UNIT_FEATURE = """Feature: sample

  Scenario Outline: Attach command
    Given a `<release>` `<machine_type>` machine

    Examples: ubuntu release
      | release | machine_type  |
      | jammy   | lxd-container |
      | noble   | lxd-vm        |
      | jammy   | wsl           |
      | jammy   | azure.generic |
      | jammy   | aws.pro-fips  |
"""


def job_file(jobs: Path, job_id: str, name: str) -> Path:
    """The path of one of a job's files, with its directory created."""
    job_dir = jobs / job_id
    job_dir.mkdir(parents=True, exist_ok=True)
    return job_dir / name


def make_repo_with_feature(
    tmp_path: Path,
    rel: str | None = "features/cli/sample.feature",
    *,
    name: str = "repo",
    suite_reader: bool = True,
) -> Path:
    """Build a minimal valid repo_root: a tox.ini, the repository's suite
    reader and one feature file.

    Pass ``rel=None`` to get just the ``features/`` directory with no
    feature file, for tests that only care about repo_root validation, and
    ``suite_reader=False`` for a checkout without a reader.
    """
    repo_root = tmp_path / name
    if rel is None:
        (repo_root / "features").mkdir(parents=True)
    else:
        feature_path = repo_root / rel
        feature_path.parent.mkdir(parents=True, exist_ok=True)
        feature_path.write_text(UNIT_FEATURE, encoding="utf-8")
    (repo_root / "tox.ini").write_text("[tox]\n", encoding="utf-8")
    if suite_reader:
        give_suite_reader(repo_root)
    return repo_root


def give_suite_reader(repo_root: Path) -> None:
    """Give a checkout the repository's suite reader, as every checkout
    carries one, for a server started on it in its own process."""
    features = repo_root / "features"
    (features / "__init__.py").touch()
    (features / "tools").symlink_to(REPO_ROOT / "features" / "tools")


class FakeLease:
    """A lane taken from a ``FakeLanePool``.

    The launcher closes its own hold once a job runs, but the lane stays
    busy until the job ends, as it does when the job process holds the lock.
    """

    def __init__(self, pool, lanes):
        self.pool = pool
        self.closed = False
        self._lanes = lanes
        self._released = False

    def close(self):
        self.closed = True

    def release(self):
        if not self._released:
            self._released = True
            self._lanes.held[self.pool] -= 1


class FakeLanePool:
    """A ``LanePool`` counting held lanes per pool."""

    def __init__(self):
        self.held = {}

    def take(self, pool, max_jobs):
        if self.held.get(pool, 0) >= max_jobs:
            return None
        self.held[pool] = self.held.get(pool, 0) + 1
        return FakeLease(pool, self)

    def busy(self, pool):
        return self.held.get(pool, 0)


class FakeJobLauncher:
    """A ``JobLauncher`` whose jobs run until the test ends them.

    ``finish`` writes the result the way the job process does; ``crash``
    ends a job without one, as a job process killed outright would. With
    ``finish_on_launch`` (``finish`` keywords), each job ends at once.
    """

    def __init__(
        self,
        jobs_dir=None,
        *,
        error=None,
        unkillable=(),
        finish_on_launch=None,
    ):
        self.jobs_dir = jobs_dir
        self.calls = []
        self.running = set()
        self.killed = []
        self._leases = {}
        self._error = error
        self._unkillable = set(unkillable)
        self._finish_on_launch = finish_on_launch

    def launch(self, job_id, command, cwd, env, lease, record):
        self.calls.append(
            {"job_id": job_id, "command": command, "cwd": cwd, "env": env}
        )
        # The real launcher holds the job's lock by now.
        record()
        lease.close()
        if self._error is not None:
            lease.release()
            raise self._error
        self.running.add(job_id)
        self._leases[job_id] = lease
        if self._finish_on_launch is not None:
            self.finish(job_id, **self._finish_on_launch)

    def is_running(self, job_id):
        return job_id in self.running

    def kill(self, job_id):
        self.killed.append(job_id)
        return job_id in self.running and job_id not in self._unkillable

    def finish(
        self,
        job_id,
        outcome=Outcome.PASSED,
        *,
        returncode=0,
        killed=False,
        log="",
        reason="",
        instances=(),
        failures=(),
    ):
        """End a job: its log, then its result, in that order."""
        store = LocalJobResultStore(self.jobs_dir)
        paths = store.write_targets(job_id)
        if log:
            paths.stdout_log.write_text(log, encoding="utf-8")
        store.write_result(
            job_id,
            (
                killed_result("T1", returncode)
                if killed
                else JobResult(
                    finished_at="T1",
                    returncode=returncode,
                    outcome=outcome,
                    reason=reason,
                    instances=list(instances),
                    failures=list(failures),
                )
            ),
        )
        self._end(job_id)

    def crash(self, job_id):
        """End a job with no result recorded."""
        self._end(job_id)

    def _end(self, job_id):
        self.running.discard(job_id)
        lease = self._leases.pop(job_id, None)
        if lease is not None:
            lease.release()


# How a fake framework's run is stopped, unless a test says otherwise. The
# grace is long enough that no command in a test reaches it by accident.
FAKE_STOPPING = Stopping(signal=signal.SIGINT, grace_seconds=60.0)


class FakeFramework:
    """A ``Framework`` whose catalog and observations are scripted.

    ``catalog`` and ``unreadable`` are the features and unreadable files
    ``catalog`` returns. ``invocation`` raises ``invocation_error`` when one
    is given. ``stopping`` is what ``stopping`` returns. ``observed`` is
    what ``observe`` returns; ``observe`` raises ``error`` when one is
    given, and calls ``on_observe`` first when one is given.
    """

    def __init__(
        self,
        *,
        catalog=(),
        unreadable=(),
        invocation_error=None,
        stopping=FAKE_STOPPING,
        observed=None,
        error=None,
        on_observe=None,
    ):
        self._catalog = list(catalog)
        self._unreadable = list(unreadable)
        self.invocation_error = invocation_error
        self._stopping = stopping
        self.observed = observed
        self.error = error
        self.on_observe = on_observe

    def catalog(self, repo_root):
        return Catalog(
            features=list(self._catalog), unreadable=list(self._unreadable)
        )

    def invocation(self, repo_root, unit, report):
        if self.invocation_error is not None:
            raise self.invocation_error
        return Invocation(command=["true"], instances=[])

    def environment(self, inherited, options, install_from):
        return dict(inherited)

    def stopping(self):
        return self._stopping

    def observe(self, report, log):
        if self.on_observe is not None:
            self.on_observe()
        if self.error is not None:
            raise self.error
        return self.observed

    def digest_log(self, lines):
        return LogDigest(
            total_lines=len(lines),
            finished=False,
            errors=[],
            errors_total=0,
            summary=None,
            tail="",
        )


class FakeConfigStore:
    """A ``ConfigStore`` in memory; ``error`` makes every read fail."""

    def __init__(self, max_jobs=None, behave=None, *, error=None):
        self.config = CheckoutConfig(
            max_jobs={**DEFAULT_MAX_JOBS, **(max_jobs or {})},
            behave=dict(behave or {}),
        )
        self._error = error

    def read(self):
        if self._error is not None:
            raise ValueError(self._error)
        return self.config

    def write(self, config):
        self.config = config


class FakeReconcileLock:
    """A ``ReconcileLock`` that counts how often it was held."""

    def __init__(self):
        self.held = 0

    @contextmanager
    def hold(self):
        self.held += 1
        yield


def make_service(workspace, **ports) -> JobService:
    """A ``JobService`` over fakes; any port or callable can be given."""
    defaults = dict(
        config=FakeConfigStore(),
        framework=behave_framework(),
        results=LocalJobResultStoreFactory(),
        lanes=FakeLanePool(),
        launcher=FakeJobLauncher(),
        reconcile_lock=FakeReconcileLock(),
        monotonic=lambda: 0.0,
        sleep=lambda seconds: None,
        now_utc=lambda: "T0",
        new_job_id=lambda: "job0001",
    )
    defaults.update(ports)
    return JobService(workspace=workspace, **defaults)


class FakeWorkspace:
    """A ``Workspace``-shaped test double usable across test files."""

    def __init__(
        self,
        *,
        repo_root: Path | None = None,
        jobs_dir: Path | None = None,
        env: dict[str, str] | None = None,
        repo_root_error: str | None = None,
        repo_state: RepoState | None = None,
        campaign_dir: Path | None = None,
        state_dir: Path | None = None,
    ) -> None:
        self._repo_root = repo_root
        self._state_dir = state_dir
        self._jobs_dir = jobs_dir
        self._campaign_dir = campaign_dir
        self._env = env if env is not None else {}
        self._repo_root_error = repo_root_error
        self._repo_state = (
            repo_state if repo_state is not None else RepoState()
        )

    def resolve_repo_root(self, override: str | None) -> Path:
        if self._repo_root_error is not None:
            raise ValueError(self._repo_root_error)
        if override:
            return Path(override)
        if self._repo_root is None:
            raise ValueError(
                "FakeWorkspace has no repo_root configured and no "
                "override was given"
            )
        return self._repo_root

    def resolve_state_dir(self) -> Path:
        if self._state_dir is None:
            raise ValueError("FakeWorkspace has no state_dir configured")
        return self._state_dir

    def resolve_jobs_dir(self) -> Path:
        if self._jobs_dir is None:
            raise ValueError("FakeWorkspace has no jobs_dir configured")
        return self._jobs_dir

    def resolve_campaign_dir(self) -> Path:
        if self._campaign_dir is None:
            raise ValueError("FakeWorkspace has no campaign_dir configured")
        return self._campaign_dir

    def subprocess_env(self) -> dict[str, str]:
        return dict(self._env)

    def repo_state(self, repo_root: Path) -> RepoState:
        return self._repo_state.model_copy(update={"root": str(repo_root)})


def result_json(result):
    assert result.isError is False
    for block in result.content:
        if hasattr(block, "text"):
            return json.loads(block.text)
    raise AssertionError("Expected text content block in tool result")


def result_error_text(result):
    """Text content of a failed tool call - MCP's own isError signal."""
    assert result.isError is True
    for block in result.content:
        if hasattr(block, "text"):
            return block.text
    raise AssertionError("Expected text content block in tool error result")


def job_result(outcome="passed", job_id="job", failures=(), reason=""):
    """A finished job as ``JobRunner.poll`` reports it. Each failure is a
    dict of ``Failure`` fields; ``instance`` may be left out."""
    return JobStatus(
        state="finished",
        job_id=job_id,
        outcome=outcome,
        reason=reason,
        failures=tuple(
            CampaignFailure(
                **{
                    "instance": "",
                    "truncated": False,
                    "traceback": "",
                    **raw,
                }
            )
            for raw in failures
        ),
    )


class FakeJobRunner:
    """A ``JobRunner`` over fake jobs.

    A queued job runs until the test calls ``finish`` or ``kill``. With
    ``auto_finish`` (``job_result`` keywords, ``{}`` for a pass), each job
    finishes on its first poll and reports it on the next, the way a real
    job is seen running at least once. A unit in ``full_pools`` is refused.
    ``started_at`` is when every running job began.
    """

    def __init__(
        self,
        *,
        full_pools=(),
        auto_finish=None,
        unkillable=(),
        started_at="",
    ):
        self.queued = []
        self.results = {}
        self.killed = []
        self.unkillable = set(unkillable)
        self.full_pools = set(full_pools)
        self.auto_finish = auto_finish
        self.started_at = started_at
        self.refusals = 0
        self.locks = 0
        self.job_reconciles = 0

    @contextmanager
    def lock(self):
        self.locks += 1
        yield

    def new_job_id(self):
        return "job{}".format(len(self.queued) + self.refusals + 1)

    def queue(
        self, job_id, unit, *, repo_root, install_from, campaign_id, record
    ):
        if unit.pool in self.full_pools:
            self.refusals += 1
            raise QueueRefused("pool is full", unit.pool)
        record()
        self.queued.append((unit, job_id, install_from, repo_root))

    def poll(self, job_id):
        if job_id in self.results:
            return self.results[job_id]
        if job_id not in {queued[1] for queued in self.queued}:
            return JobStatus(
                state="interrupted", job_id=job_id, interruption="died"
            )
        if self.auto_finish is not None:
            self.finish(job_id, **self.auto_finish)
        return JobStatus(
            state="running",
            job_id=job_id,
            started_at=self.started_at,
        )

    def finish(self, job_id, **kwargs):
        self.results[job_id] = job_result(job_id=job_id, **kwargs)

    def kill(self, job_id):
        """Kill a job; it reports itself interrupted on its next poll.

        Returns False for a job that already ended, or one in
        ``unkillable``, as the real runner does for a job whose process
        cannot be reached.
        """
        self.killed.append(job_id)
        if job_id in self.results or job_id in self.unkillable:
            return False
        self.results[job_id] = JobStatus(
            state="interrupted", job_id=job_id, interruption="killed"
        )
        return True

    def reconcile_jobs(self):
        self.job_reconciles += 1

    @property
    def queued_units(self):
        return [unit for unit, _, _, _ in self.queued]


class FakeFeatureReader:
    """A ``FeatureReader`` over a fixed unit list, filtered as discovery is."""

    def __init__(self, units):
        self.units = list(units)
        self.seen_scope = None

    def discover_units(self, repo_root, scope):
        self.seen_scope = scope
        return [unit for unit in self.units if scope.matches_unit(unit)]


class FakeJobFiles:
    """``JobFiles`` that are all present, except those named in ``without``."""

    def __init__(self, tmp_path, without=()):
        self.tmp_path = tmp_path
        self.without = set(without)

    def files(self, job_id):
        found = {}
        for name in layout.JOB_FILE_NAMES:
            if (job_id, name) in self.without:
                continue
            path = self.tmp_path / "jobs" / job_id / name
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(name)
            found[name] = path
        return found


class FakeBundleWriter:
    """A ``BundleWriter`` that keeps the entries it would have written."""

    def __init__(self):
        self.output = None
        self.top = None
        self.entries = {}
        self.markers = None

    def write(self, output, top, entries, markers):
        self.output, self.top, self.markers = output, top, markers
        self.entries = {entry.name: entry for entry in entries}
        return []


def run_one(service, feature, scenario, release, machine_type, **kwargs):
    """Start one job, as ``pro-e2e job run`` does: ``run_jobs`` with one
    combo. Returns that job."""
    (job,) = service.run_jobs(
        feature,
        scenario,
        [Combo(release=release, machine_type=machine_type)],
        **kwargs,
    ).jobs
    return job

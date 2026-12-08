"""Concrete adapters implementing the ports in ``pro_e2e.jobs.ports``."""

import fcntl
import json
import logging
import os
import shutil
import signal
import subprocess
import sys
import tempfile
import threading
from contextlib import contextmanager
from pathlib import Path
from typing import Callable, Iterator, TypeVar

from pydantic import BaseModel, ValidationError

from pro_e2e.jobs.domain import layout
from pro_e2e.jobs.domain.config import (
    CheckoutConfig,
    config_document,
    parse_config,
)
from pro_e2e.jobs.domain.pools import Pool
from pro_e2e.jobs.messages import (
    Artifacts,
    ExistsFlags,
    JobRecord,
    JobRequest,
    JobResult,
    RepoState,
)
from pro_e2e.jobs.ports import (
    JobStartError,
    Lease,
    UnreadableJobFileError,
    WriteTargets,
)

logger = logging.getLogger(__name__)

ModelT = TypeVar("ModelT", bound=BaseModel)


def _try_lock(path: Path) -> int | None:
    """Open ``path`` and take its exclusive lock without waiting.

    Returns the open descriptor holding the lock, or None if another
    open file holds it. A lock taken this way lasts until the descriptor
    and every copy of it are closed -- in this process or a child that
    inherited it -- which the kernel does however the holder dies.
    """
    path.parent.mkdir(parents=True, exist_ok=True)
    fd = os.open(path, os.O_RDWR | os.O_CREAT, 0o644)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        os.close(fd)
        return None
    except BaseException:
        os.close(fd)
        raise
    return fd


def _is_locked(path: Path) -> bool:
    """Whether some open file holds ``path``'s lock right now."""
    if not path.exists():
        return False
    fd = _try_lock(path)
    if fd is None:
        return True
    os.close(fd)
    return False


class FileLease:
    """A lane held through its lock file's descriptor."""

    def __init__(self, fd: int) -> None:
        self.fd = fd

    def close(self) -> None:
        if self.fd >= 0:
            os.close(self.fd)
            self.fd = -1


class FileLanePool:
    """Lanes as lock files, ``lanes/<pool>/<n>.lock`` for n below max jobs.

    The kernel arbitrates, so every process on one state directory shares
    the same lanes without talking to the others. Busy counts every held
    lane file, so a lane numbered above a lowered max jobs still counts.
    """

    def __init__(self, lanes_dir: Callable[[], Path]) -> None:
        self._lanes_dir = lanes_dir

    def take(self, pool: Pool, max_jobs: int) -> FileLease | None:
        if self.busy(pool) >= max_jobs:
            return None
        for lane in range(max_jobs):
            fd = _try_lock(self._path(pool, lane))
            if fd is not None:
                return FileLease(fd)
        return None

    def busy(self, pool: Pool) -> int:
        pool_dir = self._lanes_dir() / pool.value
        if not pool_dir.is_dir():
            return 0
        return sum(1 for lane in pool_dir.glob("*.lock") if _is_locked(lane))

    def _path(self, pool: Pool, lane: int) -> Path:
        return layout.lane_path(self._lanes_dir(), pool.value, lane)


def _job_process_command(
    entry: str, job_dir: Path, lane_fd: int | None, command: list[str]
) -> list[str]:
    lane = [] if lane_fd is None else ["--lane-fd", str(lane_fd)]
    return [
        sys.executable,
        "-m",
        entry,
        str(job_dir),
        *lane,
        "--",
        *command,
    ]


class JobProcessLauncher:
    """Starts each job under the job process, ``python -m <entry>``, which
    holds the lane and the job's own lock for its whole life.

    Whether a job is alive is whether its lock is held, which any process
    can ask. Once the job process can take a kill, it writes its PID into
    the lock file, so any process can also kill it -- trusted only while the
    lock is held, since a held lock means the job process is alive and its
    PID cannot have been reused.
    """

    def __init__(self, jobs_dir: Callable[[], Path], entry: str) -> None:
        self._jobs_dir = jobs_dir
        self._entry = entry

    def launch(
        self,
        job_id: str,
        command: list[str],
        cwd: str,
        env: dict[str, str],
        lease: Lease,
        record: Callable[[], None],
    ) -> None:
        paths = layout.job_paths(self._jobs_dir(), job_id)
        job_fd: int | None = None
        try:
            job_fd = _try_lock(paths.lock)
            if job_fd is None:
                raise JobStartError("job {} is already locked".format(job_id))
            record()
            lane_fd = lease.fd if isinstance(lease, FileLease) else None
            inherited = tuple(fd for fd in (lane_fd, job_fd) if fd is not None)
            try:
                subprocess.Popen(
                    _job_process_command(
                        self._entry, paths.job_dir, lane_fd, command
                    ),
                    cwd=cwd,
                    env=env,
                    stdin=subprocess.DEVNULL,
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                    # Its own session, so this process's death or a signal
                    # to its group never reaches the job.
                    start_new_session=True,
                    pass_fds=inherited,
                )
            except OSError as exc:
                raise JobStartError(str(exc)) from exc
        finally:
            # From here only the job process holds the locks.
            if job_fd is not None:
                os.close(job_fd)
            lease.close()

    def is_running(self, job_id: str) -> bool:
        return _is_locked(self._paths(job_id).lock)

    def kill(self, job_id: str) -> bool:
        """Kill a running job.

        The kill is left as a marker first. A job process still starting up
        has not written its PID yet; it reads the marker before it starts the
        job, so a kill is never lost to the race.
        """
        paths = self._paths(job_id)
        if not _is_locked(paths.lock):
            return False
        paths.kill.touch()
        try:
            pid = int(paths.lock.read_text().strip())
        except ValueError:
            return True
        try:
            os.kill(pid, signal.SIGTERM)
        except ProcessLookupError:
            return False
        return True

    def _paths(self, job_id: str) -> layout.JobPaths:
        return layout.job_paths(self._jobs_dir(), job_id)


class LocalJobResultStoreFactory:
    """Creates filesystem-backed job result stores bound to a log dir."""

    def bind(self, jobs_dir: Path) -> "LocalJobResultStore":
        return LocalJobResultStore(jobs_dir)


def _write_atomic(path: Path, text: str) -> None:
    """Write ``text`` to ``path`` whole or not at all.

    A temporary file in the same directory is synced, then renamed over
    the target, so a reader never sees half a file and a crash leaves at
    most a stray temporary file.
    """
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, temporary = tempfile.mkstemp(
        dir=path.parent, prefix=".{}.".format(path.name)
    )
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as stream:
            stream.write(text)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temporary, path)
    except BaseException:
        Path(temporary).unlink(missing_ok=True)
        raise


def _json_text(model: BaseModel) -> str:
    return (
        json.dumps(
            model.model_dump(mode="json"),
            ensure_ascii=True,
            sort_keys=True,
            indent=2,
        )
        + "\n"
    )


def _validation_summary(error: ValidationError) -> str:
    """The first problem pydantic found, and how many more there are."""
    first = error.errors()[0]
    where = ".".join(str(part) for part in first["loc"])
    summary = "{}: {}".format(where, first["msg"]) if where else first["msg"]
    more = error.error_count() - 1
    return "{} (and {} more)".format(summary, more) if more else summary


def _read_model(path: Path, model: type[ModelT], name: str) -> ModelT | None:
    """The model stored at ``path``, or None if there is no file. A file
    that cannot be read raises UnreadableJobFileError, naming the file as
    ``name`` and never by its path."""
    try:
        text = path.read_text(encoding="utf-8")
    except FileNotFoundError:
        return None
    except UnicodeDecodeError as error:
        raise UnreadableJobFileError(
            "{}: not UTF-8 text".format(name)
        ) from error
    except OSError as error:
        raise UnreadableJobFileError(
            "{}: {}".format(name, error.strerror or type(error).__name__)
        ) from error
    try:
        payload = json.loads(text)
    except json.JSONDecodeError as error:
        raise UnreadableJobFileError(
            "{}: not JSON: {} at line {}".format(name, error.msg, error.lineno)
        ) from error
    if not isinstance(payload, dict):
        raise UnreadableJobFileError("{}: not a JSON object".format(name))
    try:
        return model.model_validate(payload)
    except ValidationError as error:
        raise UnreadableJobFileError(
            "{}: {}".format(name, _validation_summary(error))
        ) from error


class LocalJobResultStore:
    """Filesystem-backed job results: one directory per job under the
    jobs directory, laid out by ``layout.job_paths``. Callers address
    results by ``job_id`` only.
    """

    def __init__(self, jobs_dir: Path) -> None:
        self._jobs_dir = jobs_dir

    def _paths(self, job_id: str) -> layout.JobPaths:
        return layout.job_paths(self._jobs_dir, job_id)

    def write_targets(self, job_id: str) -> WriteTargets:
        paths = self._paths(job_id)
        paths.job_dir.mkdir(parents=True, exist_ok=True)
        return WriteTargets(
            stdout_log=paths.stdout_log, json_report=paths.json_report
        )

    def artifacts(self, job_id: str) -> Artifacts:
        paths = self._paths(job_id)
        return Artifacts(
            job_dir=str(paths.job_dir),
            request=str(paths.request),
            record=str(paths.record),
            result=str(paths.result),
            stdout_log=str(paths.stdout_log),
            json_report=str(paths.json_report),
        )

    def read_request(self, job_id: str) -> JobRequest | None:
        return _read_model(self._paths(job_id).request, JobRequest, "request")

    def write_request(self, job_id: str, request: JobRequest) -> None:
        _write_atomic(self._paths(job_id).request, _json_text(request))

    def discard(self, job_id: str) -> None:
        shutil.rmtree(self._paths(job_id).job_dir, ignore_errors=True)

    def read_record(self, job_id: str) -> JobRecord | None:
        return _read_model(
            self._paths(job_id).record, JobRecord, "launch record"
        )

    def write_record(self, job_id: str, record: JobRecord) -> None:
        try:
            _write_atomic(self._paths(job_id).record, _json_text(record))
        except OSError:
            # A record that cannot be written must not stop the job.
            return

    def read_result(self, job_id: str) -> JobResult | None:
        return _read_model(self._paths(job_id).result, JobResult, "result")

    def write_result(self, job_id: str, result: JobResult) -> JobResult:
        written = self.read_result(job_id)
        if written is not None:
            return written
        try:
            _write_atomic(self._paths(job_id).result, _json_text(result))
        except OSError:
            # The result is still reported; it is recorded on a later look.
            pass
        return result

    def read_log_lines(self, job_id: str) -> list[str]:
        path = self._paths(job_id).stdout_log
        if not path.exists():
            return []
        text = path.read_text(encoding="utf-8", errors="replace")
        return text.rstrip("\n").split("\n") if text else []

    def exists(self, job_id: str) -> ExistsFlags:
        paths = self._paths(job_id)
        return ExistsFlags(
            request=paths.request.exists(),
            record=paths.record.exists(),
            result=paths.result.exists(),
            stdout_log=paths.stdout_log.exists(),
            json_report=paths.json_report.exists(),
        )

    def list_job_ids(self) -> list[str]:
        """Every job ever queued: ``jobs/*/request.json``."""
        if not self._jobs_dir.exists():
            return []
        return sorted(
            path.parent.name
            for path in self._jobs_dir.glob(
                "*/{}".format(layout.JOB_REQUEST_NAME)
            )
        )


# The reconcile locks this thread holds, by path, and how deeply.
_held_locks = threading.local()


class FileReconcileLock:
    """``reconcile.lock`` in the state directory, held with ``flock``.

    Re-entrant within a thread, so a command that holds it can call what
    takes it again. Other threads and processes open their own descriptor,
    so they still wait.
    """

    def __init__(self, state_dir: Callable[[], Path]) -> None:
        self._state_dir = state_dir

    @contextmanager
    def hold(self) -> Iterator[None]:
        path = layout.reconcile_lock(self._state_dir())
        depths = _held_locks.__dict__.setdefault("depths", {})
        if depths.get(path):
            depths[path] += 1
            try:
                yield
            finally:
                depths[path] -= 1
            return
        path.parent.mkdir(parents=True, exist_ok=True)
        fd = os.open(path, os.O_RDWR | os.O_CREAT, 0o644)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX)
            depths[path] = 1
            try:
                yield
            finally:
                depths[path] = 0
        finally:
            os.close(fd)


class FileConfigStore:
    """``config.json`` in the state directory, readable only by its owner,
    since it holds secrets."""

    def __init__(self, state_dir: Callable[[], Path]) -> None:
        self._state_dir = state_dir

    def read(self) -> CheckoutConfig:
        path = layout.config_file(self._state_dir())
        if not path.exists():
            return CheckoutConfig()
        try:
            document = json.loads(path.read_text(encoding="utf-8"))
        except json.JSONDecodeError as error:
            raise ValueError("{} is not JSON: {}".format(path, error))
        if not isinstance(document, dict):
            raise ValueError("{} must hold an object".format(path))
        try:
            return parse_config(document)
        except ValueError as error:
            raise ValueError("{}: {}".format(path, error))

    def write(self, config: CheckoutConfig) -> None:
        # The temporary file is created owner-only, and the rename keeps it.
        _write_atomic(
            layout.config_file(self._state_dir()),
            json.dumps(config_document(config), indent=2) + "\n",
        )


def _is_checkout(path: Path) -> bool:
    # behave reads its settings from tox.ini's [behave] section.
    return (path / "features").is_dir() and (path / "tox.ini").is_file()


def validated_repo_root(candidate: Path) -> Path:
    """``candidate``, resolved, if it is an ubuntu-pro-client checkout: a
    directory holding features/ and tox.ini. Raises ValueError otherwise.
    """
    resolved = candidate.resolve()
    if not _is_checkout(resolved):
        raise ValueError(
            "{} is not an ubuntu-pro-client checkout: it needs features/ "
            "and tox.ini".format(candidate)
        )
    return resolved


def find_checkout(start: Path) -> Path | None:
    """The checkout holding ``start``: it or its nearest parent that is
    one, as git finds a repository. None outside any checkout."""
    resolved = start.resolve()
    for candidate in [resolved, *resolved.parents]:
        if _is_checkout(candidate):
            return candidate
    return None


class LocalWorkspace:
    """Resolves repository paths and the subprocess environment at runtime.

    ``repo_root`` is the checkout this workspace serves: every call that
    names no checkout uses it. ``state_dir``, when given, fixes the state
    directory: a job process knows it from its own job directory, whatever
    its environment says.
    """

    def __init__(
        self, state_dir: Path | None = None, repo_root: Path | None = None
    ) -> None:
        self._state_dir = state_dir
        self._repo_root = repo_root

    def resolve_repo_root(self, override: str | None) -> Path:
        if override:
            return validated_repo_root(Path(override).expanduser())
        if self._repo_root is not None:
            return self._repo_root
        raise ValueError(
            "No checkout to use: pass --repo-root or set {}".format(
                layout.REPO_ENV_VAR
            )
        )

    def resolve_state_dir(self) -> Path:
        """Where everything this server writes goes.

        ``$PRO_E2E_STATE_DIR``, else the served checkout's state directory.
        A per-call ``repo_root`` never moves it.
        """
        if self._state_dir is not None:
            return self._state_dir
        configured = os.environ.get(layout.STATE_DIR_ENV_VAR)
        if configured:
            return Path(configured).expanduser().resolve()
        return layout.state_dir(self.resolve_repo_root(None), None)

    def resolve_jobs_dir(self) -> Path:
        return self._subdir(layout.JOBS_SUBDIR)

    def resolve_campaign_dir(self) -> Path:
        return self._subdir(layout.CAMPAIGNS_SUBDIR)

    def _subdir(self, name: str) -> Path:
        path = self.resolve_state_dir() / name
        path.mkdir(parents=True, exist_ok=True)
        return path

    def subprocess_env(self) -> dict[str, str]:
        return os.environ.copy()

    def repo_state(self, repo_root: Path) -> RepoState:
        commit = self._git(repo_root, "rev-parse", "HEAD")
        if commit is None:
            return RepoState(root=str(repo_root))
        branch = self._git(repo_root, "rev-parse", "--abbrev-ref", "HEAD")
        status = self._git(repo_root, "status", "--porcelain")
        return RepoState(
            root=str(repo_root),
            commit=commit,
            branch=branch,
            dirty=bool(status) if status is not None else None,
        )

    @staticmethod
    def _git(repo_root: Path, *args: str) -> str | None:
        try:
            result = subprocess.run(
                ["git", "-C", str(repo_root), *args],
                capture_output=True,
                text=True,
                timeout=10,
            )
        except Exception:
            # Best-effort by contract (see Workspace.repo_state): swallow
            # anything, including e.g. a test's global Popen monkeypatch
            # meant for the behave launcher, not this git shell-out.
            return None
        if result.returncode != 0:
            return None
        return result.stdout.strip()

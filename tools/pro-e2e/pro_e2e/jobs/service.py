"""Application service orchestrating behave jobs via injected ports."""

import logging
from pathlib import Path
from typing import Callable, ContextManager, Sequence, TypeVar

from pro_e2e.jobs.domain.catalog import (
    Catalog,
    CatalogFilter,
    FeatureDetail,
    FilterValues,
    UnitMatch,
    UnreadableFeature,
    aggregate_dimensions,
    catalog_entry,
    filter_values,
    filtered_combos,
    match_unit,
    normalize_feature_arg,
    scenario_matches,
    unknown_filter,
)
from pro_e2e.jobs.domain.config import (
    CheckoutConfig,
    behave_option_error,
    shown_options,
)
from pro_e2e.jobs.domain.jobs import (
    DEFAULT_INSTALL_FROM,
    Unit,
    job_matches_result_filters,
    job_state,
    validate_install_from,
    validate_machine_type,
)
from pro_e2e.jobs.domain.limits import (
    DEFAULT_FIND_LIMIT,
    DEFAULT_JOB_LIST_LIMIT,
    DEFAULT_LOG_CONTEXT,
    DEFAULT_LOG_LINES,
    DEFAULT_WAIT_POLL_INTERVAL_SECONDS,
    DEFAULT_WAIT_TIMEOUT_SECONDS,
    MAX_FIND_LIMIT,
    MAX_JOB_LIST_LIMIT,
    MAX_JOBS_PER_CALL,
    MAX_LOG_CONTEXT,
    MAX_LOG_LINES,
)
from pro_e2e.jobs.domain.logs import select_log_lines
from pro_e2e.jobs.domain.pools import (
    DEFAULT_MAX_JOBS,
    POOL_OF,
    Pool,
    max_jobs_error,
)
from pro_e2e.jobs.domain.queue import QueuedJob, plan_launches, queue_position
from pro_e2e.jobs.domain.results import killed_result, start_failure
from pro_e2e.jobs.messages import (
    Combo,
    ConfigResponse,
    DescribeFeatureResponse,
    ErrorsResponse,
    FindScenariosResponse,
    FullJobRow,
    FullScenarioMatch,
    JobRecord,
    JobRequest,
    JobResult,
    JobRow,
    JobState,
    KillJobResponse,
    ListDimensionsResponse,
    ListFeaturesResponse,
    ListJobsResponse,
    LogRegionView,
    LogsResponse,
    LogSummaryView,
    PoolUsage,
    RunJobsResponse,
    ScenarioMatch,
    StartedJob,
    StepView,
    WaitForJobsResponse,
    WaitUntil,
)
from pro_e2e.jobs.ports import (
    ConfigStore,
    FeatureParseError,
    Framework,
    JobLauncher,
    JobResultStore,
    JobResultStoreFactory,
    JobStartError,
    LanePool,
    ReconcileLock,
    UnreadableJobFileError,
    Workspace,
)
from pro_e2e.jobs.views import (
    JobFiles,
    job_row,
    to_catalog_entry,
    to_dimensions,
    to_scenario_match,
    to_scenario_summary,
    to_unreadable,
)

logger = logging.getLogger(__name__)

ModelT = TypeVar("ModelT")

# A job in these states has not ended.
ACTIVE_STATES = (JobState.QUEUED, JobState.RUNNING)


class JobServiceError(Exception):
    """Raised for expected, user-facing failures (bad input, unknown job,
    etc.).

    The MCP server reports it as ``isError: true`` with this message as the
    text content; the CLI prints it and exits 2.
    """


class UnknownJobError(JobServiceError):
    """Raised when no job with this id was ever queued."""

    def __init__(self, job_id: str) -> None:
        super().__init__(
            f"Unknown job_id: {job_id}. Call list_jobs to see " "known jobs."
        )


class UnreadableFeatureError(JobServiceError):
    """Raised when a call names a feature file that cannot be parsed."""

    def __init__(self, feature: UnreadableFeature) -> None:
        super().__init__(
            f"Feature cannot be parsed: {feature.path}: "
            f"{feature.error.rstrip('.')}. Fix the file, then call again."
        )
        self.feature = feature


def _refuse_a_bad_job_list(name: str, count: int) -> None:
    """Refuse a call naming no job, or more than one call may name."""
    if count == 0:
        raise JobServiceError(f"{name} must name at least one job")
    if count > MAX_JOBS_PER_CALL:
        raise JobServiceError(
            f"{name} names {count} jobs; one call takes at most "
            f"{MAX_JOBS_PER_CALL}"
        )


def _discard(results: JobResultStore, requests: list[JobRequest]) -> None:
    """Remove jobs prepared, or queued, by a call that was refused."""
    for request in requests:
        results.discard(request.job_id)


def _refuse_unreadable(feature: str | None, catalog: Catalog) -> None:
    """Refuse a feature that is on disk but cannot be parsed, naming the
    parser's error rather than calling it unknown."""
    for unreadable in catalog.unreadable:
        if unreadable.path == feature:
            raise UnreadableFeatureError(unreadable)


# Where a caller finds the values each filter may name.
WHERE_FILTER_VALUES_ARE_LISTED = {
    CatalogFilter.FEATURE: "list_features to see known features",
    CatalogFilter.SCENARIO: "describe_feature to see a feature's scenarios",
    CatalogFilter.RELEASE: "list_dimensions to see known releases",
    CatalogFilter.MACHINE_TYPE: "list_dimensions to see known machine types",
    CatalogFilter.TAG: "describe_feature to see a feature's tags",
}


def _refuse_unknown(
    given: dict[CatalogFilter, str | None], known: FilterValues
) -> None:
    """Refuse a filter value nothing has: an empty result would hide the
    typo."""
    unknown = unknown_filter(given, known)
    if unknown is None:
        return
    name, value, close = unknown
    suggestion = (
        " Did you mean {}?".format(" or ".join(close)) if close else ""
    )
    raise JobServiceError(
        f"Unknown {name.value}: {value}.{suggestion} "
        f"Call {WHERE_FILTER_VALUES_ARE_LISTED[name]}."
    )


class JobService:
    """Coordinates feature discovery and behave job lifecycle.

    All external interactions are delegated to injected ports and callables,
    so tests can supply fakes.
    """

    def __init__(
        self,
        *,
        workspace: Workspace,
        config: ConfigStore,
        framework: Framework,
        results: JobResultStoreFactory,
        lanes: LanePool,
        launcher: JobLauncher,
        reconcile_lock: ReconcileLock,
        monotonic: Callable[[], float],
        sleep: Callable[[float], None],
        now_utc: Callable[[], str],
        new_job_id: Callable[[], str],
    ) -> None:
        self._workspace = workspace
        self._config = config
        self._framework = framework
        self._results = results
        self._lanes = lanes
        self._launcher = launcher
        self._reconcile_lock = reconcile_lock
        self._monotonic = monotonic
        self._sleep = sleep
        self._now_utc = now_utc
        self._new_job_id = new_job_id

    def list_features(
        self,
        release: str | None = None,
        machine_type: str | None = None,
        tag: str | None = None,
        repo_root: str = "",
    ) -> ListFeaturesResponse:
        try:
            resolved_repo_root = self._workspace.resolve_repo_root(
                repo_root or None
            )
        except ValueError as exc:
            raise JobServiceError(str(exc)) from exc

        catalog = self._framework.catalog(resolved_repo_root)
        details = catalog.features
        _refuse_unknown(
            {
                CatalogFilter.RELEASE: release,
                CatalogFilter.MACHINE_TYPE: machine_type,
                CatalogFilter.TAG: tag,
            },
            filter_values(details),
        )
        features = [
            to_catalog_entry(catalog_entry(detail))
            for detail in details
            if self._feature_has_match(
                detail,
                release=release,
                machine_type=machine_type,
                tag=tag,
            )
        ]

        return ListFeaturesResponse(
            features=features,
            unreadable=[to_unreadable(file) for file in catalog.unreadable],
        )

    def describe_feature(
        self, feature: str, repo_root: str = "", full: bool = False
    ) -> DescribeFeatureResponse:
        """Describe one feature's scenarios with the combos each covers;
        ``full`` adds each outline's Examples rows."""
        try:
            resolved_repo_root = self._workspace.resolve_repo_root(
                repo_root or None
            )
        except ValueError as exc:
            raise JobServiceError(str(exc)) from exc

        normalized = normalize_feature_arg(feature)
        catalog = self._framework.catalog(resolved_repo_root)
        _refuse_unreadable(normalized, catalog)
        for detail in catalog.features:
            if detail.path == normalized:
                return DescribeFeatureResponse(
                    feature=detail.path,
                    title=detail.title,
                    tags=list(detail.tags),
                    requires_config=list(detail.requires_config),
                    scenarios=[
                        to_scenario_summary(scenario, full)
                        for scenario in detail.scenarios
                    ],
                )

        raise JobServiceError(
            f"Feature is not listed by list_features: {feature}"
        )

    def list_dimensions(self, repo_root: str = "") -> ListDimensionsResponse:
        try:
            resolved_repo_root = self._workspace.resolve_repo_root(
                repo_root or None
            )
        except ValueError as exc:
            raise JobServiceError(str(exc)) from exc

        details = self._framework.catalog(resolved_repo_root).features
        dimensions = to_dimensions(aggregate_dimensions(details))
        return ListDimensionsResponse(
            releases=dimensions.releases,
            machine_types=dimensions.machine_types,
        )

    def find_scenarios(
        self,
        release: str | None = None,
        machine_type: str | None = None,
        tag: str | None = None,
        repo_root: str = "",
        limit: int = DEFAULT_FIND_LIMIT,
        full: bool = False,
    ) -> FindScenariosResponse:
        """Find the scenarios matching every filter given, each with how
        many of its combos match; ``full`` lists those combos."""
        if limit <= 0:
            raise JobServiceError(
                f"limit must be a positive integer, got {limit}"
            )
        limit_clamped = limit > MAX_FIND_LIMIT
        limit = min(limit, MAX_FIND_LIMIT)
        try:
            resolved_repo_root = self._workspace.resolve_repo_root(
                repo_root or None
            )
        except ValueError as exc:
            raise JobServiceError(str(exc)) from exc

        details = self._framework.catalog(resolved_repo_root).features
        _refuse_unknown(
            {
                CatalogFilter.RELEASE: release,
                CatalogFilter.MACHINE_TYPE: machine_type,
                CatalogFilter.TAG: tag,
            },
            filter_values(details),
        )
        matches: list[ScenarioMatch | FullScenarioMatch] = []
        for detail in details:
            for scenario in detail.scenarios:
                if not scenario_matches(
                    scenario,
                    detail.tags,
                    release=release,
                    machine_type=machine_type,
                    tag=tag,
                ):
                    continue
                matches.append(
                    to_scenario_match(
                        detail.path,
                        scenario,
                        filtered_combos(scenario, release, machine_type),
                        full,
                    )
                )

        return FindScenariosResponse(
            matches=matches[:limit],
            total=len(matches),
            truncated=len(matches) > limit,
            limit_clamped=limit_clamped,
        )

    def _feature_has_match(
        self,
        feature_detail: FeatureDetail,
        *,
        release: str | None,
        machine_type: str | None,
        tag: str | None,
    ) -> bool:
        if release is None and machine_type is None and tag is None:
            return True
        return any(
            scenario_matches(
                scenario,
                feature_detail.tags,
                release=release,
                machine_type=machine_type,
                tag=tag,
            )
            for scenario in feature_detail.scenarios
        )

    def run_jobs(
        self,
        feature: str,
        scenario: str,
        combos: Sequence[Combo],
        repo_root: str = "",
        install_from: str = DEFAULT_INSTALL_FROM,
    ) -> RunJobsResponse:
        """Queue one job per combo of one scenario, each job one unit, and
        start those whose pool has a free lane.

        Every combo is checked before any job is queued, so a combo that
        names no unit, or more than one, refuses the whole call, naming
        each bad combo. A failure to queue leaves no job queued either.
        """
        _refuse_a_bad_job_list("combos", len(combos))
        pairs = [(combo.release, combo.machine_type) for combo in combos]
        repeated = sorted({pair for pair in pairs if pairs.count(pair) > 1})
        if repeated:
            raise JobServiceError(
                "combos names {} more than once; each combo is one "
                "job".format(", ".join(" ".join(pair) for pair in repeated))
            )
        resolved_repo_root, detail = self._resolve_feature(
            feature, repo_root, install_from
        )
        results = self._results.bind(self._jobs_dir())
        prepared: list[JobRequest] = []
        refusals = []
        for combo in combos:
            try:
                prepared.append(
                    self._prepare_job(
                        results,
                        resolved_repo_root,
                        detail,
                        Unit(
                            feature,
                            scenario,
                            combo.release,
                            combo.machine_type,
                        ),
                        install_from=install_from,
                    )
                )
            except UnreadableFeatureError:
                _discard(results, prepared)
                raise
            except JobServiceError as exc:
                refusals.append(f"{combo.release} {combo.machine_type}: {exc}")
        if refusals:
            _discard(results, prepared)
            raise JobServiceError("No job was queued:\n" + "\n".join(refusals))

        # Held so no reconcile starts a job before every one is queued.
        with self._reconcile_lock.hold():
            for index, request in enumerate(prepared):
                try:
                    results.write_request(request.job_id, request)
                except OSError as exc:
                    _discard(results, prepared[: index + 1])
                    raise JobServiceError(
                        f"No job was queued: could not queue one: {exc}"
                    )
            self.reconcile()

        started = []
        for request in prepared:
            row = self.job_status(request.job_id)
            started.append(
                StartedJob(
                    job_id=request.job_id,
                    state=row.state,
                    queue_position=row.queue_position,
                )
            )
        return RunJobsResponse(jobs=started)

    def new_job_id(self) -> str:
        """A fresh job id, for a caller that records it before queuing."""
        return self._new_job_id()

    def queue_job(
        self,
        feature: str,
        scenario: str,
        release: str,
        machine_type: str,
        *,
        repo_root: str = "",
        install_from: str = DEFAULT_INSTALL_FROM,
        job_id: str = "",
        campaign_id: str = "",
        record: Callable[[], None] | None = None,
    ) -> str:
        """Validate one unit and queue its job, without reconciling; return
        the job's id.

        ``record``, when given, is called once the unit is valid and before
        the job is queued: a campaign records its attempt there, so a
        refused unit has no attempt and a queued job always has one.
        """
        resolved_repo_root, detail = self._resolve_feature(
            feature, repo_root, install_from
        )
        results = self._results.bind(self._jobs_dir())
        request = self._prepare_job(
            results,
            resolved_repo_root,
            detail,
            Unit(feature, scenario, release, machine_type),
            install_from=install_from,
            job_id=job_id,
            campaign_id=campaign_id,
        )
        if record is not None:
            record()
        try:
            results.write_request(request.job_id, request)
        except OSError as exc:
            raise JobServiceError(f"Could not queue the job: {exc}")
        return request.job_id

    def _resolve_feature(
        self, feature: str, repo_root: str, install_from: str
    ) -> tuple[Path, FeatureDetail]:
        """The checkout and the listed feature a job runs, after checking
        what every job of one call shares."""
        try:
            resolved_repo_root = self._workspace.resolve_repo_root(
                repo_root or None
            )
        except ValueError as exc:
            raise JobServiceError(str(exc)) from exc

        normalized = normalize_feature_arg(feature)
        catalog = self._framework.catalog(resolved_repo_root)
        _refuse_unreadable(normalized, catalog)
        features = {detail.path: detail for detail in catalog.features}
        if normalized not in features:
            raise JobServiceError(
                f"Feature is not listed by list_features: {feature}"
            )
        install_from_error = validate_install_from(install_from)
        if install_from_error:
            raise JobServiceError(install_from_error)
        return resolved_repo_root, features[normalized]

    def _prepare_job(
        self,
        results: JobResultStore,
        repo_root: Path,
        detail: FeatureDetail,
        unit: Unit,
        *,
        install_from: str,
        job_id: str = "",
        campaign_id: str = "",
    ) -> JobRequest:
        """The request that queues ``unit``'s job, once the unit is
        checked. Nothing is queued yet."""
        machine_type_error = validate_machine_type(
            unit.machine_type, self._read_config().max_jobs
        )
        if machine_type_error:
            raise JobServiceError(machine_type_error)
        self._check_unit(
            detail, unit.scenario, unit.release, unit.machine_type
        )

        job_id = job_id or self._new_job_id()
        write_targets = results.write_targets(job_id)
        try:
            invocation = self._framework.invocation(
                repo_root, unit, write_targets.json_report
            )
        except FeatureParseError as exc:
            results.discard(job_id)
            raise UnreadableFeatureError(exc.feature) from exc
        return JobRequest(
            job_id=job_id,
            queued_at=self._now_utc(),
            feature=unit.feature,
            scenario=unit.scenario,
            release=unit.release,
            machine_type=unit.machine_type,
            install_from=install_from,
            command=invocation.command,
            instances=invocation.instances,
            repo_root=str(repo_root),
            campaign_id=campaign_id,
        )

    def reconcile_lock(self) -> ContextManager[None]:
        """Hold the state directory's reconcile lock, re-entrantly: for a
        caller that reconciles more than this service's own queue."""
        return self._reconcile_lock.hold()

    def reconcile(self) -> None:
        """Start queued jobs on free lanes, oldest first in each pool.

        Any process may call this at any time: it holds the state
        directory's reconcile lock, and everything it decides comes from
        files, so the result is the same whoever calls it.
        """
        results = self._results.bind(self._jobs_dir())
        with self._reconcile_lock.hold():
            config = self._read_config()
            busy = {pool: self._lanes.busy(pool) for pool in Pool}
            for job_id in plan_launches(
                self._queued(results), busy, config.max_jobs
            ):
                self._launch(job_id, results, config)

    def _queued(self, results: JobResultStore) -> list[QueuedJob]:
        queued = []
        for job_id in results.list_job_ids():
            flags = results.exists(job_id)
            if flags.record or flags.result:
                continue
            try:
                request = results.read_request(job_id)
            except UnreadableJobFileError as error:
                logger.warning("job %s cannot be read: %s", job_id, error)
                continue
            if request is None or request.machine_type not in POOL_OF:
                continue
            queued.append(
                QueuedJob(
                    job_id=job_id,
                    pool=POOL_OF[request.machine_type],
                    queued_at=request.queued_at,
                )
            )
        return queued

    def _launch(
        self, job_id: str, results: JobResultStore, config: CheckoutConfig
    ) -> None:
        try:
            request = results.read_request(job_id)
        except UnreadableJobFileError:
            return
        if request is None:
            return
        pool = POOL_OF[request.machine_type]
        lease = self._lanes.take(pool, config.max_jobs.get(pool, 0))
        if lease is None:
            return
        repo = self._workspace.repo_state(Path(request.repo_root))
        env = self._framework.environment(
            self._workspace.subprocess_env(),
            config.behave,
            request.install_from,
        )

        def record() -> None:
            results.write_record(
                job_id,
                JobRecord(
                    job_id=job_id,
                    started_at=self._now_utc(),
                    feature=request.feature,
                    scenario=request.scenario,
                    release=request.release,
                    machine_type=request.machine_type,
                    install_from=request.install_from,
                    command=request.command,
                    campaign_id=request.campaign_id,
                    repo=repo,
                    config=shown_options(config.behave),
                    artifacts=results.artifacts(job_id),
                ),
            )

        try:
            self._launcher.launch(
                job_id, request.command, request.repo_root, env, lease, record
            )
        except JobStartError as exc:
            # Nobody is waiting on a reconcile to raise to: the job ends
            # with the reason, rather than being retried forever.
            results.write_result(
                job_id,
                start_failure(self._now_utc(), f"Could not start: {exc}"),
            )

    def _check_unit(
        self,
        detail: FeatureDetail,
        scenario: str,
        release: str,
        machine_type: str,
    ) -> None:
        feature = detail.path
        match = match_unit(detail, scenario, release, machine_type)
        if match == UnitMatch.FOUND:
            return
        unit = f"{scenario!r} on {release} {machine_type}"
        refusals = {
            UnitMatch.NO_SCENARIO: (
                f"No scenario named {scenario!r} in {feature}. "
                "scenario must be a scenario's exact name, as "
                "describe_feature lists it."
            ),
            UnitMatch.NOT_ON_COMBO: (
                f"{feature} does not run {unit}. describe_feature "
                "lists the releases and machine types each scenario covers."
            ),
            UnitMatch.AMBIGUOUS: (
                f"More than one scenario in {feature} runs {unit}, so "
                "a job cannot name exactly one. Rename one of them."
            ),
        }
        raise JobServiceError(refusals[match])

    def kill_job(self, job_id: str) -> KillJobResponse:
        """Stop a queued or running job, from any process.

        A queued job is recorded as killed before it starts. A running
        job's process asks its command to stop and waits for the framework's
        cleanup, so the job ends later and records itself killed. Either way
        it is interrupted.
        """
        results = self._known(job_id)
        if self._state(job_id, results) == JobState.QUEUED:
            with self._reconcile_lock.hold():
                if self._state(job_id, results) == JobState.QUEUED:
                    results.write_result(
                        job_id,
                        killed_result(
                            self._now_utc(), reason="killed before it started"
                        ),
                    )
                    return KillJobResponse(
                        job_id=job_id,
                        killed=True,
                        message="Killed before it started.",
                    )
        state = self._state(job_id, results)
        if state == JobState.FINISHED:
            message = "Job had already finished."
        elif state == JobState.INTERRUPTED:
            message = "Job had already been interrupted."
        elif state == JobState.UNREADABLE:
            # Only an ended job has a result to be unreadable.
            message = "Job had already ended; its result cannot be read."
        elif self._launcher.kill(job_id):
            return KillJobResponse(
                job_id=job_id, killed=True, message="Kill sent."
            )
        else:
            message = "Job's process could not be reached."
        return KillJobResponse(job_id=job_id, killed=False, message=message)

    def job_status(
        self, job_id: str, full: bool = False
    ) -> JobRow | FullJobRow:
        """A job's row, read now, without waiting."""
        results = self._known(job_id)
        return job_row(
            self._job_files(job_id, results, self._queued(results)), full
        )

    def wait_for_jobs(
        self,
        job_ids: Sequence[str],
        until: WaitUntil = WaitUntil.ALL,
        max_wait_seconds: int = DEFAULT_WAIT_TIMEOUT_SECONDS,
        poll_interval_seconds: float = DEFAULT_WAIT_POLL_INTERVAL_SECONDS,
        full: bool = False,
    ) -> WaitForJobsResponse:
        """Wait until any or all of the jobs have ended, and return each
        one's row, in the order given. A job that had already ended counts.
        Jobs still queued or running when the wait runs out are returned as
        they stand, with ``timed_out`` set. An unknown job refuses the
        whole call before any wait."""
        ids = list(dict.fromkeys(job_ids))
        _refuse_a_bad_job_list("job_ids", len(ids))
        if max_wait_seconds <= 0:
            raise JobServiceError("max_wait_seconds must be greater than 0")
        if poll_interval_seconds <= 0:
            raise JobServiceError(
                "poll_interval_seconds must be greater than 0"
            )
        for job_id in ids:
            self._known(job_id)

        deadline = self._monotonic() + max_wait_seconds
        done = all if until == WaitUntil.ALL else any

        while True:
            rows = [self.job_status(job_id, full) for job_id in ids]
            if done(row.state not in ACTIVE_STATES for row in rows):
                return WaitForJobsResponse(jobs=rows)

            if self._monotonic() >= deadline:
                return WaitForJobsResponse(jobs=rows, timed_out=True)

            self._sleep(poll_interval_seconds)

    def job_logs(
        self,
        job_id: str,
        lines: int = DEFAULT_LOG_LINES,
        *,
        pattern: str = "",
        context: int = DEFAULT_LOG_CONTEXT,
        start: int = 0,
    ) -> LogsResponse:
        if lines <= 0:
            raise JobServiceError(
                f"lines must be a positive integer, got {lines}"
            )
        if context < 0 or start < 0:
            raise JobServiceError(
                "context and start must not be negative, got {} and {}".format(
                    context, start
                )
            )
        lines_clamped = lines > MAX_LOG_LINES
        lines = min(lines, MAX_LOG_LINES)
        context = min(context, MAX_LOG_CONTEXT)

        results = self._known(job_id)
        if not results.exists(job_id).stdout_log:
            raise JobServiceError(f"No log file exists for job_id: {job_id}")

        log_lines = results.read_log_lines(job_id)
        try:
            selection = select_log_lines(
                log_lines,
                pattern=pattern,
                context=context,
                start=start,
                limit=lines,
            )
        except ValueError as exc:
            raise JobServiceError(str(exc)) from exc
        return LogsResponse(
            job_id=job_id,
            total_lines=len(log_lines),
            first_line=selection.first_line,
            last_line=selection.last_line,
            matches=selection.matches,
            truncated=selection.truncated,
            lines_clamped=lines_clamped,
            text=selection.text,
        )

    def job_errors(self, job_id: str) -> ErrorsResponse:
        results = self._known(job_id)
        if not results.exists(job_id).stdout_log:
            raise JobServiceError(f"No log file exists for job_id: {job_id}")

        digest = self._framework.digest_log(results.read_log_lines(job_id))
        return ErrorsResponse(
            job_id=job_id,
            total_lines=digest.total_lines,
            finished=digest.finished,
            errors=[
                LogRegionView(
                    kind=region.kind,
                    first_line=region.first_line,
                    last_line=region.last_line,
                    step=(
                        StepView(line=region.step.line, text=region.step.text)
                        if region.step
                        else None
                    ),
                    exception=region.exception,
                    text=region.text,
                )
                for region in digest.errors
            ],
            errors_total=digest.errors_total,
            summary=(
                LogSummaryView(
                    first_line=digest.summary.first_line,
                    last_line=digest.summary.last_line,
                    text=digest.summary.text,
                )
                if digest.summary
                else None
            ),
            tail=digest.tail,
        )

    def list_jobs(
        self,
        job_ids: list[str] | None = None,
        feature: str = "",
        scenario: str = "",
        release: str = "",
        machine_type: str = "",
        state: str = "",
        limit: int = DEFAULT_JOB_LIST_LIMIT,
        full: bool = False,
    ) -> ListJobsResponse:
        """Every job the filters match, read off disk: queued and running
        jobs first, then ended ones, each group most recently queued
        first. ``limit`` caps the whole list."""
        state_filter: JobState | None = None
        if state:
            try:
                state_filter = JobState(state)
            except ValueError:
                allowed = ", ".join(s.value for s in JobState)
                raise JobServiceError(
                    f"Invalid state filter: {state}. "
                    f"Allowed values: {allowed}"
                ) from None
        if limit <= 0:
            raise JobServiceError(
                f"limit must be a positive integer, got {limit}"
            )
        limit_clamped = limit > MAX_JOB_LIST_LIMIT
        limit = min(limit, MAX_JOB_LIST_LIMIT)
        normalized_feature = (
            normalize_feature_arg(feature) if feature else None
        )

        results = self._results.bind(self._jobs_dir())
        requests: dict[str, JobRequest] = {}
        # Listed, but matched only by id: what they ran cannot be read.
        unreadable: set[str] = set()
        for job_id in results.list_job_ids():
            try:
                request = results.read_request(job_id)
            except UnreadableJobFileError:
                unreadable.add(job_id)
                continue
            if request is not None:
                requests[job_id] = request
        for job_id in job_ids or []:
            if job_id not in requests and job_id not in unreadable:
                raise UnknownJobError(job_id)
        given = {
            CatalogFilter.FEATURE: normalized_feature,
            CatalogFilter.SCENARIO: scenario or None,
            CatalogFilter.RELEASE: release or None,
            CatalogFilter.MACHINE_TYPE: machine_type or None,
        }
        if any(value is not None for value in given.values()):
            catalog = self._checkout_catalog()
            if normalized_feature not in {
                r.feature for r in requests.values()
            }:
                _refuse_unreadable(normalized_feature, catalog)
            _refuse_unknown(
                given, self._result_filter_values(catalog, requests)
            )

        queued = self._queued(results)
        matched = []
        for job_id in sorted(requests.keys() | unreadable):
            if not job_matches_result_filters(
                requests.get(job_id, JobRequest()),
                job_id=job_id,
                job_ids=set(job_ids) if job_ids else None,
                feature=normalized_feature,
                scenario=scenario or None,
                release=release or None,
                machine_type=machine_type or None,
            ):
                continue
            files = self._job_files(job_id, results, queued)
            if state_filter is None or files.state == state_filter:
                matched.append(files)

        matched.sort(key=lambda files: files.request.queued_at, reverse=True)
        matched.sort(key=lambda files: files.state not in ACTIVE_STATES)
        return ListJobsResponse(
            jobs=[job_row(files, full) for files in matched[:limit]],
            pools=self.pool_usage(),
            total=len(matched),
            truncated=len(matched) > limit,
            limit_clamped=limit_clamped,
        )

    def _checkout_catalog(self) -> Catalog:
        """The catalog of the server's own checkout."""
        try:
            repo_root = self._workspace.resolve_repo_root(None)
        except ValueError as exc:
            raise JobServiceError(str(exc)) from exc
        return self._framework.catalog(repo_root)

    def _result_filter_values(
        self, checkout: Catalog, requests: dict[str, JobRequest]
    ) -> FilterValues:
        """What a list_jobs filter may name: anything the checkout's
        catalog has, or any job ran, for a job run from another checkout."""
        catalog = filter_values(checkout.features)
        ran = {
            CatalogFilter.FEATURE: {r.feature for r in requests.values()},
            CatalogFilter.SCENARIO: {r.scenario for r in requests.values()},
            CatalogFilter.RELEASE: {r.release for r in requests.values()},
            CatalogFilter.MACHINE_TYPE: {
                r.machine_type for r in requests.values()
            },
        }
        return {
            name: values | ran.get(name, set())
            for name, values in catalog.items()
        }

    def _job_files(
        self,
        job_id: str,
        results: JobResultStore,
        queued: list[QueuedJob],
    ) -> JobFiles:
        errors: list[str] = []

        def read(reader: Callable[[str], ModelT | None]) -> ModelT | None:
            try:
                return reader(job_id)
            except UnreadableJobFileError as error:
                errors.append(error.error)
                return None

        request = read(results.read_request)
        record = read(results.read_record)
        result = read(results.read_result)
        state = self._state(job_id, results, result, bool(errors))
        return JobFiles(
            job_id=job_id,
            state=state,
            request=request or JobRequest(),
            record=record,
            result=result,
            queue_position=(
                queue_position(job_id, queued)
                if state == JobState.QUEUED
                else None
            ),
            error="; ".join(errors),
        )

    def _known(self, job_id: str) -> JobResultStore:
        """The store holding ``job_id``, which must have been queued."""
        results = self._results.bind(self._jobs_dir())
        if not results.exists(job_id).request:
            raise UnknownJobError(job_id)
        return results

    def _state(
        self,
        job_id: str,
        results: JobResultStore,
        result: JobResult | None = None,
        unreadable: bool = False,
    ) -> JobState:
        """The job's state, from ``result`` when given; ``unreadable`` says
        some of its files could not be read."""
        if result is None and not unreadable:
            try:
                result = results.read_result(job_id)
            except UnreadableJobFileError:
                unreadable = True
        launched = results.exists(job_id).record
        return job_state(
            result=result,
            launched=launched,
            lock_held=(
                result is None
                and launched
                and not unreadable
                and self._launcher.is_running(job_id)
            ),
            unreadable=unreadable,
        )

    def _read_config(self) -> CheckoutConfig:
        try:
            return self._config.read()
        except ValueError as exc:
            raise JobServiceError(str(exc)) from exc

    def read_config(self) -> CheckoutConfig:
        """The checkout's config, secrets included: for front-ends to
        show, never to return whole."""
        return self._read_config()

    def pool_usage(self) -> list[PoolUsage]:
        max_jobs = self._read_config().max_jobs
        return [
            PoolUsage(
                pool=pool.value,
                max_jobs=max_jobs.get(pool, 0),
                busy=self._lanes.busy(pool),
            )
            for pool in Pool
        ]

    def show_config(self) -> ConfigResponse:
        return ConfigResponse(
            checkout=self._workspace.repo_state(
                self._workspace.resolve_repo_root(None)
            ),
            state_dir=str(self._workspace.resolve_state_dir()),
            pools=self.pool_usage(),
            behave=shown_options(self._read_config().behave),
        )

    def set_config(self, key: str, value: str | None) -> ConfigResponse:
        """Set ``key`` to ``value``, or unset it when ``value`` is None.

        Keys are ``max_jobs.<pool>`` and ``behave.<option>``. Unsetting
        max jobs returns the pool to its default. The change applies to
        every job that starts after it.
        """
        section, _, name = key.partition(".")
        config = self._read_config()
        if section == "max_jobs":
            try:
                pool = Pool(name)
            except ValueError:
                raise JobServiceError(
                    f"Unknown pool in {key}. Pools: "
                    + ", ".join(p.value for p in Pool)
                ) from None
            max_jobs = dict(config.max_jobs)
            if value is None:
                max_jobs[pool] = DEFAULT_MAX_JOBS[pool]
            else:
                try:
                    count: object = int(value)
                except ValueError:
                    count = value
                error = max_jobs_error(pool, count)
                if error:
                    raise JobServiceError(error)
                max_jobs[pool] = int(value)
            config = CheckoutConfig(max_jobs=max_jobs, behave=config.behave)
        elif section == "behave":
            error = behave_option_error(name)
            if error:
                raise JobServiceError(error)
            behave = dict(config.behave)
            if value is None:
                behave.pop(name, None)
            else:
                behave[name] = value
            config = CheckoutConfig(max_jobs=config.max_jobs, behave=behave)
        else:
            raise JobServiceError(
                f"Unknown config key {key!r}: use max_jobs.<pool> or "
                "behave.<option>."
            )
        self._config.write(config)
        return self.show_config()

    def _jobs_dir(self) -> Path:
        try:
            return self._workspace.resolve_jobs_dir()
        except ValueError as exc:
            raise JobServiceError(str(exc)) from exc

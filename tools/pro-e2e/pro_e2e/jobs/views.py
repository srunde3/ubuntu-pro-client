"""The catalog's types and a job's files as the DTOs the job service
returns."""

from typing import Any, NamedTuple

from pro_e2e.jobs.domain import catalog
from pro_e2e.jobs.domain.jobs import interruption
from pro_e2e.jobs.messages import (
    Combo,
    Dimensions,
    DimensionValue,
    ExamplesRow,
    FailureSummary,
    FeatureCatalogEntry,
    FullJobRow,
    FullScenarioMatch,
    FullScenarioSummary,
    InstanceStatus,
    InstanceSummary,
    JobRecord,
    JobRequest,
    JobResult,
    JobRow,
    JobState,
    ScenarioMatch,
    ScenarioSummary,
    UnreadableFeature,
)


def to_combo(combo: catalog.Combo) -> Combo:
    return Combo(release=combo.release, machine_type=combo.machine_type)


def to_examples_row(row: catalog.ExamplesRow) -> ExamplesRow:
    return ExamplesRow(
        line=row.line, combo=to_combo(row.combo), cells=list(row.cells)
    )


def to_scenario_summary(
    scenario: catalog.ScenarioSummary, full: bool
) -> ScenarioSummary | FullScenarioSummary:
    """A scenario as ``describe_feature`` shows it; ``full`` adds its
    Examples rows."""
    brief = ScenarioSummary(
        name=scenario.name,
        line=scenario.line,
        type=scenario.type,
        tags=list(scenario.tags),
        requires_config=list(scenario.requires_config),
        combos=[to_combo(combo) for combo in scenario.combos],
    )
    if not full:
        return brief
    return FullScenarioSummary(
        **brief.model_dump(),
        example_columns=list(scenario.example_columns),
        examples=[to_examples_row(row) for row in scenario.examples],
    )


def to_scenario_match(
    feature: str,
    scenario: catalog.ScenarioSummary,
    combos: list[catalog.Combo],
    full: bool,
) -> ScenarioMatch | FullScenarioMatch:
    """A scenario as ``find_scenarios`` shows it, with how many of its
    combos match; ``full`` lists them."""
    brief = ScenarioMatch(
        feature=feature,
        name=scenario.name,
        line=scenario.line,
        type=scenario.type,
        tags=list(scenario.tags),
        requires_config=list(scenario.requires_config),
        combo_count=len(combos),
    )
    if not full:
        return brief
    return FullScenarioMatch(
        **brief.model_dump(), combos=[to_combo(combo) for combo in combos]
    )


def to_catalog_entry(
    entry: catalog.FeatureCatalogEntry,
) -> FeatureCatalogEntry:
    return FeatureCatalogEntry(
        path=entry.path,
        title=entry.title,
        scenario_count=entry.scenario_count,
        requires_config=list(entry.requires_config),
    )


def to_dimensions(dimensions: catalog.Dimensions) -> Dimensions:
    return Dimensions(
        releases=[
            DimensionValue(
                name=value.name, scenario_count=value.scenario_count
            )
            for value in dimensions.releases
        ],
        machine_types=[
            DimensionValue(
                name=value.name, scenario_count=value.scenario_count
            )
            for value in dimensions.machine_types
        ],
    )


def to_unreadable(feature: catalog.UnreadableFeature) -> UnreadableFeature:
    return UnreadableFeature(path=feature.path, error=feature.error)


class JobFiles(NamedTuple):
    """What a job's files say: its request, its launch record (None before
    it launched), its result (None before it ended), and the state read off
    them and its lock. ``queue_position`` is set while it is queued.
    ``error`` says which files cannot be read, and why; those read as
    absent."""

    job_id: str
    state: JobState
    request: JobRequest
    record: JobRecord | None
    result: JobResult | None
    queue_position: int | None
    error: str = ""


def job_row(files: JobFiles, full: bool) -> JobRow | FullJobRow:
    """One job as a listing shows it, briefly or in full."""
    request, record, result = files.request, files.record, files.result
    fields: dict[str, Any] = dict(
        job_id=files.job_id,
        state=files.state,
        interruption=(
            interruption(result)
            if files.state == JobState.INTERRUPTED
            else None
        ),
        error=files.error,
        feature=request.feature,
        scenario=request.scenario,
        release=request.release,
        machine_type=request.machine_type,
        outcome=result.outcome if result is not None else None,
        reason=result.reason if result is not None else "",
        campaign_id=request.campaign_id,
        queue_position=files.queue_position,
        finished_at=result.finished_at if result is not None else None,
    )
    if full:
        return FullJobRow(
            **fields,
            instances=list(result.instances) if result is not None else [],
            failures=list(result.failures) if result is not None else [],
            returncode=result.returncode if result is not None else None,
            queued_at=request.queued_at,
            started_at=record.started_at if record is not None else None,
            install_from=request.install_from,
            repo=record.repo if record is not None else None,
            config=dict(record.config) if record is not None else {},
        )
    return JobRow(
        **fields,
        instances=[
            InstanceSummary(
                id=instance.id, status=instance.status, reason=instance.reason
            )
            for instance in (result.instances if result is not None else [])
            if instance.status != InstanceStatus.PASSED
        ],
        failures=[
            FailureSummary(
                instance=failure.instance,
                step=failure.step,
                status=failure.status,
                message=failure.message,
                truncated=failure.truncated,
            )
            for failure in (result.failures if result is not None else [])
        ],
    )


def marked_message(message: str, job_id: str, errors_command: str) -> str:
    """A cut message as a reader sees it: it ends by naming the command
    that shows the rest."""
    return "{}… [truncated: {} {} shows the rest]".format(
        message, errors_command, job_id
    )


def capped_row(
    row: JobRow | FullJobRow, chars: int, errors_command: str
) -> JobRow | FullJobRow:
    """The row with each failure's message cut to at most ``chars``; a cut
    message is marked ``truncated`` and names ``errors_command``."""
    failures = [
        (
            failure.model_copy(
                update=dict(
                    message=marked_message(
                        failure.message[:chars], row.job_id, errors_command
                    ),
                    truncated=True,
                )
            )
            if len(failure.message) > chars
            else failure
        )
        for failure in row.failures
    ]
    return row.model_copy(update=dict(failures=failures))

"""The catalog's types and a job's files as the DTOs the job service
returns."""

from typing import Any, NamedTuple

from pro_e2e.jobs.domain import catalog
from pro_e2e.jobs.domain.jobs import interruption
from pro_e2e.jobs.messages import (
    Combo,
    Dimensions,
    DimensionValue,
    ExamplesBlock,
    FailureSummary,
    FeatureCatalogEntry,
    FullJobRow,
    InstanceStatus,
    InstanceSummary,
    JobRecord,
    JobRequest,
    JobResult,
    JobRow,
    JobState,
    ScenarioSummary,
    UnreadableFeature,
)


def to_combo(combo: catalog.Combo) -> Combo:
    return Combo(release=combo.release, machine_type=combo.machine_type)


def to_examples_block(block: catalog.ExamplesBlock) -> ExamplesBlock:
    return ExamplesBlock(
        name=block.name,
        tags=list(block.tags),
        combos=[to_combo(combo) for combo in block.combos],
    )


def to_scenario_summary(
    scenario: catalog.ScenarioSummary,
) -> ScenarioSummary:
    return ScenarioSummary(
        name=scenario.name,
        type=scenario.type,
        tags=list(scenario.tags),
        requires_config=list(scenario.requires_config),
        example_columns=list(scenario.example_columns),
        combos=[to_combo(combo) for combo in scenario.combos],
        examples=[to_examples_block(block) for block in scenario.examples],
    )


def to_catalog_entry(
    entry: catalog.FeatureCatalogEntry,
) -> FeatureCatalogEntry:
    return FeatureCatalogEntry(
        path=entry.path,
        title=entry.title,
        scenario_count=entry.scenario_count,
        requires_config=list(entry.requires_config),
        releases=list(entry.releases),
        machine_types=list(entry.machine_types),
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
    them and its lock. ``queue_position`` is set while it is queued."""

    job_id: str
    state: JobState
    request: JobRequest
    record: JobRecord | None
    result: JobResult | None
    queue_position: int | None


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
                message_omitted=failure.message_omitted,
            )
            for failure in (result.failures if result is not None else [])
        ],
    )

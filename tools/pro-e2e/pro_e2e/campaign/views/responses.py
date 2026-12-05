"""Build the response DTOs from campaign records.

Shared by the service and the runner so that one campaign fact has one
outward shape.
"""

from __future__ import annotations

from typing import Mapping, Sequence

from pro_e2e.campaign.domain.records import (
    CampaignRecord,
    FinishedRecord,
    Record,
    UnitHistory,
    max_jobs_as_dict,
    scope_size,
    shown_message,
)
from pro_e2e.campaign.domain.state import (
    campaign_state,
    count_states,
    group_by_scenario,
    in_flight,
    in_flight_by_pool,
    intent,
    progress,
    reduce_units,
)
from pro_e2e.campaign.messages import (
    AttemptView,
    CampaignListing,
    CampaignScope,
    CampaignSummary,
    Decided,
    DecidedProblemUnit,
    DecidedUnitView,
    ProblemUnit,
    RepoState,
    ScenarioProblems,
    ScopeSize,
    StateCounts,
    UnitHistoryView,
    UnitView,
)


def header_of(records: Sequence[Record]) -> CampaignRecord | None:
    for record in records:
        if isinstance(record, CampaignRecord):
            return record
    return None


def unit_view(status: UnitHistory) -> UnitView:
    return UnitView(
        feature=status.unit.feature,
        scenario=status.unit.scenario,
        release=status.unit.release,
        machine_type=status.unit.machine_type,
        state=status.state,
        job_id=status.job_id,
        attempt_count=len(status.attempts),
    )


def unit_history_view(status: UnitHistory) -> UnitHistoryView:
    return UnitHistoryView(
        **unit_view(status).model_dump(),
        attempts=[
            AttemptView(**attempt.as_dict()) for attempt in status.attempts
        ],
    )


def campaign_scope(records: Sequence[Record]) -> CampaignScope:
    header = header_of(records) or CampaignRecord()
    return CampaignScope(**header.scope.as_dict())


def campaign_repo(records: Sequence[Record]) -> RepoState:
    header = header_of(records) or CampaignRecord()
    return RepoState(**header.repo.as_dict())


def decided(
    record: FinishedRecord | None,
    errors_command: str,
    message_chars: int | None = None,
) -> Decided:
    """What decided a problem unit: its job's first failing step, or the
    reason the job gave, or a skipped instance's reason. ``message_chars``
    cuts the step's message further."""
    if record is None:
        return Decided()
    if record.failures:
        failure = record.failures[0]
        if message_chars is not None:
            failure = failure.cut(message_chars)
        return Decided(
            step=failure.step,
            message=shown_message(
                failure.message,
                failure.truncated,
                record.job_id,
                errors_command,
            ),
            truncated=failure.truncated,
        )
    reasons = [i.reason for i in record.instances if i.reason]
    return Decided(reason=record.reason or (reasons[0] if reasons else ""))


def problem_view(
    status: UnitHistory,
    decided_by: Mapping[str, FinishedRecord] | None,
    errors_command: str,
    message_chars: int | None = None,
) -> UnitView | DecidedUnitView:
    """A problem unit, with what decided it when ``decided_by`` is given."""
    view = unit_view(status)
    if decided_by is None:
        return view
    return DecidedUnitView(
        **view.model_dump(),
        **decided(
            decided_by.get(status.job_id or ""), errors_command, message_chars
        ).model_dump(),
    )


def campaign_summary(
    campaign_id: str,
    records: Sequence[Record],
    counted: Sequence[UnitHistory] | None = None,
) -> CampaignSummary:
    """The campaign's summary; ``counted`` narrows the counts to a selection.

    The state, intent, progress and ``in_flight`` are facts about the
    whole campaign and never narrow.
    """
    statuses = reduce_units(records)
    busy = in_flight(statuses)
    wanted = intent(records)
    left = progress(statuses)
    return CampaignSummary(
        campaign_id=campaign_id,
        state=campaign_state(wanted, left, bool(busy)),
        intent=wanted,
        progress=left,
        in_flight=len(busy),
        counts=StateCounts(
            **count_states(statuses if counted is None else counted)
        ),
    )


def in_flight_view(records: Sequence[Record]) -> dict[str, int]:
    """Jobs in flight for each pool the campaign has max jobs in."""
    header = header_of(records) or CampaignRecord()
    busy = in_flight_by_pool(reduce_units(records))
    return {pool.value: busy.get(pool, 0) for pool in header.max_jobs}


def campaign_listing(
    campaign_id: str,
    records: Sequence[Record],
    counted: Sequence[UnitHistory] | None = None,
) -> CampaignListing:
    """The campaign's listing; ``counted`` narrows the counts, as
    :func:`campaign_summary`'s does."""
    header = header_of(records) or CampaignRecord()
    return CampaignListing(
        **campaign_summary(campaign_id, records, counted).model_dump(),
        created_at=header.at,
        install_from=header.install_from,
        max_jobs=max_jobs_as_dict(header.max_jobs),
        total_units=len(reduce_units(records)),
        scope_size=ScopeSize(**scope_size(header.scope.as_dict())),
    )


def scenario_problems(
    statuses: Sequence[UnitHistory],
    decided_by: Mapping[str, FinishedRecord] | None,
    errors_command: str,
    message_chars: int | None = None,
) -> list[ScenarioProblems]:
    """Problem units grouped by scenario, each with what decided it when
    ``decided_by`` is given."""
    rows = []
    for (feature, scenario), units in group_by_scenario(statuses):
        row = ScenarioProblems(feature=feature, scenario=scenario)
        for status in units:
            unit = ProblemUnit(
                release=status.unit.release,
                machine_type=status.unit.machine_type,
                job_id=status.job_id,
                attempt_count=len(status.attempts),
            )
            getattr(row, str(status.state)).append(
                unit
                if decided_by is None
                else DecidedProblemUnit(
                    **unit.model_dump(),
                    **decided(
                        decided_by.get(status.job_id or ""),
                        errors_command,
                        message_chars,
                    ).model_dump(),
                )
            )
        rows.append(row)
    return rows

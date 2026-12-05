"""What a campaign announces, and how a subscriber selects it."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Sequence

from pro_e2e.campaign.domain.records import (
    CampaignError,
    CampaignState,
    Outcome,
    StringEnum,
    cut_message,
    scope_size,
    shown_message,
)


class EventFamily(StringEnum):
    """The groups a subscriber can ask for wholesale, as ``unit.*``."""

    CAMPAIGN = "campaign"
    JOB = "job"
    UNIT = "unit"
    ANOMALY = "anomaly"


class EventKind(StringEnum):
    """What a campaign announces.

    New kinds are additive: a subscriber that does not recognise one ignores
    it, and one asking for a family gets it without asking again.
    """

    # One kind per named campaign state, announced when the state changes.
    CAMPAIGN_CREATED = "campaign.created"
    CAMPAIGN_RUNNING = "campaign.running"
    CAMPAIGN_FINISHING = "campaign.finishing"
    CAMPAIGN_COMPLETE = "campaign.complete"
    CAMPAIGN_PAUSING = "campaign.pausing"
    CAMPAIGN_PAUSED = "campaign.paused"
    JOB_STARTED = "job.started"
    JOB_OVERDUE = "job.overdue"
    UNIT_PASSED = "unit.passed"
    UNIT_FAILED = "unit.failed"
    UNIT_SKIPPED = "unit.skipped"
    UNIT_ERRORED = "unit.errored"
    UNIT_INTERRUPTED = "unit.interrupted"
    UNIT_RETRIED = "unit.retried"
    ANOMALY_REPEATED_SCENARIO_FAILURE = "anomaly.repeated_scenario_failure"
    ANOMALY_REPEATED_SKIPS = "anomaly.repeated_skips"
    ANOMALY_STARVED = "anomaly.starved"

    @property
    def family(self) -> EventFamily:
        return EventFamily(self.value.split(".", 1)[0])


EVENT_KINDS = tuple(kind.value for kind in EventKind)


EVENT_FAMILIES = tuple(family.value for family in EventFamily)


# Subscription presets. ``actionable`` is what a watcher has to react to:
# every non-passing outcome, every derived signal, and the campaign's own
# transitions. Passes, lane openings and the watcher's own retries are left
# out; the counts on every response carry progress.
EVERYTHING_PRESET = "*"


ACTIONABLE_PRESET = "actionable"


ACTIONABLE_KINDS = (
    EventKind.UNIT_FAILED.value,
    EventKind.UNIT_ERRORED.value,
    EventKind.UNIT_SKIPPED.value,
    EventKind.UNIT_INTERRUPTED.value,
    EventFamily.ANOMALY.value + ".*",
    EventKind.JOB_OVERDUE.value,
    EventFamily.CAMPAIGN.value + ".*",
)


EVENT_PRESETS = (EVERYTHING_PRESET, ACTIONABLE_PRESET)


# Which unit event an outcome produces.
_UNIT_EVENT_FOR_OUTCOME = {
    Outcome.PASSED: EventKind.UNIT_PASSED,
    Outcome.FAILED: EventKind.UNIT_FAILED,
    Outcome.SKIPPED: EventKind.UNIT_SKIPPED,
    Outcome.ERROR: EventKind.UNIT_ERRORED,
}


# Which campaign event announces arriving in a state.
STATE_EVENT = {
    CampaignState.CREATED: EventKind.CAMPAIGN_CREATED,
    CampaignState.RUNNING: EventKind.CAMPAIGN_RUNNING,
    CampaignState.FINISHING: EventKind.CAMPAIGN_FINISHING,
    CampaignState.COMPLETE: EventKind.CAMPAIGN_COMPLETE,
    CampaignState.PAUSING: EventKind.CAMPAIGN_PAUSING,
    CampaignState.PAUSED: EventKind.CAMPAIGN_PAUSED,
}


@dataclass(frozen=True)
class Event:
    """A numbered event. ``seq`` is monotonic within one campaign."""

    seq: int
    kind: str
    at: str
    campaign_id: str
    data: dict[str, Any] = field(default_factory=dict)

    def as_dict(self) -> dict[str, Any]:
        return {
            "seq": self.seq,
            "kind": self.kind,
            "at": self.at,
            "campaign_id": self.campaign_id,
            "data": dict(self.data),
        }


def expand_event_kinds(kinds: Sequence[str]) -> tuple[str, ...]:
    """Return the subscription patterns, rejecting ones that match nothing.

    Each entry is an exact kind, a family (``unit.*``), or a preset:
    ``actionable`` expands to :data:`ACTIONABLE_KINDS` and ``*`` to no
    pattern at all, which is everything. A typo would otherwise look like a
    campaign that never emits anything, which is the most confusing failure
    available here.
    """
    patterns: list[str] = []
    for pattern in kinds:
        if pattern == EVERYTHING_PRESET:
            return ()
        if pattern == ACTIONABLE_PRESET:
            patterns.extend(ACTIONABLE_KINDS)
        elif pattern.endswith(".*"):
            if pattern[:-2] not in EVENT_FAMILIES:
                raise CampaignError(
                    "unknown event family {!r}; known families: {}".format(
                        pattern[:-2], ", ".join(EVENT_FAMILIES)
                    )
                )
            patterns.append(pattern)
        elif pattern in EVENT_KINDS:
            patterns.append(pattern)
        else:
            raise CampaignError(
                "unknown event kind {!r}; known kinds: {}; presets: {}".format(
                    pattern, ", ".join(EVENT_KINDS), ", ".join(EVENT_PRESETS)
                )
            )
    return tuple(patterns)


def event_matches(kind: str, patterns: Sequence[str]) -> bool:
    """Whether ``kind`` is wanted. No patterns means everything is."""
    if not patterns:
        return True
    for pattern in patterns:
        if pattern.endswith(".*"):
            if kind.startswith(pattern[:-1]):
                return True
        elif kind == pattern:
            return True
    return False


def unit_event_kind(outcome: str) -> str:
    """The event kind an outcome produces."""
    return _UNIT_EVENT_FOR_OUTCOME.get(
        Outcome(outcome), EventKind.UNIT_ERRORED
    )


def shown_event_data(
    kind: str,
    data: dict[str, Any],
    full: bool,
    errors_command: str,
    message_chars: int | None = None,
) -> dict[str, Any]:
    """An event body as a reader sees it.

    Brief, ``campaign.created`` gives the scope's size, not the scope, and
    each failure has no traceback. ``message_chars`` cuts each failure's
    message further. Either way a cut message is marked ``truncated`` and
    ends by naming ``errors_command``, which shows the rest.
    """
    shown = dict(data)
    if kind == EventKind.CAMPAIGN_CREATED and not full:
        shown["scope_size"] = scope_size(shown.pop("scope"))
    failures = shown.get("failures")
    if isinstance(failures, list):
        job_id = str(shown.get("job_id", ""))
        shown["failures"] = [
            _shown(failure, full, job_id, errors_command, message_chars)
            for failure in failures
        ]
    return shown


def _shown(
    failure: dict[str, Any],
    full: bool,
    job_id: str,
    errors_command: str,
    message_chars: int | None,
) -> dict[str, Any]:
    message, truncated = failure["message"], failure["truncated"]
    if message_chars is not None:
        message, truncated = cut_message(message, truncated, message_chars)
    shown = {
        **failure,
        "message": shown_message(message, truncated, job_id, errors_command),
        "truncated": truncated,
    }
    if not full:
        shown.pop("traceback")
    return shown

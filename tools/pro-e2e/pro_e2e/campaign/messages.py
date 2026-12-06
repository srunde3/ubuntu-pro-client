"""Typed request/response DTOs for the campaign tools and commands."""

from pydantic import BaseModel

# A full campaign is over a thousand units, so status reports counts plus
# the units that need attention. The whole list is opt-in and capped.
DEFAULT_UNITS_LIMIT = 200
MAX_UNITS_LIMIT = 2000
DEFAULT_EVENTS_LIMIT = 100
MAX_EVENTS_LIMIT = 1000
DEFAULT_PROBLEMS_LIMIT = 50


class UnitView(BaseModel):
    """One planned unit and its current state."""

    feature: str = ""
    scenario: str = ""
    release: str = ""
    machine_type: str = ""
    state: str = ""
    job_id: str | None = None
    attempt_count: int = 0


class ProblemUnit(BaseModel):
    """A problem unit under its scenario: the combo, and where to look."""

    release: str = ""
    machine_type: str = ""
    job_id: str | None = None
    attempt_count: int = 0


class Decided(BaseModel):
    """What decided a problem unit: its deciding job's first failing step
    and that step's message, or, with no failing step, the reason the job
    gave. A cut message is marked ``truncated`` and ends by naming the
    command that shows the rest."""

    step: str = ""
    message: str = ""
    truncated: bool = False
    reason: str = ""


class DecidedProblemUnit(ProblemUnit, Decided):
    """A problem unit under its scenario, with what decided it."""


class DecidedUnitView(UnitView, Decided):
    """A problem unit, with what decided it."""


class ScenarioProblems(BaseModel):
    """One scenario's problem units, bucketed by state.

    Units are ``{release, machine_type}`` combos, the catalog's own object,
    so "failed on every release" reads off one row.
    """

    feature: str = ""
    scenario: str = ""
    failed: list[ProblemUnit | DecidedProblemUnit] = []
    skipped: list[ProblemUnit | DecidedProblemUnit] = []
    error: list[ProblemUnit | DecidedProblemUnit] = []


class StateCounts(BaseModel):
    """How many units sit in each state."""

    unattempted: int = 0
    in_flight: int = 0
    passed: int = 0
    failed: int = 0
    skipped: int = 0
    error: int = 0


class RepoState(BaseModel):
    """Checkout a campaign was built from.

    ``commit``/``branch`` are None when the root isn't a git checkout;
    ``dirty`` is None whenever ``commit`` is.
    """

    root: str = ""
    commit: str | None = None
    branch: str | None = None
    dirty: bool | None = None


class CampaignScope(BaseModel):
    """Filters the campaign was created from. Empty means unrestricted."""

    features: list[str] = []
    scenarios: list[str] = []
    releases: list[str] = []
    machine_types: list[str] = []


class CampaignSummary(BaseModel):
    """Where a campaign stands now.

    ``state`` names the pair of ``intent`` (what the caller asked for) and
    ``progress`` (how much work is left). Every response that changes or
    follows a campaign carries this and no more; the scope and checkout are
    one full ``campaign_status`` away.
    """

    campaign_id: str = ""
    state: str = ""
    intent: str = ""
    progress: str = ""
    in_flight: int = 0
    counts: StateCounts = StateCounts()


class ScopeSize(BaseModel):
    """How many values each scope filter names. Zero means unrestricted."""

    features: int = 0
    scenarios: int = 0
    releases: int = 0
    machine_types: int = 0


class CampaignListing(CampaignSummary):
    """One row of ``list_campaigns``: enough to tell campaigns apart."""

    created_at: str = ""
    install_from: str = ""
    max_jobs: dict[str, int] = {}
    total_units: int = 0
    scope_size: ScopeSize = ScopeSize()


class UnreadableCampaign(BaseModel):
    """A ``list_campaigns`` row for a campaign whose files cannot be read:
    ``state`` is ``unreadable``, and ``error`` says which file and why."""

    campaign_id: str = ""
    state: str = ""
    error: str = ""


class ListCampaignsResponse(BaseModel):
    """Every stored campaign, oldest id first."""

    campaigns: list[CampaignListing | UnreadableCampaign] = []


class CampaignStatusResponse(CampaignListing):
    """Current state of one campaign: its listing, then what a caller acts
    on.

    ``latest_seq`` is the newest event's number, so a follower can start
    from now. ``problems`` lists the problem units one per row, or
    ``problem_scenarios`` one scenario per row when grouped that way; the
    other is None. Either list is capped at ``problems_limit`` (units, or
    scenario rows), ``truncated`` says some were left out, and
    ``problems_total`` counts every problem unit. ``in_flight_units`` lists
    the units ``in_flight`` counts. The counts follow the filters; the state
    and ``in_flight`` are the whole campaign's.
    """

    latest_seq: int = 0
    in_flight_by_pool: dict[str, int] = {}
    in_flight_units: list[UnitView] = []
    problems: list[UnitView | DecidedUnitView] | None = None
    problem_scenarios: list[ScenarioProblems] | None = None
    problems_total: int = 0
    truncated: bool = False


class FullCampaignStatusResponse(CampaignStatusResponse):
    """Campaign status with the scope it was created over and the checkout
    it was built from; each problem unit says what decided it."""

    scope: CampaignScope = CampaignScope()
    repo: RepoState = RepoState()


class UnitsResponse(BaseModel):
    """Every selected unit with its current state, capped at ``limit``."""

    units: list[UnitView] = []
    truncated: bool = False
    limit_clamped: bool = False


class AttemptView(BaseModel):
    """One try at a unit: one job, from start to finish.

    ``outcome`` is None while the job is in flight, and for an attempt that
    was ``interrupted``.
    """

    job_id: str = ""
    install_from: str = ""
    started_at: str = ""
    outcome: str | None = None
    finished_at: str = ""
    interrupted: bool = False


class UnitHistoryView(UnitView):
    """A unit with every attempt against it, oldest first."""

    attempts: list[AttemptView] = []


class UnitHistoryResponse(BaseModel):
    """Every selected unit with its full attempt history."""

    units: list[UnitHistoryView] = []
    truncated: bool = False
    limit_clamped: bool = False


class CampaignControlResponse(CampaignSummary):
    """State of a campaign after run or pause.

    After a pause, ``state`` is pausing while jobs drain and paused once
    they are recorded. A pause with kill lists the units whose jobs it
    ``killed``; ``not_killed`` names the jobs whose process could not be
    reached, which may still be running.
    """

    killed: list[UnitView] = []
    not_killed: list[str] = []


class EventView(BaseModel):
    """One numbered event. ``data`` is kind-specific."""

    seq: int = 0
    kind: str = ""
    at: str = ""
    data: dict = {}


class AwaitEventsResponse(CampaignSummary):
    """A batch of events, plus where the campaign stands.

    ``next_seq`` is the cursor to pass back. The state is always present,
    so a batch that came back empty on timeout still says what is
    happening -- which is why there is no separate heartbeat event.
    """

    events: list[EventView] = []
    next_seq: int = 0
    latest_seq: int = 0
    timed_out: bool = False


class RetryUnitsResponse(CampaignSummary):
    """Which units were re-queued. A retry always sets intent to run."""

    retried: int = 0
    units: list[UnitView] = []


class ExportCampaignResponse(BaseModel):
    """Where an export was written, and what it says."""

    campaign_id: str = ""
    path: str = ""
    counts: StateCounts = StateCounts()
    jobs: int = 0
    missing_files: list[str] = []

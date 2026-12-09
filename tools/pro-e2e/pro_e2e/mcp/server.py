import functools
import logging
import os
import socket
import sys
import threading
import time
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Annotated, Any, Callable

import anyio.to_thread
import uvicorn
from mcp.server import FastMCP
from mcp.server.fastmcp.server import Settings as FastMCPSettings
from mcp.types import TextContent
from mcp.types import Tool as MCPTool
from pydantic import BaseModel, Field
from starlette.responses import JSONResponse

from pro_e2e.behave.framework import BehaveFramework
from pro_e2e.behave.suite import ReaderError, load_reader
from pro_e2e.campaign.adapters import (
    CatalogFeatureReader,
    JobDirFiles,
    JsonlCampaignStore,
    ServiceJobRunner,
    TarBundleWriter,
    system_now,
)
from pro_e2e.campaign.domain.records import Filters
from pro_e2e.campaign.domain.schedule import ControlAction
from pro_e2e.campaign.domain.state import GroupBy
from pro_e2e.campaign.messages import (
    DEFAULT_EVENTS_LIMIT,
    AwaitEventsResponse,
    CampaignControlResponse,
    CampaignListing,
    CampaignStatusResponse,
    ExportCampaignResponse,
    ListCampaignsResponse,
    RetryUnitsResponse,
    UnitHistoryResponse,
)
from pro_e2e.campaign.repo import repo_state as read_repo_state
from pro_e2e.campaign.service import CampaignService
from pro_e2e.jobs.adapters import (
    FileConfigStore,
    FileLanePool,
    FileReconcileLock,
    JobProcessLauncher,
    LocalJobResultStoreFactory,
    LocalWorkspace,
)
from pro_e2e.jobs.domain import layout
from pro_e2e.jobs.domain.config import secret_options
from pro_e2e.jobs.domain.jobs import InstallFrom
from pro_e2e.jobs.domain.limits import (
    DEFAULT_JOB_LIST_LIMIT,
    DEFAULT_LOG_CONTEXT,
    DEFAULT_LOG_LINES,
    DEFAULT_WAIT_POLL_INTERVAL_SECONDS,
    MAX_JOBS_PER_CALL,
)
from pro_e2e.jobs.domain.pools import MAX_WSL_JOBS, Pool
from pro_e2e.jobs.messages import (
    Combo,
    ConfigResponse,
    DescribeFeatureResponse,
    ErrorsResponse,
    FindScenariosResponse,
    FullJobRow,
    JobRow,
    KillJobResponse,
    ListDimensionsResponse,
    ListFeaturesResponse,
    ListJobsResponse,
    LogsResponse,
    RunJobsResponse,
    WaitForJobsResponse,
    WaitUntil,
)
from pro_e2e.jobs.service import JobService, JobServiceError, UnknownJobError
from pro_e2e.jobs.views import capped_row
from pro_e2e.mcp.settings import (
    PORT_ENV_VAR,
    ConfigError,
    ignored_behave_settings,
    load_settings,
)

logger = logging.getLogger(__name__)

# How a reader of this server sees a job's errors: named at the end of a
# cut failure message.
ERRORS_COMMAND = "job_errors"

# An agent's context is the scarce resource, so an MCP answer cuts each
# failure's message to these, marked as cut; the CLI shows it whole.
BRIEF_MESSAGE_CHARS = 300
FULL_MESSAGE_CHARS = 4000

# MCP's default limits, below the CLI's for the same reason.
MCP_PROBLEMS_LIMIT = 20
MCP_HISTORY_LIMIT = 20
MCP_FIND_LIMIT = 20

# The module each job's process runs as (``pro_e2e/job_process.py``).
JOB_PROCESS = "pro_e2e.job_process"

try:
    _settings = load_settings(os.environ, Path.cwd())
except ConfigError as exc:
    print(f"pro-e2e mcp: invalid configuration: {exc}", file=sys.stderr)
    raise SystemExit(1) from None

# The test framework every job and campaign in this process uses. It reads
# feature files with the served checkout's suite reader, which main loads
# before the server listens.
FRAMEWORK = BehaveFramework(lambda: load_reader(_settings.repo_root))

# mcp's Settings.lifespan field has an unresolved forward reference at class
# definition time; rebuilding it here, once, avoids an
# IncompleteFieldDefinitionWarning on FastMCP() construction below.
# Workaround for an upstream mcp bug, pinned to mcp==1.28.1 in pyproject.toml;
# safe to drop once upgrading mcp no longer triggers the warning.
FastMCPSettings.model_rebuild()

# Keys of these hold names, not schemas: a parameter may be called title.
_NAMED_SCHEMAS = ("properties", "$defs")


def without_titles(schema: Any) -> Any:
    """A JSON schema without its ``title`` annotations: pydantic adds one
    per parameter and type, repeating its name, and an agent reads every
    one in every tool list."""
    if isinstance(schema, list):
        return [without_titles(item) for item in schema]
    if not isinstance(schema, dict):
        return schema
    return {
        key: (
            {name: without_titles(sub) for name, sub in value.items()}
            if key in _NAMED_SCHEMAS and isinstance(value, dict)
            else without_titles(value)
        )
        for key, value in schema.items()
        if key != "title"
    }


class CompactFastMCP(FastMCP):
    """FastMCP whose tools' input schemas carry no ``title`` keys."""

    async def list_tools(self) -> list[MCPTool]:
        return [
            listed.model_copy(
                update=dict(inputSchema=without_titles(listed.inputSchema))
            )
            for listed in await super().list_tools()
        ]


mcp = CompactFastMCP(
    "pro-e2e",
    host=_settings.host,
    port=_settings.port,
)


def tool(**kwargs: Any) -> Callable[[Callable[..., Any]], Callable[..., Any]]:
    """Register a tool that answers with one compact JSON text block.

    FastMCP would otherwise send every result twice -- pretty-printed text
    plus structuredContent -- and publish an outputSchema per tool that
    clients do not use. The compact form is a quarter smaller than the
    pretty one.

    Every call ends with a reconcile, whatever the tool, so queued jobs
    start as soon as anyone is talking to the server.

    FastMCP calls a sync tool on its event loop, so one blocking call would
    stall every client. The tool and its reconcile run on a worker thread.
    """

    def register(fn: Callable[..., Any]) -> Callable[..., Any]:
        def call(*args: Any, **kw: Any) -> TextContent:
            try:
                return TextContent(
                    type="text", text=fn(*args, **kw).model_dump_json()
                )
            finally:
                _reconcile_quietly()

        @functools.wraps(fn)
        async def as_text(*args: Any, **kw: Any) -> TextContent:
            return await anyio.to_thread.run_sync(
                functools.partial(call, *args, **kw)
            )

        return mcp.tool(structured_output=False, **kwargs)(as_text)

    return register


class CampaignMaxJobs(BaseModel):
    """Jobs at once per pool. A pool in scope left out gets 1."""

    lxd: int | None = Field(
        default=None, ge=1, description="lxd-container and lxd-vm."
    )
    cloud: int | None = Field(
        default=None, ge=1, description="aws.*, gcp.* and azure.*."
    )
    wsl: int | None = Field(
        default=None, ge=1, le=MAX_WSL_JOBS, description="wsl."
    )

    def requested(self) -> dict[Pool, int]:
        return {
            pool: count
            for pool, count in (
                (Pool.LXD, self.lxd),
                (Pool.CLOUD, self.cloud),
                (Pool.WSL, self.wsl),
            )
            if count is not None
        }


JobId = Annotated[
    str,
    Field(description=("A job_id returned by run_jobs or list_jobs.")),
]
ReleaseFilter = Annotated[
    str,
    Field(
        default="", description="Only keep scenarios covering this release."
    ),
]
MachineTypeFilter = Annotated[
    str,
    Field(
        default="",
        description="Only keep scenarios covering this machine_type.",
    ),
]
FullArg = Annotated[
    bool,
    Field(
        default=False,
        description=(
            "Everything about each item instead of the brief answer."
        ),
    ),
]


TagFilter = Annotated[
    str, Field(default="", description="Only keep scenarios with this tag.")
]
InstallFromArg = Annotated[
    InstallFrom,
    Field(
        default=InstallFrom.LOCAL,
        description=(
            "Where to install ubuntu-pro-client from before running the "
            "scenario. Sets UACLIENT_BEHAVE_INSTALL_FROM for the behave "
            "subprocess. Defaults to 'local' (install from this repo "
            "checkout)."
        ),
    ),
]

CampaignIdArg = Annotated[
    str, Field(description="A campaign id from list_campaigns.")
]

# Which of a campaign's units a campaign tool selects. A unit is selected
# when it has one of the values of every list given.
UnitFeatures = Annotated[
    list[str], Field(description="Only units of these feature file paths.")
]
UnitScenarios = Annotated[
    list[str], Field(description="Only units of these exact scenario names.")
]
UnitReleases = Annotated[
    list[str], Field(description="Only units on these releases.")
]
UnitMachineTypes = Annotated[
    list[str], Field(description="Only units on these machine types.")
]
UnitStates = Annotated[
    list[str],
    Field(
        description=(
            "Only units in these states: unattempted, in_flight, passed, "
            "failed, skipped, error."
        )
    ),
]


def _unit_filters(
    features: list[str],
    scenarios: list[str],
    releases: list[str],
    machine_types: list[str],
    states: list[str],
) -> Filters:
    return Filters(
        features=tuple(features),
        scenarios=tuple(scenarios),
        releases=tuple(releases),
        machine_types=tuple(machine_types),
        states=tuple(states),
    )


# How often the server reconciles on its own, in case nothing else does.
RECONCILE_INTERVAL_SECONDS = 5.0


def _utc_timestamp() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%fZ")


def create_service(workspace: LocalWorkspace) -> JobService:
    """The job service over the server's state directory, resolved per call:
    nothing about a job is held in this process."""
    return JobService(
        workspace=workspace,
        config=FileConfigStore(workspace.resolve_state_dir),
        framework=FRAMEWORK,
        results=LocalJobResultStoreFactory(),
        lanes=FileLanePool(
            lambda: layout.lanes_dir(workspace.resolve_state_dir())
        ),
        launcher=JobProcessLauncher(workspace.resolve_jobs_dir, JOB_PROCESS),
        reconcile_lock=FileReconcileLock(workspace.resolve_state_dir),
        monotonic=time.monotonic,
        sleep=time.sleep,
        now_utc=_utc_timestamp,
        new_job_id=lambda: uuid.uuid4().hex[:8],
    )


def _message_chars(full: bool) -> int:
    """How much of a failure's message an MCP answer shows."""
    return FULL_MESSAGE_CHARS if full else BRIEF_MESSAGE_CHARS


def _capped(row: JobRow | FullJobRow, full: bool) -> JobRow | FullJobRow:
    return capped_row(row, _message_chars(full), ERRORS_COMMAND)


def _refuse_a_long_wait(parameter: str, seconds: int) -> None:
    """Refuse a wait longer than the server's poll timeout: the client's
    own request timeout could cut it off. Refused, not shortened, so the
    caller learns the limit."""
    if seconds > _settings.poll_timeout:
        raise ValueError(
            "{} {} exceeds this server's limit of {}; a longer wait would "
            "outlast the client's own request timeout".format(
                parameter, seconds, _settings.poll_timeout
            )
        )


def _reconcile_quietly() -> None:
    """Reconcile campaigns and the job queue, logging what goes wrong: a
    tool has its own answer to return, and the next call or the timer
    retries."""
    try:
        campaign_service().reconcile()
    except Exception:
        logger.exception("reconcile failed; the next caller retries it")


_workspace = LocalWorkspace(repo_root=_settings.repo_root)
_service = create_service(_workspace)
_store: JsonlCampaignStore | None = None
_store_guard = threading.Lock()


def _campaign_dir() -> Path:
    return _workspace.resolve_campaign_dir()


def campaign_store() -> JsonlCampaignStore:
    """Return the one store for the server's campaign directory.

    Shared rather than per-call: a reader waiting for events is woken by
    the appends a reconcile in this process makes through this same object.
    """
    global _store
    campaign_dir = _campaign_dir()
    with _store_guard:
        if _store is None:
            _store = JsonlCampaignStore(campaign_dir)
        return _store


def campaign_service() -> CampaignService:
    """Build a CampaignService over the server's campaign store.

    It holds no state of its own, so it is assembled per call.
    """
    return CampaignService(
        store=campaign_store(),
        features=CatalogFeatureReader(FRAMEWORK.catalog),
        now=system_now,
        repo_state=read_repo_state,
        errors_command=ERRORS_COMMAND,
        max_jobs_ceiling=_service.read_config().max_jobs,
        jobs=campaign_jobs(),
    )


def campaign_jobs() -> ServiceJobRunner:
    """The job service, as campaigns use it."""
    return ServiceJobRunner(
        _service, refusal=JobServiceError, unknown_job=UnknownJobError
    )


@mcp.custom_route("/healthz", methods=["GET"])
async def healthcheck(request):
    return JSONResponse(
        {"status": "ok", "checkout": str(_workspace.resolve_repo_root(None))}
    )


@tool(
    description=(
        "Find feature files to test. The release, machine_type and tag "
        "filters keep features with a matching scenario. unreadable names "
        "each file that cannot be read, with the suite reader's reasons. "
        "Next: describe_feature for a feature's scenarios."
    )
)
def list_features(
    release: ReleaseFilter = "",
    machine_type: MachineTypeFilter = "",
    tag: TagFilter = "",
) -> ListFeaturesResponse:
    return _service.list_features(
        release=release or None,
        machine_type=machine_type or None,
        tag=tag or None,
    )


@tool(
    description=(
        "A feature's scenarios, each with the (release, machine_type) "
        "combos it runs on and the config options it requires: where to "
        "pick a unit for run_jobs or create_campaign. full adds each "
        "outline's Examples rows with their lines and cells. feature is a "
        "path from list_features."
    )
)
def describe_feature(
    feature: Annotated[
        str, Field(description="A path returned by list_features.")
    ],
    full: FullArg = False,
) -> DescribeFeatureResponse:
    return _service.describe_feature(feature, full=full)


@tool(
    description=(
        "Every release and machine_type in the suite, with how many "
        "scenarios use each: the valid values for every release and "
        "machine_type filter."
    )
)
def list_dimensions() -> ListDimensionsResponse:
    return _service.list_dimensions()


@tool(
    description=(
        "Which scenarios run on a release, machine_type or tag, across "
        "every feature. combo_count says how many of a scenario's combos "
        "match; full lists them. Narrow the filters rather than raising "
        "limit. Next: describe_feature or run_jobs."
    )
)
def find_scenarios(
    release: ReleaseFilter = "",
    machine_type: MachineTypeFilter = "",
    tag: TagFilter = "",
    limit: Annotated[
        int,
        Field(
            description=(
                "Most matches to return. Must be positive; values above "
                "the server max are capped, with limit_clamped set."
            )
        ),
    ] = MCP_FIND_LIMIT,
    full: FullArg = False,
) -> FindScenariosResponse:
    return _service.find_scenarios(
        release=release or None,
        machine_type=machine_type or None,
        tag=tag or None,
        limit=limit,
        full=full,
    )


@tool(
    description=(
        "Run units -- one scenario on each given release and machine type "
        "-- in the background, one job per combo; returns each job_id at "
        "once. scenario is an exact name from describe_feature that covers "
        "every combo. Every combo is checked first: one bad combo refuses "
        "the call, naming it, and no job is queued. Each machine type draws"
        " on a pool (lxd, cloud, wsl): with no free lane a job is queued "
        "(queue_position 1 is next) and starts by itself. A pool whose max "
        "jobs is 0 is disabled (cloud is by default); only the user changes"
        " max jobs. install_from 'proposed' tests the -proposed pocket. "
        "Next: wait_for_jobs."
    )
)
def run_jobs(
    feature: Annotated[
        str, Field(description="A path returned by list_features.")
    ],
    scenario: Annotated[
        str,
        Field(description="A scenario's exact name, from describe_feature."),
    ],
    combos: Annotated[
        list[Combo],
        Field(
            description=(
                "The releases and machine types to run the scenario on, one"
                " job each, at most {}. lxd-container and lxd-vm use the "
                "lxd pool, aws.*/gcp.*/azure.* the cloud pool, wsl the wsl "
                "pool.".format(MAX_JOBS_PER_CALL)
            )
        ),
    ],
    install_from: InstallFromArg = InstallFrom.LOCAL,
) -> RunJobsResponse:
    return _service.run_jobs(
        feature, scenario, combos, install_from=install_from
    )


@tool(
    description=(
        "Find jobs and how they ended, including jobs another process "
        "started or that ran before a restart: queued and running first, "
        "then ended, newest first. A finished row has its outcome and "
        "reason, the instances that did not pass, and each failing step's "
        "message; an interrupted job has no outcome, and interruption says "
        "killed or died. An unreadable job's files cannot be read: error "
        "says which and why, and its log still reads. full adds tracebacks,"
        " every instance and what the job ran with. pools explains a queued"
        " job's wait. Next: job_errors for the log around a failure."
    )
)
def list_jobs(
    job_ids: Annotated[
        list[str] | None,
        Field(default=None, description="Only these jobs."),
    ] = None,
    feature: Annotated[
        str,
        Field(default="", description="Only jobs for this feature."),
    ] = "",
    scenario: Annotated[
        str,
        Field(
            default="",
            description="Only jobs for the scenario of this exact name.",
        ),
    ] = "",
    release: ReleaseFilter = "",
    machine_type: MachineTypeFilter = "",
    state: Annotated[
        str,
        Field(
            default="",
            description="Only jobs in this state: queued, running, "
            "finished, interrupted or unreadable.",
        ),
    ] = "",
    limit: Annotated[
        int,
        Field(
            description=(
                "Most jobs to return. Must be positive; values above the "
                "server max are capped, with limit_clamped set."
            )
        ),
    ] = DEFAULT_JOB_LIST_LIMIT,
    full: FullArg = False,
) -> ListJobsResponse:
    listing = _service.list_jobs(
        job_ids=job_ids,
        feature=feature,
        scenario=scenario,
        release=release,
        machine_type=machine_type,
        state=state,
        limit=limit,
        full=full,
    )
    return listing.model_copy(
        update=dict(jobs=[_capped(row, full) for row in listing.jobs])
    )


@tool(
    description=(
        "Wait until any or all of the jobs have ended; returns each one's "
        "list_jobs row. A job that had already ended counts, so pass only "
        "the jobs still open. With timed_out the jobs are still going: call"
        " again. An interrupted job established nothing: run it again. A "
        "skipped instance usually needs a config option the checkout lacks"
        " (a scenario's requires_config in describe_feature, against "
        "show_config); only the user sets it, with pro-e2e config set "
        "behave.<option>. Next: job_errors for a failure."
    )
)
def wait_for_jobs(
    job_ids: Annotated[
        list[str],
        Field(
            description=(
                "Jobs from run_jobs or list_jobs, at most {}. An unknown "
                "one refuses the call.".format(MAX_JOBS_PER_CALL)
            )
        ),
    ],
    until: Annotated[
        WaitUntil,
        Field(
            description=(
                "all: return once every job has ended. any: once one has."
            )
        ),
    ] = WaitUntil.ALL,
    max_wait_seconds: Annotated[
        int,
        Field(
            description=(
                "How long to poll before returning with timed_out. "
                "Defaults to the server's PRO_E2E_MCP_POLL_TIMEOUT; above "
                "it the call is rejected rather than quietly shortened."
            )
        ),
    ] = _settings.poll_timeout,
    poll_interval_seconds: Annotated[
        float, Field(description="Delay between internal status checks.")
    ] = DEFAULT_WAIT_POLL_INTERVAL_SECONDS,
    full: FullArg = False,
) -> WaitForJobsResponse:
    _refuse_a_long_wait("max_wait_seconds", max_wait_seconds)
    waited = _service.wait_for_jobs(
        job_ids,
        until,
        max_wait_seconds,
        poll_interval_seconds,
        full,
    )
    return waited.model_copy(
        update=dict(jobs=[_capped(row, full) for row in waited.jobs])
    )


@tool(
    description=(
        "What went wrong in a job, from its log: each traceback, hook error"
        " and failed assertion in order, with its lines and the failing "
        "step above it. The first is usually the cause, later ones its "
        "consequences. Next: job_logs(start=first_line) to read around one."
        " No errors on a failed job may mean behave never ran: read tail."
    )
)
def job_errors(job_id: JobId) -> ErrorsResponse:
    return _service.job_errors(job_id)


@tool(
    description=(
        "Read part of a job's log, each line prefixed 'N: '. With pattern "
        "(a case-insensitive regex): matching lines from start, with "
        "context lines, grep-style, until lines is reached. Without: lines "
        "lines from start, or the last ones when start is 0. Locate with "
        "pattern='Traceback|Error', context=0, then read around with "
        "start=N."
    )
)
def job_logs(
    job_id: JobId,
    pattern: Annotated[
        str,
        Field(
            default="",
            description="Regex to search for; empty reads a range instead.",
        ),
    ] = "",
    context: Annotated[
        int,
        Field(
            default=DEFAULT_LOG_CONTEXT,
            description="Lines to include either side of each match.",
        ),
    ] = DEFAULT_LOG_CONTEXT,
    start: Annotated[
        int,
        Field(
            default=0,
            description=(
                "1-based line to read or search from. 0 means the end of "
                "the log when reading, the beginning when searching."
            ),
        ),
    ] = 0,
    lines: Annotated[
        int,
        Field(
            description=(
                "Most lines to return. Must be positive; values above "
                "the server max are capped, with lines_clamped set."
            )
        ),
    ] = DEFAULT_LOG_LINES,
) -> LogsResponse:
    return _service.job_logs(
        job_id,
        lines,
        pattern=pattern,
        context=context,
        start=start,
    )


@tool(
    description=(
        "Plan a campaign and store it without starting anything. A campaign"
        " records which units -- one scenario on one release and "
        "machine_type -- are in scope, what was attempted and what each "
        "attempt established. Units come only from the combos each scenario"
        " supports. Omit every filter for the whole suite; a scope over a "
        "feature file that cannot be read is refused. Check total_units "
        "before running. max_jobs sets the jobs in flight per pool (lxd, "
        "cloud, wsl): 1 when left out, never above the checkout's max jobs,"
        " which only the user changes. Next: control_campaign to run it."
    )
)
def create_campaign(
    campaign_id: Annotated[
        str,
        Field(
            description=(
                "Identifier for this campaign, also its file name. For SRU "
                "work this is the Launchpad bug number. Letters, digits, "
                "'.', '_' and '-' only."
            )
        ),
    ],
    releases: Annotated[
        list[str],
        Field(description="Releases in scope."),
    ] = [],
    machine_types: Annotated[
        list[str],
        Field(description="Machine types in scope."),
    ] = [],
    features: Annotated[
        list[str],
        Field(
            description="Feature file paths in scope, from list_features.",
        ),
    ] = [],
    scenarios: Annotated[
        list[str],
        Field(
            description="Exact scenario names in scope.",
        ),
    ] = [],
    install_from: InstallFromArg = InstallFrom.LOCAL,
    max_jobs: CampaignMaxJobs = CampaignMaxJobs(),
) -> CampaignListing:
    return campaign_service().create_campaign(
        campaign_id=campaign_id,
        repo_root=_workspace.resolve_repo_root(None),
        releases=releases,
        machine_types=machine_types,
        features=features,
        scenarios=scenarios,
        install_from=install_from.value,
        max_jobs=max_jobs.requested(),
    )


@tool(
    description=(
        "Every stored campaign with its counts by unit state: where to find"
        " a campaign id, or what work is outstanding. A campaign whose "
        "files cannot be read has state unreadable, and error says why."
    )
)
def list_campaigns() -> ListCampaignsResponse:
    return campaign_service().list_campaigns()


@tool(
    description=(
        "Where a campaign stands: its counts, the units in flight, and the "
        "units needing action (failed, skipped, error), one scenario per "
        "row so a scenario failing on every release shows at once; "
        "group_by='unit' lists one unit per row. latest_seq starts "
        "await_campaign_events from now. full adds the scope, the checkout,"
        " and what decided each problem unit. The filters narrow what is "
        "counted and listed. Next: unit_history for a unit's attempts, "
        "retry_units to try again."
    )
)
def campaign_status(
    campaign_id: Annotated[
        str, Field(description="A campaign id from list_campaigns.")
    ],
    releases: UnitReleases = [],
    machine_types: UnitMachineTypes = [],
    features: UnitFeatures = [],
    scenarios: UnitScenarios = [],
    states: UnitStates = [],
    group_by: Annotated[
        GroupBy,
        Field(
            default=GroupBy.SCENARIO,
            description=(
                "How problems are listed: 'scenario' (one scenario per "
                "row, units by state) or 'unit' (one per row)."
            ),
        ),
    ] = GroupBy.SCENARIO,
    problems_limit: Annotated[
        int,
        Field(
            default=MCP_PROBLEMS_LIMIT,
            description=(
                "Most problem rows to list; problems_total counts them all."
            ),
        ),
    ] = MCP_PROBLEMS_LIMIT,
    full: FullArg = False,
) -> CampaignStatusResponse:
    return campaign_service().campaign_status(
        campaign_id=campaign_id,
        filters=_unit_filters(
            features, scenarios, releases, machine_types, states
        ),
        group_by=group_by.value,
        problems_limit=problems_limit,
        full=full,
        message_chars=_message_chars(full),
    )


@tool(
    description=(
        "Every attempt at each selected unit, oldest first, with its job, "
        "install source, time and outcome: how to see that a unit errored, "
        "was retried and then passed. The usual question is one scenario "
        "across its releases."
    )
)
def unit_history(
    campaign_id: CampaignIdArg,
    releases: UnitReleases = [],
    machine_types: UnitMachineTypes = [],
    features: UnitFeatures = [],
    scenarios: UnitScenarios = [],
    states: UnitStates = [],
    limit: Annotated[
        int,
        Field(
            default=MCP_HISTORY_LIMIT,
            description="Most units to list.",
        ),
    ] = MCP_HISTORY_LIMIT,
) -> UnitHistoryResponse:
    return campaign_service().unit_history(
        campaign_id=campaign_id,
        filters=_unit_filters(
            features, scenarios, releases, machine_types, states
        ),
        limit=limit,
    )


@tool(
    description=(
        "Run or pause a campaign. A campaign's state is its intent "
        "(never_run, run or hold) plus how much work is left. Campaigns "
        "share lanes with each other and with one-off jobs.\n"
        "  run    Queues up to max_jobs per pool; the server records each "
        "outcome and queues the next unit with no further calls. A complete"
        " campaign stays complete: retry_units gives it work.\n"
        "  pause  No new job starts; jobs in flight finish and are "
        "recorded. With kill=true they are killed instead: their units are "
        "recorded interrupted and run again on the next run; not_killed "
        "names any job that could not be reached.\n"
        "Next: await_campaign_events or campaign_status."
    )
)
def control_campaign(
    campaign_id: CampaignIdArg,
    action: Annotated[
        ControlAction,
        Field(description="run or pause; see above."),
    ],
    kill: Annotated[
        bool,
        Field(
            default=False,
            description="With pause: kill the jobs in flight.",
        ),
    ] = False,
) -> CampaignControlResponse:
    campaigns = campaign_service()
    if action == ControlAction.RUN:
        if kill:
            raise ValueError("kill applies only to pause")
        return campaigns.run(campaign_id=campaign_id)
    return campaigns.pause(campaign_id=campaign_id, kill=kill)


@tool(
    description=(
        "Wait for news about a campaign: every event after since_seq, "
        "blocking up to timeout_seconds, always with the campaign's state, "
        "so an empty batch still says where things stand. Pass next_seq as "
        "the next since_seq. kinds defaults to the actionable preset; ['*']"
        " is everything. unit.failed carries each failing step's message; "
        "full adds the tracebacks. A unit.skipped usually means the "
        "checkout lacks an option in the scenario's requires_config, which "
        "only the user sets. A unit.errored whose reason says the campaign "
        "could not read the job's status is a fault in this tool: report "
        "it, do not retry it."
    )
)
def await_campaign_events(
    campaign_id: CampaignIdArg,
    since_seq: Annotated[
        int,
        Field(
            default=0,
            description=(
                "Return events numbered above this. Use next_seq from the "
                "previous response; 0 starts from the beginning."
            ),
        ),
    ] = 0,
    kinds: Annotated[
        list[str],
        Field(
            description=(
                "Event kinds (unit.failed), families (unit.*), or the "
                "presets 'actionable' (every non-passing outcome, anomaly.*, "
                "job.overdue, campaign.*) and '*' (everything). Defaults to "
                "actionable; progress is in counts on every response."
            ),
        ),
    ] = ["actionable"],
    timeout_seconds: Annotated[
        int,
        Field(
            default=0,
            description=(
                "How long to wait for a matching event. 0 returns whatever "
                "is already there without blocking. Above the server's "
                "PRO_E2E_MCP_POLL_TIMEOUT the call is rejected rather "
                "than quietly shortened."
            ),
        ),
    ] = 0,
    limit: Annotated[
        int,
        Field(
            default=DEFAULT_EVENTS_LIMIT,
            description="Most events to return in one batch.",
        ),
    ] = DEFAULT_EVENTS_LIMIT,
    full: FullArg = False,
) -> AwaitEventsResponse:
    _refuse_a_long_wait("timeout_seconds", timeout_seconds)
    return campaign_service().await_events(
        campaign_id=campaign_id,
        since_seq=since_seq,
        kinds=kinds,
        limit=limit,
        timeout=float(max(timeout_seconds, 0)),
        full=full,
        message_chars=_message_chars(full),
    )


@tool(
    description=(
        "Try units again: nothing re-runs a non-passing unit on its own. "
        "With no states it selects failed, skipped and error units; name "
        "states to retry others, even passed. Units in flight are "
        "never selected. The campaign's intent becomes run, so the units "
        "start at once."
    )
)
def retry_units(
    campaign_id: CampaignIdArg,
    releases: UnitReleases = [],
    machine_types: UnitMachineTypes = [],
    features: UnitFeatures = [],
    scenarios: UnitScenarios = [],
    states: Annotated[
        list[str],
        Field(
            description=(
                "Only units in these states. Defaults to failed, skipped "
                "and error."
            ),
        ),
    ] = [],
    reason: Annotated[
        str,
        Field(
            default="",
            description=(
                "Why these are being re-run, recorded with the request."
            ),
        ),
    ] = "",
) -> RetryUnitsResponse:
    return campaign_service().retry_units(
        campaign_id=campaign_id,
        filters=_unit_filters(
            features, scenarios, releases, machine_types, states
        ),
        reason=reason,
    )


@tool(
    description=(
        "Write a complete campaign's evidence bundle, a .tar.gz for an SRU "
        "bug: a summary and a units table for a reviewer, every attempt's "
        "job files, and the raw campaign files, with every configured "
        "secret replaced by <REDACTED:option>. Only a complete campaign "
        "exports, never over an existing file. path is relative to the "
        "state_dir in show_config."
    )
)
def export_campaign(campaign_id: CampaignIdArg) -> ExportCampaignResponse:
    state = _workspace.resolve_state_dir()
    exported = campaign_service().export_campaign(
        campaign_id=campaign_id,
        output=layout.export_file(state, campaign_id),
        jobs=JobDirFiles(layout.jobs_dir(state)),
        writer=TarBundleWriter(),
        secrets=secret_options(_service.read_config().behave),
    )
    # Relative: the client may see the state directory at another path.
    return exported.model_copy(
        update={"path": str(Path(exported.path).relative_to(state))}
    )


@tool(
    description=(
        "Kill a queued or running job, whichever process started it, such "
        "as one that hung. Returns at once; behave is interrupted and runs "
        "its cleanup, deleting the machines it made, so the job stays "
        "running for up to 5 minutes. It ends interrupted, never failed, "
        "and a running campaign queues its unit again. killed is false when "
        "there was nothing to stop."
    )
)
def kill_job(job_id: JobId) -> KillJobResponse:
    return _service.kill_job(job_id)


@tool(
    description=(
        "The checkout this server serves, with its git state, and its "
        "config, which every job runs with: each pool's max jobs and busy "
        "lanes, and the behave options set, each secret shown as <set>. "
        "Every job runs the checkout's working tree as it is. Read-only: "
        "only the user changes the config, with pro-e2e config set. A "
        "scenario's requires_config names options it needs."
    )
)
def show_config() -> ConfigResponse:
    return _service.show_config()


def _reconcile_forever() -> None:
    while True:
        time.sleep(RECONCILE_INTERVAL_SECONDS)
        _reconcile_quietly()


def _listen(host: str, port: int) -> socket.socket:
    """A socket bound to the server's address, or exit with a message that
    says what to do: uvicorn's own error is lost among its startup logs."""
    family = socket.AF_INET6 if ":" in host else socket.AF_INET
    sock = socket.socket(family, socket.SOCK_STREAM)
    # As uvicorn binds: a restart need not wait out TIME_WAIT.
    sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    try:
        sock.bind((host, port))
    except OSError as error:
        sock.close()
        print(
            "pro-e2e mcp: cannot listen on {host}:{port}: {reason}. If "
            "another server is there, http://{host}:{port}/healthz names "
            "the checkout it serves; {port_var} picks another port.".format(
                host=host,
                port=port,
                reason=error.strerror,
                port_var=PORT_ENV_VAR,
            ),
            file=sys.stderr,
        )
        raise SystemExit(1) from None
    return sock


def main() -> None:
    try:
        load_reader(_settings.repo_root)
    except ReaderError as error:
        print("pro-e2e mcp: {}".format(error), file=sys.stderr)
        raise SystemExit(1) from None
    sock = _listen(_settings.host, _settings.port)
    print(
        "pro-e2e mcp: serving {} at http://{}:{}/mcp".format(
            _settings.repo_root, _settings.host, _settings.port
        ),
        file=sys.stderr,
    )
    ignored = ignored_behave_settings(os.environ)
    if ignored:
        print(
            "pro-e2e mcp: ignoring {}: jobs take behave settings only "
            "from the checkout's config. Set each with pro-e2e "
            "config set behave.<option> VALUE.".format(", ".join(ignored)),
            file=sys.stderr,
        )
    threading.Thread(
        target=_reconcile_forever, name="reconcile", daemon=True
    ).start()
    # Served on the socket bound above, so no other process can take the
    # port in between.
    uvicorn.Server(
        uvicorn.Config(
            mcp.streamable_http_app(),
            log_level=mcp.settings.log_level.lower(),
        )
    ).run(sockets=[sock])

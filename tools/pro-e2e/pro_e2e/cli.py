"""``pro-e2e``: the command line, which also starts the MCP server.

Commands are grouped by what they act on -- ``job``, ``campaign``,
``feature``, ``scenario``, ``dimension`` and ``config`` -- and each is the
same command as its MCP tool; ``mcp`` serves those tools. Every other
command is a handler: read arguments, call one service method, print the
response as JSON. Behaviour lives in the services, so the CLI and the MCP
tools cannot drift apart. Every handler ends with a reconcile, as every
tool call does.
"""

from __future__ import annotations

import argparse
import csv
import json
import os
import sys
import time
import uuid
from pathlib import Path
from typing import Any, Callable, Iterator, Sequence

from pydantic import BaseModel

from pro_e2e.behave.framework import BehaveFramework
from pro_e2e.behave.suite import SuiteReader
from pro_e2e.behave.suite import load_reader as load_checkout_reader
from pro_e2e.campaign.adapters import (
    CampaignDirStore,
    CatalogFeatureReader,
    JobDirFiles,
    JsonlCampaignStore,
    ServiceJobRunner,
    TarBundleWriter,
    system_now,
)
from pro_e2e.campaign.domain.events import EVENT_FAMILIES, EVENT_PRESETS
from pro_e2e.campaign.domain.records import (
    DEFAULT_INSTALL_FROM,
    INSTALL_FROM_VALUES,
    STATES,
    CampaignState,
    Filters,
)
from pro_e2e.campaign.domain.state import GROUPINGS, GroupBy
from pro_e2e.campaign.messages import (
    DEFAULT_EVENTS_LIMIT,
    DEFAULT_UNITS_LIMIT,
    MAX_UNITS_LIMIT,
    AwaitEventsResponse,
)
from pro_e2e.campaign.repo import repo_state
from pro_e2e.campaign.service import CampaignService
from pro_e2e.jobs.adapters import (
    FileConfigStore,
    FileLanePool,
    FileReconcileLock,
    JobProcessLauncher,
    LocalJobResultStoreFactory,
    LocalWorkspace,
    find_checkout,
)
from pro_e2e.jobs.domain import layout
from pro_e2e.jobs.domain.config import secret_options
from pro_e2e.jobs.domain.limits import (
    DEFAULT_FIND_LIMIT,
    DEFAULT_JOB_LIST_LIMIT,
    DEFAULT_LOG_CONTEXT,
    DEFAULT_LOG_LINES,
    DEFAULT_WAIT_POLL_INTERVAL_SECONDS,
    DEFAULT_WAIT_TIMEOUT_SECONDS,
)
from pro_e2e.jobs.domain.pools import Pool
from pro_e2e.jobs.messages import Combo, JobState, WaitUntil
from pro_e2e.jobs.service import JobService, JobServiceError, UnknownJobError

Output = BaseModel | Iterator[BaseModel]


# The module each job's process runs as (``pro_e2e/job_process.py``).
JOB_PROCESS = "pro_e2e.job_process"

# How a person at the CLI sees a job's errors: named at the end of a cut
# failure message.
ERRORS_COMMAND = "pro-e2e job errors"


def _service(
    campaign_dir: Path, args: argparse.Namespace, *, queue: bool = False
) -> CampaignService:
    """The campaign service over one campaign's directory. With ``queue``
    and the checkout known, it can queue and kill jobs, under the
    checkout's max jobs; a campaign directory named outright cannot."""
    jobs = None
    ceiling = None
    if queue:
        try:
            service = _job_service(args)
        except ValueError:
            service = None
        if service is not None:
            jobs = _job_runner(service)
            ceiling = service.read_config().max_jobs
    return CampaignService(
        store=CampaignDirStore(campaign_dir),
        features=CatalogFeatureReader(args.framework.catalog),
        now=system_now,
        repo_state=repo_state,
        errors_command=ERRORS_COMMAND,
        max_jobs_ceiling=ceiling,
        jobs=jobs,
    )


def _job_runner(service: JobService) -> ServiceJobRunner:
    return ServiceJobRunner(
        service, refusal=JobServiceError, unknown_job=UnknownJobError
    )


def _jobs(args: argparse.Namespace) -> JobService:
    """The job service over this checkout's state directory."""
    return _job_service(args)


def _repo_root(args: argparse.Namespace) -> Path:
    """``--repo-root``, else ``$UBUNTU_PRO_CLIENT_REPO``, else the checkout
    holding the current directory."""
    given = getattr(args, "repo_root", None) or os.environ.get(
        layout.REPO_ENV_VAR
    )
    if given:
        return Path(given).expanduser().resolve()
    found = find_checkout(Path.cwd())
    if found is None:
        raise ValueError(
            "not in an ubuntu-pro-client checkout: run this in one, pass "
            "--repo-root or set {}".format(layout.REPO_ENV_VAR)
        )
    return found


def _state_dir(args: argparse.Namespace) -> Path:
    """Where the server keeps its state for this checkout."""
    configured = os.environ.get(layout.STATE_DIR_ENV_VAR)
    return layout.state_dir(
        _repo_root(args),
        Path(configured).expanduser().resolve() if configured else None,
    )


def _campaign_dir(args: argparse.Namespace) -> Path:
    """The campaign's directory: given outright, or the server's for an id.

    The id names the directory the way the server names it, so a human and
    the server read the same record by the same name.
    """
    if args.campaign_dir is not None:
        return args.campaign_dir
    return layout.campaign_paths(
        layout.campaigns_dir(_state_dir(args)), args.campaign_id
    ).campaign_dir


def _campaign_id(args: argparse.Namespace) -> str:
    """The campaign's id: always its directory's name."""
    return _campaign_dir(args).name


def _filters(args: argparse.Namespace) -> Filters:
    return Filters(
        features=tuple(args.feature or ()),
        scenarios=tuple(args.scenario or ()),
        releases=tuple(args.release or ()),
        machine_types=tuple(args.machine_type or ()),
        states=tuple(getattr(args, "state", None) or ()),
    )


# -- the catalogue --------------------------------------------------------


def _command_feature_list(args: argparse.Namespace) -> BaseModel:
    return _jobs(args).list_features(
        release=args.release,
        machine_type=args.machine_type,
        tag=args.tag,
        repo_root=str(_repo_root(args)),
    )


def _command_feature_describe(args: argparse.Namespace) -> BaseModel:
    return _jobs(args).describe_feature(
        args.feature, repo_root=str(_repo_root(args)), full=args.full
    )


def _command_scenario_find(args: argparse.Namespace) -> BaseModel:
    return _jobs(args).find_scenarios(
        release=args.release,
        machine_type=args.machine_type,
        tag=args.tag,
        repo_root=str(_repo_root(args)),
        limit=args.limit,
        full=args.full,
    )


def _command_dimension_list(args: argparse.Namespace) -> BaseModel:
    return _jobs(args).list_dimensions(repo_root=str(_repo_root(args)))


# -- jobs -----------------------------------------------------------------


def _command_job_run(args: argparse.Namespace) -> BaseModel:
    service = _jobs(args)
    started = service.run_jobs(
        args.feature,
        args.scenario,
        [Combo(release=args.release, machine_type=args.machine_type)],
        repo_root=str(_repo_root(args)),
        install_from=args.install_from,
    )
    if not args.wait:
        return started
    return service.wait_for_jobs(
        [job.job_id for job in started.jobs],
        WaitUntil.ALL,
        args.max_wait,
        args.interval,
        args.full,
    )


def _command_job_list(args: argparse.Namespace) -> BaseModel:
    return _jobs(args).list_jobs(
        job_ids=args.job_id or None,
        feature=args.feature or "",
        scenario=args.scenario or "",
        release=args.release or "",
        machine_type=args.machine_type or "",
        state=args.state or "",
        limit=args.limit,
        full=args.full,
    )


def _command_job_wait(args: argparse.Namespace) -> BaseModel:
    return _jobs(args).wait_for_jobs(
        args.job_id,
        WaitUntil(args.until),
        args.max_wait,
        args.interval,
        args.full,
    )


def _command_job_errors(args: argparse.Namespace) -> BaseModel:
    return _jobs(args).job_errors(args.job_id)


def _command_job_logs(args: argparse.Namespace) -> BaseModel:
    return _jobs(args).job_logs(
        args.job_id,
        args.lines,
        pattern=args.pattern,
        context=args.context,
        start=args.start,
    )


def _command_job_kill(args: argparse.Namespace) -> BaseModel:
    return _jobs(args).kill_job(args.job_id)


# -- campaigns ------------------------------------------------------------


def _command_list(args: argparse.Namespace) -> BaseModel:
    return CampaignService(
        store=JsonlCampaignStore(layout.campaigns_dir(_state_dir(args))),
        features=CatalogFeatureReader(args.framework.catalog),
        now=system_now,
        repo_state=repo_state,
        errors_command=ERRORS_COMMAND,
    ).list_campaigns()


def _command_run(args: argparse.Namespace) -> BaseModel:
    return _service(_campaign_dir(args), args, queue=True).run(
        campaign_id=_campaign_id(args)
    )


def _command_pause(args: argparse.Namespace) -> BaseModel:
    return _service(_campaign_dir(args), args, queue=True).pause(
        campaign_id=_campaign_id(args), kill=args.kill
    )


def _command_retry(args: argparse.Namespace) -> BaseModel:
    return _service(_campaign_dir(args), args, queue=True).retry_units(
        campaign_id=_campaign_id(args),
        filters=_filters(args),
        reason=args.reason,
    )


def _command_create(args: argparse.Namespace) -> BaseModel:
    return _service(_campaign_dir(args), args, queue=True).create_campaign(
        campaign_id=_campaign_id(args),
        repo_root=_repo_root(args),
        releases=args.release or (),
        machine_types=args.machine_type or (),
        features=args.feature or (),
        scenarios=args.scenario or (),
        install_from=args.install_from,
        max_jobs={
            pool: getattr(args, "max_{}_jobs".format(pool))
            for pool in Pool
            if getattr(args, "max_{}_jobs".format(pool)) is not None
        },
    )


def _command_status(args: argparse.Namespace) -> BaseModel:
    return _service(_campaign_dir(args), args).campaign_status(
        campaign_id=_campaign_id(args),
        filters=_filters(args),
        group_by=args.group_by,
        problems_limit=args.problems_limit,
        full=args.full,
    )


def _command_units(args: argparse.Namespace) -> BaseModel:
    return _service(_campaign_dir(args), args).list_units(
        campaign_id=_campaign_id(args),
        filters=_filters(args),
        limit=args.limit,
    )


def _command_history(args: argparse.Namespace) -> BaseModel:
    return _service(_campaign_dir(args), args).unit_history(
        campaign_id=_campaign_id(args),
        filters=_filters(args),
        limit=args.limit,
    )


def _command_export(args: argparse.Namespace) -> BaseModel:
    state = _state_dir(args)
    campaign_id = _campaign_id(args)
    output = args.output or layout.export_file(state, campaign_id)
    return _service(_campaign_dir(args), args).export_campaign(
        campaign_id=campaign_id,
        output=Path(output).expanduser().resolve(),
        jobs=JobDirFiles(layout.jobs_dir(state)),
        writer=TarBundleWriter(),
        secrets=secret_options(_job_service(args).read_config().behave),
    )


def _job_service(args: argparse.Namespace) -> JobService:
    """The job service over this checkout and its state directory, the
    same as the server and every job process build."""
    workspace = LocalWorkspace(_state_dir(args), _repo_root(args))
    return JobService(
        workspace=workspace,
        config=FileConfigStore(workspace.resolve_state_dir),
        framework=args.framework,
        results=LocalJobResultStoreFactory(),
        lanes=FileLanePool(
            lambda: layout.lanes_dir(workspace.resolve_state_dir())
        ),
        launcher=JobProcessLauncher(workspace.resolve_jobs_dir, JOB_PROCESS),
        reconcile_lock=FileReconcileLock(workspace.resolve_state_dir),
        monotonic=time.monotonic,
        sleep=time.sleep,
        now_utc=system_now,
        new_job_id=lambda: uuid.uuid4().hex[:8],
    )


def _command_config(args: argparse.Namespace) -> BaseModel:
    service = _job_service(args)
    if args.action == "set":
        value = sys.stdin.read().strip() if args.value == "-" else args.value
        return service.set_config(args.key, value)
    if args.action == "unset":
        return service.set_config(args.key, None)
    return service.show_config()


def _reconcile(args: argparse.Namespace) -> None:
    """Bring every campaign up to date and start any queued job with a free
    lane, as every front-end does."""
    try:
        state = _state_dir(args)
    except ValueError:
        # No checkout found: there is no state directory to reconcile.
        return
    try:
        CampaignService(
            store=JsonlCampaignStore(layout.campaigns_dir(state)),
            features=CatalogFeatureReader(args.framework.catalog),
            now=system_now,
            repo_state=repo_state,
            errors_command=ERRORS_COMMAND,
            jobs=_job_runner(_job_service(args)),
        ).reconcile()
    except (JobServiceError, ValueError, OSError) as error:
        # The command's own answer stands; the next caller retries.
        print("reconcile failed: {}".format(error), file=sys.stderr)


def _read_events(
    args: argparse.Namespace, since_seq: int
) -> AwaitEventsResponse:
    return _service(_campaign_dir(args), args).await_events(
        campaign_id=_campaign_id(args),
        since_seq=since_seq,
        kinds=args.kinds or (),
        limit=args.limit,
        full=args.full,
    )


def _command_events(args: argparse.Namespace) -> Output:
    if not args.follow:
        return _read_events(args, args.since_seq)
    return _follow_events(args)


def _follow_events(args: argparse.Namespace) -> Iterator[BaseModel]:
    """Print each new batch until the campaign stops: paused or complete.

    Each poll reconciles first, so following a campaign from a terminal
    keeps it moving when no server runs.
    """
    since_seq = args.since_seq
    while True:
        _reconcile(args)
        batch = _read_events(args, since_seq)
        if batch.events:
            yield batch
            since_seq = batch.next_seq
            continue
        if batch.state in (CampaignState.PAUSED, CampaignState.COMPLETE):
            return
        time.sleep(args.interval)


UNIT_COLUMNS = (
    "feature",
    "scenario",
    "release",
    "machine_type",
    "state",
    "job_id",
    "attempt_count",
)
ATTEMPT_COLUMNS = (
    "attempt",
    "job_id",
    "install_from",
    "started_at",
    "outcome",
    "finished_at",
    "interrupted",
)


def _unit_rows(response: BaseModel) -> tuple[Sequence[str], list[dict]]:
    """One row per unit."""
    units = getattr(response, "units")
    return UNIT_COLUMNS, [unit.model_dump() for unit in units]


def _attempt_rows(response: BaseModel) -> tuple[Sequence[str], list[dict]]:
    """One row per attempt; a unit never attempted still gets one row."""
    columns = (*UNIT_COLUMNS[:5], *ATTEMPT_COLUMNS)
    rows = []
    for unit in getattr(response, "units"):
        base = {key: getattr(unit, key) for key in UNIT_COLUMNS[:5]}
        if not unit.attempts:
            rows.append(base)
        for number, attempt in enumerate(unit.attempts, 1):
            rows.append({**base, "attempt": number, **attempt.model_dump()})
    return columns, rows


def _write_csv(response: BaseModel, args: argparse.Namespace) -> None:
    columns, rows = args.csv_rows(response)
    writer = csv.DictWriter(sys.stdout, fieldnames=columns)
    writer.writeheader()
    writer.writerows(rows)
    if getattr(response, "truncated", False):
        print(
            "listing cut at --limit {}; more units match".format(args.limit),
            file=sys.stderr,
        )


def _add_format(
    parser: argparse.ArgumentParser, rows: Callable[[BaseModel], Any]
) -> None:
    parser.add_argument(
        "--format",
        choices=("json", "csv"),
        default="json",
        help="json (default), or csv with one row per item",
    )
    parser.set_defaults(csv_rows=rows)


def _add_filters(
    parser: argparse.ArgumentParser, with_state: bool = True
) -> None:
    parser.add_argument("--feature", action="append")
    parser.add_argument("--scenario", action="append")
    parser.add_argument("--release", action="append")
    parser.add_argument("--machine-type", action="append", dest="machine_type")
    if with_state:
        parser.add_argument("--state", action="append", choices=STATES)


def _add_command(
    subparsers: Any,
    name: str,
    help_text: str,
    handler: Callable[[argparse.Namespace], BaseModel],
    with_state: bool = True,
) -> argparse.ArgumentParser:
    parser = subparsers.add_parser(name, help=help_text)
    _add_campaign(parser)
    _add_filters(parser, with_state=with_state)
    parser.set_defaults(handler=handler)
    return parser


def _add_campaign(parser: argparse.ArgumentParser) -> None:
    which = parser.add_mutually_exclusive_group(required=True)
    which.add_argument(
        "--campaign-id",
        dest="campaign_id",
        metavar="ID",
        help=(
            "the campaign, by the name the server uses: "
            "<repo-root>/{}/{}/ID/".format(
                layout.DEFAULT_STATE_DIR_NAME, layout.CAMPAIGNS_SUBDIR
            )
        ),
    )
    which.add_argument(
        "--campaign",
        type=Path,
        dest="campaign_dir",
        metavar="DIR",
        help="a campaign directory anywhere; its id is the directory's name",
    )
    _add_repo_root(parser)


def _add_repo_root(
    parser: argparse.ArgumentParser, *, nested: bool = False
) -> None:
    """``--repo-root``. ``nested`` is for a subcommand of a parser that
    already takes it, so it is accepted in either place."""
    parser.add_argument(
        "--repo-root",
        type=Path,
        dest="repo_root",
        metavar="DIR",
        default=argparse.SUPPRESS if nested else None,
        help=(
            "ubuntu-pro-client checkout holding features/ and the server's "
            "state (default: ${}, else the checkout holding the current "
            "directory)".format(layout.REPO_ENV_VAR)
        ),
    )


def _group(subparsers: Any, name: str, help_text: str) -> Any:
    """A noun with its own verbs, as ``job`` or ``campaign``."""
    parser = subparsers.add_parser(name, help=help_text)
    return parser.add_subparsers(dest="verb", required=True, metavar="VERB")


def _verb(
    verbs: Any,
    name: str,
    help_text: str,
    handler: Callable[[argparse.Namespace], Any],
) -> argparse.ArgumentParser:
    parser = verbs.add_parser(name, help=help_text)
    _add_repo_root(parser)
    parser.set_defaults(handler=handler)
    return parser


def _add_catalogue_filters(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("--release")
    parser.add_argument("--machine-type", dest="machine_type")
    parser.add_argument("--tag")


def _add_wait(parser: argparse.ArgumentParser) -> None:
    parser.add_argument(
        "--max-wait",
        type=int,
        default=DEFAULT_WAIT_TIMEOUT_SECONDS,
        dest="max_wait",
        metavar="SECONDS",
        help="how long to wait before returning with timed_out",
    )
    parser.add_argument(
        "--interval",
        type=float,
        default=DEFAULT_WAIT_POLL_INTERVAL_SECONDS,
        metavar="SECONDS",
    )


def _add_full(parser: argparse.ArgumentParser) -> None:
    parser.add_argument(
        "--full",
        action="store_true",
        help="everything about each item instead of the brief answer",
    )


def _add_job_commands(subparsers: Any) -> None:
    jobs = _group(subparsers, "job", "run behave jobs and read what they did")

    run = _verb(jobs, "run", "queue one unit's job", _command_job_run)
    run.add_argument("feature", help="a path that feature list returns")
    run.add_argument("scenario", help="a scenario's exact name")
    run.add_argument("--release", required=True)
    run.add_argument("--machine-type", required=True, dest="machine_type")
    run.add_argument(
        "--install-from",
        default=DEFAULT_INSTALL_FROM,
        choices=INSTALL_FROM_VALUES,
        dest="install_from",
    )
    run.add_argument(
        "--wait", action="store_true", help="wait for the job to end"
    )
    _add_wait(run)
    _add_full(run)

    listed = _verb(
        jobs,
        "list",
        "queued and running jobs, then ended ones",
        _command_job_list,
    )
    listed.add_argument("--job-id", action="append", dest="job_id")
    listed.add_argument("--feature")
    listed.add_argument("--scenario", help="a scenario's exact name")
    listed.add_argument("--release")
    listed.add_argument("--machine-type", dest="machine_type")
    listed.add_argument("--state", choices=[s.value for s in JobState])
    listed.add_argument("--limit", type=int, default=DEFAULT_JOB_LIST_LIMIT)
    _add_full(listed)

    wait = _verb(
        jobs, "wait", "wait for any or all jobs to end", _command_job_wait
    )
    wait.add_argument("job_id", metavar="JOB_ID", nargs="+")
    wait.add_argument(
        "--until",
        choices=[until.value for until in WaitUntil],
        default=WaitUntil.ALL.value,
        help="return once every job has ended, or once one has",
    )
    _add_wait(wait)
    _add_full(wait)

    for name, help_text, handler in (
        (
            "errors",
            "what went wrong in a job, from its log",
            _command_job_errors,
        ),
        ("logs", "part of a job's log", _command_job_logs),
        ("kill", "kill a queued or running job", _command_job_kill),
    ):
        verb = _verb(jobs, name, help_text, handler)
        verb.add_argument("job_id", metavar="JOB_ID")
        if name == "logs":
            verb.add_argument("--lines", type=int, default=DEFAULT_LOG_LINES)
            verb.add_argument("--pattern", help="a regex to search for")
            verb.add_argument(
                "--context", type=int, default=DEFAULT_LOG_CONTEXT
            )
            verb.add_argument("--start", type=int, default=0)


def _add_catalogue_commands(subparsers: Any) -> None:
    features = _group(subparsers, "feature", "the feature files")
    listed = _verb(
        features, "list", "every feature file", _command_feature_list
    )
    _add_catalogue_filters(listed)
    described = _verb(
        features,
        "describe",
        "one feature's scenarios",
        _command_feature_describe,
    )
    described.add_argument("feature", help="a path that feature list returns")
    _add_full(described)

    scenarios = _group(subparsers, "scenario", "scenarios across features")
    found = _verb(
        scenarios, "find", "scenarios matching filters", _command_scenario_find
    )
    _add_catalogue_filters(found)
    found.add_argument("--limit", type=int, default=DEFAULT_FIND_LIMIT)
    _add_full(found)

    dimensions = _group(
        subparsers, "dimension", "the releases and machine types in use"
    )
    _verb(
        dimensions,
        "list",
        "every release and machine type, with scenario counts",
        _command_dimension_list,
    )


def _add_campaign_commands(subparsers: Any) -> None:
    campaigns = _group(
        subparsers, "campaign", "plan, run and report on campaigns"
    )

    create = _add_command(
        campaigns,
        "create",
        "create the campaign from the feature files",
        _command_create,
        with_state=False,
    )
    create.add_argument(
        "--install-from",
        default=DEFAULT_INSTALL_FROM,
        choices=INSTALL_FROM_VALUES,
        dest="install_from",
        help=(
            "install source every job in this campaign should use "
            "(default: {})".format(DEFAULT_INSTALL_FROM)
        ),
    )
    for pool in Pool:
        create.add_argument(
            "--max-{}-jobs".format(pool),
            type=int,
            dest="max_{}_jobs".format(pool),
            metavar="N",
            help=(
                "how many of this campaign's {} jobs may be in flight at "
                "once (default: 1 if the scope covers the {} pool)".format(
                    pool, pool
                )
            ),
        )

    _verb(campaigns, "list", "every campaign on this checkout", _command_list)

    run = campaigns.add_parser("run", help="set the intent to run")
    _add_campaign(run)
    run.set_defaults(handler=_command_run)

    pause = campaigns.add_parser("pause", help="set the intent to hold")
    _add_campaign(pause)
    pause.add_argument(
        "--kill", action="store_true", help="kill the jobs in flight"
    )
    pause.set_defaults(handler=_command_pause)

    retry = _add_command(
        campaigns,
        "retry",
        "ask for another attempt at units, and run",
        _command_retry,
    )
    retry.add_argument("--reason", default="")

    status = _add_command(
        campaigns, "status", "show current state per unit", _command_status
    )
    status.add_argument(
        "--problems",
        type=int,
        default=MAX_UNITS_LIMIT,
        dest="problems_limit",
        metavar="N",
        help="list at most N problem rows (default: all)",
    )
    status.add_argument(
        "--group-by",
        default=GroupBy.SCENARIO.value,
        choices=GROUPINGS,
        dest="group_by",
        help=(
            "list problems one scenario per row with its units by state, "
            "or one unit per row (default: scenario)"
        ),
    )
    _add_full(status)

    units = _add_command(
        campaigns, "units", "list every unit with its state", _command_units
    )
    units.add_argument("--limit", type=int, default=DEFAULT_UNITS_LIMIT)
    _add_format(units, _unit_rows)

    history = _add_command(
        campaigns, "history", "show every attempt per unit", _command_history
    )
    history.add_argument("--limit", type=int, default=DEFAULT_UNITS_LIMIT)
    _add_format(history, _attempt_rows)

    exported = campaigns.add_parser(
        "export",
        help=(
            "write a complete campaign's evidence bundle: a summary for "
            "review, plus every job's files and the raw records"
        ),
    )
    _add_campaign(exported)
    exported.add_argument(
        "--output",
        type=Path,
        metavar="PATH",
        help=(
            "where to write the .tar.gz; an existing file is never "
            "replaced (default: <state dir>/{}/ID.tar.gz)".format(
                layout.EXPORTS_SUBDIR
            )
        ),
    )
    exported.set_defaults(handler=_command_export)

    events = campaigns.add_parser(
        "events", help="read the events a campaign's records announce"
    )
    _add_campaign(events)
    events.add_argument(
        "--since-seq",
        type=int,
        default=0,
        dest="since_seq",
        help="return events numbered above this (default: all)",
    )
    events.add_argument(
        "--kinds",
        action="append",
        metavar="KIND",
        help=(
            "an event kind, family or preset to return, repeatable; omit "
            "for all. Families: {}. Presets: {}".format(
                ", ".join(EVENT_FAMILIES), ", ".join(EVENT_PRESETS)
            )
        ),
    )
    events.add_argument("--limit", type=int, default=DEFAULT_EVENTS_LIMIT)
    events.add_argument(
        "--follow",
        action="store_true",
        help=(
            "keep printing batches, one JSON document per line, until the "
            "campaign is paused or complete, reconciling as it goes"
        ),
    )
    events.add_argument(
        "--interval",
        type=float,
        default=5.0,
        help="seconds between polls with --follow (default: 5)",
    )
    _add_full(events)
    events.set_defaults(handler=_command_events)


def _add_config_command(subparsers: Any) -> None:
    config = subparsers.add_parser(
        "config",
        help=(
            "show or change this checkout's config: max jobs per pool, and "
            "the behave options every job runs with"
        ),
    )
    _add_repo_root(config)
    actions = config.add_subparsers(dest="action")
    shower = actions.add_parser("show", help="show the config (the default)")
    _add_repo_root(shower, nested=True)
    setter = actions.add_parser(
        "set", help="set max_jobs.<pool> or behave.<option>"
    )
    _add_repo_root(setter, nested=True)
    setter.add_argument("key", metavar="KEY")
    setter.add_argument(
        "value",
        metavar="VALUE",
        help="the value, or - to read it from stdin (for secrets)",
    )
    unsetter = actions.add_parser(
        "unset",
        help="return max_jobs.<pool> to its default, or drop an option",
    )
    unsetter.add_argument("key", metavar="KEY")
    _add_repo_root(unsetter, nested=True)
    config.set_defaults(handler=_command_config)


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="pro-e2e",
        description=(
            "Run behave jobs and campaigns on an ubuntu-pro-client checkout."
        ),
    )
    subparsers = parser.add_subparsers(dest="command", metavar="NOUN")
    _add_job_commands(subparsers)
    _add_campaign_commands(subparsers)
    _add_catalogue_commands(subparsers)
    _add_config_command(subparsers)
    server = subparsers.add_parser(
        "mcp",
        help=(
            "serve the MCP tools for one checkout over streamable HTTP, "
            "until stopped; PRO_E2E_MCP_HOST and PRO_E2E_MCP_PORT set the "
            "address"
        ),
    )
    _add_repo_root(server)
    return parser


def main(
    argv: Sequence[str] | None = None,
    load_reader: Callable[[Path], SuiteReader] = load_checkout_reader,
) -> int:
    """Run one command. ``load_reader`` loads the suite reader of the
    checkout the command reads feature files from, when it first does."""
    parser = build_parser()
    args = parser.parse_args(argv)
    # Only a command that reads feature files loads the reader, so the
    # others work while it is broken, or with no checkout at all.
    args.framework = BehaveFramework(lambda: load_reader(_repo_root(args)))
    if args.command == "mcp":
        if args.repo_root is not None:
            # The server reads its settings from the environment when it
            # loads, and its jobs inherit them.
            os.environ[layout.REPO_ENV_VAR] = str(args.repo_root)
        # Imported here: the MCP framework loads only for the server.
        from pro_e2e.mcp import server

        server.main()
        return 0
    handler = getattr(args, "handler", None)
    if handler is None:
        parser.print_usage(sys.stderr)
        print("a command is required", file=sys.stderr)
        return 2

    try:
        result = handler(args)
        if getattr(args, "format", "json") == "csv":
            assert isinstance(result, BaseModel)
            _write_csv(result, args)
            return 0
        outputs = [result] if isinstance(result, BaseModel) else result
        for output in outputs:
            json.dump(output.model_dump(), sys.stdout, sort_keys=True)
            sys.stdout.write("\n")
            sys.stdout.flush()
    except (ValueError, OSError, JobServiceError) as error:
        print(str(error), file=sys.stderr)
        return 2
    finally:
        _reconcile(args)
    return 0


if __name__ == "__main__":
    sys.exit(main())

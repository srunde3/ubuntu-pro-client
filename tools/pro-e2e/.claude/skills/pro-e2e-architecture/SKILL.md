---
name: pro-e2e-architecture
description: Architecture and design rules for tools/pro-e2e, which runs ubuntu-pro-client's behave scenarios and campaigns from a CLI or over MCP. Use before changing code in tools/pro-e2e, when adding or changing an MCP tool, a CLI command or a config variable, and when deciding which module a change belongs in.
---

# pro-e2e architecture

`tools/pro-e2e` is a standalone `uv` project for Python 3.10 and later. The root repository's Python 3.5 rule does not apply here. It ships one package, `pro_e2e`, in six parts:

- `jobs/` is the job service: the catalog, and scenarios run as queued jobs. It knows no test framework.
- `behave/` is the test framework's adapter: loading the checkout's suite reader and mapping what it reads onto the catalog, the command and environment a job runs with, how a running job is stopped so it cleans up, and reading a job's report and log. It implements `jobs`' `Framework` port.
- `campaign/` keeps the durable record of a campaign and queues its jobs through the job service.
- `job_process.py` is the process each job runs under.
- `mcp/` is the MCP server: `server.py` and its own `settings.py`.
- `cli.py` is the `pro-e2e` command. `pro-e2e mcp` starts the server.

## Dependency direction

The parts are layered: `cli`, then `mcp` and `job_process`, then `behave` and `campaign`, then `jobs`. A part imports only the parts below it, and parts on one level import neither each other. So `behave` is an adapter that `jobs` and `campaign` never import: the composition roots (`cli.py`, `mcp/server.py`, `job_process.py`) build `BehaveFramework` and pass it in. `campaign` imports only `jobs.domain.catalog` (in its adapters only), `jobs.domain.pools` and `jobs.domain.layout`, so it can be extracted on its own. `jobs` imports no other part. The job process imports neither `campaign` nor a front-end. No module imports the checkout's `features` package by name: `behave/suite.py` loads it from the checkout's files (DEC-58). Only `mcp/server.py` imports the MCP framework; `cli.py` imports the server only when `pro-e2e mcp` runs.

`uv run lint-imports` enforces these rules and the layer table below, using the contracts under `[tool.importlinter]` in `pyproject.toml`. If a change breaks a contract, first move the code to the layer it belongs in. Change a contract only when the architecture itself changes, in the same commit, with the reason in the commit message.

## Layers

`jobs` and `campaign` use ports and adapters. A layer with more than one concern is a package with one module per concern. `behave/` is the adapter for `jobs`' `Framework` port: `framework.py` holds `BehaveFramework`, `suite` loads the checkout's suite reader, and `command`, `environment`, `report` and `logs` hold what it knows about behave.

| Layer | `jobs/` | `campaign/` | Rule |
| --- | --- | --- | --- |
| Domain | `domain/`: `jobs`, `catalog`, `results`, `queue`, `config`, `logs`, `limits`, `pools`, `layout` | `domain/`: `records`, `state`, `schedule`, `classify`, `events`, `feed`, `signals`, `discovery`, `bundle` | Pure rules. No file, process or network I/O. |
| Views | `views.py` | `views/`: `responses`, `export` | Pure projections of domain types into DTOs and export files. A view decides nothing. |
| Ports | `ports.py` | `ports.py` | `Protocol` interfaces the services depend on. |
| Adapters | `adapters.py` | `adapters.py`, `repo.py` | Implement the ports with the filesystem, `subprocess`, `fcntl` and git. |
| Services | `service.py` (`JobService`) | `service.py` (`CampaignService`) | Orchestrate domain and ports. Most behaviour changes belong here. |
| DTOs | `messages.py` | `messages.py` | Pydantic models returned to front-ends. |

`job_process.py` is the process each job runs under. It builds its own `JobService` and reconciles jobs only.

The front-ends are `mcp/server.py` and `cli.py`. Each builds its own `JobService` and `CampaignService` from the real adapters, as `job_process.py` builds its `JobService`, and gives a campaign's `CatalogFeatureReader` the same framework's catalog that its `JobService` validates units against; the copies are deliberate, and `tests/jobs/test_reconcile.py` runs the server's and the CLI's reconcile in their own processes, and a job process's reconcile after it exits. Their handlers parse arguments, call one service method and serialise the result. `mcp/settings.py` parses the server's own env vars (address, poll timeout, the checkout served) once into `Settings`; the checkout's config is `jobs/domain/config.py`, stored in `config.json`.

Small collaborators are passed as plain callables, not ports: the clock (`now_utc`, `now`, `monotonic`), `sleep`, `new_job_id` and the git read (`repo_state`). Tests replace them with lambdas.

## Where a change goes

| Change | Put it in |
| --- | --- |
| A rule about units, attempts, campaign states, scheduling or classification | the module for that concern in the part's `domain/` |
| Anything about how behave reads, runs, stops or reports a scenario (mapping the suite model onto the catalog, run names, the command, `UACLIENT_BEHAVE_*`, the stop signal and grace period, the JSON report, the plain-formatter log) | `behave/`, reached through the `Framework` port |
| A rule about what a valid feature file is | the suite reader in `features/tools/suite`, on main |
| How a result is shown to a caller or written for a reviewer | the part's views |
| A new kind of external interaction | a `Protocol` in `ports.py`, an adapter in `adapters.py`, and a fake for tests |
| What a tool or command does | the service method |
| A new MCP tool | a handler in `mcp/server.py` registered with the local `@tool`, plus the README. Its description is the only agent documentation (DEC-50) |
| A new CLI command | a handler in `cli.py` under its noun group (`job`, `campaign`, `feature`, `scenario`, `dimension`, `config`), over the same service method as its MCP tool, with the same name |
| A new setting for jobs | `jobs/domain/config.py`, set with `pro-e2e config`, and the README's configuration section. Never an env var: a job must not depend on who starts it |
| A new server env var | `mcp/settings.py` (`Settings` and its parser) and the README's environment section |
| A new path under the state directory | `jobs/domain/layout.py`, which names paths and reads no env vars. The caller resolves `PRO_E2E_STATE_DIR` and passes it in. |

Register MCP tools with the local `@tool` decorator in `mcp/server.py`, never with `@mcp.tool`. It returns one compact JSON text block and publishes no output schema, and the server lists input schemas without `title` annotations, which keeps results and the tool list small.

## State on disk

A server serves one checkout, fixed when it starts: `--repo-root`, else `UBUNTU_PRO_CLIENT_REPO`, else the checkout holding its working directory (DEC-01). Everything it writes lives under that checkout's `.pro-e2e/`, or under `$PRO_E2E_STATE_DIR` when it is set. A CLI command finds its checkout the same way, and with it the state directory:

| Path | Holds | Written by |
| --- | --- | --- |
| `config.json` | the checkout's config (`CheckoutConfig`): max jobs, behave options; owner-only | `pro-e2e config` |
| `reconcile.lock` | held while a process reconciles or a command writes; re-entrant within a thread | `reconcile`, campaign create/run/pause/retry, `kill_job` on a queued job |
| `jobs/<job_id>/request.json` | what to run (`JobRequest`), written once when queued | `JobService.queue_job` (from `run_job`, and from campaigns) |
| `jobs/<job_id>/job.json` | the launch record (`JobRecord`), written once while holding `job.lock` | `JobService.reconcile` |
| `jobs/<job_id>/result.json` | the job's result (`JobResult`), written once by rename | the job process; reconcile for a job that could not start; `kill_job` for a job still queued |
| `jobs/<job_id>/job.lock` | held by the job process while the job lives; holds its PID | the job process |
| `jobs/<job_id>/kill` | left by a kill, for a job process still starting up | `kill_job` |
| `lanes/<pool>/<n>.lock` | held by the process of the job using that lane | the job process |
| `jobs/<job_id>/stdout.log` | combined stdout and stderr of the job | the job process (the output of uv and behave) |
| `jobs/<job_id>/report.json` | behave's JSON report | the behave subprocess |
| `campaigns/<id>/campaign.json` | the header and the units in scope, written once | `CampaignService` (create) |
| `campaigns/<id>/records.jsonl` | every later record, append only; a torn last line is ignored and cut off by the next append | `CampaignService`, under `reconcile.lock` |
| `exports/<id>.tar.gz` | the evidence bundle | `export_campaign`, `pro-e2e campaign export` |

Only facts are written (the plan, intents, retries, attempts and their outcomes, starved pools and overdue jobs). Events are never stored: `domain/feed.py` derives them from the records on every read. Its unit states, progress and named state are rebuilt by replaying its record file through `domain/state.py` (`reduce_units`, `progress`, `state_of`).

## Process model

- A server process serves MCP over streamable HTTP at `http://PRO_E2E_MCP_HOST:PRO_E2E_MCP_PORT/mcp`. The `@tool` decorator runs each call on a worker thread, because FastMCP would run a sync tool on its event loop, where one waiting call stalls every client. Several servers and CLIs may share a state directory.
- Nothing long-lived drives jobs. `JobService.reconcile` starts queued jobs on free lanes, under `reconcile.lock`, from files alone. It runs after every tool call (in the `@tool` decorator), every 5 s in the server, after every CLI command, and in a job's own process after it records its result and lets go of its lane.
- Campaigns have no driver either. `CampaignService.reconcile` brings every campaign up to date -- records ended jobs, queues queueable units up to each campaign's max jobs -- and then reconciles the job queue, all under one hold of `reconcile.lock`. The server and the CLI run it; the job process runs only `JobService.reconcile`, because the job layer knows nothing of campaigns. Any number of campaigns run at once.
- `mcp/server.py` holds one `JobService` and one `JsonlCampaignStore`, shared so a reader waiting for events is woken by this process's appends. `CampaignService` is built per call, with `campaign_jobs()` as its job runner. Nothing about a job or a campaign is held in memory.
- Each job runs under `pro_e2e/job_process.py`, in its own session. The job process holds the job's lane lock (`lanes/<pool>/<n>.lock`) and `jobs/<id>/job.lock` for its whole life, runs behave under `uv run` (DEC-55) as a child with a parent-death signal and stdin from `/dev/null`, and when it exits decides the unit's result through the `Framework` port and the rules in `jobs/domain/results.py`, and writes `result.json`. A job's state is read off those files and locks, from any process: a killed job is interrupted, never failed. `kill_job` sends SIGTERM to the job process and returns. The job process asks its child to stop with the `Framework` port's stop signal, once (SIGINT to uv alone, which passes it to behave once, so behave runs its after hooks and cleanups and deletes its machines), and keeps waiting; after the framework's grace period (5 minutes for behave) it kills the child's whole process group, and once the child exits it kills whatever is left of the group (DEC-44). It first leaves `jobs/<id>/kill` for a job process still starting; a queued job gets a `result.json` marked killed and never starts.

## Surface rules

- Shape the service and CLI first: what a response carries, and how many calls a task takes. Tune MCP defaults, limits and schema size separately, with constants of MCP's own where it differs from the CLI. Token cost justifies only the tuning.
- A read whose items have two natural sizes answers briefly by default; `full` (`--full`) adds the rest. A brief item carries what the next decision needs, nothing the caller sent or can derive. A full item is a subclass of the brief one, in a union, so each serialises by its own class (DEC-51).
- No response names a path in the state directory: a job's contents are read by job id (DEC-52). The checkout a job ran in and an export bundle's path, relative to the state directory, are the exceptions.
- No MCP tool takes a path on the server's disk: a client may see the checkout at another path (DEC-01).
- A failure's `message` is whole wherever it is stored first; every bounded copy or view marks a cut with `truncated` and a marker naming the command that shows the rest (DEC-38).
- A tool description says what the tool is for, the facts an agent cannot work out from the tools, and where to go next. It does not restate the response shape.
- One name per command: the MCP tool, the CLI command and the service method say the same thing (`run_job`, `job run`, `JobService.run_job`). Parameters use the glossary's terms: `feature`, `scenario`, `release`, `machine_type`.
- Reuse the existing taxonomy. A combo is `{release, machine_type}`, and a unit is a scenario on one combo. Do not invent notation such as `release/machine_type` strings.
- Every list that grows takes a `limit`, and reports `total` and `truncated` (plus `limit_clamped` when the limit was capped).
- Reject unknown filter values with an error. An empty result would hide the typo.
- Raise `JobServiceError` or `CampaignError` for caller mistakes. FastMCP reports them as `isError`, and the CLI prints them and exits 2. Return an expected outcome that is not an error, such as a queued job or a wait that ran out (`timed_out`), as its own typed response.

## Duplication and vocabulary

Duplication across `jobs` and `campaign` is intentional, so each part can move upstream on its own. Do not merge copies or add imports between parts or sync tests. Feature files are the exception: the checkout's own suite reader (`features/tools/suite` on main) reads them, and `behave/framework.py` maps its model onto the catalog's types. A rule about what a valid feature file is belongs in that reader, upstream, not here. Copy small reference lists from `features/` by hand, as `pools.py` does for machine types.

Copies must agree on the concept. A field, enum value or term that means the same thing has the same name and the same values in every copy. When you touch a copy that disagrees, make it agree.

## Change policy

- The package has no consumers. Make a breaking change when it improves the design, for example its maintainability, its surface or its duplication, and say which in the commit. Add no compatibility shims, optional fields or legacy readers. Mark the change with `!` in the commit type, and tell the user.
- Commit messages are concise and use conventional commits: `fix(jobs): ...`, `feat(campaign)!: ...`.
- Code should explain itself. Keep comments short. If behaviour needs a long comment to be understood, raise it with the user.
- Code comments and docstrings describe the current behaviour only, never history.
- `README.md` is the source of truth for the tool surface, env vars and defaults. Update it in the same commit as the change.
- When a tool's name, parameters or behaviour changes, update its MCP description in the same commit.

## Tests

The test tree mirrors the source tree, so a failing file names the module that broke. The tests of `pro_e2e/campaign/domain/schedule.py` are in `tests/campaign/domain/test_schedule.py`, and so on for every module:

| Directory | Holds |
| --- | --- |
| `tests/jobs/` | one file per `jobs/` module, with `domain/` mirrored as a directory, plus `test_golden.py` for on-disk byte shapes and `test_reconcile.py` for reconcile across processes |
| `tests/behave/` | one file per `behave/` module, plus `test_framework_integration.py` for the real corpus |
| `tests/campaign/` | one file per `campaign/` module, with `domain/` and `views/` mirrored as directories; `test_service.py` and `test_service_commands.py` both test `service.py` |
| `tests/mcp/` | the tools over the real MCP protocol, the server's wiring, `test_settings.py`, and `test_startup.py` for settings at import |
| `tests/test_cli.py` | the `pro-e2e` command |
| `tests/e2e/` | the e2e tests, with real uv and behave |

A test file holds the tests of one module. Helpers and constants it needs are defined in it, so the file reads on its own.

Each directory is a Python package, so test files with the same name can coexist. Every fake lives in `tests/conftest.py`, one per port, so tests across tiers share it. Tests read feature files with the repository's own suite reader (`behave_framework()`, `repo_reader`), as a server reads every checkout with its own checkout's reader; `make_service` builds a `JobService` over them, so a new port is added in one place. An autouse fixture points `PRO_E2E_STATE_DIR` at the test's own directory, because every front-end reconciles. The `pro-e2e-unit-tests`, `pro-e2e-integration-tests` and `pro-e2e-e2e-tests` skills describe what each tier tests.

## Checks

Run these from `tools/pro-e2e`. Every one must pass before a change is done:

```bash
uv sync --extra test --extra lint
uv run pytest -q -m "not e2e" --cov
uv run black --check pro_e2e tests
uv run isort --check-only pro_e2e tests
uv run flake8 pro_e2e tests
uv run mypy pro_e2e
uv run lint-imports
```

Coverage is a signal, not a gate: nothing fails on a number. The report lists the lines and branches each file misses. Read them for the files you changed, and either cover them or say in the commit why they stay uncovered.

`uv sync --extra lint` alone removes pytest from the environment. Always sync both extras together. CI runs these checks, without coverage, on every push and pull request that touches `tools/pro-e2e`, but a commit must pass them locally first.

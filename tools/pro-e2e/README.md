# pro-e2e

`pro-e2e` runs this repository's behave scenarios (`features/`) as queued
jobs, and records campaigns of them, such as an SRU verification. Use it from
the `pro-e2e` command, or over MCP with `pro-e2e mcp`.

## What it does

The MCP server exposes these tools. Each is also a `pro-e2e` command; the
[CLI reference](../../dev-docs/reference/pro_e2e_cli.md) maps one to the
other.

- `list_features` -- lightweight catalog of feature files.
  - Each entry: `path`, `title`, `scenario_count`, `requires_config`. `describe_feature` gives the combos each scenario covers.
  - Optional `release`, `machine_type` and `tag` filters keep only features with at least one matching scenario.
  - `unreadable` lists every feature file that cannot be read, with `path` and `error`, the suite reader's reasons on one line, whatever the filters.
- `describe_feature` -- detail for a single feature (`feature` must be a path from `list_features`).
  - Returns its title, tags, required config, and every scenario: name, line, type, tags, required config, and the distinct `(release, machine_type)` combos it supports.
  - `full` adds each outline's `example_columns` and `examples`: every `Examples` row with its `line`, its `combo` and its `cells`, in the order of `example_columns`.
- `list_dimensions` -- every distinct `release` and `machine_type` (substrate) used across the whole suite, each with a count of scenarios that reference it.
  - Use it to discover valid filter values.
- `find_scenarios` -- reverse lookup across all features.
  - Optional `release`, `machine_type` and `tag` filters.
  - Returns each match's `feature`, `name`, `line`, `type`, `tags`, required config, and `combo_count`, how many of its combos satisfy the filters; `full` adds those `combos`.
  - `limit` caps the matches (default 20 over MCP, 50 from the CLI), with `total` and `truncated` alongside; `limit_clamped` is set when a value above the server max was capped.
- `run_jobs` -- queues one job per combo of one scenario, to run in the background: each job is one unit, the scenario on one release and one machine type.
  - Returns `jobs`, in the order of `combos`: each one's `job_id` and `state`, `running` when its pool had a free lane, else `queued` with `queue_position` (1 is next in its pool). A queued job starts by itself when a lane frees; see [How a job runs](#how-a-job-runs).
  - `feature`, `scenario` and `combos` (each a `release` and `machine_type`, at most 50) are required. `scenario` is a scenario's exact name, as `describe_feature` lists it, and the scenario must cover every combo. Each job runs that scenario's rows for its combo and no other scenario.
  - Every combo is checked before any job is queued. A combo that matches no unit is refused, and so is one that matches more than one: two scenarios with the same name that both cover the combo, which behave would run together. A refused combo, a combo given twice, or a failure to queue leaves no job queued, and the error names each refused combo.
  - Each job runs in its own session with no stdin, so `kill_job` stops it and everything it started.
  - Optional `install_from` controls where `ubuntu-pro-client` is installed from before the scenario runs (sets `UACLIENT_BEHAVE_INSTALL_FROM` for the behave subprocess). Allowed values: `local` (default), `archive`, `daily`, `staging`, `stable`, `proposed`.
  - Each job's record holds `repo`: the checkout's `root`, and its git `commit`, `branch` and `dirty` flag when the job started (the last three `null` when it isn't a git checkout), so results can be correlated back to the exact code tested.
- `list_jobs` -- lists jobs and what came of them, read off disk, so a job started by another server, by the CLI, or before a restart is listed and its state is current. See [A job's result](#a-jobs-result).
  - Queued and running jobs come first, then ended ones (finished, interrupted or unreadable), each group most recently queued first. `limit` caps the whole list, with `total` and `truncated` alongside; it must be positive, and values above the server max are capped, with `limit_clamped` set.
  - A brief row (`JobRow`, the default) has `job_id`, `state`, `interruption` (`killed` or `died`, for an interrupted job), `error` (for an unreadable job: which of its files cannot be read, and why), the unit (`feature`, `scenario`, `release`, `machine_type`), `outcome`, `reason`, the `instances` that did not pass (`id`, `status`, `reason`), each failure without its traceback, `campaign_id`, `queue_position` (queued only) and `finished_at`.
  - `full: true` gives full rows (`FullJobRow`): every instance with its name, each failure with its `traceback`, and `returncode`, `queued_at`, `started_at`, `install_from`, `repo` and `config` (each secret shown only as `<set>`).
  - `pools` gives each pool's max jobs and busy lanes, which is why a job is queued.
  - Optional `job_ids`, `feature`, `scenario` (exact name), `release`, `machine_type`, and `state` filters. An unknown `job_id` is rejected. A job whose request cannot be read matches only `job_ids` and `state`.
- `wait_for_jobs` -- waits until any or all of up to 50 jobs have ended.
  - `until` is `all` (the default) or `any`. A job that had already ended counts, so to follow several jobs, pass only those still open. A job named twice is waited for once; an unknown job refuses the call before any wait.
  - Returns `jobs`, each job's `list_jobs` row in the order given, brief or with `full`. If the wait runs out first, it returns every job as it stands, with `timed_out: true`; call it again to keep waiting.
  - `max_wait_seconds` defaults to the server's `PRO_E2E_MCP_POLL_TIMEOUT`, and a longer wait is rejected; see [Environment variables](#environment-variables).
- `job_errors` -- what went wrong in a job, from its log: every traceback, hook error and failed assertion in the order they happened, each with its line range, the failing step above it, and the exception raised.
  - The first region is usually the cause and later ones its consequences; `errors` is capped with `errors_total` alongside, long regions and lines are elided.
  - `finished` says whether behave reached its summary; `summary` is that block; `tail` is there when the parser has nothing to say (uv failing before behave starts, a killed job).
- `job_logs` -- reads part of a job's stdout log, every line prefixed with its number.
  - With `pattern` (a regex): the matching lines from `start` on, each with `context` lines around it, grep-style, until the next window would exceed `lines`. `matches` counts every match whether or not it fit.
  - Without: `lines` lines from `start`, or the last `lines` when `start` is 0.
  - `truncated` says the `lines` budget cut something.
- `kill_job` -- kills a queued or running job, whichever process started it. The job ends `interrupted` with `interruption` `killed`, never as a failure; `killed` is false when there was nothing to stop.
  - It returns once the kill is sent. A running job's behave is interrupted and runs its cleanup, which deletes the machines it made, so the job stays `running` until that ends, for up to 5 minutes; see [How a job runs](#how-a-job-runs).
- `show_config` -- the checkout served (`checkout`: its root, commit, branch and whether it is `dirty`) and its `state_dir`, and the checkout's config, read-only: each pool's `max_jobs` and `busy` lanes, and the behave options set, each secret shown only as `<set>`. Only the user changes it, with `pro-e2e config`; see [Configuration](#configuration).

A filter value nothing has is rejected rather than answered with an empty
list, and the error names the tool that lists the valid values:

- `list_features` and `find_scenarios` take the releases and machine types
  `list_dimensions` lists, and the tags on the features and scenarios
  `describe_feature` shows.
- `list_jobs` takes a `feature`, `scenario`, `release` or `machine_type`
  that the checkout's feature files have, or that some job ran.
- `create_campaign` takes the releases, machine types and features the
  checkout's feature files have, and the scenarios of the features in scope.
- `campaign_status`, `unit_history` and `retry_units` take lists of
  `features`, `scenarios`, `releases` and `machine_types` that some unit of
  the campaign has, and of unit `states`. A unit is selected when it has
  one of the values of every list given.

Campaign tools are listed under [Campaigns](#campaigns).

Release and substrate values are derived by parsing each feature's Gherkin `Examples` tables with the `behave` library, so the catalog always reflects the current feature files. Which machine types a job may run on is fixed in `pro_e2e/jobs/domain/pools.py`, copied from `features/machine_types.py`.

## Campaigns

A campaign is the durable record of which test units are in scope for a verification run, what has been attempted, and what to
run next. A job knows only what it ran; a campaign records what each attempt
established, across as many jobs and days as it takes.

`create_campaign` plans one and stores it without starting anything;
`list_campaigns` and `campaign_status` report on them. A campaign whose files
cannot be read is listed with `state` `unreadable` and an `error` saying which
file and why; every other tool refuses it with that error, and reconcile
skips it with a warning, so it holds up no other campaign or job. A campaign's state is
its intent -- what the caller last asked for: `never_run`, `run` or `hold` --
plus its progress, read off its units. `control_campaign` takes two actions:

- `run` sets the intent to run, and queues up to the campaign's `max_jobs`
  behave jobs in each pool. The server's reconcile, every 5 seconds and
  after every tool call, records each outcome and queues the next unit, so
  no further calls are needed to keep the campaign moving.
- `pause` sets the intent to hold. No new job starts, and jobs in flight
  finish and are recorded. With `kill: true` the jobs in flight are killed
  instead: their attempts are recorded as interrupted, and their units run
  again on the next `run`.

The named states follow from the two: `created`, `running`, `finishing` (the
last jobs are in flight), `complete` (every unit has an outcome; nothing writes
this), `pausing` (on hold, jobs still draining) and `paused`. A complete
campaign is never closed: `retry_units` gives it work and sets it running
again.

Any number of campaigns may run at once, sharing the checkout's lanes with
one-off jobs; see [How a job runs](#how-a-job-runs). A campaign's `max_jobs`
is its own share, within the checkout's max jobs.

`await_campaign_events` is how a caller follows a running campaign: it blocks
until something happens, returns every event after a cursor, and always
reports the campaign's state -- state, intent, progress, jobs in flight,
counts by unit state -- so an empty batch is still informative. Each change of
state is announced as `campaign.<state>`. Events are filtered by kind (`unit.failed`) or family
(`unit.*`), and a `unit.failed` event carries the failing steps so a failure
can be judged without fetching the job's report. `anomaly.*` events and
`job.overdue` are derived signals offered for judgement -- repeated skips,
one scenario failing across every release, a unit the job service refused, a job running far
too long -- and nothing acts on them automatically.

`unit_history` lists every attempt at each selected unit -- the job it ran
as, what it installed from, and its outcome -- so how a unit got to where it
is can be read without scanning the event stream.

`retry_units` asks for another attempt at units that already had one, which
is the only way a non-passing unit is ever re-run. It always sets the
campaign's intent to run. `kill_job` kills a job that has hung: the job is
interrupted, and a running campaign queues its unit again.
`export_campaign` writes a complete campaign's evidence bundle under
`exports/`. Every secret set in the config is replaced, in every file of
the bundle, by a marker naming its option, such as
`<REDACTED:contract_token>`.

Everything is also usable without the server through the `pro-e2e`
CLI, whose commands are the tools' own under noun-first names (`job run`
for `run_jobs`, `campaign status` for `campaign_status`), reading and
writing the same files. See the
[CLI reference](../../dev-docs/reference/pro_e2e_cli.md), and
[pro_e2e/campaign/README.md](pro_e2e/campaign/README.md) for the record
format and how job results map onto attempts.

## Running the server

The server serves MCP over streamable HTTP, for one checkout. Start it
inside the checkout, for example from `tools/pro-e2e`:

```bash
uv run pro-e2e mcp
```

It serves `--repo-root` if given, else `UBUNTU_PRO_CLIENT_REPO`, else the
checkout holding the directory it starts in: the nearest directory, from there
upwards, holding `features/` and `tox.ini`. Outside any checkout, or given a
directory that is not one, the server exits with an error.

The server reads feature files with the checkout's own suite reader
(`features/tools/suite` on main), so a file is judged by that checkout's
conventions. It loads the reader before it listens, and exits with an error if
the checkout has none: rebase an older checkout onto main. A file the reader
rejects is listed as unreadable, with the reader's reasons. Feature files are
read again whenever they change; an edit to the reader itself takes effect when
the server restarts. A CLI command loads the reader only when it reads feature
files, so `job kill`, `config` and the like work while it is broken.

Every tool lists features from that checkout, runs jobs in its working tree as it is, and
keeps its state there, so an agent tests its edits by saving them and running a
job. No tool takes a checkout: an MCP client may see the checkout at another
path, as an agent in a container that mounts it does. `show_config` names the
checkout served, with its commit, branch and whether it has uncommitted
changes. To serve a second checkout, start a second server on another port.

What the jobs need, such as a contract token, goes in the checkout's
[configuration](#configuration), not the server's environment.

It listens on `http://127.0.0.1:21000/mcp`; `PRO_E2E_MCP_HOST` and
`PRO_E2E_MCP_PORT` change the address, and `/healthz` answers
`{"status": "ok", "checkout": "<the checkout served>"}`. A server whose port
another process holds exits at once and says so. Each tool call runs on a worker thread of its own, so a
call that waits holds up only its own caller.

Then point an MCP client at it. For Claude Code:

```bash
claude mcp add --transport http pro-e2e http://127.0.0.1:21000/mcp
```

Other clients take the same URL, for example:

```json
{
  "mcpServers": {
    "pro-e2e": {
      "type": "http",
      "url": "http://127.0.0.1:21000/mcp"
    }
  }
}
```

## Configuration

Each state directory has one config, `config.json`, set only with
`pro-e2e config`, run from `tools/pro-e2e`. Every process that starts jobs reads it, so a
job runs the same whoever starts it.

```bash
# Run inside a checkout, or pass --repo-root, or set UBUNTU_PRO_CLIENT_REPO.
uv run pro-e2e config                                   # show it
uv run pro-e2e config set max_jobs.lxd 3
echo "$TOKEN" | uv run pro-e2e config set behave.contract_token -
uv run pro-e2e config unset behave.custom_ppa
```

- `max_jobs.<pool>`: how many behave jobs may run at once in that pool.
  Defaults are `lxd` 1, `cloud` 0, `wsl` 1. `0` disables the pool, so cloud
  machine types are off until `max_jobs.cloud` is set. `wsl` may only be `0`
  or `1`, because WSL jobs share one Windows host.
- `behave.<option>`: any option behave reads from `UACLIENT_BEHAVE_<OPTION>`
  (`features/environment.py`), such as `contract_token` or `custom_ppa`.
  `install_from`, `releases` and `machine_types` are set per job and cannot
  be configured. Secrets (the contract tokens, the staging service account
  password, the Landscape keys) are never shown: `config` prints them as
  `<set>`, and `-` reads the value from stdin so it stays out of your shell
  history. `config.json` is readable only by you.

A change applies to every job that starts after it, campaign jobs included.

A job gets no `UACLIENT_BEHAVE_*` variable from the process that starts it,
only those from the config, plus `UACLIENT_BEHAVE_INSTALL_FROM` from its own
request. The server warns at startup about any it was started with. behave
still reads `~/.config/protest.yaml` itself, underneath the config.

Each machine type draws on one pool:

| Pool | Machine types |
| --- | --- |
| `lxd` | `lxd-container`, `lxd-vm` |
| `cloud` | `aws.*`, `gcp.*`, `azure.*`, including `pro` and `pro-fips` |
| `wsl` | `wsl` |

A running job holds one lane in its pool. Lanes are lock files under
`lanes/<pool>/`, shared by every process on the state directory. Busy counts
every held lane, so lowering max jobs takes effect at once: nothing new
starts until busy falls below it.

## Environment variables

The server reads these at startup:

- `PRO_E2E_MCP_HOST`: host to bind. Defaults to `127.0.0.1`.
- `PRO_E2E_MCP_PORT`: port to bind. Defaults to `21000`.
- `PRO_E2E_MCP_POLL_TIMEOUT`: longest wait `wait_for_jobs` and
  `await_campaign_events` may be asked for, in seconds, and how long
  `wait_for_jobs` waits by default. Defaults to `60`, and must be between 1
  and 120 -- the real ceiling is the MCP client's own request timeout, which
  varies per host. A call asking for longer is rejected rather than quietly
  shortened.
- `UBUNTU_PRO_CLIENT_REPO`: the checkout the server serves, when
  `--repo-root` is not given. Defaults to the checkout the server starts in.
- `PRO_E2E_STATE_DIR`: where everything is written -- the config, job
  artifacts under `jobs/`, campaign records under `campaigns/`. Defaults to
  `.pro-e2e` in the served checkout. The `pro-e2e` command reads it too.

No response names a path in the state directory. A job's contents are
reached by its id: `list_jobs` with `full` gives what its request, launch
record and result hold, `job_errors` digests its log, and `job_logs` reads
any part of it. A job's or campaign's `repo` names the checkout it tested.
The export bundle's `path` is the one exception, and it is relative to the
`state_dir` that `show_config` gives, since a client may see the state
directory at another path.

## Safety constraints

- `feature` must be one of the paths returned by `list_features`.
- A call that names a feature file that cannot be read is refused with the suite reader's reasons, and so is a campaign whose scope covers one.
- A job is exactly one unit: `scenario`, `release` and `machine_type` are required.
- Cloud machine types are blocked by default and require `pro-e2e config set max_jobs.cloud N`.
- Concurrent jobs are capped per pool: one LXD job and one WSL job by default.

## How a job runs

A job is queued first: `run_jobs` writes its `request.json` and then
reconciles. **Reconcile** is one short step, run under `reconcile.lock` by
whichever process calls it: it reads the config and every job's files, and
starts the oldest queued jobs in each pool on that pool's free lanes. Pools
are independent, so a full LXD pool never holds back a WSL job.

Nothing long-lived drives the queue. Reconcile runs:

- after every MCP tool call, and every 5 seconds in the server;
- after every `pro-e2e` command;
- in a job's own process, after it records its result and lets go of its lane,
  so the next queued job takes that lane at once.

The server and the CLI first bring every campaign up to date, in the same
hold of the lock: they record the campaign jobs that ended, and queue each
running campaign's next units up to its max jobs. A job's own process does
not: it knows only jobs. So with no server running and nobody using the
CLI, queued jobs still run to the end, but a campaign waits after its
current batch until the next call.

Any number of servers and CLIs may share one state directory: they
coordinate through the lock and the files, and they all read the same
config.

Each job runs under its own job process,
`python -m pro_e2e.job_process`, in its own session, so the death of whatever started it, or a signal to it,
never reaches the job. Reconcile takes a lane and `jobs/<id>/job.lock`,
writes `job.json` while holding the lock, starts the job process and hands
it both. The job process holds them while it runs behave under `uv run` as
its child, and when that exits it decides the unit's result and writes
`result.json`.

The child runs in the job's checkout:

```
uv run --no-project --isolated --python /usr/bin/python3 \
  --with-requirements pro_e2e/behave/requirements.txt -- behave -v FEATURE ...
```

`uv` must be on the `PATH` of whatever starts the job. uv builds behave's
environment from `pro_e2e/behave/requirements.txt`, which mirrors the
behave deps in the repository's `tox.ini`, on the host's `/usr/bin/python3`,
without the host's site-packages. It builds it once, in its own cache, and
never changes it in place, so jobs side by side share it. The first job on a
host with an empty uv cache takes about a minute longer while it is built.
behave imports the checkout's `uaclient/` and `features/` from its working
directory, and reads its settings from the `[behave]` section of the
checkout's `tox.ini`, so a checkout needs `features/` and `tox.ini`.

Everything the server writes lives under one directory in the checkout it
serves, `.pro-e2e`, with a subdirectory per kind of artifact. A `pro-e2e`
command that names another checkout with `--repo-root` runs there and keeps
its files in that checkout's `.pro-e2e`:

```
.pro-e2e/
  config.json     the config; see Configuration
  reconcile.lock  held while a process reconciles, or a command writes
  jobs/           one directory per behave job
  lanes/          one lock file per lane, held by the job using it
  campaigns/      one directory per campaign: its records
  exports/        campaign evidence bundles, one .tar.gz per export
```

`PRO_E2E_STATE_DIR` moves the whole thing; there is no separate variable
per kind.

For each job, these files live under `jobs/`:

- `<job_id>/request.json`: what the job is to run -- unit, built command, the unit's own instances, install source, checkout, queue time, and the campaign it is an attempt for, if any. Written once, when it is queued.
- `<job_id>/job.json`: what the job ran with -- the request, plus its start time, the checkout's git state, every behave option in force (each secret shown only as `<set>`) and artifact paths. Written once, when it starts.
- `<job_id>/result.json`: how it ended -- `finished_at`, `returncode`, `killed`, and for a job that was not killed its `outcome`, `reason`, `instances` and `failures`. Written once, by the job process, by reconcile for a job that could not start, or by `kill_job` for a job still queued; a job without one is running, or its process died.
- `<job_id>/job.lock`: held by the job process for as long as it lives, and holding its PID.
- `<job_id>/kill`: left by `kill_job` on a running job, so a job process still starting up sees the kill.
- `<job_id>/stdout.log`: combined stdout/stderr stream
- `<job_id>/report.json`: behave JSON formatter output

The JSON files are written to a temporary file and renamed into place, so a reader never sees half of one. `list_jobs` lists every directory holding a `request.json`.

Those three files make a job's state readable from any process, after any crash:

| `result.json` | `job.json` | `job.lock` held | state |
| --- | --- | --- | --- |
| yes, `killed: false` | either | either | `finished` |
| yes, `killed: true` | either | either | `interrupted`, `killed` |
| no | no | either | `queued` |
| no | yes | yes | `running` |
| no | yes | no | `interrupted`, `died`: the job process died without writing a result |

An interrupted job has no result: it is never a failure or an error, and
nothing it did counts.

A job whose `request.json`, `job.json` or `result.json` is there but cannot
be read is `unreadable`, whatever the rest say, and its row's `error` names
the file (`request`, `launch record`, `result`) and why. The row keeps what
the readable files say, and `job_errors` and `job_logs` still read its log.
Reconcile never starts a queued job whose request cannot be read; a campaign
records an unreadable job's attempt as `error`, with the reason.

A job that cannot be started at all finishes at once, `outcome: error`,
with the reason in `reason`, such as `Could not start: [Errno 2] No such
file or directory: 'uv'` when `uv` is not on the `PATH` of whatever started
it. uv gets a parent-death signal, so it cannot outlive its job process. `kill_job` on a queued job records it as killed before it
starts. On a running job it signals the job process, which sends SIGINT to
uv alone and waits. uv passes it on to behave once, and behave aborts the
run and still runs its after hooks and context cleanups, which delete the
machines the scenario made. A second kill adds nothing: another SIGINT
would cut that cleanup short. If uv is still running 5 minutes after the
SIGINT, its whole process group is killed with SIGKILL; once uv exits,
whatever is left of its group is killed too. The result is recorded with
`killed: true`. A kill that arrives after uv exits is ignored, so it cannot
stop the result being written. An instance can still be left behind by a
kill while the machine step is setting it up (it registers the instance's
cleanup only when setup ends), by cleanup still going after 5 minutes, by
a crashed job process (its parent-death signal, SIGTERM, ends uv and behave
at once), or by a reboot: cleaning those up is pycloudlib's business, not
this tool's.

## A job's result

A job's result is decided once, when uv exits, from the job's files, and
every reader gets that one result: `wait_for_jobs`, `list_jobs` and
campaigns.

When a job is queued, its request records the unit's own instances: one per
`Examples` row on the unit's combo, or the scenario itself, each with its
location in the feature file and its name. behave reports every row of the
scenario and skips the rows of other combos; those rows are not part of the
unit, and the result neither counts nor lists them, except to explain a
non-zero exit.

The first rule that matches decides the `outcome`:

| The job | `outcome` |
| --- | --- |
| left no readable report | `error` |
| shows none of the unit's instances | `error` |
| shows an instance missing, twice, or renamed | `error`: the feature changed since the job was queued |
| has an instance with a failing step | `failed`, with the `failures` |
| has an instance whose test machinery broke (a hook or cleanup error, an undefined step) | `error`, with the reason |
| exited non-zero | `error`, naming the row that broke, if any |
| skipped every instance | `skipped`, each instance with its skip reason |
| passed at least one instance and skipped the rest | `passed` |

A killed job has no outcome, and neither does one whose process died: both
are interrupted. If reading the result itself fails, the outcome is `error`
with the exception as the reason.

Each of the `failures` is one failing step, split into two parts that
together lose nothing:

- `message`: what went wrong, such as an assertion's expected-against-actual
  text, or the exception a step raised. The job's result keeps it whole.
- `traceback`: every frame, from `Traceback (most recent call last):` to the
  last frame. The final exception line repeats the message, so it is left
  out.

behave writes a step's text into its report only for a failed assertion.
For any other exception in a step, the message and frames are read from the
job's log, under the failing step.

`truncated` says a bounded copy cut `message`; the job's own result keeps
it whole. A campaign's record of a failure holds at most 2,000 characters
of its message, and an MCP answer shows at most 300 characters of each
message, or 4,000 with `full`; the CLI shows what it reads whole. A cut
message, as the CLI or an MCP tool shows it, ends with a marker naming the
command that shows the rest:
`… [truncated: job_errors <job_id> shows the rest]` over MCP, and
`pro-e2e job errors <job_id>` in its place from the CLI.

## Testing

Run the package tests:

```bash
uv run pytest -q
```

Run only fast tests (exclude end-to-end long-running test):

```bash
uv run pytest -q -m "not e2e"
```

Run only the integration tests (the real MCP protocol, the CLI, startup and
the real `features/`):

```bash
uv run pytest -q -m integration
```

Run only the long-running end-to-end tests:

```bash
uv run pytest -q -m "e2e and long_running"
```

`tests/e2e/test_jobs_e2e.py` and `test_campaign_e2e.py` hold the e2e
tests that need no contract token and no LXD. They run real jobs of
`features/_version.feature`'s attached-version scenario, which skips for want
of `contract_token` config. The job tests kill a running job from another
process, and run two queued jobs back to back on one lane with nobody
calling. The campaign tests reconcile while they wait, as the server's timer
does: one runs a campaign to completion and checks, from the jobs' own start
and end times, that three ran at once; the other pauses with kill on a real
job and runs the campaign to completion. Each takes as long as the behave
runs it starts.

## Linting and type checking

This project is not covered by the repo-root `tox.ini` lint/type envs
(those only check `uaclient/ features/ lib/`), so it keeps its own
`lint` extra and runs these tools directly via `uv`:

```bash
uv sync --extra test --extra lint
uv run black --check pro_e2e tests
uv run isort --check-only pro_e2e tests
uv run flake8 pro_e2e tests
uv run mypy pro_e2e
uv run lint-imports
```

`lint-imports` checks the import contracts in `pyproject.toml`: which
modules may import which, within and between the package's parts.

## TODOs

- An MCP tool that returns `pro-e2e config`'s view (secrets shown as `<set>`), so an agent can correlate skipped tests with missing config.
- Take a second look at the response shapes on each endpoint. See if we can reduce the default response size and add flags for more verbose info. It would be great to have a clean integration between the MCP results and the test tracker inputs. Cutting down on response size also reduces token usage.

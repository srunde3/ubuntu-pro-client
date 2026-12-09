# Decisions

Each decision has an ID that stays fixed. Where a review doc gave it an ID first, the Source column keeps that ID (R1 to R12 and D1 to D15 from the architecture review, Q1 to Q5 from the framework seam design).

## One checkout per server, and no process owns the work

| ID | Decision | Why | Source |
| --- | --- | --- | --- |
| DEC-01 | A server serves one checkout, fixed when it starts: `--repo-root`, else `UBUNTU_PRO_CLIENT_REPO`, else the checkout holding the directory it starts in. Outside any checkout it refuses to start. It reads that checkout's feature files, runs behave in its working tree and keeps its state there. No MCP tool takes a checkout; a CLI command finds its own the same way. To test another checkout, start another server. The startup line and `/healthz` name the checkout served. | One server keeps one set of jobs and lanes. An MCP client may see the checkout at another path than the server, as an agent in a container that mounts it does, so a path it sends would name nothing on the server. The checkout comes from where the user starts the server, which they can see, never from where pro-e2e is installed, which they cannot. | R1 |
| DEC-02 | MCP is served over streamable HTTP only. | One transport. Under stdio, a job's child process could read MCP protocol bytes from the stdin it inherited. | R9 |
| DEC-03 | Nothing long-lived drives jobs or campaigns. Reconcile works from files, and every front-end command, the server's timer and each job's own process run it. Several servers and CLIs may share a state directory. | Work finishes with nothing driving it, and there is no in-memory state to recover after a crash. Recovery means reading the files and locks of live jobs. | R5 |
| DEC-04 | Crash-first: each fact is written once, whole, by rename. A process that dies leaves no fact, and the absence reads as interrupted. | The state is correct after any crash, with no recovery code. The user will not trade this model away. | Q3 |
| DEC-43 | The CLI launches jobs and drives campaigns as the server does. It takes lanes from the same pool, through the same reconcile. | A person or a script can do everything an agent can, with or without a server running. | R7 |

## A job is one unit, kept in files

| ID | Decision | Why | Source |
| --- | --- | --- | --- |
| DEC-05 | A job runs exactly one unit, selected exactly. A selection that matches no unit, or more than one, is refused, for one-off jobs and campaign units alike. | A result belongs to one unit, with nothing else mixed in. | R3 |
| DEC-06 | Lanes belong to the server, and one-off jobs and campaigns share them. A lane is a lock file the job process holds. Max jobs per pool is checkout config. | Capacity is shared across processes through the kernel, with nothing held in memory. | R4 |
| DEC-07 | A killed job is interrupted (`killed`), and a job whose process died is interrupted (`died`). Neither is an error. | Neither established anything about the unit, so a campaign queues the unit again. | review vocabulary |
| DEC-44 | `kill_job` stops the job's process tree and nothing else, and returns once the kill is sent. The job process asks its child to stop with the framework's stop signal, once, and waits: for behave that is SIGINT, sent to uv alone, which passes it on to behave. behave then aborts the run and still runs its after hooks and context cleanups, which delete the machines the scenario made. If the child is still running when the framework's grace period (5 minutes for behave) is over, its whole process group gets SIGKILL; when it exits, whatever is left of the group gets SIGKILL. A second kill adds nothing. The job stays `running` until then and ends `interrupted`, `killed`. The parent-death signal stays SIGTERM. The tool never removes LXD or cloud machines itself. | Removing infrastructure is pycloudlib's business, and a tool that deletes machines could delete ones it did not make. SIGINT is the one signal behave answers with its cleanup; Python dies at once on SIGTERM. uv passes a SIGINT on to its child when its stdin is not a terminal, so a SIGINT to the whole group would reach behave twice, and the second cuts its cleanup short. The grace covers the slowest cleanup the hooks do (collecting logs, waiting for the WSL host VM to shut down); only a run still going after it can leave a machine behind. The parent-death signal fires when the job process has crashed, and then nothing is left to escalate, so it must end the child at once. | R12 |
| DEC-08 | Job settings have one interface: `config.json` in the state directory, set with `pro-e2e config`, secrets included and never shown. A job drops every inherited `UACLIENT_BEHAVE_*` variable. | A job must not depend on who starts it. | p4 design |
| DEC-09 | The job layer knows nothing of campaigns. A job's own process reconciles jobs only. | The job service stays usable on its own, and campaigns can be lifted out. | |
| DEC-45 | One-off jobs are first-class, beside campaigns. Both queue jobs through one launcher and take lanes from one pool. | An agent checking one fix needs one unit run, not a campaign. Sharing the launcher and lanes keeps the two from competing for capacity unseen. | R11 |

## A campaign writes its intent and derives the rest

| ID | Decision | Why | Source |
| --- | --- | --- | --- |
| DEC-10 | Any pass counts: a unit that has ever passed stays passed. | A flaky failure after a pass says nothing new about the unit. | R6 |
| DEC-11 | The commands are `run`, `pause` (optionally killing what is in flight) and `retry`, which always sets the intent to run. There is no cancel and no terminal state. | Intent is the only state written, so three commands cover every change, and a complete campaign can still be retried. | review state model |
| DEC-12 | A unit with a problem outcome is run again only when someone asks. | Judging a failure flaky or real is the watcher's call, never the scheduler's. | |
| DEC-13 | Each campaign caps its own jobs per pool, 1 by default for each pool in its scope. | The job queue is first in, first out per pool, so a campaign's cap keeps it from crowding out others. | p5 design |
| DEC-46 | Any number of campaigns may run at once, sharing the checkout's pool capacity with each other and with one-off jobs. | Each campaign's cap (DEC-13) and the first-in, first-out queue per pool keep one campaign from taking every lane. | R2 |
| DEC-14 | A campaign stores facts only. Its events are derived from its records on every read, and a starved pool or an overdue job is recorded once per episode. | One log, nothing to keep in sync, and a watcher hears of each problem once, across restarts. | |
| DEC-47 | Every result is recorded by the job and campaign machinery. No command records a result by hand. | A job decides its unit's result (DEC-24), so a hand-written result could only disagree with it. | R8 |

## One surface, shaped for the CLI first

| ID | Decision | Why | Source |
| --- | --- | --- | --- |
| DEC-15 | The MCP tool, the CLI command and the service method have one name (`run_jobs`, `job run`, `JobService.run_jobs`). A command may take less than its tool: `job run` starts one combo's job, and a shell loop starts several. | One concept, one name, whichever front-end is used. | p6 design |
| DEC-16 | Shape the service and CLI first: what a response carries, and how many calls a task takes. Tune MCP defaults, limits and schema size separately. | Token cost justifies only the tuning. | |
| DEC-17 | Parameters use the glossary's terms (`feature`, `scenario`, `release`, `machine_type`) and the existing taxonomy (a combo is `{release, machine_type}`). Combos stay dimension-agnostic, and outputs invent no notation. | The same thing reads the same way everywhere. | |
| DEC-57 | A tool parameter that takes several values has a plural name (`job_ids`, `combos`, `states`), and one that takes one value a singular name (`release`, `state`). Its CLI command takes the values as a repeatable flag of the singular name (`--state failed --state error`), or, when they are what the command acts on, as its arguments (`job wait JOB_ID...`). A list in a response or a stored file is named the same way: a campaign's scope is `features`, `scenarios`, `releases` and `machine_types`, in its record, its responses and its export. | The schema's type says a list, and the name says it in the description an agent reads first. A repeated flag is how a shell takes several values. | agent responses design |
| DEC-18 | Every list that grows takes a `limit` and reports `total` and `truncated`. Unknown filter values are refused. | Bounded responses, and a typo is an error rather than an empty result. | |
| DEC-51 | Each read whose items have two natural sizes answers briefly by default, and `full` (`--full` in the CLI) asks for everything else. A brief answer carries what the next decision needs and nothing the caller sent or can derive. Jobs are read through one listing, `list_jobs`, whose rows `wait_for_jobs` also returns: queued and running jobs first, then ended ones, most recently queued first, with one `limit` over the whole list. `create_campaign` answers with the campaign's listing, and `campaign_status` opens with it, groups problems by scenario by default, and in full says what decided each problem unit. A catalog read keeps the combos a caller picks a unit from: `describe_feature` lists each scenario's, `find_scenarios` counts them and lists them in full; full descriptions add each Examples row's line, combo and cells. | The common question is "did it pass, and if not, what broke?". One listing answers the questions two overlapping tools answered, in one shape. | agent responses design |
| DEC-56 | Several jobs start in one call and are awaited in one call. `run_jobs` takes one scenario and its combos, one job each (DEC-05), and checks every combo before it queues any: a refused combo, a repeated combo or a failure to queue leaves no job queued. `wait_for_jobs` returns once any or all of its jobs have ended, a job that had already ended counting, and an unknown job refuses the call before any wait. Each call takes at most 50 jobs. | A batch is one call rather than one per combo, and a call that fails leaves nothing to clean up. | agent responses design |
| DEC-52 | No response names a path in the state directory. A job's contents are reached by its id, through `list_jobs` (`full`), `job_errors` and `job_logs`. A checkout path stays where it identifies what was tested (a job's or campaign's `repo`); a catalog read does not echo the checkout it was given. The export bundle's path stays, relative to the state directory, which `show_config` names: the user collects the bundle, and a client may see the state directory at another path. | Results may later live on another filesystem than the caller's, and a path an agent opens ties it to the server's disk. `show_config` names the checkout the server serves. | agent responses design |
| DEC-53 | MCP answers show at most 300 characters of each failure message, or 4,000 with `full`, each cut marked as DEC-38 says. MCP's default limits for campaign problems, unit history and scenario search are 20. Tool input schemas carry no `title` annotations, and each tool's description says what the tool is for and where to go next, not the shape of its answer. The CLI keeps the service's defaults and shows messages whole. | An agent's context is the scarce resource, and the tool list is read on every session; a person at a terminal can scroll. | DEC-16, DEC-50 |
| DEC-49 | A feature file that cannot be read stays in view. The catalog carries it with the suite reader's reasons, on one line, and `list_features` lists it under `unreadable` whatever the filters. A call that names it is refused with that error, and so is a campaign whose scope covers it. | An agent that breaks a file learns why from the next call that names it, and a campaign never covers less than its scope says. | D10 |
| DEC-54 | A stored record that cannot be read is reported where it is, and never fails the caller. A job one of whose files cannot be read is `unreadable` in its row, with `error` naming the file and why. A campaign whose files cannot be read is a `list_campaigns` row with `state` `unreadable` and `error`; a command on that campaign is refused with that error. Reconcile skips what it cannot read with a one-line warning and goes on, and a campaign records an unreadable job's attempt as `error`. An `error` is one line and names no path (DEC-52). Older shapes get no reader (DEC-20). | One bad record must not stop every command, and must not pass for something else: a job whose result cannot be read did not die. | DEC-49 |
| DEC-50 | The MCP tool descriptions are the only documentation an agent using the server gets. No skills ship with the server, and it sends no instructions. A fact an agent needs and cannot work out from the tools goes, briefly, in the description of the tool where the agent meets it. | One place to keep in step with the tools, and every MCP client reads it. | |

## State is files, sized for one campaign

| ID | Decision | Why | Source |
| --- | --- | --- | --- |
| DEC-48 | The tool is sized for campaigns of up to 10,000 units, and every query reads within one campaign. State stays in JSON and JSON Lines files, with no database. | Replaying one campaign's records at that size is fast enough, and files keep the crash-first model (DEC-04) with nothing to migrate. | R10 |

## The parts stay independent, and breaking changes are welcome

| ID | Decision | Why | Source |
| --- | --- | --- | --- |
| DEC-19 | Duplication across `jobs` and `campaign` is intentional. Copies must agree on names, fields and values. | Each part can move upstream on its own. | |
| DEC-20 | No compatibility shims, optional fields or legacy readers. | The tool has no consumers. | |

## Behave is one adapter behind a framework-neutral tool

The framework seam design, settled in review.

| ID | Decision | Why | Source |
| --- | --- | --- | --- |
| DEC-22 | The tool, its package, state directory, environment variables, skills and MCP client registration are named `pro-e2e`. | The name should say what the tool runs, and stay true after a framework change. | Q1, Q4 |
| DEC-23 | Behave sits behind one adapter with four seams: catalog, invocation, stopping and interpretation. | A move to pytest becomes a sibling adapter. | |
| DEC-24 | A job decides its unit's result when it ends, and every reader gets that one result. The result counts only the unit's own instances, which the request records when the job is queued. | A single run and a campaign must report the same outcome. Rows for other combos are not part of the unit. | |
| DEC-25 | The job process writes the result with the exit, in one file and one write. A failed interpretation becomes an `error` result. | Keeps DEC-04: a finished job always has its result. | Q3 |
| DEC-26 | Scenario filters match exact names. Substring search by name goes. | Units are selected exactly (DEC-05). | |
| DEC-27 | A unit passes when at least one of its own instances passes and none fails. Its skipped instances are listed in the result with their skip reasons. A unit whose own instances all skip is `skipped`. | What matters is a pass on the unit that was asked for. | Q2 |
| DEC-28 | The file that marks a job's end is `result.json`. A killed job's result says `killed`, with no outcome. | Readers look for a job's result there, and a kill is a fair thing for a result to say. | Q5 |

## Built: the framework seam

Step 1 of the framework seam design. Each decision was reviewed by an independent agent before it was built.

| ID | Decision | Why | Source |
| --- | --- | --- | --- |
| DEC-29 | The catalog's types and its queries are framework-neutral, in `jobs/domain/catalog.py`. The behave adapter maps the checkout's suite model onto them (DEC-58), guarded by a test that maps a fully populated feature. | The job service and campaigns query the catalog without importing behave or the checkout's reader, and another framework's adapter fills the same types. | |
| DEC-30 | `match_unit` stays in the domain: a unit's key must name exactly one catalog scenario. The suite reader already refuses a feature whose scenarios share a name, so for behave the check never fires. | Units are keyed by scenario name under any framework, so the check guards every adapter. | |
| DEC-31 | The port builds the command at queue time (`invocation`) and the environment at launch (`environment`), in separate methods. `Invocation` holds the command, and step 2 adds the unit's instances to it. | The command is stored in the request. The environment carries secrets, so it is never stored. | |
| DEC-32 | The job process is a composition root at `pro_e2e/job_process.py`. The launcher is given the module to run, and a contract keeps the job process out of `campaign` and the front-ends. It reads no feature files: its behave adapter has no suite reader and refuses a catalog read. | It must build the behave adapter, which `jobs` may not import, and DEC-09 must stay enforced. A job's runs are known when it is queued. | |
| DEC-33 | The campaign domain works on campaign-owned `CatalogScenario` values. Only campaign adapters read the catalog, from the framework the job service uses. | A campaign plans against the same catalog its jobs are validated against, and its domain imports nothing from the catalog. | |

## Built: a job decides its result

Step 2. Each decision was reviewed by an independent agent before it was built.

| ID | Decision | Why | Source |
| --- | --- | --- | --- |
| DEC-34 | An instance is identified by its location (`<feature>:<line>`) and recorded with its expected name in the request, at queue time. | A location names one Examples row. The name check catches a feature edited before the job ran. | |
| DEC-35 | The adapter observes, with a neutral status per run; the domain decides, with one set of rules for every framework. `failed` means a step failed; `error` means the test machinery broke. | The rules must not be copied into each adapter, and a broken hook says nothing about the product. | |
| DEC-36 | The rules end in `error`, never in `passed`. A missing, duplicated or renamed instance is `error`, and so is a non-zero exit, named after the row that broke even when it is another combo's. | A result must never claim a pass it cannot show. Hooks run for skipped rows too, so their failures explain the exit. | |
| DEC-37 | The job process takes a copy of `killed` when its command exits, ignores any later kill, and builds the result inside a guard whose fallback uses plain values only. Domain constructors build every result: finished, killed, could not start, unreadable. A validator keeps `killed` exactly when there is no outcome. | Keeps DEC-04: a finished job always has its result, and every writer produces one shape. | DEC-25 |
| DEC-38 | Job responses carry `outcome`, `reason`, `instances` and `failures`. A failure is `instance`, `step`, `status`, `message`, `truncated` and `traceback`: the message says what went wrong and is stored whole in `result.json`, whose `truncated` is false; the traceback is every frame without the final exception line, which repeats the message; `truncated` says a bounded copy cut the message. A cut message as a front end shows it ends with `… [truncated: <command> <job_id> shows the rest]`, naming the front end's own command for a job's errors (`job_errors` over MCP, `pro-e2e job errors` from the CLI). No character count is kept. A failing step behave reports with no text takes its message and frames from the log under the step. The campaign record's copy holds at most 2,000 characters of the message. An interruption's cause is `interruption`, so `reason` means one thing. The response item is a job row, brief (`JobRow`) or full (`FullJobRow`); `JobResult` is the file. | Every reader gets the same result, and one field name has one type. Every failure has a message, and no reader takes a cut message for the whole one. | DEC-26 |
| DEC-39 | A campaign's `JobRunner.poll` returns the campaign's own typed `JobStatus`, which its adapter builds from the job service's response by field name. Finished records carry the unit's instances, and each failure names its instance. | One parse, at the adapter; the campaign's copies agree with the jobs copies in name and fields. | |
| DEC-40 | `unit.unclassifiable` goes. `FinishedRecord.reason` means what `JobResult.reason` means, and every `error` is announced as `unit.errored` with its reason. A finished status the campaign cannot read is `error` with a reason that names it a fault in the tool. | One meaning per field; a watcher acts on both the same way, by looking at the job. | |

## A job runs behave with uv

| ID | Decision | Why | Source |
| --- | --- | --- | --- |
| DEC-55 | A job runs `uv run --no-project --isolated --python /usr/bin/python3 --with-requirements <requirements> -- behave -v …` in its checkout. The requirements file ships in `pro_e2e/behave/` and copies the behave deps in `tox.ini`'s `[testenv:behave]`, which CI and people use; the two lists may diverge until one serves both. The interpreter is the host's, named by path, because uv takes a name such as `python3` to mean a uv-managed Python or the active virtualenv first. `--isolated` keeps the host's site-packages out, as tox's env did. uv passes the job's whole environment through, where tox kept only its `passenv`. `uv` must be on the job's `PATH`. | Jobs run side by side in one checkout. Under tox they share `.tox/behave`, and tox locks only its packaging env: when the env is new or recreated, concurrent runs build it in one folder and crash (2 to 3 of 4 failed new, 3 of 4 on recreate). Warm runs survive only because that lock (about 1.25 s a run) staggers an unlocked `pip install --force-reinstall` of the sdist, which fails 29 of 40 times with 8 at once, and each run empties the shared log folder (2 of 260 runs crashed). The reinstall (about 3 s a run) is unused: behave puts its working directory first on `sys.path`, so the steps import the checkout's `uaclient/`. uv builds the env in its own cache, under its own lock, and never changes it in place: 4 at once on an empty cache passed 4 of 4 (about 65 s), 8 at once warm passed 24 of 24, and uv adds about 0.6 s a run. | |

## Exports carry no secrets

| ID | Decision | Why | Source |
| --- | --- | --- | --- |
| DEC-42 | An export replaces every secret value set in the config, in every file it bundles, by `<REDACTED:option>`, the marker behave's own log redaction writes. The front-end reads the secrets and passes them to the service; the writer redacts each file as it adds it. Only exact values are matched. | A bundle is attached to a public bug, and a log can leak a secret that behave's redaction missed. Matching the log-side marker means a reader sees one shape for a removed secret. | |

## Feature files are read with the checkout's own suite reader

| ID | Decision | Why | Source |
| --- | --- | --- | --- |
| DEC-58 | pro-e2e reads feature files with the suite reader the served checkout ships (`features/tools/suite`). It loads the checkout's `features` package from its file, never through the search path, and no module imports it by name. A checkout without a reader of the model version pro-e2e maps is refused by name. The server loads the reader before it listens and refuses to start without it. The CLI loads it when a command first reads feature files. | Each checkout's files are judged by that checkout's own conventions, and pro-e2e keeps no copy of them. A broken reader stops only the commands that need it. | |
| DEC-59 | One process holds one reader, and reads every checkout with it, including another checkout's campaign queued through a shared state directory. | Several `features` packages in one process would mean swapping modules under the threads that serve tool calls, for a setup that needs a shared state directory and two diverged readers. | |
| DEC-60 | The reader's code loads once per process. Feature files are found again on every catalog read and read again when their modification time changes. A change to the reader takes effect at the next restart. | An agent's edits to feature files show at once. Reloading modules while tool calls run is risky, for a rare edit that the reader's own tests check. | |

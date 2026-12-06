# Agent responses: a brief answer first, the rest on request

Status: the brief/full part is built, with `full: true|false` as the switch (the Q1 recommendation): the failure split, the one job listing (`list_jobs`, whose rows `wait_for_jobs` returns), no state-directory paths, the campaign and catalog reads, and the MCP tuning (message caps, default limits of 20, input schemas without titles, shorter tool descriptions). As built, `campaign_status` carries the listing's fields at its top level rather than under `summary`, and names its list of in-flight units `in_flight_units`, because `in_flight` is the listing's count. `run_jobs` and `wait_for_jobs` are built (Q2: they replace `run_job` and `wait_for_job`; `run_jobs` takes one scenario and a list of combos), and so is `show_config`. Q3 is built for the campaign tools' parameters: `campaign_status`, `unit_history` and `retry_units` take plural lists, named as DEC-57 says. Campaign scope in responses, stored files and the export keeps its singular keys. Not built: instance selection, which waits for the suite model's cases, and access to behave's raw report (Q4: nothing until a need appears). Written against `behave-agent-mcp` at `0a49f0cca`, and reviewed against that commit by an independent agent.

This design asks for approval of one shape for every response an agent reads from pro-e2e. Each read that lists or waits answers briefly by default: what happened, and enough to choose the next step. One switch asks for everything else. Jobs are read through one listing; several jobs start in one call and are awaited in one call; a job can be narrowed to a single test; and the checkout's config can be read. Campaign reads stop repeating what the caller already has, and no response hands out a path into the state directory: a job's contents are reached by its id. Tool descriptions stay the only agent documentation; no skills or server instructions ship with the tool.

## Every read answers briefly, and one switch asks for the rest

A brief answer carries what the next decision needs and nothing the caller sent or can derive. A full answer adds everything the tool knows about each item, still chosen for a reader rather than dumped from files.

The switch applies to the reads whose items have two natural sizes: the job listing, the job wait, campaign status, campaign events, and the two catalog reads that list scenarios. It does not apply to the drill-down reads, which have their own budgets (`job_errors`, `job_logs`), to control commands, or to reads that are already small.

Brief is the default because the common question is "did it pass, and if not, what broke?" Measured on a copy of real state (104 jobs, a complete 74-unit campaign), today's defaults are 13 to 75 KB per call, mostly repeated scope, artifact paths and stored files.

## Common workflows take fewer and smaller calls

The workflow that changes most is running one scenario on several combos, which today takes one start and one wait per combo:

```mermaid
flowchart LR
  subgraph today [Today: 13 calls, 21.9 KB]
    d1[describe feature] --> r1[run job x6] --> w1[wait for job x6]
  end
  subgraph proposed [Proposed: 3 calls, about 5 KB]
    d2[describe feature] --> r2[run jobs] --> w2[wait for jobs]
  end
```

| Workflow | Today | Proposed |
| --- | --- | --- |
| One scenario on one combo, then diagnose | 5 calls, 16.1 KB | 3 calls, about 3.5 KB |
| One scenario on six combos, wait for all | 13 calls, 21.9 KB | 3 calls, about 5 KB |
| Plan and start a campaign | 6.3 KB | 1.6 KB |
| Follow a campaign, first read from the start | 74.9 KB | 30.1 KB; about 300 B when the reader starts from the latest event |
| Resume a campaign in a new session | 89 KB | 6.1 KB |
| Final report: problems by scenario, with messages | 89 KB | 18 to 22 KB, in one call |

Proposed sizes were rebuilt from the same real responses in a scratch script, using failure text as stored today (bounded at 2,000 characters; MCP answers stay within that). Savings from dropped artifact paths are overstated by about a fifth, because the scratch state directory's path is longer than `.pro-e2e`. Brief catalog reads keep combos (see below), which adds back under 1 KB per feature.

## A failure has a message and its traceback's frames

Each failing step's text is split, when the job's result is decided, into two parts that together lose nothing:

- **The message:** what went wrong, such as an assertion's expected-against-actual text, or `ERROR: CalledProcessError: ...`. Stored whole in the job's result.
- **The traceback:** every frame, from `Traceback (most recent call last):` to the last frame. Its final exception line repeats the message, so it is left out rather than stored twice. No frame is dropped. Frames average 724 B and reach about 1.1 KB on real data.

behave writes a message into its report only for an assertion failure. For any other exception in a step (a subprocess, LXD or pycloudlib failure), the report has no text at all: 22 of 72 real failures. For those, the message and frames come from the job's log, under the failing step, where the log digest behind `job_errors` already finds them. Every failure then has a message, and the brief answer covers all of them.

### Only copies and agent views are bounded, and every cut says so

A message can be large: untrimmed failure text on real jobs averages 61 KB and reached 3.4 MB on one job. The job's own result is read once per job, so it keeps the whole message, and the CLI shows all of it, brief or full. The size matters in two places, and only they are bounded:

- **The campaign's record of a failure** holds an excerpt of the message, 2,000 characters at most, because the record log is replayed on every campaign read and every reconcile.
- **MCP answers** cap the message at 300 characters in brief and 4,000 in full, because an agent's context is the scarce resource.

Every failure carries `truncated`, true when its message was cut, so no reader takes a cut message for the whole one. The job's own result always keeps the whole message, so its `truncated` is false. When the CLI or an MCP answer shows a cut message, the shown text ends with a marker naming how to read the rest: `… [truncated: job_errors <job_id> shows the rest]` over MCP, with `pro-e2e job errors <job_id>` in its place from the CLI. No character count is kept. The campaign's copy has the same fields as the job's (DEC-19), and its `truncated` says when its value is an excerpt. Its extra cap of three failures per job goes.

## Jobs are read through one listing

`list_jobs` and `job_results` answer overlapping questions, so they merge into `list_jobs`. Its brief row says what the job ran (its unit, or the one instance it was narrowed to), its state and outcome, how an interrupted job ended (killed or died), its non-passing instances with their failures' messages, and its campaign. It keeps the pools, so a queued job's wait is still explained, and it takes the union of both tools' filters. Twenty jobs drop from 28.5 KB to about 10 KB.

Queued and running jobs come first, then ended jobs, most recent first. The limit caps the whole list, with `total` and `truncated` (DEC-18).

`job_artifacts` goes. Its request, launch record and result become the full row's fields, without the command line and the artifact paths, which are state-directory paths.

## Job contents are reached by job id, never by path

Results may later live on another filesystem than the agent's, so no response field is a state-directory path to open. A job's contents are reached by job id through the server: the listing's full row carries what its request, launch record and result hold; `job_errors` digests the log; `job_logs` reads any part of it. The paths responses carry today go: each job's six artifact paths, the log path on `job_errors` and `job_logs`, and the campaign directory.

Checkout paths stay where they identify what was tested (a job's or campaign's `repo`), because callers name checkouts by path (DEC-01). The checkout path echoed back by catalog reads goes because the caller already has it. Log text may still mention paths; it is the log as written.

The export bundle's path stays: the user collects the bundle on the server's host and attaches it to a bug.

Two things no read covers: behave's raw JSON report, and the command a job ran. How an agent would reach them is Q4.

## Several jobs start in one call and are awaited in one call

Starting jobs takes a list, each entry naming one job exactly as a single start does: a feature and scenario (or an instance, below), a release and a machine type. It is a single start in a loop, with one difference: every entry is checked before any job is queued, so a bad entry is refused, with the entries it names, before anything starts. A single job is a list of one. Each entry becomes one job (DEC-05).

Waiting takes a list of job ids and returns when any or all of them have ended, with each job's listing row. "Any" counts jobs already ended, so a caller following several jobs passes only the ones still open. The list is bounded, and an unknown id refuses the whole call. The wait keeps the server cap the single wait has. It no longer returns recent output for a running job; `job_logs` reads that.

## A job can be narrowed to one instance

A caller may name an instance instead of a feature and scenario: its location, `<feature>:<line>`, the instance id the request already records (DEC-34). Release and machine type are still required, and must match the instance's combo; they confirm the caller is running what it thinks it is.

- An instance is an Examples row of an outline, or a plain scenario (which has one instance). Its line is the row's line, or the scenario's line.
- Any other line is refused: an outline's own line (the refusal lists its rows on that combo), a step, a comment. behave would otherwise move such a line to the nearest scenario and run something else.
- Selecting by line is exact, so an instance of a scenario whose name is shared on its combo can be run on its own.

This changes what a job is. A job now runs one unit, or exactly one instance of one unit. The request records which, the listing row shows it, and the result counts only that instance, so the result rules (DEC-24, DEC-27) apply unchanged. Campaign units stay whole scenarios on a combo; instances are for one-off jobs. A unit reads as passed only from jobs that ran the whole unit.

To pick a row by meaning, an agent needs each row's values. The full catalog read lists each Examples row with its line, its combo and its cells.

A feature, scenario or instance that matches nothing is refused with the closest names, as unknown filter values already are.

## Catalog reads keep the combos an agent picks from

The brief feature description keeps each scenario's combos, because that is where an agent picks one. Separate release and machine type lists would imply 104 combos that do not exist, across 22 of 274 scenarios. The brief scenario search, which answers "which scenarios cover this?", gives each scenario's combo count instead. Full reads add Examples detail.

## The checkout's config can be read, never written, over MCP

The config view already exists in the service and the CLI. MCP gains it as a read: each pool's max jobs and busy lanes, and every behave option the checkout sets, with secrets shown only as `<set>`. It lets an agent tie a skipped unit's `requires_config` to an option the checkout lacks. Setting and unsetting stay CLI-only, done by the user (DEC-08).

## Campaign reads drop what the caller already has

- Creating a campaign answers with the campaign's listing: its size by dimension, its max jobs and unit count, not the scope it was given.
- Campaign status opens with the same listing and the latest event number, so a follower can start from now. Its problems are grouped by scenario by default, in the service, the CLI and MCP alike.
- Full status adds the scope and the checkout, and gives each problem unit the message of the failure that decided it, which makes the final report one call.
- The campaign-created event carries the scope's size, not the scope. Brief events carry each failure's message, capped; full events add the traceback.

## A parameter's name says how many values it takes

A plural name takes a list, and a singular name takes one value. Today the service and CLI let campaign filters take several values, but MCP exposes them as single values under singular names, except `state`, which takes a list under a singular name. Stored campaign scope keeps lists under singular keys.

The proposal makes the names honest without narrowing anything: campaign filters and campaign scope become plural lists everywhere they are JSON (MCP parameters, responses, stored files, the export). Job and catalog filters stay single values with singular names. CLI flags keep the CLI convention, a singular flag given more than once. See Q3.

## The service and CLI change shape; MCP only tunes limits

Shape changes go into the service and the CLI first, so both front ends answer the same way (DEC-16). MCP changes only defaults, limits and schema size, with constants of its own where it differs from the CLI.

| Service and CLI | MCP only |
| --- | --- |
| The switch on every listed read; the CLI defaults to brief and takes a flag for full | Default limits for problems, history and scenario search drop from 50 to 20 |
| Failures split into message and frames; messages for exceptions taken from the log | Message caps in MCP answers: 300 characters brief, 4,000 full, each cut marked |
| One job listing; starting and waiting take lists; `job_artifacts` goes | Schema `title` keys stripped (2.4 KB of the tool list) |
| Instance selection; the catalog lists Examples rows with their lines and cells | Tool descriptions stop restating response shapes |
| Campaign listing header, latest event number, inline deciding failures, scenario grouping by default | One compact text block per answer, as today |
| No state-directory paths in responses | |
| Plural names for list-valued campaign parameters | |

## Stored state and docs change with the shape

- **Stored state.** Job results, campaign records and stored campaign scope change shape. There is no reader for the old shape (DEC-20), so existing state directories are cleared before the new version runs.
- **Decisions.** DEC-05 and the glossary's job say "one unit, or exactly one instance of one unit". DEC-38 names the new failure fields. A new decision records that responses carry no state-directory paths.
- **Docs.** The README's tool list and "A job's result", the CLI reference, and the architecture skill's layer notes follow the new tools and fields. The `.github/skills` folders are deleted separately, as decided.

## What stays as it is

- One compact JSON text block per answer; no structured output schema.
- No grouping of failures by identical message: judging a class is the watcher's call (DEC-12).
- `job_errors` and `job_logs` keep their own budgets; the drill-down order stays result, then `job_errors`, then `job_logs`.
- No skills and no server instructions: each tool's description says where to go next.

## Open questions

**Q1. What is the switch called?**

| Option | For | Against |
| --- | --- | --- |
| `verbosity: brief\|full` | Says what it controls; room for a third level | Longer |
| `full: true\|false`, CLI `--full` | Simplest; exactly two levels | A boolean, if a third level is ever wanted |
| `detail: brief\|full` | Short | Reads oddly as a parameter name, per review |
| `response_format: concise\|detailed` | Anthropic's name for the pattern | Suggests a data format such as JSON or text |

Recommendation: `full: true|false`. The design has exactly two levels, and nothing points to a third.

**Q2. Does the list start replace the single start?** Recommendation: yes, one tool, `run_jobs`, with a single job as a list of one; the CLI's `job run` keeps starting one job per command, so a shell loop starts several. The alternative keeps `run_job` beside `run_jobs`: two tools for one concept (DEC-15).

**Q3. Do list-valued campaign parameters become plural everywhere?** Recommendation: yes, as described above. The alternative is to narrow campaign filters to one value to match their names, which removes what the service and CLI already do.

**Q4. How does an agent reach what no read covers: behave's raw report and a job's command?**

| Option | For | Against |
| --- | --- | --- |
| a) Nothing new now; add a read when an agent needs one | Smallest change; the covered reads answer every workflow above | The raw report and command are unreachable over MCP |
| b) A tool that reads part of a job's file by job id and a fixed file name, never a path, with a CLI twin | Works on every MCP client; one concept for every file; `job_logs` could become this tool on the log | One more tool, unless it replaces `job_logs` |
| c) MCP resources: a template such as `pro-e2e://jobs/{job_id}/{file}`, with resource links in tool results; a CLI verb mirrors the template | The MCP-native answer; a client fetches only what it opens, from wherever results live | Not every client lets the model read resources |

Recommendation: a now, and b when a need appears. Option c can later point at the same job ids and file names, so nothing built now stands in its way.

## Appendix: for the implementer

### Fields by tool

Brief is the default; full adds the listed fields.

| Tool | Brief | Full adds |
| --- | --- | --- |
| `list_jobs` | `job_id`, `state`, `interruption`, `feature`, `scenario`, `instance` (empty for a unit job), `release`, `machine_type`, `outcome`, `reason`, non-passing `instances` (`id`, `status`, `reason`), `failures` (`instance`, `step`, `status`, `message`, `truncated`), `campaign_id`, `queue_position` (queued only), `finished_at`; `pools`, `total`, `truncated` | whole `message` and `traceback` per failure, `returncode`, `queued_at`, `started_at`, `install_from`, `repo`, `config` (secrets as `<set>`), all instances |
| `wait_for_jobs` | `jobs` as `list_jobs` rows, `timed_out` | as `list_jobs` |
| `run_jobs` | per job: `job_id`, `state`, `queue_position` | none |
| `describe_feature` | per scenario: `name`, `line`, `type`, `tags`, `requires_config`, `combos` | `examples`: each row's `line`, combo and cells; `example_columns` |
| `find_scenarios` | `feature`, `name`, `line`, `type`, `tags`, `requires_config`, `combo_count` | `combos` |
| `list_features` | `path`, `title`, `scenario_count`, `requires_config` | no switch |
| `create_campaign` | the campaign listing: id, `state`, `total_units`, `scope_size`, `max_jobs`, `install_from` | no switch |
| `campaign_status` | listing header, `latest_seq`, `summary`, `in_flight_by_pool`, `in_flight`, `problems` grouped by scenario, `problems_total`, `truncated` | `scope`, `repo`; each problem unit's deciding failure (`step`, `message`) or `reason` |
| `await_campaign_events` | events with failures' `message` capped; `campaign.created` with `scope_size` | whole `message` and `traceback` per failure; `campaign.created` with `scope` |
| `show_config` | `pools` (`max_jobs`, `busy`), set `behave` options, secrets as `<set>` | no switch |
| `list_campaigns` | as today, without `campaign_dir` | no switch |
| `job_errors`, `job_logs` | as today, without `log_path` | no switch |
| catalog reads | as above, without `repo_root` | |

Removed: `job_results` (into `list_jobs`), `job_artifacts` (into `list_jobs` full), `failure_chars` (into the switch). Renamed: `wait_for_job` to `wait_for_jobs`, `run_job` to `run_jobs` (Q2). Added: `show_config`. Tool count goes from 20 to 19. The service method behind `pro-e2e config show` is renamed `show_config` to match (DEC-15).

### Where the code changes

- **Failure split.** `behave/report.py` builds `message` and `traceback` from the report's `error_message` (one traceback per assertion message on all 50 real cases), and from the log region under the step when behave's status is `error` (behave 1.3.3 writes `error_message` only for `failed`, `behave/formatter/json.py:162`). `observe()` already runs `digest_log`. Store the message whole in `result.json` (`MAX_ERROR_MESSAGE_CHARS` no longer applies to the job's result). The campaign record's copy holds an excerpt of at most 2,000 characters with `truncated`; drop `MAX_EVENT_FAILURES` in `campaign/domain/classify.py`; update `FAILURE_FIELDS` and encode/decode in `campaign/domain/records.py`, the adapter copy in `campaign/adapters.py`, and `shorten_failures` in `campaign/domain/events.py`.
- **Instance selection.** behave 1.3.3 selects one outline row by `<feature>:<row line>` (`model.py:1423`; `runner_util.py:353-376, 483`); pass it without `--name`. behave moves any other line to the entity before it (`runner_util.py:76-96`), so pro-e2e checks the line against the catalog's instances first. `Framework.invocation` takes the selection, unit or instance (DEC-31). The parser, catalog types, messages and the DEC-29 mapping test gain an Examples row type with line, combo and cells. CLI: `job run --instance <feature>:<line> --release R --machine-type M`, with FEATURE and SCENARIO omitted.
- **Listing and wait.** The merged listing replaces both paging rules in `jobs/service.py` (`list_jobs`, `job_results`) with the one above. The job id list for the wait has a bound, tuned in MCP. `command` stays out of the full row: it holds the report path (`behave/command.py`, `-o`). `JobRecord.artifacts` stays out too.
- **Limits.** `DEFAULT_FIND_LIMIT` is shared by the CLI and MCP today; MCP's lower default needs its own constant.

"""Campaign tools over the real MCP protocol, in process."""

import tarfile

import pytest
from mcp.shared.memory import create_connected_server_and_client_session

from pro_e2e.jobs.adapters import FileConfigStore
from pro_e2e.jobs.domain.config import CheckoutConfig
from pro_e2e.mcp.server import mcp
from tests.conftest import FakeJobRunner, result_error_text, result_json

pytestmark = pytest.mark.integration

FEATURE = """Feature: Example feature

  Scenario Outline: Runs everywhere
    Given a `<release>` `<machine_type>` machine
    Then I verify that `esm-infra` is enabled

    Examples: ubuntu release
      | release | machine_type  |
      | jammy   | lxd-container |
      | noble   | lxd-vm        |
"""


@pytest.fixture
def repo(tmp_path, monkeypatch, serve_checkout):
    """A minimal checkout, served, with campaign files kept out of it."""
    repo_root = tmp_path / "repo"
    features = repo_root / "features"
    features.mkdir(parents=True)
    (features / "example.feature").write_text(FEATURE)
    (repo_root / "tox.ini").write_text("[tox]\n")
    serve_checkout(repo_root)
    monkeypatch.setenv("PRO_E2E_STATE_DIR", str(tmp_path / "state"))
    return repo_root


@pytest.mark.asyncio
async def test_create_campaign_plans_units_without_starting_them(repo):
    async with create_connected_server_and_client_session(mcp) as client:
        result = await client.call_tool(
            "create_campaign", {"campaign_id": "1234567"}
        )

    payload = result_json(result)

    assert payload["campaign_id"] == "1234567"
    assert payload["total_units"] == 2
    assert payload["counts"]["unattempted"] == 2
    assert payload["counts"]["in_flight"] == 0
    assert payload["state"] == "created"


@pytest.mark.asyncio
async def test_create_campaign_records_scope_and_install_source(repo):
    async with create_connected_server_and_client_session(mcp) as client:
        result = await client.call_tool(
            "create_campaign",
            {
                "campaign_id": "1234567",
                "releases": ["jammy"],
                "install_from": "proposed",
            },
        )

    campaign = result_json(result)

    assert campaign["total_units"] == 1
    assert campaign["scope_size"]["releases"] == 1
    assert campaign["install_from"] == "proposed"


@pytest.mark.asyncio
async def test_create_campaign_names_a_mistyped_scenario(repo):
    async with create_connected_server_and_client_session(mcp) as client:
        result = await client.call_tool(
            "create_campaign",
            {"campaign_id": "1234567", "scenarios": ["Runs everywere"]},
        )

    error_text = result_error_text(result)
    assert "unknown scenario: Runs everywere" in error_text
    assert "Runs everywhere" in error_text


# A Gherkin syntax error on line 5: a step outside any scenario.
BROKEN_FEATURE = """Feature: Broken

  Scenario: Fine so far
    Given a `jammy` `lxd-container` machine
  Bogus line here
"""


@pytest.mark.asyncio
async def test_create_campaign_names_a_broken_feature_file_in_scope(repo):
    (repo / "features" / "broken.feature").write_text(BROKEN_FEATURE)

    async with create_connected_server_and_client_session(mcp) as client:
        result = await client.call_tool(
            "create_campaign",
            {
                "campaign_id": "1234567",
                "features": ["features/broken.feature"],
            },
        )
        listed = await client.call_tool("list_campaigns", {})

    error_text = result_error_text(result)
    assert "features/broken.feature" in error_text
    assert 'line 5: "Bogus line here"' in error_text
    assert result_json(listed)["campaigns"] == []


@pytest.mark.asyncio
async def test_creating_the_same_campaign_twice_is_an_error(repo):
    async with create_connected_server_and_client_session(mcp) as client:
        await client.call_tool("create_campaign", {"campaign_id": "1234567"})
        result = await client.call_tool(
            "create_campaign", {"campaign_id": "1234567"}
        )

    assert "already holds a campaign" in result_error_text(result)


@pytest.mark.asyncio
async def test_more_max_jobs_than_the_checkout_allows_is_an_error(repo):
    # max_jobs.lxd defaults to 1, so 8 lanes cannot be honoured.
    async with create_connected_server_and_client_session(mcp) as client:
        result = await client.call_tool(
            "create_campaign",
            {"campaign_id": "1234567", "max_jobs": {"lxd": 8}},
        )

    assert "max_jobs.lxd of 1" in result_error_text(result)


@pytest.mark.asyncio
async def test_more_than_one_wsl_lane_is_refused_by_the_schema(repo):
    async with create_connected_server_and_client_session(mcp) as client:
        result = await client.call_tool(
            "create_campaign",
            {"campaign_id": "1234567", "max_jobs": {"wsl": 2}},
        )

    assert "less than or equal to 1" in result_error_text(result)


@pytest.mark.asyncio
async def test_an_unknown_release_is_an_error(repo):
    async with create_connected_server_and_client_session(mcp) as client:
        result = await client.call_tool(
            "create_campaign",
            {"campaign_id": "1234567", "releases": ["bogus"]},
        )

    assert "unknown release" in result_error_text(result)


@pytest.mark.asyncio
async def test_list_campaigns_reports_created_campaigns(repo):
    async with create_connected_server_and_client_session(mcp) as client:
        await client.call_tool("create_campaign", {"campaign_id": "111"})
        await client.call_tool(
            "create_campaign",
            {"campaign_id": "222", "releases": ["jammy"]},
        )
        result = await client.call_tool("list_campaigns", {})

    campaigns = result_json(result)["campaigns"]

    assert [c["campaign_id"] for c in campaigns] == ["111", "222"]
    assert [c["total_units"] for c in campaigns] == [2, 1]


@pytest.mark.asyncio
async def test_list_campaigns_shows_an_unreadable_campaign(repo, tmp_path):
    async with create_connected_server_and_client_session(mcp) as client:
        await client.call_tool("create_campaign", {"campaign_id": "111"})
        records = tmp_path / "state" / "campaigns" / "111" / "records.jsonl"
        records.write_text("[]\n")
        result = await client.call_tool("list_campaigns", {})

    assert result_json(result)["campaigns"] == [
        {
            "campaign_id": "111",
            "state": "unreadable",
            "error": "records line 1: each record must be a JSON object",
        }
    ]


@pytest.mark.asyncio
async def test_a_read_of_an_unreadable_campaign_is_an_error(repo, tmp_path):
    async with create_connected_server_and_client_session(mcp) as client:
        await client.call_tool("create_campaign", {"campaign_id": "111"})
        records = tmp_path / "state" / "campaigns" / "111" / "records.jsonl"
        records.write_text("[]\n")
        result = await client.call_tool(
            "campaign_status", {"campaign_id": "111"}
        )

    assert result.isError
    assert str(tmp_path) not in result_error_text(result)


@pytest.mark.asyncio
async def test_list_campaigns_is_empty_before_any_exist(repo):
    async with create_connected_server_and_client_session(mcp) as client:
        result = await client.call_tool("list_campaigns", {})

    assert result_json(result)["campaigns"] == []


@pytest.mark.asyncio
async def test_campaign_status_of_an_unknown_id_is_an_error(repo):
    async with create_connected_server_and_client_session(mcp) as client:
        result = await client.call_tool(
            "campaign_status", {"campaign_id": "absent"}
        )

    # Never an empty record with header defaults that reads like a real one.
    assert result.isError
    assert "absent" in result_error_text(result)


@pytest.mark.asyncio
async def test_campaign_status_is_a_summary(repo):
    async with create_connected_server_and_client_session(mcp) as client:
        await client.call_tool("create_campaign", {"campaign_id": "1234567"})
        result = await client.call_tool(
            "campaign_status", {"campaign_id": "1234567"}
        )

    payload = result_json(result)

    # Individual units are unit_history's job.
    assert "units" not in payload
    assert payload["in_flight_units"] == []
    assert payload["problem_scenarios"] == []
    assert payload["counts"]["unattempted"] == 2
    assert payload["latest_seq"] == 1


@pytest.mark.asyncio
async def test_campaign_status_filters_by_release(repo):
    async with create_connected_server_and_client_session(mcp) as client:
        await client.call_tool("create_campaign", {"campaign_id": "1234567"})
        result = await client.call_tool(
            "campaign_status",
            {"campaign_id": "1234567", "releases": ["noble"]},
        )

    payload = result_json(result)

    assert payload["counts"]["unattempted"] == 1
    assert "units" not in payload


# A new campaign's two units are both unattempted: a unit in any of the
# named states is selected.
ANY_OF_THE_STATES = [
    (["passed", "unattempted"], 2),
    (["passed", "failed"], 0),
]


@pytest.mark.asyncio
@pytest.mark.parametrize("states, selected", ANY_OF_THE_STATES)
async def test_campaign_status_counts_units_in_any_of_the_states(
    repo, states, selected
):
    async with create_connected_server_and_client_session(mcp) as client:
        await client.call_tool("create_campaign", {"campaign_id": "1234567"})
        result = await client.call_tool(
            "campaign_status", {"campaign_id": "1234567", "states": states}
        )

    assert result_json(result)["counts"]["unattempted"] == selected


@pytest.mark.asyncio
@pytest.mark.parametrize("states, selected", ANY_OF_THE_STATES)
async def test_unit_history_lists_units_in_any_of_the_states(
    repo, states, selected
):
    async with create_connected_server_and_client_session(mcp) as client:
        await client.call_tool("create_campaign", {"campaign_id": "1234567"})
        result = await client.call_tool(
            "unit_history", {"campaign_id": "1234567", "states": states}
        )

    assert len(result_json(result)["units"]) == selected


# The example campaign has two units of one scenario: jammy on
# lxd-container and noble on lxd-vm. A unit is selected when it has one of
# the values of every filter given.
SELECTED_RELEASES = [
    ({"releases": ["noble"]}, ["noble"]),
    ({"releases": ["jammy", "noble"]}, ["jammy", "noble"]),
    ({"machine_types": ["lxd-vm"]}, ["noble"]),
    ({"machine_types": ["lxd-container", "lxd-vm"]}, ["jammy", "noble"]),
    ({"releases": ["jammy", "noble"], "machine_types": ["lxd-vm"]}, ["noble"]),
]


@pytest.mark.asyncio
@pytest.mark.parametrize("filters, releases", SELECTED_RELEASES)
async def test_unit_history_selects_units_with_any_of_each_filters_values(
    repo, filters, releases
):
    async with create_connected_server_and_client_session(mcp) as client:
        await client.call_tool("create_campaign", {"campaign_id": "1234567"})
        result = await client.call_tool(
            "unit_history", {"campaign_id": "1234567", **filters}
        )

    units = result_json(result)["units"]
    assert sorted(unit["release"] for unit in units) == releases


@pytest.mark.asyncio
async def test_full_campaign_status_adds_the_scope(repo):
    async with create_connected_server_and_client_session(mcp) as client:
        await client.call_tool("create_campaign", {"campaign_id": "1234567"})
        result = await client.call_tool(
            "campaign_status", {"campaign_id": "1234567", "full": True}
        )

    payload = result_json(result)

    assert payload["scope"]["releases"] == []


@pytest.mark.asyncio
async def test_campaign_status_on_an_unknown_campaign_is_an_error(repo):
    async with create_connected_server_and_client_session(mcp) as client:
        result = await client.call_tool(
            "campaign_status", {"campaign_id": "absent"}
        )

    assert "no campaign" in result_error_text(result)


@pytest.fixture
def jobs(repo, monkeypatch):
    """The server's campaigns run on fake jobs: nothing launches behave."""
    import pro_e2e.mcp.server as server_module

    jobs = FakeJobRunner()
    monkeypatch.setattr(server_module, "campaign_jobs", lambda: jobs)
    return jobs


def settle(jobs, **result):
    """Let every job end with ``result`` (``job_result`` keywords; a pass by
    default), and reconcile until nothing is left to do, as job processes
    and tool calls would."""
    import pro_e2e.mcp.server as server_module

    jobs.auto_finish = result
    # A few units finish within a handful of reconciles.
    for _ in range(10):
        server_module.campaign_service().reconcile()


@pytest.mark.asyncio
async def test_run_campaign_marks_it_running(repo, jobs):
    async with create_connected_server_and_client_session(mcp) as client:
        await client.call_tool("create_campaign", {"campaign_id": "1234567"})
        result = await client.call_tool(
            "control_campaign", {"campaign_id": "1234567", "action": "run"}
        )

    payload = result_json(result)

    assert payload["state"] == "running"
    assert payload["intent"] == "run"
    assert payload["campaign_id"] == "1234567"


@pytest.mark.asyncio
async def test_running_an_unknown_campaign_is_an_error(repo, jobs):
    async with create_connected_server_and_client_session(mcp) as client:
        result = await client.call_tool(
            "control_campaign", {"campaign_id": "absent", "action": "run"}
        )

    assert "no campaign" in result_error_text(result)


@pytest.mark.asyncio
async def test_two_campaigns_run_at_once(repo, jobs):
    async with create_connected_server_and_client_session(mcp) as client:
        await client.call_tool("create_campaign", {"campaign_id": "111"})
        await client.call_tool("create_campaign", {"campaign_id": "222"})
        await client.call_tool(
            "control_campaign", {"campaign_id": "111", "action": "run"}
        )
        result = await client.call_tool(
            "control_campaign", {"campaign_id": "222", "action": "run"}
        )

    assert result_json(result)["state"] == "running"


@pytest.mark.asyncio
async def test_pause_then_run_round_trips(repo, jobs):
    async with create_connected_server_and_client_session(mcp) as client:
        await client.call_tool("create_campaign", {"campaign_id": "1234567"})
        await client.call_tool(
            "control_campaign", {"campaign_id": "1234567", "action": "run"}
        )

        paused = await client.call_tool(
            "control_campaign", {"campaign_id": "1234567", "action": "pause"}
        )
        resumed = await client.call_tool(
            "control_campaign", {"campaign_id": "1234567", "action": "run"}
        )

    # The run queued a job, so the pause drains it.
    assert result_json(paused)["state"] == "pausing"
    assert result_json(paused)["intent"] == "hold"
    assert result_json(resumed)["state"] == "running"


@pytest.mark.asyncio
async def test_pausing_a_campaign_that_never_ran_holds_it(repo, jobs):
    async with create_connected_server_and_client_session(mcp) as client:
        await client.call_tool("create_campaign", {"campaign_id": "1234567"})
        result = await client.call_tool(
            "control_campaign", {"campaign_id": "1234567", "action": "pause"}
        )

    assert result_json(result)["state"] == "paused"


@pytest.mark.asyncio
async def test_pause_with_kill_interrupts_the_jobs_in_flight(repo, jobs):
    async with create_connected_server_and_client_session(mcp) as client:
        await client.call_tool("create_campaign", {"campaign_id": "1234567"})
        await client.call_tool(
            "control_campaign", {"campaign_id": "1234567", "action": "run"}
        )
        # The run queued one job, and nothing finishes it.
        result = await client.call_tool(
            "control_campaign",
            {"campaign_id": "1234567", "action": "pause", "kill": True},
        )

    payload = result_json(result)

    assert payload["state"] == "paused"
    assert [u["job_id"] for u in payload["killed"]] == ["job1"]
    assert jobs.killed == ["job1"]


@pytest.mark.asyncio
async def test_kill_only_applies_to_pause(repo, jobs):
    async with create_connected_server_and_client_session(mcp) as client:
        await client.call_tool("create_campaign", {"campaign_id": "1234567"})
        result = await client.call_tool(
            "control_campaign",
            {"campaign_id": "1234567", "action": "run", "kill": True},
        )

    assert "kill applies only to pause" in result_error_text(result)


@pytest.mark.asyncio
@pytest.mark.parametrize("action", ["start", "resume", "cancel"])
async def test_an_old_verb_is_refused(repo, jobs, action):
    async with create_connected_server_and_client_session(mcp) as client:
        await client.call_tool("create_campaign", {"campaign_id": "1234567"})
        result = await client.call_tool(
            "control_campaign", {"campaign_id": "1234567", "action": action}
        )

    assert result.isError


@pytest.mark.asyncio
async def test_running_a_campaign_queues_its_jobs_at_once(repo, jobs):
    async with create_connected_server_and_client_session(mcp) as client:
        await client.call_tool("create_campaign", {"campaign_id": "1234567"})
        await client.call_tool(
            "control_campaign", {"campaign_id": "1234567", "action": "run"}
        )
        status = await client.call_tool(
            "campaign_status", {"campaign_id": "1234567"}
        )

    payload = result_json(status)

    assert len(jobs.queued) == 1
    assert payload["counts"]["in_flight"] == 1
    assert len(payload["in_flight_units"]) == 1


@pytest.mark.asyncio
async def test_await_events_reports_the_campaign_being_created(repo, jobs):
    async with create_connected_server_and_client_session(mcp) as client:
        await client.call_tool("create_campaign", {"campaign_id": "1234567"})
        result = await client.call_tool(
            "await_campaign_events", {"campaign_id": "1234567"}
        )

    payload = result_json(result)

    assert [e["kind"] for e in payload["events"]] == ["campaign.created"]
    assert payload["next_seq"] == 1
    assert payload["state"] == "created"


@pytest.mark.asyncio
async def test_export_campaign_writes_the_bundle(repo, jobs, tmp_path):
    async with create_connected_server_and_client_session(mcp) as client:
        await client.call_tool("create_campaign", {"campaign_id": "1234567"})
        await client.call_tool(
            "control_campaign", {"campaign_id": "1234567", "action": "run"}
        )
        settle(jobs)

        result = await client.call_tool(
            "export_campaign", {"campaign_id": "1234567"}
        )

    payload = result_json(result)
    # Relative to the state directory, which the client may see elsewhere.
    assert payload["path"] == "exports/1234567.tar.gz"
    assert (tmp_path / "state" / payload["path"]).is_file()
    assert payload["counts"]["passed"] == 2


TOKEN = "C1token"


@pytest.mark.asyncio
async def test_export_campaign_redacts_configured_secrets(
    repo, jobs, tmp_path
):
    state = tmp_path / "state"
    FileConfigStore(lambda: state).write(
        CheckoutConfig(behave={"contract_token": TOKEN})
    )
    async with create_connected_server_and_client_session(mcp) as client:
        await client.call_tool("create_campaign", {"campaign_id": "1234567"})
        await client.call_tool(
            "control_campaign", {"campaign_id": "1234567", "action": "run"}
        )
        settle(jobs)
        # The fake runner numbers its jobs from job1.
        log = state / "jobs" / "job1" / "stdout.log"
        log.parent.mkdir(parents=True)
        log.write_text("attach " + TOKEN)

        result = await client.call_tool(
            "export_campaign", {"campaign_id": "1234567"}
        )

    with tarfile.open(state / result_json(result)["path"]) as archive:
        bundled = archive.extractfile("1234567/jobs/job1/stdout.log").read()
    assert bundled == b"attach <REDACTED:contract_token>"


@pytest.mark.asyncio
async def test_an_unfinished_campaign_does_not_export(repo, jobs):
    async with create_connected_server_and_client_session(mcp) as client:
        await client.call_tool("create_campaign", {"campaign_id": "1234567"})
        result = await client.call_tool(
            "export_campaign", {"campaign_id": "1234567"}
        )

    assert "only a complete campaign" in result_error_text(result)


@pytest.mark.asyncio
async def test_unit_history_lists_every_attempt(repo, jobs):
    async with create_connected_server_and_client_session(mcp) as client:
        await client.call_tool("create_campaign", {"campaign_id": "1234567"})
        await client.call_tool(
            "control_campaign", {"campaign_id": "1234567", "action": "run"}
        )
        settle(jobs)

        result = await client.call_tool(
            "unit_history",
            {"campaign_id": "1234567", "releases": ["jammy"]},
        )

    payload = result_json(result)

    (unit,) = payload["units"]
    assert unit["release"] == "jammy"
    assert unit["state"] == "passed"
    (attempt,) = unit["attempts"]
    assert attempt["outcome"] == "passed"
    assert attempt["job_id"]


@pytest.mark.asyncio
async def test_await_events_defaults_to_what_needs_acting_on(repo, jobs):
    async with create_connected_server_and_client_session(mcp) as client:
        await client.call_tool("create_campaign", {"campaign_id": "1234567"})
        await client.call_tool(
            "control_campaign", {"campaign_id": "1234567", "action": "run"}
        )
        settle(jobs)

        result = await client.call_tool(
            "await_campaign_events", {"campaign_id": "1234567"}
        )

    payload = result_json(result)

    # Two passes and two lane openings happened; the default keeps the
    # campaign's own transitions and leaves progress to the counts.
    assert [e["kind"] for e in payload["events"]] == [
        "campaign.created",
        "campaign.running",
        "campaign.finishing",
        "campaign.complete",
    ]
    assert payload["counts"]["passed"] == 2


@pytest.mark.asyncio
async def test_await_events_follows_a_campaign_through_a_lane(repo, jobs):
    async with create_connected_server_and_client_session(mcp) as client:
        await client.call_tool("create_campaign", {"campaign_id": "1234567"})
        await client.call_tool(
            "control_campaign", {"campaign_id": "1234567", "action": "run"}
        )
        settle(jobs)

        result = await client.call_tool(
            "await_campaign_events",
            {"campaign_id": "1234567", "kinds": ["unit.*"]},
        )

    payload = result_json(result)

    # Every unit in the fixture feature, run to completion.
    assert [e["kind"] for e in payload["events"]] == [
        "unit.passed",
        "unit.passed",
    ]
    assert payload["counts"]["passed"] == 2
    assert payload["counts"]["unattempted"] == 0
    assert payload["state"] == "complete"


@pytest.mark.asyncio
async def test_the_cursor_reads_the_stream_without_repeats(repo, jobs):
    async with create_connected_server_and_client_session(mcp) as client:
        await client.call_tool("create_campaign", {"campaign_id": "1234567"})
        await client.call_tool(
            "control_campaign", {"campaign_id": "1234567", "action": "run"}
        )

        first = result_json(
            await client.call_tool(
                "await_campaign_events", {"campaign_id": "1234567"}
            )
        )
        second = result_json(
            await client.call_tool(
                "await_campaign_events",
                {"campaign_id": "1234567", "since_seq": first["next_seq"]},
            )
        )

    assert [e["kind"] for e in first["events"]] == [
        "campaign.created",
        "campaign.running",
    ]
    assert second["events"] == []
    assert second["timed_out"] is True


@pytest.mark.asyncio
async def test_an_empty_batch_still_says_where_things_stand(repo, jobs):
    async with create_connected_server_and_client_session(mcp) as client:
        await client.call_tool("create_campaign", {"campaign_id": "1234567"})
        result = await client.call_tool(
            "await_campaign_events",
            {"campaign_id": "1234567", "since_seq": 99},
        )

    payload = result_json(result)

    # This is why there is no heartbeat event: a quiet poll is informative.
    assert payload["events"] == []
    assert payload["counts"]["unattempted"] == 2
    assert payload["state"] == "created"


@pytest.mark.asyncio
async def test_an_unknown_event_kind_is_an_error(repo, jobs):
    async with create_connected_server_and_client_session(mcp) as client:
        await client.call_tool("create_campaign", {"campaign_id": "1234567"})
        result = await client.call_tool(
            "await_campaign_events",
            {"campaign_id": "1234567", "kinds": ["unit.exploded"]},
        )

    assert "unknown event kind" in result_error_text(result)


# A value no unit of the campaign has, for each filter: the campaign is
# jammy's one unit, so noble and lxd-vm are outside it.
OUTSIDE_THE_CAMPAIGN = [
    ("features", "features/absent.feature", "feature"),
    ("scenarios", "Runs nowhere", "scenario"),
    ("releases", "noble", "release"),
    ("machine_types", "lxd-vm", "machine_type"),
]


@pytest.mark.asyncio
@pytest.mark.parametrize("name, value, label", OUTSIDE_THE_CAMPAIGN)
async def test_a_filter_value_outside_the_campaign_is_refused(
    repo, name, value, label
):
    async with create_connected_server_and_client_session(mcp) as client:
        await client.call_tool(
            "create_campaign",
            {"campaign_id": "1234567", "releases": ["jammy"]},
        )
        result = await client.call_tool(
            "campaign_status", {"campaign_id": "1234567", name: [value]}
        )

    error_text = result_error_text(result)
    assert "unknown {} in this campaign: {}".format(label, value) in error_text


@pytest.mark.asyncio
async def test_a_timeout_beyond_the_server_limit_is_refused(repo, jobs):
    async with create_connected_server_and_client_session(mcp) as client:
        await client.call_tool("create_campaign", {"campaign_id": "1234567"})
        result = await client.call_tool(
            "await_campaign_events",
            {"campaign_id": "1234567", "timeout_seconds": 9999},
        )

    assert "exceeds this server's limit" in result_error_text(result)


@pytest.mark.asyncio
async def test_retry_units_requeues_a_failure(repo, jobs):
    failure = dict(
        outcome="failed",
        failures=[
            {
                "step": "Then it works",
                "status": "failed",
                "message": "it did not",
            }
        ],
    )

    async with create_connected_server_and_client_session(mcp) as client:
        # lanes stay at 1: max_jobs.lxd defaults to 1, and a campaign
        # asking for more than the checkout allows is refused.
        await client.call_tool("create_campaign", {"campaign_id": "1234567"})
        await client.call_tool(
            "control_campaign", {"campaign_id": "1234567", "action": "run"}
        )
        settle(jobs, **failure)

        status = result_json(
            await client.call_tool(
                "campaign_status", {"campaign_id": "1234567"}
            )
        )
        assert status["counts"]["failed"] == 2

        retried = result_json(
            await client.call_tool(
                "retry_units",
                {"campaign_id": "1234567", "reason": "maybe flaky"},
            )
        )

    assert retried["retried"] == 2
    # One lane: the first retry is queued, the second waits for it.
    assert retried["state"] == "running"
    assert retried["intent"] == "run"


@pytest.mark.asyncio
async def test_retry_units_retries_units_in_any_of_the_named_states(
    repo, jobs
):
    async with create_connected_server_and_client_session(mcp) as client:
        await client.call_tool("create_campaign", {"campaign_id": "1234567"})
        result = await client.call_tool(
            "retry_units",
            {"campaign_id": "1234567", "states": ["passed", "unattempted"]},
        )

    assert result_json(result)["retried"] == 2


@pytest.mark.asyncio
async def test_retry_units_with_nothing_to_retry_is_an_error(repo, jobs):
    async with create_connected_server_and_client_session(mcp) as client:
        await client.call_tool("create_campaign", {"campaign_id": "1234567"})
        await client.call_tool(
            "control_campaign", {"campaign_id": "1234567", "action": "run"}
        )
        result = await client.call_tool(
            "retry_units", {"campaign_id": "1234567"}
        )

    assert "nothing was re-queued" in result_error_text(result)


@pytest.mark.asyncio
async def test_killing_an_unknown_job_is_an_error(repo, jobs):
    async with create_connected_server_and_client_session(mcp) as client:
        result = await client.call_tool("kill_job", {"job_id": "nope"})

    assert result.isError

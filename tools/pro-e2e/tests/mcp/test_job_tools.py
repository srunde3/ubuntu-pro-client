import itertools
import time
from pathlib import Path

import pytest
from mcp.shared.memory import create_connected_server_and_client_session

import pro_e2e.mcp.server as server_module
from pro_e2e.jobs.adapters import LocalWorkspace
from pro_e2e.jobs.domain.pools import Pool
from pro_e2e.jobs.messages import Failure, Outcome
from pro_e2e.mcp.server import mcp
from tests.conftest import (
    UNIT_SCENARIO,
    FakeConfigStore,
    FakeJobLauncher,
    FakeWorkspace,
    make_repo_with_feature,
    make_service,
    result_error_text,
    result_json,
)

pytestmark = pytest.mark.integration

# The real ubuntu-pro-client repo this package lives in.
# Used by tests that need to parse actual features/*.feature files.
_REPO_ROOT = Path(__file__).resolve().parents[4]


@pytest.mark.asyncio
async def test_mcp_lists_expected_tools():
    async with create_connected_server_and_client_session(mcp) as client:
        result = await client.list_tools()

    tools = {tool.name: tool for tool in result.tools}
    # One name per command, shared with the CLI and the service.
    assert set(tools) == {
        "list_features",
        "describe_feature",
        "list_dimensions",
        "find_scenarios",
        "run_jobs",
        "list_jobs",
        "wait_for_jobs",
        "job_errors",
        "job_logs",
        "kill_job",
        "create_campaign",
        "list_campaigns",
        "campaign_status",
        "unit_history",
        "control_campaign",
        "await_campaign_events",
        "retry_units",
        "export_campaign",
        "show_config",
    }
    assert all(tool.description for tool in tools.values())


@pytest.mark.asyncio
async def test_every_tool_call_ends_with_a_reconcile(monkeypatch):
    monkeypatch.setenv("UBUNTU_PRO_CLIENT_REPO", str(_REPO_ROOT))
    reconciles = []
    monkeypatch.setattr(
        server_module._service, "reconcile", lambda: reconciles.append(1)
    )

    async with create_connected_server_and_client_session(mcp) as client:
        # A tool that touches no job: the queue still moves.
        await client.call_tool("list_dimensions", {})

    assert reconciles == [1]


@pytest.mark.asyncio
async def test_mcp_list_features_returns_json(monkeypatch):
    monkeypatch.setenv("UBUNTU_PRO_CLIENT_REPO", str(_REPO_ROOT))

    async with create_connected_server_and_client_session(mcp) as client:
        result = await client.call_tool("list_features", {})

    payload = result_json(result)
    assert "features" in payload
    paths = [feature["path"] for feature in payload["features"]]
    assert "features/cli/attach.feature" in paths


@pytest.mark.asyncio
async def test_mcp_list_features_uses_repo_root_override(tmp_path):
    fake_repo = make_repo_with_feature(tmp_path)

    async with create_connected_server_and_client_session(mcp) as client:
        result = await client.call_tool(
            "list_features", {"repo_root": str(fake_repo)}
        )

    payload = result_json(result)
    assert [feature["path"] for feature in payload["features"]] == [
        "features/cli/sample.feature"
    ]


@pytest.mark.asyncio
async def test_mcp_list_features_rejects_invalid_repo_root(tmp_path):
    invalid_repo = tmp_path / "invalid-root"
    invalid_repo.mkdir()

    async with create_connected_server_and_client_session(mcp) as client:
        result = await client.call_tool(
            "list_features", {"repo_root": str(invalid_repo)}
        )

    error_text = result_error_text(result)
    assert "Invalid repo_root" in error_text


@pytest.mark.asyncio
async def test_mcp_describe_feature_returns_detail(monkeypatch):
    monkeypatch.setenv("UBUNTU_PRO_CLIENT_REPO", str(_REPO_ROOT))

    async with create_connected_server_and_client_session(mcp) as client:
        result = await client.call_tool(
            "describe_feature",
            {"feature": "features/cli/attach.feature"},
        )

    payload = result_json(result)
    assert payload["feature"] == "features/cli/attach.feature"
    assert payload["scenarios"]


@pytest.mark.parametrize("full, has_examples", [(False, False), (True, True)])
@pytest.mark.asyncio
async def test_mcp_describe_feature_adds_examples_rows_in_full(
    monkeypatch, full, has_examples
):
    monkeypatch.setenv("UBUNTU_PRO_CLIENT_REPO", str(_REPO_ROOT))

    async with create_connected_server_and_client_session(mcp) as client:
        result = await client.call_tool(
            "describe_feature",
            {"feature": "features/cli/attach.feature", "full": full},
        )

    scenarios = result_json(result)["scenarios"]
    assert {"examples" in scenario for scenario in scenarios} == {has_examples}


@pytest.mark.asyncio
async def test_mcp_list_dimensions_returns_values(monkeypatch):
    monkeypatch.setenv("UBUNTU_PRO_CLIENT_REPO", str(_REPO_ROOT))

    async with create_connected_server_and_client_session(mcp) as client:
        result = await client.call_tool("list_dimensions", {})

    payload = result_json(result)
    assert payload["releases"]
    assert payload["machine_types"]


@pytest.mark.asyncio
async def test_mcp_find_scenarios_refuses_an_unknown_release(tmp_path):
    fake_repo = make_repo_with_feature(tmp_path)

    async with create_connected_server_and_client_session(mcp) as client:
        result = await client.call_tool(
            "find_scenarios", {"release": "nobel", "repo_root": str(fake_repo)}
        )

    error_text = result_error_text(result)
    assert "Unknown release: nobel. Did you mean noble?" in error_text
    assert "list_dimensions" in error_text


# A Gherkin syntax error on line 5: a step outside any scenario.
BROKEN_FEATURE = """Feature: Broken

  Scenario: Fine so far
    Given a `jammy` `lxd-container` machine
  Bogus line here
"""
BROKEN_PATH = "features/broken.feature"
PARSE_ERROR = 'line 5: "Bogus line here"'


def broken_checkout(tmp_path, monkeypatch):
    """A checkout with one good feature file and one broken one, served by
    a job service that starts nothing."""
    repo_root = make_repo_with_feature(tmp_path / "repo")
    (repo_root / BROKEN_PATH).write_text(BROKEN_FEATURE)
    monkeypatch.setenv("PRO_E2E_STATE_DIR", str(tmp_path / "state"))
    launcher = FakeJobLauncher(tmp_path / "state" / "jobs")
    monkeypatch.setattr(
        server_module,
        "_service",
        make_service(LocalWorkspace(), launcher=launcher),
    )
    return repo_root, launcher


@pytest.mark.asyncio
async def test_mcp_list_features_shows_a_broken_feature_file(
    tmp_path, monkeypatch
):
    repo_root, _ = broken_checkout(tmp_path, monkeypatch)

    async with create_connected_server_and_client_session(mcp) as client:
        result = await client.call_tool(
            "list_features", {"repo_root": str(repo_root)}
        )

    payload = result_json(result)
    assert [f["path"] for f in payload["features"]] == [
        "features/cli/sample.feature"
    ]
    assert [f["path"] for f in payload["unreadable"]] == [BROKEN_PATH]
    assert PARSE_ERROR in payload["unreadable"][0]["error"]


@pytest.mark.asyncio
async def test_mcp_describe_feature_names_a_broken_file_and_its_error(
    tmp_path, monkeypatch
):
    repo_root, _ = broken_checkout(tmp_path, monkeypatch)

    async with create_connected_server_and_client_session(mcp) as client:
        result = await client.call_tool(
            "describe_feature",
            {"feature": BROKEN_PATH, "repo_root": str(repo_root)},
        )

    error_text = result_error_text(result)
    assert f"Feature cannot be parsed: {BROKEN_PATH}" in error_text
    assert PARSE_ERROR in error_text


@pytest.mark.asyncio
async def test_mcp_run_jobs_refuses_a_broken_feature_file(
    tmp_path, monkeypatch
):
    repo_root, launcher = broken_checkout(tmp_path, monkeypatch)

    async with create_connected_server_and_client_session(mcp) as client:
        result = await client.call_tool(
            "run_jobs",
            {
                "feature": BROKEN_PATH,
                "scenario": "Fine so far",
                "combos": [
                    {"release": "jammy", "machine_type": "lxd-container"}
                ],
                "repo_root": str(repo_root),
            },
        )

    error_text = result_error_text(result)
    assert f"Feature cannot be parsed: {BROKEN_PATH}" in error_text
    assert PARSE_ERROR in error_text
    assert launcher.calls == []


# A scenario of the real features/cli/attach.feature with a jammy
# lxd-container row.
REAL_UNIT_SCENARIO = "Attach command with json output"


@pytest.mark.asyncio
async def test_mcp_run_jobs_wait_and_log_flow(monkeypatch, tmp_path):
    monkeypatch.setenv("UBUNTU_PRO_CLIENT_REPO", str(_REPO_ROOT))
    monkeypatch.setenv("PRO_E2E_STATE_DIR", str(tmp_path))

    # Real wiring but for the launcher: each job ends as soon as it starts,
    # with a log and a passing result, as a real job process would leave them.
    launcher = FakeJobLauncher(
        tmp_path / "jobs",
        finish_on_launch=dict(log="line1\nline2\nline3\n"),
    )
    monkeypatch.setattr(
        server_module,
        "_service",
        make_service(
            LocalWorkspace(),
            launcher=launcher,
            monotonic=time.monotonic,
            sleep=time.sleep,
            new_job_id=lambda: "job-flow",
        ),
    )

    async with create_connected_server_and_client_session(mcp) as client:
        start_result = await client.call_tool(
            "run_jobs",
            {
                "feature": "features/cli/attach.feature",
                "scenario": REAL_UNIT_SCENARIO,
                "combos": [
                    {"release": "jammy", "machine_type": "lxd-container"}
                ],
            },
        )
        (started,) = result_json(start_result)["jobs"]
        # The fake job ends the moment it starts.
        assert started["state"] == "finished"
        job_id = started["job_id"]

        completed_result = await client.call_tool(
            "wait_for_jobs",
            {
                "job_ids": [job_id],
                "max_wait_seconds": 5,
                "poll_interval_seconds": 0.01,
            },
        )
        completed_payload = result_json(completed_result)
        (completed,) = completed_payload["jobs"]
        assert (completed["state"], completed["outcome"]) == (
            "finished",
            "passed",
        )

        logs_result = await client.call_tool(
            "job_logs", {"job_id": job_id, "lines": 2}
        )
        logs_payload = result_json(logs_result)
        assert logs_payload["text"] == "2: line2\n3: line3"

        jobs_result = await client.call_tool(
            "list_jobs", {"job_ids": [job_id]}
        )
        jobs_payload = result_json(jobs_result)
        # One row for one job, however it is asked for.
        assert jobs_payload["jobs"] == [completed]

        full_result = await client.call_tool(
            "list_jobs", {"job_ids": [job_id], "full": True}
        )
        (full,) = result_json(full_result)["jobs"]
        assert full["install_from"] == "local"


# Longer than any MCP answer shows.
LONG_MESSAGE = "x" * (server_module.FULL_MESSAGE_CHARS + 1)


@pytest.mark.parametrize(
    "full, chars",
    [
        (False, server_module.BRIEF_MESSAGE_CHARS),
        (True, server_module.FULL_MESSAGE_CHARS),
    ],
)
@pytest.mark.asyncio
async def test_mcp_job_rows_cut_a_long_failure_message(
    monkeypatch, tmp_path, full, chars
):
    monkeypatch.setenv("UBUNTU_PRO_CLIENT_REPO", str(_REPO_ROOT))
    monkeypatch.setenv("PRO_E2E_STATE_DIR", str(tmp_path))
    launcher = FakeJobLauncher(
        tmp_path / "jobs",
        finish_on_launch=dict(
            outcome=Outcome.FAILED,
            failures=[
                Failure(
                    instance="features/cli/attach.feature:10",
                    step="Then it works",
                    status="failed",
                    message=LONG_MESSAGE,
                    truncated=False,
                    traceback="",
                )
            ],
        ),
    )
    monkeypatch.setattr(
        server_module,
        "_service",
        make_service(
            LocalWorkspace(), launcher=launcher, new_job_id=lambda: "job-1"
        ),
    )

    async with create_connected_server_and_client_session(mcp) as client:
        await client.call_tool(
            "run_jobs",
            {
                "feature": "features/cli/attach.feature",
                "scenario": REAL_UNIT_SCENARIO,
                "combos": [
                    {"release": "jammy", "machine_type": "lxd-container"}
                ],
            },
        )
        listed = result_json(
            await client.call_tool(
                "list_jobs", {"job_ids": ["job-1"], "full": full}
            )
        )
        waited = result_json(
            await client.call_tool(
                "wait_for_jobs", {"job_ids": ["job-1"], "full": full}
            )
        )

    expected = (
        LONG_MESSAGE[:chars]
        + "… [truncated: job_errors job-1 shows the rest]",
        True,
    )
    shown = [
        (failure["message"], failure["truncated"])
        for row in (listed["jobs"][0], waited["jobs"][0])
        for failure in row["failures"]
    ]
    assert shown == [expected, expected]


@pytest.mark.asyncio
async def test_mcp_run_jobs_requires_a_whole_unit():
    async with create_connected_server_and_client_session(mcp) as client:
        result = await client.call_tool(
            "run_jobs",
            {
                "feature": "features/cli/attach.feature",
                "scenario": UNIT_SCENARIO,
                "combos": [{"release": "jammy"}],
            },
        )

    assert "machine_type" in result_error_text(result)


@pytest.mark.asyncio
async def test_mcp_run_jobs_rejects_unlisted_feature():
    async with create_connected_server_and_client_session(mcp) as client:
        result = await client.call_tool(
            "run_jobs",
            {
                "feature": "features/cli/does-not-exist.feature",
                "scenario": UNIT_SCENARIO,
                "combos": [
                    {"release": "jammy", "machine_type": "lxd-container"}
                ],
            },
        )

    error_text = result_error_text(result)
    assert "Feature is not listed by list_features" in error_text


@pytest.mark.asyncio
async def test_mcp_run_jobs_rejects_cloud_machine_types():
    """
    Avoid accidental calls to cloud providers for now.

    In the future, this might change.
    """

    async with create_connected_server_and_client_session(mcp) as client:
        result = await client.call_tool(
            "run_jobs",
            {
                "feature": "features/cli/attach.feature",
                "scenario": UNIT_SCENARIO,
                "combos": [
                    {"release": "jammy", "machine_type": "azure.generic"}
                ],
            },
        )

    error_text = result_error_text(result)
    assert "max_jobs.cloud" in error_text


# No job has this id: a refused wait must not get as far as looking.
UNKNOWN_JOB_ID = "no-such-job"


@pytest.mark.asyncio
async def test_a_wait_beyond_the_server_limit_is_refused():
    too_long = server_module._settings.poll_timeout + 1

    async with create_connected_server_and_client_session(mcp) as client:
        result = await client.call_tool(
            "wait_for_jobs",
            {"job_ids": [UNKNOWN_JOB_ID], "max_wait_seconds": too_long},
        )

    assert result_error_text(result) == (
        "Error executing tool wait_for_jobs: max_wait_seconds {} exceeds "
        "this server's limit of {}; a longer wait would outlast the "
        "client's own request timeout".format(
            too_long, server_module._settings.poll_timeout
        )
    )


@pytest.mark.asyncio
async def test_wait_for_jobs_waits_up_to_the_server_limit_by_default():
    async with create_connected_server_and_client_session(mcp) as client:
        result = await client.list_tools()

    (wait,) = [tool for tool in result.tools if tool.name == "wait_for_jobs"]
    default = wait.inputSchema["properties"]["max_wait_seconds"]["default"]
    assert default == server_module._settings.poll_timeout


# Any value but the lxd pool's default.
RAISED_LXD_MAX_JOBS = 3
SECRET_TOKEN = "secret"
# A behave option that is not a secret, so it is shown as it is.
PLAIN_PPA = "ppa:a/b"


@pytest.mark.asyncio
async def test_show_config_shows_the_config_with_secrets_hidden(
    monkeypatch,
):
    config = FakeConfigStore(
        max_jobs={Pool.LXD: RAISED_LXD_MAX_JOBS},
        behave={"contract_token": SECRET_TOKEN, "custom_ppa": PLAIN_PPA},
    )
    monkeypatch.setattr(
        server_module,
        "_service",
        make_service(LocalWorkspace(), config=config),
    )

    async with create_connected_server_and_client_session(mcp) as client:
        shown = result_json(await client.call_tool("show_config", {}))

    assert shown == {
        "pools": [
            {"pool": "lxd", "max_jobs": RAISED_LXD_MAX_JOBS, "busy": 0},
            {"pool": "cloud", "max_jobs": 0, "busy": 0},
            {"pool": "wsl", "max_jobs": 1, "busy": 0},
        ],
        "behave": {"contract_token": "<set>", "custom_ppa": PLAIN_PPA},
    }


@pytest.mark.asyncio
async def test_mcp_runs_several_jobs_and_waits_until_any_ends(
    monkeypatch, tmp_path
):
    monkeypatch.setenv("UBUNTU_PRO_CLIENT_REPO", str(_REPO_ROOT))
    launcher = FakeJobLauncher(tmp_path)
    issued = iter(["job-1", "job-2"])
    monkeypatch.setattr(
        server_module,
        "_service",
        make_service(
            FakeWorkspace(repo_root=_REPO_ROOT, jobs_dir=tmp_path),
            launcher=launcher,
            config=FakeConfigStore(max_jobs={Pool.LXD: 2}),
            new_job_id=lambda: next(issued),
            # Each read moves the clock on, so a wait that does not return
            # runs out rather than hanging.
            monotonic=itertools.count(step=10).__next__,
        ),
    )

    async with create_connected_server_and_client_session(mcp) as client:
        started = result_json(
            await client.call_tool(
                "run_jobs",
                {
                    "feature": "features/cli/attach.feature",
                    "scenario": REAL_UNIT_SCENARIO,
                    "combos": [
                        {"release": "jammy", "machine_type": "lxd-container"},
                        {"release": "noble", "machine_type": "lxd-container"},
                    ],
                },
            )
        )
        launcher.finish("job-1")
        waited = result_json(
            await client.call_tool(
                "wait_for_jobs",
                {
                    "job_ids": ["job-1", "job-2"],
                    "until": "any",
                    "max_wait_seconds": 15,
                    "poll_interval_seconds": 0.01,
                },
            )
        )

    assert [job["state"] for job in started["jobs"]] == [
        "running",
        "running",
    ]
    assert (
        [(row["job_id"], row["state"]) for row in waited["jobs"]],
        waited["timed_out"],
    ) == ([("job-1", "finished"), ("job-2", "running")], False)


def test_main_serves_streamable_http(monkeypatch):
    captured = {}

    def fake_run(transport, mount_path=None):
        captured["transport"] = transport
        captured["mount_path"] = mount_path

    monkeypatch.setattr(server_module.mcp, "run", fake_run)

    server_module.main()

    assert captured["transport"] == "streamable-http"

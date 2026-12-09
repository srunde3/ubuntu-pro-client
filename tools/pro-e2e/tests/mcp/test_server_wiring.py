"""How the server assembles its collaborators and serves its clients.

Every campaign service the server builds shares one campaign store: a
reader blocked in await_campaign_events is woken by the very object a
reconcile in this process appends through. A tool that blocks holds up
only its own caller.
"""

import asyncio
import os
import socket
import subprocess
import sys
import time
from contextlib import asynccontextmanager, contextmanager

import httpx
import pytest
from mcp import ClientSession
from mcp.client.streamable_http import streamable_http_client
from mcp.shared.memory import create_connected_server_and_client_session

import pro_e2e.mcp.server as server_module
from pro_e2e.campaign import adapters as campaign_adapters
from tests.conftest import make_repo_with_feature, result_json

pytestmark = pytest.mark.integration


@pytest.fixture
def fresh_server(tmp_path, monkeypatch, serve_checkout):
    """A server with no campaign store built yet."""
    serve_checkout(make_repo_with_feature(tmp_path))
    monkeypatch.setenv("PRO_E2E_STATE_DIR", str(tmp_path / "state"))
    monkeypatch.setattr(server_module, "_store", None)
    return server_module


def test_every_campaign_service_shares_one_store(fresh_server):
    service = fresh_server.campaign_service()
    again = fresh_server.campaign_service()

    assert service._store is again._store


def test_a_campaign_service_can_queue_jobs(fresh_server):
    # control_campaign and every reconcile need the job service.
    service = fresh_server.campaign_service()

    assert service._jobs is not None


CAMPAIGN_ID = "1234567"

# Any machine type of a pool enabled by default.
LXD_MACHINE_TYPE = "lxd-container"

# Long enough that a call stuck behind the wait is plainly slow, short
# enough to keep the test quick.
WAIT_SECONDS = 4

# Far less than WAIT_SECONDS, and far more than a local call takes.
PROMPT_SECONDS = 1.0

# Time for the waiting call to reach the server before the second is sent.
WAIT_ARRIVES_SECONDS = 0.5

STARTUP_SECONDS = 30

# Longer than any wait in these tests.
NEVER_POLL_SECONDS = 3600


def _free_port() -> int:
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        return probe.getsockname()[1]


def _wait_until_healthy(base_url: str, process: subprocess.Popen) -> None:
    deadline = time.monotonic() + STARTUP_SECONDS
    while time.monotonic() < deadline:
        assert process.poll() is None, "the server exited during startup"
        try:
            if httpx.get(base_url + "/healthz").status_code == 200:
                return
        except httpx.TransportError:
            pass
        time.sleep(0.1)
    raise AssertionError("the server did not answer /healthz in time")


@contextmanager
def _running_server(tmp_path, repo_root, port):
    """A real ``pro-e2e mcp`` serving ``repo_root`` on ``port``, stopped by
    its own PID afterwards. Yields its base URL."""
    process = subprocess.Popen(
        [sys.executable, "-m", "pro_e2e.cli", "mcp"],
        env=_server_env(tmp_path, repo_root, port),
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    base_url = "http://127.0.0.1:{}".format(port)
    try:
        _wait_until_healthy(base_url, process)
        yield base_url
    finally:
        process.terminate()
        try:
            process.wait(timeout=10)
        except subprocess.TimeoutExpired:
            process.kill()
            process.wait()


def _server_env(tmp_path, repo_root, port):
    return {
        **os.environ,
        "UBUNTU_PRO_CLIENT_REPO": str(repo_root),
        "PRO_E2E_STATE_DIR": str(tmp_path / "state"),
        "PRO_E2E_MCP_HOST": "127.0.0.1",
        "PRO_E2E_MCP_PORT": str(port),
    }


@pytest.fixture
def served_url(tmp_path):
    """The MCP URL of a real ``pro-e2e mcp`` on a port of its own."""
    repo_root = make_repo_with_feature(tmp_path)
    with _running_server(tmp_path, repo_root, _free_port()) as base_url:
        yield base_url + "/mcp"


def test_healthz_names_the_checkout_served(tmp_path):
    repo_root = make_repo_with_feature(tmp_path)

    with _running_server(tmp_path, repo_root, _free_port()) as base_url:
        health = httpx.get(base_url + "/healthz").json()

    assert health == {"status": "ok", "checkout": str(repo_root.resolve())}


def test_a_second_server_on_a_taken_port_exits_and_says_why(tmp_path):
    repo_root = make_repo_with_feature(tmp_path)
    port = _free_port()

    with _running_server(tmp_path, repo_root, port) as base_url:
        second = subprocess.run(
            [sys.executable, "-m", "pro_e2e.cli", "mcp"],
            env=_server_env(tmp_path, repo_root, port),
            capture_output=True,
            text=True,
            timeout=STARTUP_SECONDS,
        )
        first_still_serves = httpx.get(base_url + "/healthz").status_code

    assert (second.returncode, second.stderr.strip()) == (
        1,
        "pro-e2e mcp: cannot listen on 127.0.0.1:{port}: Address already in "
        "use. If another server is there, http://127.0.0.1:{port}/healthz "
        "names the checkout it serves; PRO_E2E_MCP_PORT picks another "
        "port.".format(port=port),
    )
    assert first_still_serves == 200


def test_a_server_on_a_checkout_without_a_suite_reader_exits_and_says_why(
    tmp_path,
):
    repo_root = make_repo_with_feature(tmp_path, suite_reader=False).resolve()

    result = subprocess.run(
        [sys.executable, "-m", "pro_e2e.cli", "mcp"],
        env=_server_env(tmp_path, repo_root, _free_port()),
        capture_output=True,
        text=True,
        timeout=STARTUP_SECONDS,
    )

    assert (result.returncode, result.stderr.strip()) == (
        1,
        "pro-e2e mcp: {} has no suite reader "
        "(features/tools/suite/reader.py): rebase it onto main".format(
            repo_root
        ),
    )


@asynccontextmanager
async def _client(url):
    async with streamable_http_client(url) as (read, write, _):
        async with ClientSession(read, write) as session:
            await session.initialize()
            yield session


@pytest.mark.asyncio
async def test_a_blocked_wait_does_not_hold_up_another_client(served_url):
    async with _client(served_url) as waiter, _client(served_url) as other:
        await waiter.call_tool(
            "create_campaign",
            {"campaign_id": CAMPAIGN_ID, "machine_types": [LXD_MACHINE_TYPE]},
        )
        # The campaign never runs, so nothing arrives after this cursor
        # and the wait lasts its whole timeout.
        cursor = result_json(
            await waiter.call_tool(
                "await_campaign_events",
                {"campaign_id": CAMPAIGN_ID, "kinds": ["*"]},
            )
        )["next_seq"]
        wait = asyncio.create_task(
            waiter.call_tool(
                "await_campaign_events",
                {
                    "campaign_id": CAMPAIGN_ID,
                    "kinds": ["*"],
                    "since_seq": cursor,
                    "timeout_seconds": WAIT_SECONDS,
                },
            )
        )
        await asyncio.sleep(WAIT_ARRIVES_SECONDS)

        started = time.monotonic()
        listed = await other.call_tool("list_jobs", {})
        elapsed = time.monotonic() - started
        still_waiting = not wait.done()
        waited = result_json(await wait)

    assert result_json(listed)["jobs"] == []
    assert elapsed < PROMPT_SECONDS
    assert still_waiting
    assert waited["events"] == []


@pytest.mark.asyncio
async def test_another_clients_append_wakes_a_waiting_reader(
    fresh_server, monkeypatch
):
    # The reader never polls the file in this test, so only the append's
    # own wakeup can end its wait before the timeout.
    monkeypatch.setattr(
        campaign_adapters._Changes, "POLL_SECONDS", NEVER_POLL_SECONDS
    )
    mcp = fresh_server.mcp
    async with (
        create_connected_server_and_client_session(mcp) as waiter,
        create_connected_server_and_client_session(mcp) as other,
    ):
        await waiter.call_tool(
            "create_campaign",
            {"campaign_id": CAMPAIGN_ID, "machine_types": [LXD_MACHINE_TYPE]},
        )
        cursor = result_json(
            await waiter.call_tool(
                "await_campaign_events",
                {"campaign_id": CAMPAIGN_ID, "kinds": ["*"]},
            )
        )["next_seq"]
        wait = asyncio.create_task(
            waiter.call_tool(
                "await_campaign_events",
                {
                    "campaign_id": CAMPAIGN_ID,
                    "kinds": ["*"],
                    "since_seq": cursor,
                    "timeout_seconds": WAIT_SECONDS,
                },
            )
        )
        await asyncio.sleep(WAIT_ARRIVES_SECONDS)

        await other.call_tool(
            "control_campaign", {"campaign_id": CAMPAIGN_ID, "action": "pause"}
        )
        woken = result_json(await wait)

    assert [event["kind"] for event in woken["events"]] == ["campaign.paused"]

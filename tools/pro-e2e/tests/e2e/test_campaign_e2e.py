"""A real campaign running real behave jobs.

Everything below the campaign is genuine: uv starts behave, which runs
against the actual feature corpus, a JSON report lands on disk, and each
job's own process starts the next queued job when it ends. While it waits,
the test reconciles every half second, as the MCP server's timer does, which
records outcomes and queues the campaign's next units.

``features/_version.feature``'s attached-version scenario is used because it
is short and expected to pass: it attaches a real machine with the contract
token and checks the version. Every unit must pass. The scenario needs a
contract token (``@uses.config.contract_token``), so these tests skip when
behave has none, from ``UACLIENT_BEHAVE_CONTRACT_TOKEN`` or
``~/.config/protest.yaml``, the two places behave reads it from.
"""

import os
import re
import time
from pathlib import Path

import pytest

from pro_e2e.behave.framework import BehaveFramework
from pro_e2e.campaign.adapters import (
    CatalogFeatureReader,
    JsonlCampaignStore,
    ServiceJobRunner,
    system_now,
)
from pro_e2e.campaign.domain.feed import derive_feed
from pro_e2e.campaign.domain.records import CampaignState, UnitState
from pro_e2e.campaign.domain.state import reduce_units, state_of
from pro_e2e.campaign.repo import repo_state
from pro_e2e.campaign.service import CampaignService
from pro_e2e.jobs.domain.pools import Pool
from pro_e2e.jobs.service import JobServiceError, UnknownJobError
from pro_e2e.mcp.server import create_service

FEATURE = "features/_version.feature"
# Naming one scenario keeps the campaign to exactly one unit per release, so
# the lane arithmetic is unambiguous.
SCENARIO = "Attached show version in a ubuntu machine"
RELEASES = ["focal", "jammy", "noble"]
LANES = 3
CAMPAIGN_ID = "e2e-concurrency"

# Three behave starts under uv; the first may build behave's environment.
CAMPAIGN_TIMEOUT_SECONDS = 1800
SAMPLE_INTERVAL_SECONDS = 0.5

# Where behave reads its settings from, besides its environment variables.
BEHAVE_CONFIG_FILE = Path("~/.config/protest.yaml").expanduser()


def _contract_token_configured():
    if os.environ.get("UACLIENT_BEHAVE_CONTRACT_TOKEN"):
        return True
    if not BEHAVE_CONFIG_FILE.is_file():
        return False
    text = BEHAVE_CONFIG_FILE.read_text(encoding="utf-8")
    return re.search(r"^\s*contract_token\s*:\s*\S", text, re.M) is not None


needs_contract_token = pytest.mark.skipif(
    not _contract_token_configured(),
    reason="the scenario attaches, so behave needs a contract token",
)


def campaigns_over(service, store):
    """The campaign service every entry point builds, over ``service``."""
    return CampaignService(
        store=store,
        features=CatalogFeatureReader(BehaveFramework().catalog),
        now=system_now,
        repo_state=repo_state,
        errors_command="job_errors",
        max_jobs_ceiling=service.read_config().max_jobs,
        jobs=ServiceJobRunner(
            service, refusal=JobServiceError, unknown_job=UnknownJobError
        ),
    )


def _wait_for(predicate, timeout, what, meanwhile=lambda: None):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return
        meanwhile()
        time.sleep(SAMPLE_INTERVAL_SECONDS)
    raise AssertionError(
        "timed out after {}s waiting for {}".format(timeout, what)
    )


def _most_at_once(spans):
    """The most (start, end) spans that overlap at any moment."""
    moments = sorted(
        [(start, 1) for start, _ in spans] + [(end, -1) for _, end in spans]
    )
    running = most = 0
    for _, change in moments:
        running += change
        most = max(most, running)
    return most


@pytest.mark.e2e
@pytest.mark.long_running
@needs_contract_token
def test_a_campaign_runs_its_jobs_side_by_side(monkeypatch, tmp_path):
    repo_root = Path(__file__).resolve().parents[4]
    monkeypatch.setenv("UBUNTU_PRO_CLIENT_REPO", str(repo_root))
    monkeypatch.setenv("PRO_E2E_STATE_DIR", str(tmp_path / "state"))

    store = JsonlCampaignStore(tmp_path / "state" / "campaigns")
    # The test's own state directory, so max jobs is this test's.
    service = create_service()
    service.set_config("max_jobs.lxd", str(LANES))
    campaigns = campaigns_over(service, store)
    created = campaigns.create_campaign(
        campaign_id=CAMPAIGN_ID,
        repo_root=repo_root,
        releases=RELEASES,
        machine_types=["lxd-container"],
        features=[FEATURE],
        scenarios=[SCENARIO],
        max_jobs={Pool.LXD: LANES},
    )
    assert created.total_units == len(RELEASES)

    campaigns.run(campaign_id=CAMPAIGN_ID)
    _wait_for(
        lambda: state_of(store.read_records(CAMPAIGN_ID))
        == CampaignState.COMPLETE,
        CAMPAIGN_TIMEOUT_SECONDS,
        "the campaign to complete",
        meanwhile=campaigns.reconcile,
    )

    records = store.read_records(CAMPAIGN_ID)
    statuses = reduce_units(records)
    states = {s.unit.release: s.state for s in statuses}
    assert states == {release: UnitState.PASSED for release in RELEASES}

    # Each unit was attempted exactly once, and that attempt finished.
    for status in statuses:
        assert len(status.attempts) == 1, status
        attempt = status.attempts[0]
        assert not attempt.in_flight
        assert attempt.outcome == status.state

    # The jobs really ran side by side, by their own clocks.
    spans = []
    for status in statuses:
        row = service.job_status(status.job_id, full=True)
        assert row.campaign_id == CAMPAIGN_ID
        spans.append((row.started_at, row.finished_at))
    assert _most_at_once(spans) == LANES, spans

    # Every recorded job left artifacts behind to inspect.
    for status in statuses:
        job_dir = tmp_path / "state" / "jobs" / status.job_id
        for name in ("job.json", "result.json", "report.json", "stdout.log"):
            assert (job_dir / name).is_file(), job_dir / name

    # The stream a watching agent would have seen, from real jobs.
    stream = derive_feed(CAMPAIGN_ID, records)
    kinds = [event.kind for event in stream]
    assert kinds[0] == "campaign.created"
    assert kinds[-1] == "campaign.complete"
    assert kinds.count("job.started") == len(RELEASES)
    assert sum(1 for kind in kinds if kind.startswith("unit.")) == len(
        RELEASES
    )
    # seq is dense and monotonic, so a cursor cannot skip anything.
    assert [event.seq for event in stream] == list(range(1, len(stream) + 1))


KILL_CAMPAIGN_ID = "e2e-pause-with-kill"


@pytest.mark.e2e
@pytest.mark.long_running
@needs_contract_token
def test_pause_with_kill_stops_a_real_job_and_run_redoes_it(
    monkeypatch, tmp_path
):
    repo_root = Path(__file__).resolve().parents[4]
    monkeypatch.setenv("UBUNTU_PRO_CLIENT_REPO", str(repo_root))
    monkeypatch.setenv("PRO_E2E_STATE_DIR", str(tmp_path / "state"))

    store = JsonlCampaignStore(tmp_path / "state" / "campaigns")
    service = create_service()
    campaigns = campaigns_over(service, store)
    campaigns.create_campaign(
        campaign_id=KILL_CAMPAIGN_ID,
        repo_root=repo_root,
        releases=[RELEASES[0]],
        machine_types=["lxd-container"],
        features=[FEATURE],
        scenarios=[SCENARIO],
        max_jobs={Pool.LXD: 1},
    )

    def unit():
        (status,) = reduce_units(store.read_records(KILL_CAMPAIGN_ID))
        return status

    def complete():
        records = store.read_records(KILL_CAMPAIGN_ID)
        return state_of(records) == CampaignState.COMPLETE

    try:
        campaigns.run(campaign_id=KILL_CAMPAIGN_ID)
        assert unit().state == UnitState.IN_FLIGHT
        killed_job = unit().job_id

        paused = campaigns.pause(campaign_id=KILL_CAMPAIGN_ID, kill=True)

        assert paused.state == CampaignState.PAUSED
        assert paused.not_killed == []
        assert unit().attempts[-1].interrupted
        # The job's process group really went away.
        _wait_for(
            lambda: service.job_status(killed_job).state == "interrupted",
            CAMPAIGN_TIMEOUT_SECONDS,
            "the killed job to exit",
        )

        campaigns.run(campaign_id=KILL_CAMPAIGN_ID)
        _wait_for(
            complete,
            CAMPAIGN_TIMEOUT_SECONDS,
            "the campaign to end",
            meanwhile=campaigns.reconcile,
        )
    finally:
        # A job that outlives the test holds a lane.
        for status in reduce_units(store.read_records(KILL_CAMPAIGN_ID)):
            if status.in_flight and status.job_id:
                service.kill_job(status.job_id)

    final = unit()
    assert [a.interrupted for a in final.attempts] == [True, False]
    assert final.attempts[0].job_id == killed_job
    assert final.state == UnitState.PASSED

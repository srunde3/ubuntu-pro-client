import pytest

from pro_e2e.campaign.adapters import JsonlCampaignStore
from pro_e2e.campaign.domain.records import (
    CampaignError,
    Cause,
    Failure,
    Filters,
    FinishedRecord,
    Intent,
    IntentRecord,
    RepoState,
    Scope,
    StartedRecord,
    Unit,
)
from pro_e2e.campaign.domain.redaction import SecretMarker
from pro_e2e.campaign.service import CampaignService
from pro_e2e.jobs.domain.pools import Pool
from tests.conftest import FakeBundleWriter, FakeFeatureReader, FakeJobFiles

AT = "2026-09-12T12:00:00Z"
REPO = RepoState(root="/repo", commit="abc123", branch="main", dirty=False)

UNITS = [
    Unit("features/a.feature", "A", "jammy", "lxd-container"),
    Unit("features/a.feature", "A", "noble", "lxd-vm"),
    Unit("features/b.feature", "B", "jammy", "lxd-container"),
]


@pytest.fixture
def features():
    return FakeFeatureReader(UNITS)


@pytest.fixture
def service(tmp_path, features):
    return CampaignService(
        store=JsonlCampaignStore(tmp_path / "campaigns"),
        features=features,
        now=lambda: AT,
        repo_state=lambda root: REPO,
        errors_command=ERRORS_COMMAND,
        max_jobs_ceiling={Pool.LXD: 8, Pool.CLOUD: 2, Pool.WSL: 1},
    )


MIXED_UNITS = [
    *UNITS,
    Unit("features/c.feature", "C", "jammy", "aws.generic"),
    Unit("features/d.feature", "D", "noble", "wsl"),
]


def _service_over(
    tmp_path,
    units,
    ceiling={Pool.LXD: 8, Pool.CLOUD: 2, Pool.WSL: 1},
):
    return CampaignService(
        store=JsonlCampaignStore(tmp_path / "campaigns"),
        features=FakeFeatureReader(units),
        now=lambda: AT,
        repo_state=lambda root: REPO,
        errors_command=ERRORS_COMMAND,
        max_jobs_ceiling=ceiling,
    )


@pytest.fixture
def store(tmp_path):
    return JsonlCampaignStore(tmp_path / "campaigns")


def create(service, **overrides):
    fields = {"campaign_id": "1234567", "repo_root": "/repo"}
    fields.update(overrides)
    return service.create_campaign(**fields)


def ran(store):
    """Set intent to run, as the runner does before any attempt."""
    store.append("1234567", [IntentRecord(Intent.RUN, Cause.RUN, AT)])


class TestCreateCampaign:
    def test_it_plans_every_matching_unit(self, service):
        result = create(service)

        assert result.campaign.total_units == 3
        assert result.summary.counts.unattempted == 3
        assert result.summary.counts.passed == 0
        assert result.summary.state == "created"

    def test_it_records_how_the_campaign_was_built(self, service):
        result = create(
            service,
            install_from="proposed",
            max_jobs={Pool.LXD: 8},
            releases=["jammy"],
        )

        assert result.campaign.campaign_id == "1234567"
        assert result.campaign.created_at == AT
        assert result.campaign.install_from == "proposed"
        assert result.campaign.max_jobs == {"lxd": 8}
        assert result.campaign.repo.commit == "abc123"
        assert result.campaign.scope.release == ["jammy"]

    def test_filters_narrow_the_plan(self, service):
        result = create(service, releases=["jammy"])

        assert result.campaign.total_units == 2

    def test_it_passes_every_filter_through(self, service, features):
        create(
            service,
            releases=["jammy"],
            machine_types=["lxd-container"],
            features=["features/a.feature"],
            scenarios=["A"],
        )

        assert features.seen_scope == Scope(
            feature=("features/a.feature",),
            scenario=("A",),
            release=("jammy",),
            machine_type=("lxd-container",),
        )

    def test_it_starts_nothing(self, service, store):
        create(service)

        kinds = [
            type(record).__name__ for record in store.read_records("1234567")
        ]

        assert "AttemptRecord" not in kinds

    def test_a_scope_matching_nothing_is_rejected(self, service):
        with pytest.raises(CampaignError) as error:
            create(service, releases=["focal"])

        assert "no test units matched" in str(error.value)

    def test_an_unusable_campaign_id_is_rejected(self, service):
        with pytest.raises(CampaignError) as error:
            create(service, campaign_id="../escape")

        assert "campaign id" in str(error.value)

    def test_an_empty_campaign_id_is_rejected(self, service):
        with pytest.raises(CampaignError):
            create(service, campaign_id="")

    def test_an_unknown_install_source_is_rejected(self, service):
        with pytest.raises(CampaignError) as error:
            create(service, install_from="nightly")

        assert "install source" in str(error.value)

    def test_more_max_jobs_than_the_checkout_allows_is_rejected(self, service):
        with pytest.raises(CampaignError) as error:
            create(service, max_jobs={Pool.LXD: 9})

        assert "max_jobs.lxd of 8" in str(error.value)

    def test_the_server_limit_itself_is_allowed(self, service):
        result = create(service, max_jobs={Pool.LXD: 8})

        assert result.campaign.max_jobs == {"lxd": 8}

    def test_a_pool_left_out_gets_one_lane(self, service):
        assert create(service).campaign.max_jobs == {"lxd": 1}

    def test_lanes_are_kept_for_each_pool_in_scope(self, tmp_path):
        service = _service_over(tmp_path, MIXED_UNITS)

        result = create(service, max_jobs={Pool.LXD: 6, Pool.CLOUD: 2})

        assert result.campaign.max_jobs == {"lxd": 6, "cloud": 2, "wsl": 1}

    def test_zero_lanes_is_rejected(self, service):
        with pytest.raises(CampaignError, match="lxd max jobs must be"):
            create(service, max_jobs={Pool.LXD: 0})

    def test_lanes_for_a_pool_out_of_scope_are_rejected(self, service):
        with pytest.raises(CampaignError, match="no unit in scope"):
            create(service, max_jobs={Pool.WSL: 1})

    def test_more_than_one_wsl_lane_is_rejected(self, tmp_path):
        service = _service_over(tmp_path, MIXED_UNITS)

        with pytest.raises(CampaignError, match="wsl max jobs may not exceed"):
            create(service, max_jobs={Pool.WSL: 2})

    def test_a_pool_the_checkout_disabled_is_rejected(self, tmp_path):
        service = _service_over(
            tmp_path, MIXED_UNITS, ceiling={Pool.LXD: 8, Pool.WSL: 1}
        )

        with pytest.raises(CampaignError, match="cloud pool is disabled"):
            create(service)

    def test_without_a_ceiling_any_lane_count_is_allowed(self, tmp_path):
        service = _service_over(tmp_path, UNITS, ceiling=None)

        result = create(service, max_jobs={Pool.LXD: 64})

        assert result.campaign.max_jobs == {"lxd": 64}


class TestListUnits:
    def test_every_selected_unit_with_its_state(self, service, store):
        create(service)
        store.append(
            "1234567",
            [
                FinishedRecord(
                    unit=UNITS[0], job_id="job1", outcome="failed", at=AT
                )
            ],
        )

        listed = service.list_units(campaign_id="1234567")

        assert [(u.release, u.state, u.job_id) for u in listed.units] == [
            ("jammy", "failed", "job1"),
            ("noble", "unattempted", None),
            ("jammy", "unattempted", None),
        ]
        assert not listed.truncated

    def test_the_list_is_capped_and_says_so(self, service):
        create(service)

        listed = service.list_units(campaign_id="1234567", limit=2)

        assert len(listed.units) == 2
        assert listed.truncated

    def test_an_oversized_limit_is_clamped(self, service):
        create(service)

        assert service.list_units(
            campaign_id="1234567", limit=10_000
        ).limit_clamped

    def test_a_non_positive_limit_is_rejected(self, service):
        create(service)

        with pytest.raises(CampaignError):
            service.list_units(campaign_id="1234567", limit=0)


class TestListCampaigns:
    def test_it_summarises_each_stored_campaign(self, service):
        create(service, campaign_id="111")
        create(service, campaign_id="222", releases=["jammy"])

        result = service.list_campaigns()

        assert [c.campaign_id for c in result.campaigns] == ["111", "222"]
        assert [c.total_units for c in result.campaigns] == [3, 2]
        assert [c.state for c in result.campaigns] == ["created"] * 2
        # A row says how wide the scope is, not what is in it.
        assert [c.scope_size.releases for c in result.campaigns] == [0, 1]
        assert not hasattr(result.campaigns[0], "scope")

    def test_it_reports_where_campaigns_live(self, service, store):
        create(service)

        assert result_dir(service) == str(store.root)

    def test_no_campaigns_is_an_empty_list(self, service):
        assert service.list_campaigns().campaigns == []


def result_dir(service):
    return service.list_campaigns().campaign_dir


class TestCampaignStatus:
    def test_a_fresh_campaign_is_all_unattempted(self, service):
        create(service)

        status = service.campaign_status(campaign_id="1234567")

        assert status.summary.counts.unattempted == 3
        assert status.in_flight == []
        assert status.problems == []

    def test_status_never_lists_individual_units(self, service):
        create(service)

        status = service.campaign_status(campaign_id="1234567")

        assert not hasattr(status, "units")

    def test_in_flight_and_problem_units_are_always_reported(
        self, service, store
    ):
        create(service)
        ran(store)
        store.append(
            "1234567",
            [
                StartedRecord(
                    unit=UNITS[0],
                    job_id="job1",
                    install_from="proposed",
                    at=AT,
                ),
                FinishedRecord(
                    unit=UNITS[1], job_id="job2", outcome="failed", at=AT
                ),
            ],
        )

        status = service.campaign_status(campaign_id="1234567")

        assert [u.job_id for u in status.in_flight] == ["job1"]
        assert [u.job_id for u in status.problems] == ["job2"]
        assert status.summary.counts.in_flight == 1
        assert status.summary.counts.failed == 1
        assert status.summary.counts.unattempted == 1
        assert status.summary.state == "running"
        assert status.summary.progress == "open"
        assert status.problem_scenarios is None

    def test_it_counts_busy_lanes_in_each_pool(self, tmp_path, store):
        service = _service_over(tmp_path, MIXED_UNITS)
        create(service)
        ran(store)
        store.append(
            "1234567",
            [
                StartedRecord(
                    unit=MIXED_UNITS[-1],
                    job_id="job1",
                    install_from="proposed",
                    at=AT,
                ),
            ],
        )

        status = service.campaign_status(campaign_id="1234567")

        assert status.in_flight_by_pool == {"lxd": 0, "cloud": 0, "wsl": 1}

    def test_problems_can_be_grouped_by_scenario(self, service, store):
        create(service)
        ran(store)
        store.append(
            "1234567",
            [
                FinishedRecord(
                    unit=UNITS[0], job_id="job1", outcome="failed", at=AT
                ),
                FinishedRecord(
                    unit=UNITS[1], job_id="job2", outcome="error", at=AT
                ),
                FinishedRecord(
                    unit=UNITS[2], job_id="job3", outcome="passed", at=AT
                ),
            ],
        )

        status = service.campaign_status(
            campaign_id="1234567", group_by="scenario"
        )

        assert status.problems is None
        (row,) = status.problem_scenarios or []
        assert (row.feature, row.scenario) == ("features/a.feature", "A")
        # Units are the catalog's own combos, plus where to look.
        assert [u.model_dump() for u in row.failed] == [
            {
                "release": "jammy",
                "machine_type": "lxd-container",
                "job_id": "job1",
                "attempt_count": 1,
            }
        ]
        assert [(u.release, u.machine_type) for u in row.error] == [
            ("noble", "lxd-vm")
        ]
        assert row.skipped == []

    def test_problems_are_capped_but_counted(self, service, store):
        create(service)
        ran(store)
        store.append(
            "1234567",
            [
                FinishedRecord(
                    unit=unit, job_id="job%d" % i, outcome="failed", at=AT
                )
                for i, unit in enumerate(UNITS)
            ],
        )

        status = service.campaign_status(
            campaign_id="1234567", problems_limit=2
        )
        grouped = service.campaign_status(
            campaign_id="1234567", problems_limit=1, group_by="scenario"
        )

        assert len(status.problems or []) == 2
        assert status.problems_total == 3
        # Grouped, the cap is on scenario rows; the total is still units.
        assert len(grouped.problem_scenarios or []) == 1
        assert grouped.problems_total == 3

    def test_an_unknown_grouping_is_rejected(self, service):
        create(service)

        with pytest.raises(CampaignError, match="group_by"):
            service.campaign_status(campaign_id="1234567", group_by="feature")

    def test_filters_narrow_the_counts(self, service):
        create(service)

        status = service.campaign_status(
            campaign_id="1234567", filters=Filters(release=("noble",))
        )

        assert status.summary.counts.unattempted == 1

    @pytest.mark.parametrize(
        "query", ["campaign_status", "list_units", "unit_history"]
    )
    def test_a_release_outside_the_campaign_is_refused(self, service, query):
        # noble is in the catalog, but not in this campaign.
        create(service, releases=["jammy"])

        with pytest.raises(CampaignError):
            getattr(service, query)(
                campaign_id="1234567", filters=Filters(release=("noble",))
            )

    def test_a_state_filter_selects_units(self, service, store):
        create(service)
        store.append(
            "1234567",
            [
                FinishedRecord(
                    unit=UNITS[0], job_id="job1", outcome="passed", at=AT
                )
            ],
        )

        listed = service.list_units(
            campaign_id="1234567", filters=Filters(state=("passed",))
        )

        assert [u.state for u in listed.units] == ["passed"]

    def test_it_reports_the_stored_header(self, service):
        create(service, install_from="proposed", max_jobs={Pool.LXD: 4})

        status = service.campaign_status(campaign_id="1234567")

        assert status.campaign.install_from == "proposed"
        assert status.campaign.max_jobs == {"lxd": 4}
        assert status.campaign.created_at == AT


class TestUnitHistory:
    def test_every_attempt_is_listed_oldest_first(self, service, store):
        create(service)
        ran(store)
        finish(store, UNITS[0], "job1", "failed")
        finish(store, UNITS[0], "job2", "passed")

        result = service.unit_history(
            campaign_id="1234567", filters=Filters(release=("jammy",))
        )
        attempts = result.units[0].attempts

        # Two tries, so two attempts.
        assert [(a.outcome, a.job_id) for a in attempts] == [
            ("failed", "job1"),
            ("passed", "job2"),
        ]
        assert all(a.install_from == "proposed" for a in attempts)

    def test_units_without_attempts_are_still_listed(self, service):
        create(service)

        result = service.unit_history(campaign_id="1234567")

        assert len(result.units) == 3
        assert result.units[0].attempts == []

    def test_the_list_is_capped_and_says_so(self, service):
        create(service)

        result = service.unit_history(campaign_id="1234567", limit=2)

        assert len(result.units) == 2
        assert result.truncated

    def test_an_oversized_limit_is_clamped(self, service):
        create(service)

        result = service.unit_history(campaign_id="1234567", limit=10_000)

        assert result.limit_clamped


# How this test's reader sees a job's errors.
ERRORS_COMMAND = "show-errors"

# Any lengths: a message, and a shorter cut of it.
WHOLE = 50
SHORT = 5


class TestAwaitEvents:
    def test_failure_messages_can_be_shortened_on_read(self, service, store):
        create(service)
        ran(store)
        store.append(
            "1234567",
            [
                StartedRecord(
                    unit=UNITS[0], job_id="job1", install_from="local", at=AT
                ),
                FinishedRecord(
                    unit=UNITS[0],
                    job_id="job1",
                    outcome="failed",
                    at=AT,
                    failures=(
                        Failure(
                            instance="features/a.feature:9",
                            step="s",
                            status="failed",
                            message="x" * WHOLE,
                            truncated=False,
                            traceback="",
                        ),
                    ),
                ),
            ],
        )

        short = service.await_events(
            campaign_id="1234567", kinds=["unit.failed"], failure_chars=SHORT
        )
        whole = service.await_events(
            campaign_id="1234567", kinds=["unit.failed"]
        )

        (cut,) = short.events[0].data["failures"]
        (kept,) = whole.events[0].data["failures"]
        assert (cut["message"], cut["truncated"]) == (
            "x" * SHORT
            + "… [truncated: {} job1 shows the rest]".format(ERRORS_COMMAND),
            True,
        )
        assert (kept["message"], kept["truncated"]) == ("x" * WHOLE, False)

    def test_creating_a_campaign_announces_it(self, service):
        create(service, install_from="proposed", max_jobs={Pool.LXD: 4})

        result = service.await_events(campaign_id="1234567")

        assert [e.kind for e in result.events] == ["campaign.created"]
        assert result.events[0].data["total_units"] == 3
        assert result.events[0].data["install_from"] == "proposed"
        assert result.events[0].data["max_jobs"] == {"lxd": 4}

    def test_the_cursor_advances_past_what_was_read(self, service):
        create(service)

        first = service.await_events(campaign_id="1234567")
        again = service.await_events(
            campaign_id="1234567", since_seq=first.next_seq
        )

        assert first.next_seq == 1
        assert again.events == []
        assert again.next_seq == 1

    def test_it_always_reports_where_the_campaign_stands(self, service):
        create(service)

        # Read past everything, so the batch is empty on purpose.
        result = service.await_events(campaign_id="1234567", since_seq=99)

        assert result.events == []
        assert result.timed_out
        assert result.counts.unattempted == 3
        assert result.state == "created"
        assert result.intent == "never_run"
        assert result.progress == "untouched"
        assert result.in_flight == 0

    def test_a_filter_selects_kinds(self, service):
        create(service)

        result = service.await_events(campaign_id="1234567", kinds=["unit.*"])

        assert result.events == []
        assert result.latest_seq == 1

    def test_an_unknown_kind_is_rejected(self, service):
        create(service)

        with pytest.raises(CampaignError):
            service.await_events(campaign_id="1234567", kinds=["nope.*"])

    def test_a_non_positive_limit_is_rejected(self, service):
        create(service)

        with pytest.raises(CampaignError):
            service.await_events(campaign_id="1234567", limit=0)


def finish(store, unit, job_id, outcome):
    store.append(
        "1234567",
        [
            StartedRecord(
                unit=unit, job_id=job_id, install_from="proposed", at=AT
            ),
            FinishedRecord(unit=unit, job_id=job_id, outcome=outcome, at=AT),
        ],
    )


@pytest.fixture
def completed(service, store):
    """A campaign that ran, retried one unit, and finished."""
    create(service, install_from="proposed")
    ran(store)
    finish(store, UNITS[0], "a1", "failed")
    finish(store, UNITS[0], "a2", "passed")
    finish(store, UNITS[1], "n1", "passed")
    finish(store, UNITS[2], "b1", "error")
    return "1234567"


TOKEN = "C1token"


def export(service, tmp_path, jobs=None, writer=None, secrets=None):
    writer = writer or FakeBundleWriter()
    response = service.export_campaign(
        campaign_id="1234567",
        output=tmp_path / "out.tar.gz",
        jobs=jobs or FakeJobFiles(tmp_path),
        writer=writer,
        secrets=secrets or {},
    )
    return response, writer


class TestExportCampaign:
    def test_only_a_complete_campaign_exports(self, service, store, tmp_path):
        create(service)
        ran(store)
        finish(store, UNITS[0], "a1", "passed")

        with pytest.raises(CampaignError, match="is running .* 2 queueable"):
            export(service, tmp_path)

    def test_a_refused_export_names_the_jobs_in_flight(
        self, service, store, tmp_path
    ):
        create(service)
        store.append("1234567", [IntentRecord(Intent.HOLD, Cause.PAUSE, AT)])
        store.append(
            "1234567",
            [
                StartedRecord(
                    unit=UNITS[0], job_id="a1", install_from="local", at=AT
                )
            ],
        )

        with pytest.raises(CampaignError, match="is pausing .*jobs a1"):
            export(service, tmp_path)

    def test_bundles_every_attempt_and_the_raw_records(
        self, service, completed, tmp_path
    ):
        response, writer = export(service, tmp_path)

        assert writer.top == "1234567"
        assert response.jobs == 4
        for job_id in ("a1", "a2", "n1", "b1"):
            for name in (
                "job.json",
                "result.json",
                "report.json",
                "stdout.log",
            ):
                assert "jobs/{}/{}".format(job_id, name) in writer.entries
        assert "audit/campaign.json" in writer.entries
        assert "audit/records.jsonl" in writer.entries
        for name in ("SUMMARY.md", "export.json", "units.csv"):
            assert writer.entries[name].data

    def test_secrets_become_the_writer_markers(
        self, service, completed, tmp_path
    ):
        _, writer = export(
            service, tmp_path, secrets={"contract_token": TOKEN}
        )

        assert writer.markers == (
            SecretMarker(b"C1token", b"<REDACTED:contract_token>"),
        )

    def test_summary_shows_each_unit_once_in_its_final_state(
        self, service, completed, tmp_path
    ):
        response, writer = export(service, tmp_path)
        summary = writer.entries["SUMMARY.md"].data.decode()

        assert response.counts.passed == 2
        assert response.counts.error == 1
        assert "## Passed (2)" in summary
        assert "## Not passed (1)" in summary
        assert "a1" not in summary
        assert "(error, job b1)" in summary

    def test_missing_job_files_are_reported(
        self, service, completed, tmp_path
    ):
        jobs = FakeJobFiles(tmp_path, without=[("b1", "report.json")])

        response, writer = export(service, tmp_path, jobs=jobs)

        assert response.missing_files == ["jobs/b1/report.json"]
        assert "jobs/b1/report.json" not in writer.entries
        summary = writer.entries["SUMMARY.md"].data.decode()
        assert "(error, job b1, files missing)" in summary

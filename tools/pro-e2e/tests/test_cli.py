import io
import json
import os
import tarfile

import pytest

from pro_e2e import cli
from pro_e2e.behave.suite import ReaderError
from pro_e2e.campaign.adapters import CampaignDirStore
from pro_e2e.campaign.domain.records import (
    Cause,
    FinishedRecord,
    Intent,
    IntentRecord,
    StartedRecord,
    Unit,
)
from pro_e2e.jobs.adapters import FileConfigStore, LocalJobResultStore
from pro_e2e.jobs.domain.config import CheckoutConfig
from pro_e2e.jobs.domain.results import killed_result
from pro_e2e.jobs.messages import JobRequest
from tests.conftest import repo_reader

pytestmark = pytest.mark.integration

UNIT_A_JAMMY = ["features/a.feature", "A", "jammy", "lxd-container"]
UNIT_A_NOBLE = ["features/a.feature", "A", "noble", "lxd-vm"]
UNIT_B_JAMMY = ["features/b.feature", "B", "jammy", "lxd-container"]
AT = "2026-10-06T00:00:00Z"
TOKEN = "C1token"
JOB_ID = "job-under-test"
# Why a campaign whose records hold a JSON list cannot be read.
UNREADABLE_RECORDS = "records line 1: each record must be a JSON object"

FEATURE_A = """Feature: A feature

  Scenario Outline: A
    Given a `<release>` `<machine_type>` machine
    Then I verify that `esm-infra` is enabled

    Examples: ubuntu release
      | release | machine_type  |
      | jammy   | lxd-container |
      | noble   | lxd-vm        |
"""

FEATURE_B = """Feature: B feature

  Scenario Outline: B
    Given a `<release>` `<machine_type>` machine
    Then I verify that `esm-apps` is enabled

    Examples: ubuntu release
      | release | machine_type  |
      | jammy   | lxd-container |
"""


def main(argv):
    """The CLI, reading feature files with the repository's suite reader,
    whichever checkout a test builds."""
    return cli.main(argv, load_reader=lambda checkout: repo_reader())


def attempt(unit, outcome, job_id):
    """One completed try: its start and its finish."""
    tried = Unit(*unit)
    return [
        StartedRecord(
            unit=tried, job_id=job_id, install_from="proposed", at=AT
        ),
        FinishedRecord(unit=tried, job_id=job_id, outcome=outcome, at=AT),
    ]


def record(campaign_file, attempts):
    """Write attempts as a runner does: intent run, then each try."""
    CampaignDirStore(campaign_file).append(
        campaign_file.name,
        [
            IntentRecord(Intent.RUN, Cause.RUN, AT),
            *(item for tried in attempts for item in tried),
        ],
    )


def unit_of(reported):
    return [
        reported["feature"],
        reported["scenario"],
        reported["release"],
        reported["machine_type"],
    ]


@pytest.fixture
def campaign_file(tmp_path):
    return tmp_path / "records"


@pytest.fixture
def repo(tmp_path):
    features = tmp_path / "features"
    features.mkdir()
    (features / "a.feature").write_text(FEATURE_A)
    (features / "b.feature").write_text(FEATURE_B)
    (tmp_path / "tox.ini").write_text("[tox]\n")
    return tmp_path


@pytest.fixture
def run(tmp_path, campaign_file, repo, capsys):
    def _run(args, payload=None, expect=0):
        if payload is not None:
            source = tmp_path / "input.json"
            source.write_text(json.dumps(payload))
            args = [*args, "--input", str(source)]
        if args[1] == "create":
            args = [*args, "--repo-root", str(repo)]
        if "--campaign-id" not in args:
            args = [*args, "--campaign", str(campaign_file)]
        code = main(args)
        captured = capsys.readouterr()
        assert code == expect, captured.err
        return json.loads(captured.out) if code == 0 else captured.err

    return _run


@pytest.fixture
def planned(run):
    return run(["campaign", "create"])


class TestInit:
    def test_campaign_covers_every_discovered_unit(self, planned, run):
        assert planned["counts"]["unattempted"] == 3
        assert planned["total_units"] == 3
        history = run(["campaign", "history"])
        assert [unit_of(unit) for unit in history["units"]] == [
            UNIT_A_JAMMY,
            UNIT_A_NOBLE,
            UNIT_B_JAMMY,
        ]

    def test_filters_define_the_campaign(self, run):
        result = run(["campaign", "create", "--machine-type", "lxd-vm"])

        assert result["counts"]["unattempted"] == 1
        history = run(["campaign", "history"])
        assert [unit_of(unit) for unit in history["units"]] == [UNIT_A_NOBLE]

    def test_max_jobs_are_set_per_pool(self, run, repo, capsys):
        # Within the checkout's own max jobs, which create checks.
        main(["config", "--repo-root", str(repo), "set", "max_jobs.lxd", "4"])
        capsys.readouterr()

        result = run(["campaign", "create", "--max-lxd-jobs", "4"])

        assert result["max_jobs"] == {"lxd": 4}

    def test_max_jobs_for_a_pool_out_of_scope_are_rejected(self, run):
        error = run(["campaign", "create", "--max-wsl-jobs", "1"], expect=2)

        assert "no unit in scope" in error

    def test_initialising_twice_is_rejected(self, planned, run):
        error = run(["campaign", "create"], expect=2)

        assert "already holds a campaign" in error

    def test_unknown_filter_value_is_rejected(self, run):
        error = run(["campaign", "create", "--release", "bogus"], expect=2)

        assert "unknown release: bogus" in error

    def test_full_campaign_needs_no_filters(self, run):
        result = run(["campaign", "create"])

        assert result["counts"]["unattempted"] == 3
        assert result["scope_size"] == {
            "features": 0,
            "scenarios": 0,
            "releases": 0,
            "machine_types": 0,
        }

    def test_campaign_header_records_how_it_was_built(self, run, repo):
        run(["campaign", "create", "--release", "jammy"])

        campaign = run(["campaign", "status", "--full"])

        assert campaign["campaign_id"] == "records"
        assert campaign["scope"]["releases"] == ["jammy"]
        assert campaign["repo"]["root"] == str(repo)
        assert campaign["created_at"].endswith("Z")


class TestUnits:
    def test_lists_every_unit_with_its_state(
        self, planned, run, campaign_file
    ):
        record(campaign_file, [attempt(UNIT_A_JAMMY, "failed", "job-1")])

        result = run(["campaign", "units"])

        assert [(unit_of(u), u["state"]) for u in result["units"]] == [
            (UNIT_A_JAMMY, "failed"),
            (UNIT_A_NOBLE, "unattempted"),
            (UNIT_B_JAMMY, "unattempted"),
        ]
        assert result["truncated"] is False

    def test_filters_and_limit_apply(self, planned, run):
        result = run(
            ["campaign", "units", "--release", "jammy", "--limit", "1"]
        )

        assert [unit_of(u) for u in result["units"]] == [UNIT_A_JAMMY]
        assert result["truncated"] is True

    def test_csv_is_one_row_per_unit(
        self, planned, run, capsys, campaign_file
    ):
        record(campaign_file, [attempt(UNIT_A_JAMMY, "failed", "job-1")])

        code = main(
            [
                "campaign",
                "units",
                "--campaign",
                str(campaign_file),
                "--format",
                "csv",
            ]
        )
        out = capsys.readouterr().out.splitlines()

        assert code == 0
        assert out[0] == (
            "feature,scenario,release,machine_type,state,job_id,attempt_count"
        )
        assert (
            out[1] == "features/a.feature,A,jammy,lxd-container,failed,job-1,1"
        )
        assert out[2] == "features/a.feature,A,noble,lxd-vm,unattempted,,0"
        assert len(out) == 4

    def test_csv_warns_when_cut_by_the_limit(
        self, planned, capsys, campaign_file
    ):
        main(
            [
                "campaign",
                "units",
                "--campaign",
                str(campaign_file),
                "--format",
                "csv",
                "--limit",
                "1",
            ]
        )
        captured = capsys.readouterr()

        assert len(captured.out.splitlines()) == 2
        assert "--limit 1" in captured.err

    def test_history_csv_is_one_row_per_attempt(
        self, planned, run, capsys, campaign_file
    ):
        record(
            campaign_file,
            [
                attempt(UNIT_A_JAMMY, "failed", "job-1"),
                attempt(UNIT_A_JAMMY, "passed", "job-2"),
            ],
        )

        main(
            [
                "campaign",
                "history",
                "--campaign",
                str(campaign_file),
                "--format",
                "csv",
                "--feature",
                "features/a.feature",
            ]
        )
        out = capsys.readouterr().out.splitlines()

        assert out[0].startswith(
            "feature,scenario,release,machine_type,state,"
        )
        assert out[0].endswith(
            "attempt,job_id,install_from,started_at,outcome,finished_at,"
            "interrupted"
        )
        # Two attempts at A/jammy, then A/noble with none.
        assert [row.split(",")[5:7] for row in out[1:]] == [
            ["1", "job-1"],
            ["2", "job-2"],
            ["", ""],
        ]


class TestAddressing:
    """A campaign is named the way the server names it, or by its file."""

    @pytest.fixture(autouse=True)
    def default_state_dir(self, monkeypatch):
        """These tests are about the state directory a checkout has when
        nothing overrides it."""
        monkeypatch.delenv("PRO_E2E_STATE_DIR")

    def test_an_id_resolves_to_the_servers_file(self, run, repo):
        created = run(["campaign", "create", "--campaign-id", "1234567"])
        status = run(
            [
                "campaign",
                "status",
                "--campaign-id",
                "1234567",
                "--repo-root",
                str(repo),
            ]
        )

        expected = repo / ".pro-e2e" / "campaigns" / "1234567"
        assert (expected / "campaign.json").is_file()
        assert created["campaign_id"] == "1234567"
        assert status["campaign_id"] == "1234567"

    def test_repo_root_falls_back_to_the_environment(
        self, run, repo, monkeypatch
    ):
        monkeypatch.setenv("UBUNTU_PRO_CLIENT_REPO", str(repo))

        # create's run() adds --repo-root; status must find the same file
        # from the environment alone.
        run(["campaign", "create", "--campaign-id", "1234567"])
        status = main(["campaign", "status", "--campaign-id", "1234567"])

        assert status == 0

    def test_without_either_is_an_error(self, capsys):
        with pytest.raises(SystemExit) as exit:
            main(["campaign", "status"])

        assert exit.value.code == 2
        assert "--campaign-id" in capsys.readouterr().err

    def test_both_is_an_error(self, campaign_file, capsys):
        with pytest.raises(SystemExit) as exit:
            main(
                [
                    "campaign",
                    "status",
                    "--campaign-id",
                    "1234567",
                    "--campaign",
                    str(campaign_file),
                ]
            )

        assert exit.value.code == 2
        assert "not allowed with" in capsys.readouterr().err

    def test_a_directory_names_its_own_id(self, planned, run, campaign_file):
        result = run(["campaign", "status"])

        assert result["campaign_id"] == campaign_file.name

    def test_missing_repo_root_is_a_clear_error(
        self, monkeypatch, capsys, tmp_path_factory
    ):
        monkeypatch.delenv("UBUNTU_PRO_CLIENT_REPO", raising=False)
        # In no checkout, so none is found either.
        monkeypatch.chdir(tmp_path_factory.mktemp("outside"))

        code = main(["campaign", "status", "--campaign-id", "1234567"])

        assert code == 2
        assert "UBUNTU_PRO_CLIENT_REPO" in capsys.readouterr().err

    def test_the_header_is_in_the_campaign_record(
        self, planned, campaign_file
    ):
        record = json.loads((campaign_file / "campaign.json").read_text())

        assert record["campaign"]["type"] == "campaign"

    def test_full_status_reports_the_campaign_s_scope(self, planned, run):
        result = run(["campaign", "status", "--full"])

        assert result["scope"]["releases"] == []


class TestQueries:
    def test_status_filters_narrow_units_and_counts(self, planned, run):
        result = run(["campaign", "status", "--machine-type", "lxd-vm"])

        assert result["counts"]["unattempted"] == 1
        assert result["in_flight_units"] == []
        assert result["problem_scenarios"] == []

    def test_a_release_outside_the_campaign_is_refused(self, run):
        run(["campaign", "create", "--release", "jammy"])

        error = run(["campaign", "status", "--release", "noble"], expect=2)

        assert "unknown release in this campaign: noble" in error
        assert "known values: jammy" in error

    def test_status_reports_problems(self, planned, run, campaign_file):
        record(
            campaign_file,
            [
                attempt(UNIT_A_JAMMY, "failed", "job-1"),
                attempt(UNIT_A_NOBLE, "skipped", "job-2"),
            ],
        )

        result = run(["campaign", "status", "--group-by", "unit"])

        assert result["counts"]["failed"] == 1
        assert result["counts"]["skipped"] == 1
        assert result["in_flight_units"] == []
        assert {u["job_id"] for u in result["problems"]} == {"job-1", "job-2"}
        assert {u["state"] for u in result["problems"]} == {
            "failed",
            "skipped",
        }

    def test_status_groups_problems_by_scenario(
        self, planned, run, campaign_file
    ):
        record(
            campaign_file,
            [
                attempt(UNIT_A_JAMMY, "failed", "job-1"),
                attempt(UNIT_A_NOBLE, "skipped", "job-2"),
            ],
        )

        result = run(["campaign", "status"])

        assert result["problems"] is None
        (row,) = result["problem_scenarios"]
        assert row["scenario"] == "A"
        assert [u["job_id"] for u in row["failed"]] == ["job-1"]
        assert [u["job_id"] for u in row["skipped"]] == ["job-2"]

    def test_history_lists_every_attempt(self, planned, run, campaign_file):
        record(campaign_file, [attempt(UNIT_A_JAMMY, "failed", "job-1")])
        record(campaign_file, [attempt(UNIT_A_JAMMY, "passed", "job-2")])

        result = run(
            ["campaign", "history", "--release", "jammy", "--scenario", "A"]
        )

        attempts = result["units"][0]["attempts"]

        # Two tries, so two attempts -- not four records' worth.
        assert [(a["outcome"], a["job_id"]) for a in attempts] == [
            ("failed", "job-1"),
            ("passed", "job-2"),
        ]
        assert all(a["install_from"] == "proposed" for a in attempts)
        assert all(a["started_at"].endswith("Z") for a in attempts)
        assert all(a["finished_at"].endswith("Z") for a in attempts)

    def test_a_missing_campaign_is_an_error_not_an_empty_record(
        self, run, campaign_file
    ):
        # An absent file used to read as a fresh campaign with header
        # defaults -- no lanes, no repo -- which looks like a real one.
        for command in (
            ["campaign", "status"],
            ["campaign", "history"],
            ["campaign", "events"],
        ):
            error = run(command, expect=2)
            assert str(campaign_file) in error, command

    def test_a_missing_id_is_an_error(self, run, repo):
        error = run(
            [
                "campaign",
                "status",
                "--campaign-id",
                "absent",
                "--repo-root",
                str(repo),
            ],
            expect=2,
        )

        assert "absent" in error


class TestEvents:
    """``events`` reads the events a campaign's records announce."""

    def test_reads_the_campaigns_events(self, planned, run, campaign_file):
        record(campaign_file, [attempt(UNIT_A_JAMMY, "failed", "job-1")])

        result = run(["campaign", "events"])

        assert [e["kind"] for e in result["events"]] == [
            "campaign.created",
            "campaign.running",
            "job.started",
            "unit.failed",
        ]
        assert result["events"][3]["data"]["job_id"] == "job-1"
        assert result["next_seq"] == 4
        assert "campaign_id" not in result["events"][0]

    def test_cursor_and_kinds_narrow_the_batch(
        self, planned, run, campaign_file
    ):
        record(
            campaign_file,
            [
                attempt(UNIT_A_JAMMY, "failed", "job-1"),
                attempt(UNIT_A_NOBLE, "passed", "job-2"),
            ],
        )

        result = run(
            ["campaign", "events", "--since-seq", "4", "--kinds", "unit.*"]
        )

        assert [e["kind"] for e in result["events"]] == ["unit.passed"]

    def test_unknown_kind_is_rejected(self, planned, run):
        error = run(
            ["campaign", "events", "--kinds", "unit.exploded"], expect=2
        )

        assert "unit.exploded" in error

    def test_follow_stops_once_the_campaign_is_complete(
        self, planned, capsys, campaign_file
    ):
        # Every unit has an outcome, so a follower prints what there is and
        # returns.
        record(
            campaign_file,
            [
                attempt(UNIT_A_JAMMY, "passed", "j1"),
                attempt(UNIT_A_NOBLE, "passed", "j2"),
                attempt(UNIT_B_JAMMY, "passed", "j3"),
            ],
        )

        code = main(
            [
                "campaign",
                "events",
                "--campaign",
                str(campaign_file),
                "--follow",
                "--limit",
                "1",
                "--interval",
                "0",
            ]
        )
        out = capsys.readouterr().out

        assert code == 0
        batches = [json.loads(line) for line in out.splitlines()]
        seqs = [b["events"][0]["seq"] for b in batches]
        assert seqs == list(range(1, len(batches) + 1))
        assert batches[-1]["events"][0]["kind"] == "campaign.complete"
        assert batches[-1]["state"] == "complete"


class TestExport:

    @pytest.fixture(autouse=True)
    def default_state_dir(self, monkeypatch):
        """These tests are about the state directory a checkout has when
        nothing overrides it."""
        monkeypatch.delenv("PRO_E2E_STATE_DIR")

    @pytest.fixture
    def finished(self, run, repo):
        """A campaign the server ran to completion, with its job files."""
        run(
            [
                "campaign",
                "create",
                "--campaign-id",
                "1234567",
                "--install-from",
                "proposed",
            ]
        )
        state = repo / ".pro-e2e"
        attempts = []
        for unit, job_id in (
            (UNIT_A_JAMMY, "j1"),
            (UNIT_A_NOBLE, "n1"),
            (UNIT_B_JAMMY, "b1"),
        ):
            attempts.append(attempt(unit, "passed", job_id))
            for name in (
                "job.json",
                "result.json",
                "report.json",
                "stdout.log",
            ):
                path = state / "jobs" / job_id / name
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_text("[]" if name == "report.json" else "x")
        record(state / "campaigns" / "1234567", attempts)
        return state

    def export(self, run, repo, *extra):
        return run(
            [
                "campaign",
                "export",
                "--campaign-id",
                "1234567",
                "--repo-root",
                str(repo),
                *extra,
            ]
        )

    def test_writes_the_bundle_to_the_state_dir(self, finished, run, repo):
        result = self.export(run, repo)

        output = finished / "exports" / "1234567.tar.gz"
        assert result["path"] == str(output)
        assert result["counts"]["passed"] == 3
        assert result["missing_files"] == []
        with tarfile.open(output) as archive:
            names = archive.getnames()
        assert "1234567/SUMMARY.md" in names
        assert "1234567/jobs/j1/stdout.log" in names
        assert "1234567/audit/campaign.json" in names
        assert "1234567/audit/records.jsonl" in names

    def test_an_existing_output_is_refused(
        self, finished, run, repo, tmp_path
    ):
        output = tmp_path / "taken.tar.gz"
        output.write_text("keep")

        error = run(
            [
                "campaign",
                "export",
                "--campaign-id",
                "1234567",
                "--repo-root",
                str(repo),
                "--output",
                str(output),
            ],
            expect=2,
        )

        assert "already exists" in error
        assert output.read_text() == "keep"

    def test_configured_secrets_are_redacted(self, finished, run, repo):
        FileConfigStore(lambda: finished).write(
            CheckoutConfig(behave={"contract_token": TOKEN})
        )
        (finished / "jobs" / "j1" / "stdout.log").write_text("attach " + TOKEN)

        result = self.export(run, repo)

        with tarfile.open(result["path"]) as archive:
            log = archive.extractfile("1234567/jobs/j1/stdout.log").read()
        assert log == b"attach <REDACTED:contract_token>"

    def test_an_unfinished_campaign_is_refused(self, run, repo):
        run(["campaign", "create", "--campaign-id", "1234567"])

        error = run(
            [
                "campaign",
                "export",
                "--campaign-id",
                "1234567",
                "--repo-root",
                str(repo),
            ],
            expect=2,
        )

        assert "only a complete campaign can be exported" in error


class TestConfig:
    @pytest.fixture
    def config(self, repo, capsys, monkeypatch):
        def _config(*action, stdin=None, expect=0):
            if stdin is not None:
                monkeypatch.setattr("sys.stdin", io.StringIO(stdin))
            code = main(["config", "--repo-root", str(repo), *action])
            captured = capsys.readouterr()
            assert code == expect, captured.err
            return json.loads(captured.out) if code == 0 else captured.err

        return _config

    def test_with_nothing_set_it_shows_the_defaults(self, config):
        shown = config()

        assert {pool["pool"]: pool["max_jobs"] for pool in shown["pools"]} == {
            "lxd": 1,
            "cloud": 0,
            "wsl": 1,
        }
        assert shown["behave"] == {}

    def test_max_jobs_can_be_set_and_unset(self, config):
        config("set", "max_jobs.cloud", "2")
        raised = config()
        config("unset", "max_jobs.cloud")
        restored = config()

        assert {p["pool"]: p["max_jobs"] for p in raised["pools"]}[
            "cloud"
        ] == 2
        assert {p["pool"]: p["max_jobs"] for p in restored["pools"]}[
            "cloud"
        ] == 0

    def test_a_secret_read_from_stdin_is_never_shown(self, config):
        # Unlike the word "secret", which the test's own paths contain.
        token = "C0ntractT0ken"
        shown = config("set", "behave.contract_token", "-", stdin=token + "\n")

        assert shown["behave"] == {"contract_token": "<set>"}
        assert token not in json.dumps(config())

    @pytest.mark.parametrize(
        "key, value, message",
        [
            pytest.param("max_jobs.wsl", "2", "wsl max jobs", id="above-cap"),
            pytest.param("max_jobs.moon", "1", "Unknown pool", id="pool"),
            pytest.param("behave.releases", "jammy", "per job", id="owned"),
            pytest.param("color", "blue", "Unknown config key", id="key"),
        ],
    )
    def test_a_bad_setting_is_refused_by_name(
        self, config, key, value, message
    ):
        error = config("set", key, value, expect=2)

        assert message in error


@pytest.fixture
def command(repo, capsys):
    """Run one ``pro-e2e`` command on the fixture checkout."""

    def _command(*args, expect=0):
        code = main([*args, "--repo-root", str(repo)])
        captured = capsys.readouterr()
        assert code == expect, captured.err
        return json.loads(captured.out) if code == 0 else captured.err

    return _command


class TestCatalogue:
    """The same commands as the catalogue tools, through the job service."""

    def test_feature_list(self, command):
        listed = command("feature", "list")

        assert [f["path"] for f in listed["features"]] == [
            "features/a.feature",
            "features/b.feature",
        ]

    def test_feature_describe(self, command):
        described = command("feature", "describe", "features/a.feature")

        assert [s["name"] for s in described["scenarios"]] == ["A"]

    def test_a_full_description_lists_examples_rows(self, command):
        described = command(
            "feature", "describe", "features/a.feature", "--full"
        )

        assert "examples" in described["scenarios"][0]

    def test_a_full_find_lists_each_match_s_combos(self, command):
        found = command("scenario", "find", "--release", "noble", "--full")

        assert [m["combos"] for m in found["matches"]] == [
            [{"release": "noble", "machine_type": "lxd-vm"}]
        ]

    def test_scenario_find(self, command):
        found = command("scenario", "find", "--release", "noble")

        assert [m["name"] for m in found["matches"]] == ["A"]

    def test_an_unknown_release_is_refused(self, command):
        error = command("scenario", "find", "--release", "nobel", expect=2)

        assert "Unknown release: nobel. Did you mean noble?" in error
        assert "list_dimensions" in error

    def test_dimension_list(self, command):
        dimensions = command("dimension", "list")

        assert [r["name"] for r in dimensions["releases"]] == [
            "jammy",
            "noble",
        ]


class TestJobs:
    def test_a_checkout_with_no_jobs_lists_none(self, command):
        listed = command("job", "list")

        assert listed["jobs"] == []
        assert [p["pool"] for p in listed["pools"]] == ["lxd", "cloud", "wsl"]

    def test_a_filtered_full_listing_of_no_jobs_is_empty(self, command):
        listed = command("job", "list", "--state", "finished", "--full")

        assert (listed["jobs"], listed["total"]) == ([], 0)

    def test_an_unknown_job_is_an_error(self, command):
        error = command("job", "kill", "no-such-job", expect=2)

        assert "Unknown job_id" in error

    def test_a_job_whose_result_cannot_be_read_is_listed_as_such(
        self, command, tmp_path
    ):
        jobs = tmp_path / "state" / "jobs"
        LocalJobResultStore(jobs).write_request(
            JOB_ID, JobRequest(job_id=JOB_ID, machine_type="lxd-container")
        )
        (jobs / JOB_ID / "result.json").write_text("[]")

        listed = command("job", "list")

        assert [
            (row["job_id"], row["state"], row["error"])
            for row in listed["jobs"]
        ] == [(JOB_ID, "unreadable", "result: not a JSON object")]


def open_and_ended_jobs(command, tmp_path):
    """Two jobs: one queued behind a disabled pool, so no real job starts
    on any command's reconcile, and one killed before it started."""
    command("config", "set", "max_jobs.lxd", "0")
    store = LocalJobResultStore(tmp_path / "state" / "jobs")
    for job_id in (OPEN_JOB, ENDED_JOB):
        store.write_request(
            job_id, JobRequest(job_id=job_id, machine_type="lxd-container")
        )
    store.write_result(ENDED_JOB, killed_result("T1"))
    return OPEN_JOB, ENDED_JOB


OPEN_JOB = "job-open"
ENDED_JOB = "job-ended"


def job_states(waited):
    rows = [(row["job_id"], row["state"]) for row in waited["jobs"]]
    return rows, waited["timed_out"]


class TestJobWait:
    """``job wait`` over several jobs."""

    def test_until_any_returns_once_one_has_ended(self, command, tmp_path):
        open_job, ended_job = open_and_ended_jobs(command, tmp_path)

        waited = command(
            "job",
            "wait",
            open_job,
            ended_job,
            "--until",
            "any",
            "--max-wait",
            "1",
            "--interval",
            "0.01",
        )

        assert job_states(waited) == (
            [(open_job, "queued"), (ended_job, "interrupted")],
            False,
        )

    def test_until_all_is_the_default_and_runs_out_while_one_is_open(
        self, command, tmp_path
    ):
        open_job, ended_job = open_and_ended_jobs(command, tmp_path)

        waited = command(
            "job",
            "wait",
            open_job,
            ended_job,
            "--max-wait",
            "1",
            "--interval",
            "0.01",
        )

        assert job_states(waited) == (
            [(open_job, "queued"), (ended_job, "interrupted")],
            True,
        )


class TestCampaignCommands:
    """run, pause, retry and list, on a checkout that starts no jobs."""

    @pytest.fixture
    def created(self, command):
        command("campaign", "create", "--campaign-id", "1234567")
        # The lxd pool is disabled after the campaign exists, so a run
        # queues nothing and no real job starts.
        command("config", "set", "max_jobs.lxd", "0")
        return "1234567"

    def test_list_shows_the_checkout_s_campaigns(self, command, created):
        listed = command("campaign", "list")

        assert [c["campaign_id"] for c in listed["campaigns"]] == [created]

    @pytest.fixture
    def unreadable(self, created, tmp_path):
        records = tmp_path / "state" / "campaigns" / created / "records.jsonl"
        records.write_text("[]\n")
        return created

    def test_list_shows_an_unreadable_campaign_and_why(
        self, command, unreadable
    ):
        listed = command("campaign", "list")

        assert listed["campaigns"] == [
            {
                "campaign_id": unreadable,
                "state": "unreadable",
                "error": UNREADABLE_RECORDS,
            }
        ]

    def test_an_unreadable_campaign_fails_no_other_command(
        self, command, unreadable, caplog
    ):
        listed = command("job", "list")

        assert listed["jobs"] == []
        assert caplog.messages == [
            f"reconcile skipped a campaign: campaign '{unreadable}' cannot be"
            f" read: {UNREADABLE_RECORDS}"
        ]

    def test_a_read_of_an_unreadable_campaign_is_an_error(
        self, command, unreadable
    ):
        error = command(
            "campaign", "status", "--campaign-id", unreadable, expect=2
        )

        assert error.startswith(
            f"campaign '{unreadable}' cannot be read: {UNREADABLE_RECORDS}"
        )

    def test_run_sets_the_intent_and_reports_a_refusal(self, command, created):
        ran = command("campaign", "run", "--campaign-id", created)
        events = command(
            "campaign",
            "events",
            "--campaign-id",
            created,
            "--kinds",
            "anomaly.starved",
        )

        assert ran["intent"] == "run"
        assert [e["data"]["pool"] for e in events["events"]] == ["lxd"]

    def test_pause_holds_it(self, command, created):
        command("campaign", "run", "--campaign-id", created)

        paused = command("campaign", "pause", "--campaign-id", created)

        assert (paused["intent"], paused["state"]) == ("hold", "paused")

    def test_retry_with_nothing_to_retry_is_an_error(self, command, created):
        error = command(
            "campaign", "retry", "--campaign-id", created, expect=2
        )

        assert "nothing was re-queued" in error

    def test_a_campaign_named_by_directory_cannot_run(
        self, capsys, campaign_file, run, monkeypatch, tmp_path_factory
    ):
        run(["campaign", "create"])
        monkeypatch.delenv("UBUNTU_PRO_CLIENT_REPO", raising=False)
        monkeypatch.chdir(tmp_path_factory.mktemp("outside"))

        code = main(["campaign", "run", "--campaign", str(campaign_file)])

        assert code == 2
        assert "job service" in capsys.readouterr().err


def test_a_command_defaults_to_the_checkout_it_runs_in(
    monkeypatch, tmp_path, capsys
):
    checkout = tmp_path / "checkout"
    (checkout / "features").mkdir(parents=True)
    (checkout / "tox.ini").write_text("[tox]\n")
    inside = checkout / "tools" / "pro-e2e"
    inside.mkdir(parents=True)
    monkeypatch.delenv("UBUNTU_PRO_CLIENT_REPO", raising=False)
    monkeypatch.chdir(inside)

    assert main(["config"]) == 0

    shown = json.loads(capsys.readouterr().out)
    assert shown["checkout"]["root"] == str(checkout.resolve())


def broken_reader(checkout):
    raise ReaderError("half edited")


def test_a_command_that_reads_no_feature_file_works_with_a_broken_reader(
    repo, capsys
):
    code = cli.main(
        ["config", "--repo-root", str(repo)], load_reader=broken_reader
    )

    assert code == 0, capsys.readouterr().err


def test_a_command_that_reads_feature_files_says_the_reader_is_broken(
    repo, capsys
):
    code = cli.main(
        ["feature", "list", "--repo-root", str(repo)],
        load_reader=broken_reader,
    )

    assert code == 2
    assert capsys.readouterr().err.startswith("half edited")


def test_a_broken_reader_fails_reconcile_and_not_the_command(repo, capsys):
    # A running campaign has units to queue, and queueing one reads its
    # feature file. The broken reader fails before any job is launched.
    main(
        [
            "campaign",
            "create",
            "--campaign-id",
            "1234567",
            "--repo-root",
            str(repo),
        ]
    )
    cli.main(
        [
            "campaign",
            "run",
            "--campaign-id",
            "1234567",
            "--repo-root",
            str(repo),
        ],
        load_reader=broken_reader,
    )
    capsys.readouterr()

    code = cli.main(
        ["config", "--repo-root", str(repo)], load_reader=broken_reader
    )

    captured = capsys.readouterr()
    assert code == 0
    assert json.loads(captured.out)["checkout"]["root"] == str(repo)
    assert captured.err.startswith("reconcile failed: half edited")


def test_feature_files_are_read_with_the_named_checkout_s_reader(repo):
    asked = []

    def loader(checkout):
        asked.append(checkout)
        return repo_reader()

    code = cli.main(
        ["feature", "list", "--repo-root", str(repo)], load_reader=loader
    )

    assert (code, set(asked)) == (0, {repo.resolve()})


def test_mcp_serves_the_tools_and_reconciles_nothing(monkeypatch, tmp_path):
    from pro_e2e.mcp import server

    served = []
    monkeypatch.setattr(server, "main", lambda: served.append(True))
    monkeypatch.setenv("UBUNTU_PRO_CLIENT_REPO", str(tmp_path))

    assert main(["mcp"]) == 0

    assert served == [True]
    assert not (tmp_path / "state").exists()


def test_mcp_serves_the_checkout_given_with_repo_root(monkeypatch, tmp_path):
    from pro_e2e.mcp import server

    monkeypatch.setattr(server, "main", lambda: None)
    # The server reads its checkout from the environment when it loads.
    monkeypatch.setenv("UBUNTU_PRO_CLIENT_REPO", "/elsewhere")

    assert main(["mcp", "--repo-root", str(tmp_path)]) == 0

    assert os.environ["UBUNTU_PRO_CLIENT_REPO"] == str(tmp_path)

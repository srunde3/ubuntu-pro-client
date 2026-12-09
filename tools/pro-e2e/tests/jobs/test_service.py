import dataclasses
import itertools
import json
from pathlib import Path

import pytest

from pro_e2e.jobs.adapters import (
    LocalJobResultStore,
    LocalJobResultStoreFactory,
)
from pro_e2e.jobs.domain import catalog
from pro_e2e.jobs.domain.catalog import CatalogFilter
from pro_e2e.jobs.domain.limits import (
    DEFAULT_JOB_LIST_LIMIT,
    MAX_JOB_LIST_LIMIT,
    MAX_JOBS_PER_CALL,
    MAX_LOG_LINES,
)
from pro_e2e.jobs.domain.pools import Pool
from pro_e2e.jobs.domain.results import killed_result
from pro_e2e.jobs.messages import (
    Combo,
    Failure,
    FailureSummary,
    FullJobRow,
    InstanceResult,
    InstanceStatus,
    InstanceSummary,
    JobRecord,
    JobRequest,
    JobRow,
    JobState,
    Outcome,
    RepoState,
    RunJobsResponse,
    StartedJob,
    UnreadableFeature,
    WaitUntil,
)
from pro_e2e.jobs.ports import FeatureParseError, JobStartError
from pro_e2e.jobs.service import (
    WHERE_FILTER_VALUES_ARE_LISTED,
    JobService,
    JobServiceError,
    UnknownJobError,
    UnreadableFeatureError,
)
from tests.conftest import (
    UNIT_FEATURE,
    UNIT_SCENARIO,
    FakeConfigStore,
    FakeFramework,
    FakeJobLauncher,
    FakeLanePool,
    FakeWorkspace,
    job_file,
    make_repo_with_feature,
    make_service,
    run_one,
)


def _make_service(workspace, *, max_jobs=None, **ports) -> JobService:
    if max_jobs is not None:
        ports.setdefault("config", FakeConfigStore(max_jobs))
    return make_service(workspace, **ports)


def start(service, machine_type):
    """Start the unit fixture feature's scenario on ``machine_type``."""
    return run_one(
        service,
        "features/cli/attach.feature",
        scenario=UNIT_SCENARIO,
        release="jammy",
        machine_type=machine_type,
    ).model_dump(mode="json")


def test_list_features_returns_feature_files(tmp_path):
    repo_root = make_repo_with_feature(tmp_path, "features/cli/attach.feature")
    service = _make_service(FakeWorkspace(repo_root=repo_root))

    result = service.list_features().model_dump(mode="json")

    paths = [feature["path"] for feature in result["features"]]
    assert "features/cli/attach.feature" in paths


def test_list_features_uses_repo_root_override(tmp_path):
    repo_root = make_repo_with_feature(tmp_path, "features/cli/sample.feature")
    service = _make_service(FakeWorkspace(repo_root=None))

    result = service.list_features(repo_root=str(repo_root)).model_dump(
        mode="json"
    )

    assert [feature["path"] for feature in result["features"]] == [
        "features/cli/sample.feature"
    ]


def test_list_features_rejects_invalid_repo_root():
    service = _make_service(
        FakeWorkspace(repo_root_error="Invalid repo_root: bad")
    )

    with pytest.raises(JobServiceError, match="Invalid repo_root"):
        service.list_features(repo_root="/whatever")


_OUTLINE_FEATURE = """\
@uses.config.contract_token
Feature: Attach things

  Scenario Outline: Attach on a machine
    Given a `<release>` `<machine_type>` machine with \
ubuntu-advantage-tools installed
    When I attach

    Examples: ubuntu release
      | release  | machine_type  |
      | jammy    | lxd-container |
      | resolute | lxd-vm        |

  @arm64
  Scenario Outline: Attach invalid token
    Given a `<release>` `<machine_type>` machine with \
ubuntu-advantage-tools installed
    When I attach INVALID

    Examples: ubuntu release
      | release | machine_type  |
      | jammy   | lxd-container |
"""


def _make_repo_with_outline(tmp_path) -> Path:
    repo_root = tmp_path / "repo"
    feature_path = repo_root / "features" / "cli" / "attach.feature"
    feature_path.parent.mkdir(parents=True, exist_ok=True)
    (repo_root / "tox.ini").write_text("[tox]\n", encoding="utf-8")
    feature_path.write_text(_OUTLINE_FEATURE, encoding="utf-8")
    return repo_root


def test_list_features_returns_catalog_entry(tmp_path):
    repo_root = _make_repo_with_outline(tmp_path)
    service = _make_service(FakeWorkspace(repo_root=repo_root))

    result = service.list_features().model_dump(mode="json")

    assert result["features"] == [
        {
            "path": "features/cli/attach.feature",
            "title": "Attach things",
            "scenario_count": 2,
            "requires_config": ["contract_token"],
        }
    ]


def test_list_features_filters_by_release_and_machine_type(tmp_path):
    repo_root = _make_repo_with_outline(tmp_path)
    service = _make_service(FakeWorkspace(repo_root=repo_root))

    match = service.list_features(
        release="resolute", machine_type="lxd-vm"
    ).model_dump(mode="json")
    assert len(match["features"]) == 1

    no_match = service.list_features(
        release="resolute", machine_type="lxd-container"
    ).model_dump(mode="json")
    assert no_match["features"] == []


# The first scenario of _OUTLINE_FEATURE as a brief description shows it.
ATTACH_ON_A_MACHINE = {
    "name": "Attach on a machine",
    "line": 4,
    "type": "scenario_outline",
    "tags": [],
    "requires_config": ["contract_token"],
    "combos": [
        {"release": "jammy", "machine_type": "lxd-container"},
        {"release": "resolute", "machine_type": "lxd-vm"},
    ],
}


def test_describe_feature_returns_scenarios_with_their_combos(tmp_path):
    repo_root = _make_repo_with_outline(tmp_path)
    service = _make_service(FakeWorkspace(repo_root=repo_root))

    result = service.describe_feature(
        "features/cli/attach.feature"
    ).model_dump(mode="json")

    assert result["requires_config"] == ["contract_token"]
    assert result["scenarios"][0] == ATTACH_ON_A_MACHINE


def test_a_full_description_adds_each_examples_row(tmp_path):
    repo_root = _make_repo_with_outline(tmp_path)
    service = _make_service(FakeWorkspace(repo_root=repo_root))

    result = service.describe_feature(
        "features/cli/attach.feature", full=True
    ).model_dump(mode="json")

    assert result["scenarios"][0] == {
        **ATTACH_ON_A_MACHINE,
        "example_columns": ["release", "machine_type"],
        "examples": [
            {
                "line": 10,
                "combo": {"release": "jammy", "machine_type": "lxd-container"},
                "cells": ["jammy", "lxd-container"],
            },
            {
                "line": 11,
                "combo": {"release": "resolute", "machine_type": "lxd-vm"},
                "cells": ["resolute", "lxd-vm"],
            },
        ],
    }


def test_describe_feature_rejects_unlisted_feature(tmp_path):
    repo_root = _make_repo_with_outline(tmp_path)
    service = _make_service(FakeWorkspace(repo_root=repo_root))

    with pytest.raises(
        JobServiceError, match="Feature is not listed by list_features"
    ):
        service.describe_feature("features/cli/missing.feature")


def test_list_dimensions_counts_scenarios(tmp_path):
    repo_root = _make_repo_with_outline(tmp_path)
    service = _make_service(FakeWorkspace(repo_root=repo_root))

    result = service.list_dimensions().model_dump(mode="json")

    assert result["releases"] == [
        {"name": "jammy", "scenario_count": 2},
        {"name": "resolute", "scenario_count": 1},
    ]
    assert result["machine_types"] == [
        {"name": "lxd-container", "scenario_count": 2},
        {"name": "lxd-vm", "scenario_count": 1},
    ]


def test_find_scenarios_caps_matches_but_counts_them_all(tmp_path):
    repo_root = _make_repo_with_outline(tmp_path)
    service = _make_service(FakeWorkspace(repo_root=repo_root))

    result = service.find_scenarios(limit=1)

    assert len(result.matches) == 1
    assert result.total >= 2
    assert result.truncated is True
    assert result.limit_clamped is False

    with pytest.raises(JobServiceError, match="limit must be"):
        service.find_scenarios(limit=0)


def test_find_scenarios_filters_by_tag(tmp_path):
    repo_root = _make_repo_with_outline(tmp_path)
    service = _make_service(FakeWorkspace(repo_root=repo_root))

    result = service.find_scenarios(tag="arm64").model_dump(mode="json")

    assert result["matches"] == [
        {
            "feature": "features/cli/attach.feature",
            "name": "Attach invalid token",
            # Under its @arm64 tag, in _OUTLINE_FEATURE.
            "line": 14,
            "type": "scenario_outline",
            "tags": ["arm64"],
            "requires_config": ["contract_token"],
            "combo_count": 1,
        }
    ]


def test_find_scenarios_filters_combos_by_machine_type(tmp_path):
    repo_root = _make_repo_with_outline(tmp_path)
    service = _make_service(FakeWorkspace(repo_root=repo_root))

    brief = service.find_scenarios(machine_type="lxd-vm")
    full = service.find_scenarios(machine_type="lxd-vm", full=True)

    assert [m.combo_count for m in brief.matches] == [1]
    assert [m.model_dump()["combos"] for m in full.matches] == [
        [{"release": "resolute", "machine_type": "lxd-vm"}]
    ]


# A value of each catalog filter that _OUTLINE_FEATURE does not have.
UNKNOWN_CATALOG_VALUE = {
    CatalogFilter.RELEASE: "bionic",
    CatalogFilter.MACHINE_TYPE: "lxd-vn",
    CatalogFilter.TAG: "arm46",
}


@pytest.mark.parametrize("query", ["list_features", "find_scenarios"])
@pytest.mark.parametrize("name, value", UNKNOWN_CATALOG_VALUE.items(), ids=str)
def test_a_catalog_query_refuses_an_unknown_filter_value(
    tmp_path, query, name, value
):
    repo_root = _make_repo_with_outline(tmp_path)
    service = _make_service(FakeWorkspace(repo_root=repo_root))

    with pytest.raises(JobServiceError):
        getattr(service, query)(**{name.value: value})


def test_every_filter_says_where_its_values_are_listed():
    assert set(WHERE_FILTER_VALUES_ARE_LISTED) == set(CatalogFilter)


def test_run_jobs_rejects_unlisted_feature(tmp_path):
    repo_root = make_repo_with_feature(tmp_path, "features/cli/attach.feature")
    service = _make_service(
        FakeWorkspace(repo_root=repo_root, jobs_dir=tmp_path)
    )

    with pytest.raises(
        JobServiceError, match="Feature is not listed by list_features"
    ):
        run_one(
            service,
            "features/cli/does-not-exist.feature",
            scenario=UNIT_SCENARIO,
            release="jammy",
            machine_type="lxd-container",
        )


ATTACH_PATH = "features/cli/attach.feature"
# A feature with the unit fixture's scenario on one combo.
ATTACH = catalog.FeatureDetail(
    path=ATTACH_PATH,
    title="CLI attach",
    tags=[],
    requires_config=[],
    scenarios=[
        catalog.ScenarioSummary(
            name=UNIT_SCENARIO,
            line=4,
            type="scenario_outline",
            tags=[],
            requires_config=[],
            example_columns=["release", "machine_type"],
            combos=[catalog.Combo("jammy", "lxd-container")],
        )
    ],
)
# Any reason a file cannot be read: the service passes it on as it is.
PARSE_ERROR = 'Parser failure in state=steps at line 9: "Bogus line"'
BROKEN = catalog.UnreadableFeature(
    path="features/broken.feature", error=PARSE_ERROR
)


def unreadable_checkout(tmp_path, launcher=None, **framework):
    """A service over a checkout with one good feature and one file that
    cannot be read."""
    framework.setdefault("catalog", [ATTACH])
    framework.setdefault("unreadable", [BROKEN])
    return _make_service(
        FakeWorkspace(repo_root=tmp_path, jobs_dir=tmp_path),
        framework=FakeFramework(**framework),
        launcher=launcher or FakeJobLauncher(tmp_path),
    )


def test_list_features_lists_files_that_cannot_be_parsed(tmp_path):
    service = unreadable_checkout(tmp_path)

    result = service.list_features()

    assert [feature.path for feature in result.features] == [ATTACH_PATH]
    assert result.unreadable == [
        UnreadableFeature(path=BROKEN.path, error=PARSE_ERROR)
    ]


def test_a_filtered_listing_still_lists_files_that_cannot_be_parsed(
    tmp_path,
):
    # Whether the file matches the filter cannot be known.
    service = unreadable_checkout(tmp_path)

    result = service.list_features(release="jammy")

    assert result.unreadable == [
        UnreadableFeature(path=BROKEN.path, error=PARSE_ERROR)
    ]


def test_describe_feature_refuses_a_file_that_cannot_be_parsed(tmp_path):
    service = unreadable_checkout(tmp_path)

    with pytest.raises(UnreadableFeatureError) as error:
        service.describe_feature(BROKEN.path)

    assert error.value.feature == BROKEN


def test_run_jobs_refuses_a_feature_file_that_cannot_be_parsed(tmp_path):
    launcher = FakeJobLauncher(tmp_path)
    service = unreadable_checkout(tmp_path, launcher)

    with pytest.raises(UnreadableFeatureError) as error:
        run_one(
            service,
            BROKEN.path,
            scenario=UNIT_SCENARIO,
            release="jammy",
            machine_type="lxd-container",
        )

    assert error.value.feature == BROKEN
    assert launcher.calls == []
    assert LocalJobResultStore(tmp_path).list_job_ids() == []


def test_run_jobs_refuses_a_file_that_breaks_before_its_invocation(tmp_path):
    # The file parsed for the catalog and broke before the invocation read
    # it again.
    broke = catalog.UnreadableFeature(path=ATTACH_PATH, error=PARSE_ERROR)
    service = unreadable_checkout(
        tmp_path, unreadable=[], invocation_error=FeatureParseError(broke)
    )

    with pytest.raises(UnreadableFeatureError) as error:
        run_one(
            service,
            ATTACH_PATH,
            scenario=UNIT_SCENARIO,
            release="jammy",
            machine_type="lxd-container",
        )

    assert error.value.feature == broke
    # Not even the directory the job's report would have gone to.
    assert list(tmp_path.iterdir()) == []


def test_run_jobs_accepts_normalized_listed_feature(tmp_path):
    repo_root = make_repo_with_feature(tmp_path, "features/cli/attach.feature")
    launcher = FakeJobLauncher()
    service = _make_service(
        FakeWorkspace(repo_root=repo_root, jobs_dir=tmp_path),
        launcher=launcher,
    )

    result = run_one(
        service,
        "features/cli/../cli/attach.feature",
        scenario=UNIT_SCENARIO,
        release="jammy",
        machine_type="lxd-container",
    ).model_dump(mode="json")

    assert result["state"] == "running"


def test_run_jobs_refuses_a_name_the_feature_lacks(tmp_path):
    repo_root = make_repo_with_feature(tmp_path, "features/cli/attach.feature")
    (repo_root / "features/cli/attach.feature").write_text(
        UNIT_FEATURE.replace(UNIT_SCENARIO, "Attach command with token"),
        encoding="utf-8",
    )
    launcher = FakeJobLauncher()
    service = _make_service(
        FakeWorkspace(repo_root=repo_root, jobs_dir=tmp_path),
        launcher=launcher,
    )

    with pytest.raises(JobServiceError, match="exact name"):
        run_one(
            service,
            "features/cli/attach.feature",
            scenario="Attach command",
            release="jammy",
            machine_type="lxd-container",
        )
    assert launcher.calls == []


def test_run_jobs_refuses_a_combo_the_scenario_lacks(tmp_path):
    repo_root = make_repo_with_feature(tmp_path, "features/cli/attach.feature")
    launcher = FakeJobLauncher()
    service = _make_service(
        FakeWorkspace(repo_root=repo_root, jobs_dir=tmp_path),
        launcher=launcher,
    )

    with pytest.raises(JobServiceError, match="does not run"):
        run_one(
            service,
            "features/cli/attach.feature",
            scenario=UNIT_SCENARIO,
            release="noble",
            machine_type="lxd-container",
        )
    assert launcher.calls == []


def test_run_jobs_refuses_an_ambiguous_unit(tmp_path):
    # Two scenarios share a name and a combo, so the framework would run
    # both: no job can name exactly one unit. behave's suite reader refuses
    # such a file; a framework without that rule relies on this check.
    launcher = FakeJobLauncher(tmp_path)
    service = _make_service(
        FakeWorkspace(repo_root=tmp_path, jobs_dir=tmp_path),
        framework=FakeFramework(
            catalog=[
                dataclasses.replace(
                    ATTACH, scenarios=ATTACH.scenarios + ATTACH.scenarios
                )
            ]
        ),
        launcher=launcher,
    )

    with pytest.raises(JobServiceError, match="More than one scenario"):
        run_one(
            service,
            ATTACH_PATH,
            scenario=UNIT_SCENARIO,
            release="jammy",
            machine_type="lxd-container",
        )
    assert launcher.calls == []


def test_run_jobs_builds_command(tmp_path):
    repo_root = make_repo_with_feature(tmp_path, "features/cli/attach.feature")
    launcher = FakeJobLauncher()
    service = _make_service(
        FakeWorkspace(
            repo_root=repo_root,
            jobs_dir=tmp_path,
            env={"PATH": "/bin"},
        ),
        launcher=launcher,
    )

    result = run_one(
        service,
        "features/cli/attach.feature",
        scenario=UNIT_SCENARIO,
        release="jammy",
        machine_type="lxd-container",
    ).model_dump(mode="json")

    assert result["state"] == "running"
    assert "job_id" in result
    call = launcher.calls[0]
    behave = call["command"].index("behave")
    assert call["command"][behave : behave + 3] == [
        "behave",
        "-v",
        "features/cli/attach.feature",
    ]
    assert "--name" in call["command"]
    assert "-f" in call["command"]
    assert "json" in call["command"]
    assert (
        "features.behave_combo_formatter:ComboFormatter" not in call["command"]
    )
    assert call["cwd"] == str(repo_root)
    assert call["env"]["PATH"] == "/bin"


def test_run_jobs_defaults_install_from_to_local(tmp_path):
    repo_root = make_repo_with_feature(tmp_path, "features/cli/attach.feature")
    launcher = FakeJobLauncher()
    service = _make_service(
        FakeWorkspace(repo_root=repo_root, jobs_dir=tmp_path),
        launcher=launcher,
    )

    run_one(
        service,
        "features/cli/attach.feature",
        scenario=UNIT_SCENARIO,
        release="jammy",
        machine_type="lxd-container",
    )

    assert launcher.calls[0]["env"]["UACLIENT_BEHAVE_INSTALL_FROM"] == "local"


def test_run_jobs_sets_install_from_env_var(tmp_path):
    repo_root = make_repo_with_feature(tmp_path, "features/cli/attach.feature")
    launcher = FakeJobLauncher()
    service = _make_service(
        FakeWorkspace(repo_root=repo_root, jobs_dir=tmp_path),
        launcher=launcher,
    )

    run_one(
        service,
        "features/cli/attach.feature",
        scenario=UNIT_SCENARIO,
        release="jammy",
        machine_type="lxd-container",
        install_from="proposed",
    )

    assert (
        launcher.calls[0]["env"]["UACLIENT_BEHAVE_INSTALL_FROM"] == "proposed"
    )


def test_run_jobs_rejects_invalid_install_from(tmp_path):
    repo_root = make_repo_with_feature(tmp_path, "features/cli/attach.feature")
    service = _make_service(
        FakeWorkspace(repo_root=repo_root, jobs_dir=tmp_path)
    )

    with pytest.raises(JobServiceError, match="Unsupported install_from"):
        run_one(
            service,
            "features/cli/attach.feature",
            scenario=UNIT_SCENARIO,
            release="jammy",
            machine_type="lxd-container",
            install_from="custom",
        )


def test_a_job_records_the_repo_it_ran_in(tmp_path):
    repo_root = make_repo_with_feature(tmp_path, "features/cli/attach.feature")
    launcher = FakeJobLauncher()
    service = _make_service(
        FakeWorkspace(
            repo_root=repo_root,
            jobs_dir=tmp_path,
            repo_state=RepoState(
                commit="deadbeef", branch="main", dirty=False
            ),
        ),
        launcher=launcher,
    )

    result = run_one(
        service,
        "features/cli/attach.feature",
        scenario=UNIT_SCENARIO,
        release="jammy",
        machine_type="lxd-container",
    ).model_dump(mode="json")

    store = LocalJobResultStoreFactory().bind(tmp_path)
    record = store.read_record(result["job_id"])
    assert record.repo == RepoState(
        root=str(repo_root), commit="deadbeef", branch="main", dirty=False
    )


def test_a_repo_root_override_runs_there_but_files_stay_with_the_server(
    tmp_path,
):
    other_checkout = make_repo_with_feature(
        tmp_path, "features/cli/sample.feature", name="worktree"
    )
    server_jobs = tmp_path / "server-state" / "jobs"
    server_jobs.mkdir(parents=True)
    launcher = FakeJobLauncher()
    service = _make_service(
        FakeWorkspace(repo_root=None, jobs_dir=server_jobs), launcher=launcher
    )

    result = run_one(
        service,
        "features/cli/sample.feature",
        scenario=UNIT_SCENARIO,
        release="jammy",
        machine_type="lxd-container",
        repo_root=str(other_checkout),
    ).model_dump(mode="json")

    assert result["state"] == "running"
    assert launcher.calls[0]["cwd"] == str(other_checkout)
    assert (server_jobs / result["job_id"] / "job.json").is_file()
    record = json.loads(
        (job_file(server_jobs, result["job_id"], "job.json")).read_text()
    )
    assert record["repo"]["root"] == str(other_checkout)


def test_run_jobs_does_not_reference_combo_formatter(tmp_path):
    repo_root = _make_repo_with_outline(tmp_path)
    launcher = FakeJobLauncher()
    service = _make_service(
        FakeWorkspace(repo_root=repo_root, jobs_dir=tmp_path),
        launcher=launcher,
    )

    run_one(
        service,
        "features/cli/attach.feature",
        scenario="Attach on a machine",
        release="jammy",
        machine_type="lxd-container",
    ).model_dump(mode="json")

    call = launcher.calls[0]
    assert (
        "features.behave_combo_formatter:ComboFormatter" not in call["command"]
    )
    assert call["command"][-2:] == ["-f", "plain"]


def test_run_jobs_rejects_invalid_repo_root():
    service = _make_service(
        FakeWorkspace(repo_root_error="Invalid repo_root: bad")
    )

    with pytest.raises(JobServiceError, match="Invalid repo_root"):
        run_one(
            service,
            "features/cli/attach.feature",
            scenario=UNIT_SCENARIO,
            release="jammy",
            machine_type="lxd-container",
            repo_root="/bad",
        )


def test_run_jobs_refuses_an_unknown_machine_type(tmp_path):
    repo_root = make_repo_with_feature(tmp_path, "features/cli/attach.feature")
    service = _make_service(
        FakeWorkspace(repo_root=repo_root, jobs_dir=tmp_path)
    )

    with pytest.raises(JobServiceError, match="Unsupported machine_type"):
        run_one(
            service,
            "features/cli/attach.feature",
            scenario=UNIT_SCENARIO,
            release="jammy",
            machine_type="lxd-ctr",
        )


@pytest.mark.parametrize("machine_type", ["azure.generic", "aws.pro-fips"])
def test_run_jobs_rejects_cloud_machine_type_by_default(
    tmp_path, machine_type
):
    repo_root = make_repo_with_feature(tmp_path, "features/cli/attach.feature")
    service = _make_service(
        FakeWorkspace(repo_root=repo_root, jobs_dir=tmp_path)
    )

    with pytest.raises(
        JobServiceError,
        match="cloud machine types are disabled.*max_jobs.cloud",
    ):
        run_one(
            service,
            "features/cli/attach.feature",
            scenario=UNIT_SCENARIO,
            release="jammy",
            machine_type=machine_type,
        )


def test_run_jobs_rejects_a_disabled_pool_naming_the_setting(tmp_path):
    repo_root = make_repo_with_feature(tmp_path, "features/cli/attach.feature")
    service = _make_service(
        FakeWorkspace(repo_root=repo_root, jobs_dir=tmp_path),
        max_jobs={Pool.WSL: 0},
    )

    with pytest.raises(JobServiceError, match="max_jobs.wsl"):
        start(service, "wsl")


def test_a_job_with_a_free_lane_starts_at_once(tmp_path):
    repo_root = make_repo_with_feature(tmp_path, "features/cli/attach.feature")
    service = _make_service(
        FakeWorkspace(repo_root=repo_root, jobs_dir=tmp_path),
        max_jobs={Pool.CLOUD: 1},
    )

    result = start(service, "azure.generic")

    assert (result["state"], result["queue_position"]) == ("running", None)


def queue_service(tmp_path, launcher, ids, ports=None, **max_jobs):
    """A service whose jobs get ``ids`` in turn, with ``max_jobs`` per
    pool, and any other ``ports``."""
    repo_root = make_repo_with_feature(tmp_path, "features/cli/attach.feature")
    issued = iter(ids)
    return _make_service(
        FakeWorkspace(repo_root=repo_root, jobs_dir=tmp_path),
        max_jobs={Pool(pool): count for pool, count in max_jobs.items()},
        launcher=launcher,
        new_job_id=lambda: next(issued),
        **(ports or {}),
    )


def test_a_job_with_no_free_lane_is_queued(tmp_path):
    service = queue_service(tmp_path, FakeJobLauncher(tmp_path), ["j1", "j2"])
    start(service, "lxd-container")

    second = start(service, "lxd-container")

    assert (second["state"], second["queue_position"]) == ("queued", 1)


def test_a_full_pool_leaves_other_pools_free(tmp_path):
    service = queue_service(
        tmp_path, FakeJobLauncher(tmp_path), ["w1", "w2", "l1"], lxd=2, wsl=1
    )
    start(service, "wsl")

    second_wsl = start(service, "wsl")
    lxd = start(service, "lxd-container")

    assert second_wsl["state"] == "queued"
    assert lxd["state"] == "running"


def test_a_freed_lane_goes_to_the_oldest_queued_job(tmp_path):
    launcher = FakeJobLauncher(tmp_path)
    clock = iter(["T1", "T2", "T3", "T4", "T5", "T6"])
    service = queue_service(tmp_path, launcher, ["j1", "j2", "j3"])
    service._now_utc = lambda: next(clock)
    start(service, "lxd-container")
    start(service, "lxd-container")
    start(service, "lxd-container")

    launcher.finish("j1")
    service.reconcile()

    assert [call["job_id"] for call in launcher.calls] == ["j1", "j2"]
    assert service.job_status("j3").queue_position == 1


def test_a_launch_that_fails_ends_the_job_with_the_reason(tmp_path):
    lanes = FakeLanePool()
    repo_root = make_repo_with_feature(tmp_path, "features/cli/attach.feature")
    service = _make_service(
        FakeWorkspace(repo_root=repo_root, jobs_dir=tmp_path),
        lanes=lanes,
        launcher=FakeJobLauncher(tmp_path, error=JobStartError("boom")),
        new_job_id=lambda: JOB_ID,
    )

    result = start(service, "lxd-container")

    assert result["state"] == "finished"
    status = service.job_status(JOB_ID)
    assert (status.outcome, status.reason) == (
        Outcome.ERROR,
        "Could not start: boom",
    )
    assert lanes.busy(Pool.LXD) == 0


def test_a_queued_job_can_be_killed_and_never_starts(tmp_path):
    launcher = FakeJobLauncher(tmp_path)
    service = queue_service(tmp_path, launcher, ["j1", "j2"])
    start(service, "lxd-container")
    start(service, "lxd-container")

    killed = service.kill_job("j2")
    launcher.finish("j1")
    service.reconcile()

    assert killed.killed is True
    status = service.job_status("j2")
    assert (status.state, status.interruption) == ("interrupted", "killed")
    assert [call["job_id"] for call in launcher.calls] == ["j1"]


def test_a_wait_that_runs_out_returns_the_queued_job(tmp_path):
    service = queue_service(tmp_path, FakeJobLauncher(tmp_path), ["j1", "j2"])
    clock = iter([0.0, 10.0])
    service._monotonic = lambda: next(clock)
    start(service, "lxd-container")
    start(service, "lxd-container")

    result = service.wait_for_jobs(
        ["j2"], max_wait_seconds=5, poll_interval_seconds=1
    )

    assert (result.jobs[0].state, result.timed_out) == ("queued", True)


def test_a_job_gets_behave_settings_only_from_the_config(tmp_path):
    repo_root = make_repo_with_feature(tmp_path, "features/cli/attach.feature")
    launcher = FakeJobLauncher(tmp_path)
    service = _make_service(
        FakeWorkspace(
            repo_root=repo_root,
            jobs_dir=tmp_path,
            env={"PATH": "/bin", "UACLIENT_BEHAVE_CUSTOM_PPA": "inherited"},
        ),
        config=FakeConfigStore(behave={"contract_token": "secret"}),
        launcher=launcher,
        new_job_id=lambda: JOB_ID,
    )

    start(service, "lxd-container")

    env = launcher.calls[0]["env"]
    assert env["UACLIENT_BEHAVE_CONTRACT_TOKEN"] == "secret"
    assert "UACLIENT_BEHAVE_CUSTOM_PPA" not in env
    assert env["PATH"] == "/bin"


def test_a_job_records_its_config_without_secret_values(tmp_path):
    repo_root = make_repo_with_feature(tmp_path, "features/cli/attach.feature")
    service = _make_service(
        FakeWorkspace(repo_root=repo_root, jobs_dir=tmp_path),
        config=FakeConfigStore(
            behave={"contract_token": "secret", "custom_ppa": "ppa:x/y"}
        ),
        launcher=FakeJobLauncher(tmp_path),
        new_job_id=lambda: JOB_ID,
    )

    start(service, "lxd-container")

    record = LocalJobResultStore(tmp_path).read_record(JOB_ID)
    assert record.config == {
        "contract_token": "<set>",
        "custom_ppa": "ppa:x/y",
    }


def test_an_invalid_config_is_reported_by_name(tmp_path):
    service = job_service(
        tmp_path,
        FakeJobLauncher(tmp_path),
        config=FakeConfigStore(error="config.json: unknown pool"),
    )

    with pytest.raises(JobServiceError, match="unknown pool"):
        service.reconcile()


# ---- one job, read from its files and its lock ----


JOB_ID = "job-under-test"


OTHER_JOB_ID = "job-from-another-run"


def launched(tmp_path, job_id=JOB_ID, launch=True, **record):
    """A job as the service queued it, and launched it unless ``launch`` is
    false: its request, then its record."""
    fields = dict(
        job_id=job_id,
        feature="features/cli/attach.feature",
        scenario=UNIT_SCENARIO,
        release="jammy",
        machine_type="lxd-container",
    )
    fields.update(record)
    started_at = fields.pop("started_at", "T0")
    queued_at = fields.pop("queued_at", started_at)
    store = LocalJobResultStore(tmp_path)
    store.write_request(job_id, JobRequest(queued_at=queued_at, **fields))
    if launch:
        store.write_record(job_id, JobRecord(started_at=started_at, **fields))


def job_service(tmp_path, launcher, **kwargs):
    return _make_service(
        FakeWorkspace(repo_root=tmp_path, jobs_dir=tmp_path),
        launcher=launcher,
        **kwargs,
    )


# A failing step of the unit's one instance.
FAILURE = Failure(
    instance="features/cli/attach.feature:10",
    step="Then it works",
    status="failed",
    message="boom",
    truncated=False,
    traceback="",
)


# A result.json no reader can parse, and why.
UNREADABLE_RESULT = "not json"
UNREADABLE_RESULT_ERROR = "result: not JSON: Expecting value at line 1"


def arrange(tmp_path, state):
    """A job in ``state``, and the launcher that knows of it."""
    launched(tmp_path, launch=state != JobState.QUEUED)
    launcher = FakeJobLauncher(tmp_path)
    if state == JobState.RUNNING:
        launcher.running.add(JOB_ID)
    elif state == JobState.FINISHED:
        launcher.finish(JOB_ID)
    elif state == JobState.UNREADABLE:
        job_file(tmp_path, JOB_ID, "result.json").write_text(UNREADABLE_RESULT)
    job_file(tmp_path, JOB_ID, "stdout.log").write_text("line1\nline2\n")
    return launcher


# What a status read reports for a job in each state.
STATUS_OF = {
    JobState.QUEUED: ("queued", None),
    JobState.RUNNING: ("running", None),
    JobState.FINISHED: ("finished", Outcome.PASSED),
    JobState.INTERRUPTED: ("interrupted", None),
    JobState.UNREADABLE: ("unreadable", None),
}


def test_every_job_state_has_an_expected_status():
    assert set(STATUS_OF) == set(JobState)


@pytest.mark.parametrize("state, expected", STATUS_OF.items(), ids=str)
def test_job_status_reads_the_state_off_disk(tmp_path, state, expected):
    service = job_service(tmp_path, arrange(tmp_path, state))

    row = service.job_status(JOB_ID)

    assert (row.state, row.outcome) == expected


PASSED_ROW = InstanceResult(
    id="features/cli/attach.feature:9",
    name="Attach -- @1.1 rows",
    status=InstanceStatus.PASSED,
)
FAILED_ROW = InstanceResult(
    id="features/cli/attach.feature:10",
    name="Attach -- @1.2 rows",
    status=InstanceStatus.FAILED,
)
FRAMES = 'Traceback (most recent call last):\n  File "steps.py", line 4'
FAILURE_WITH_FRAMES = FAILURE.model_copy(update={"traceback": FRAMES})


def failed_job(tmp_path):
    """A finished job with one instance passed and one failed."""
    launched(
        tmp_path,
        queued_at="T0",
        started_at="T1",
        install_from="proposed",
        campaign_id="1234567",
        repo=RepoState(root="/repo", commit="abc"),
        config={"contract_token": "<set>"},
    )
    launcher = FakeJobLauncher(tmp_path)
    launcher.finish(
        JOB_ID,
        Outcome.FAILED,
        returncode=1,
        instances=[PASSED_ROW, FAILED_ROW],
        failures=[FAILURE_WITH_FRAMES],
    )
    return job_service(tmp_path, launcher)


def test_a_brief_row_shows_what_did_not_pass_without_tracebacks(tmp_path):
    service = failed_job(tmp_path)

    row = service.job_status(JOB_ID)

    assert row.model_dump(mode="json") == {
        "job_id": JOB_ID,
        "state": "finished",
        "interruption": None,
        "error": "",
        "feature": "features/cli/attach.feature",
        "scenario": UNIT_SCENARIO,
        "release": "jammy",
        "machine_type": "lxd-container",
        "outcome": "failed",
        "reason": "",
        "campaign_id": "1234567",
        "queue_position": None,
        "finished_at": "T1",
        "instances": [
            InstanceSummary(
                id=FAILED_ROW.id, status=InstanceStatus.FAILED
            ).model_dump(mode="json")
        ],
        "failures": [
            FailureSummary(
                instance=FAILURE.instance,
                step=FAILURE.step,
                status=FAILURE.status,
                message=FAILURE.message,
                truncated=False,
            ).model_dump(mode="json")
        ],
    }


def test_an_unreadable_result_keeps_the_unit_and_says_why(tmp_path):
    service = job_service(tmp_path, arrange(tmp_path, JobState.UNREADABLE))

    row = service.job_status(JOB_ID)

    assert row.model_dump(mode="json") == {
        "job_id": JOB_ID,
        "state": "unreadable",
        "interruption": None,
        "error": UNREADABLE_RESULT_ERROR,
        "feature": "features/cli/attach.feature",
        "scenario": UNIT_SCENARIO,
        "release": "jammy",
        "machine_type": "lxd-container",
        "outcome": None,
        "reason": "",
        "campaign_id": "",
        "queue_position": None,
        "finished_at": None,
        "instances": [],
        "failures": [],
    }


def test_a_job_whose_request_cannot_be_read_is_listed_by_id(tmp_path):
    job_file(tmp_path, JOB_ID, "request.json").write_text("[]")
    service = job_service(tmp_path, FakeJobLauncher(tmp_path))

    listing = service.list_jobs(job_ids=[JOB_ID])

    assert listing.jobs == [
        JobRow(
            job_id=JOB_ID,
            state=JobState.UNREADABLE,
            error="request: not a JSON object",
        )
    ]


def test_a_unit_filter_leaves_out_a_job_whose_request_cannot_be_read(
    tmp_path,
):
    launched(tmp_path, job_id=OTHER_JOB_ID)
    job_file(tmp_path, JOB_ID, "request.json").write_text("[]")
    service = job_service(tmp_path, FakeJobLauncher(tmp_path))

    listing = service.list_jobs(release="jammy")

    assert [row.job_id for row in listing.jobs] == [OTHER_JOB_ID]


def test_the_state_filter_finds_unreadable_jobs(tmp_path):
    launcher = arrange(tmp_path, JobState.UNREADABLE)
    launched(tmp_path, job_id=OTHER_JOB_ID)
    launcher.finish(OTHER_JOB_ID)
    service = job_service(tmp_path, launcher)

    listing = service.list_jobs(state="unreadable")

    assert [row.job_id for row in listing.jobs] == [JOB_ID]


def test_reconcile_skips_a_queued_job_it_cannot_read(tmp_path, caplog):
    job_file(tmp_path, JOB_ID, "request.json").write_text("[]")
    launched(tmp_path, job_id=OTHER_JOB_ID, launch=False)
    launcher = FakeJobLauncher(tmp_path)
    service = job_service(tmp_path, launcher)

    service.reconcile()

    assert [call["job_id"] for call in launcher.calls] == [OTHER_JOB_ID]
    assert caplog.messages == [
        f"job {JOB_ID} cannot be read: request: not a JSON object"
    ]


def test_a_full_row_adds_everything_the_job_s_files_hold(tmp_path):
    service = failed_job(tmp_path)

    row = service.job_status(JOB_ID, full=True)

    assert row == FullJobRow(
        job_id=JOB_ID,
        state=JobState.FINISHED,
        feature="features/cli/attach.feature",
        scenario=UNIT_SCENARIO,
        release="jammy",
        machine_type="lxd-container",
        outcome=Outcome.FAILED,
        campaign_id="1234567",
        finished_at="T1",
        instances=[PASSED_ROW, FAILED_ROW],
        failures=[FAILURE_WITH_FRAMES],
        returncode=1,
        queued_at="T0",
        started_at="T1",
        install_from="proposed",
        repo=RepoState(root="/repo", commit="abc"),
        config={"contract_token": "<set>"},
    )


def test_a_queued_job_s_row_has_its_place_in_the_queue(tmp_path):
    service = queue_service(tmp_path, FakeJobLauncher(tmp_path), ["j1", "j2"])
    start(service, "lxd-container")
    start(service, "lxd-container")

    row = service.job_status("j2", full=True)

    assert (row.queue_position, row.started_at, row.repo) == (1, None, None)


def test_a_killed_job_is_interrupted_whatever_its_command_returned(tmp_path):
    launched(tmp_path)
    launcher = FakeJobLauncher(tmp_path)
    launcher.finish(JOB_ID, returncode=0, killed=True)
    service = job_service(tmp_path, launcher)

    status = service.job_status(JOB_ID)

    assert (status.state, status.interruption, status.outcome) == (
        "interrupted",
        "killed",
        None,
    )


def test_reading_a_job_never_writes_its_result(tmp_path):
    # The job process alone records a result; the server only reads it.
    launcher = arrange(tmp_path, JobState.RUNNING)
    service = job_service(tmp_path, launcher)

    service.job_status(JOB_ID)
    service.list_jobs()

    assert not job_file(tmp_path, JOB_ID, "result.json").exists()


def test_a_wait_returns_once_the_job_ends(tmp_path):
    launcher = arrange(tmp_path, JobState.RUNNING)
    service = job_service(
        tmp_path,
        launcher,
        sleep=lambda seconds: launcher.finish(JOB_ID),
    )

    result = service.wait_for_jobs(
        [JOB_ID], max_wait_seconds=5, poll_interval_seconds=0.01
    )

    assert (
        result.jobs[0].state,
        result.jobs[0].outcome,
        result.timed_out,
    ) == (
        "finished",
        Outcome.PASSED,
        False,
    )


def test_a_wait_returns_an_interrupted_job(tmp_path):
    launcher = arrange(tmp_path, JobState.RUNNING)
    service = job_service(
        tmp_path, launcher, sleep=lambda seconds: launcher.crash(JOB_ID)
    )

    result = service.wait_for_jobs(
        [JOB_ID], max_wait_seconds=5, poll_interval_seconds=0.01
    )

    assert (result.jobs[0].state, result.jobs[0].interruption) == (
        "interrupted",
        "died",
    )


def test_a_wait_times_out_on_a_running_job(tmp_path):
    launcher = arrange(tmp_path, JobState.RUNNING)
    clock = iter([0.0, 0.0, 10.0])
    service = job_service(tmp_path, launcher, monotonic=lambda: next(clock))

    result = service.wait_for_jobs(
        [JOB_ID], max_wait_seconds=5, poll_interval_seconds=1
    )

    assert (result.jobs[0].state, result.timed_out) == ("running", True)


def test_a_full_wait_returns_the_full_row(tmp_path):
    service = failed_job(tmp_path)

    result = service.wait_for_jobs([JOB_ID], max_wait_seconds=1, full=True)

    assert result.jobs[0] == service.job_status(JOB_ID, full=True)


@pytest.mark.parametrize(
    "call",
    [
        lambda service: service.wait_for_jobs(["nope"], max_wait_seconds=1),
        lambda service: service.job_status("nope"),
        lambda service: service.job_logs("nope"),
        lambda service: service.job_errors("nope"),
        lambda service: service.kill_job("nope"),
        lambda service: service.list_jobs(job_ids=["nope"]),
    ],
    ids=["wait", "status", "logs", "errors", "kill", "list"],
)
def test_an_unknown_job_id_is_actionable(tmp_path, call):
    service = job_service(tmp_path, FakeJobLauncher(tmp_path))

    with pytest.raises(UnknownJobError, match="list_jobs"):
        call(service)


# What kill_job does to a job in each state.
KILL_OF = {
    JobState.QUEUED: (True, "before it started"),
    JobState.RUNNING: (True, "Kill sent"),
    JobState.FINISHED: (False, "already finished"),
    JobState.INTERRUPTED: (False, "already been interrupted"),
    JobState.UNREADABLE: (False, "already ended"),
}


def test_every_job_state_has_an_expected_kill():
    assert set(KILL_OF) == set(JobState)


@pytest.mark.parametrize("state, expected", KILL_OF.items(), ids=str)
def test_kill_job_by_state(tmp_path, state, expected):
    launcher = arrange(tmp_path, state)
    service = job_service(tmp_path, launcher)

    result = service.kill_job(JOB_ID)

    killed, message = expected
    assert result.killed is killed
    assert message in result.message
    signalled = state == JobState.RUNNING
    assert launcher.killed == ([JOB_ID] if signalled else [])


def test_a_job_process_that_cannot_be_reached_is_reported(tmp_path):
    launched(tmp_path)
    launcher = FakeJobLauncher(tmp_path, unkillable={JOB_ID})
    launcher.running.add(JOB_ID)
    service = job_service(tmp_path, launcher)

    result = service.kill_job(JOB_ID)

    assert result.killed is False
    assert "could not be reached" in result.message


# ---- logs, errors and artifacts ----


def logged(tmp_path, text):
    launched(tmp_path)
    log = job_file(tmp_path, JOB_ID, "stdout.log")
    log.write_text(text, encoding="utf-8")
    return log


def test_get_logs_returns_tail(tmp_path):
    logged(tmp_path, "l1\nl2\nl3\n")
    service = job_service(tmp_path, FakeJobLauncher(tmp_path))

    result = service.job_logs(JOB_ID, lines=2).model_dump(mode="json")

    assert result["text"] == "2: l2\n3: l3"
    assert result["total_lines"] == 3


def test_get_logs_searches_with_context(tmp_path):
    logged(
        tmp_path,
        "ok\nTraceback (most recent call last):\n  x\nKeyError: k\nok\n",
    )
    service = job_service(tmp_path, FakeJobLauncher(tmp_path))

    result = service.job_logs(
        JOB_ID, pattern="traceback|error", context=0
    ).model_dump(mode="json")

    assert (
        result["text"]
        == "2: Traceback (most recent call last):\n--\n4: KeyError: k"
    )
    assert result["matches"] == 2


def test_get_logs_rejects_an_invalid_pattern(tmp_path):
    logged(tmp_path, "ok\n")
    service = job_service(tmp_path, FakeJobLauncher(tmp_path))

    with pytest.raises(JobServiceError, match="invalid pattern"):
        service.job_logs(JOB_ID, pattern="(")


def test_get_logs_clamps_lines_above_max(tmp_path):
    logged(tmp_path, "l1\nl2\nl3\n")
    service = job_service(tmp_path, FakeJobLauncher(tmp_path))

    result = service.job_logs(JOB_ID, lines=MAX_LOG_LINES + 1000)

    assert result.lines_clamped is True


def test_get_logs_rejects_non_positive_lines(tmp_path):
    logged(tmp_path, "l1\n")
    service = job_service(tmp_path, FakeJobLauncher(tmp_path))

    with pytest.raises(JobServiceError, match="positive"):
        service.job_logs(JOB_ID, lines=0)


def test_get_logs_of_a_job_with_no_log_yet_is_an_error(tmp_path):
    launched(tmp_path)
    service = job_service(tmp_path, FakeJobLauncher(tmp_path))

    with pytest.raises(JobServiceError, match="No log file"):
        service.job_logs(JOB_ID)


def test_get_errors_digests_the_log(tmp_path):
    logged(
        tmp_path,
        "    Given a machine ... error in 0.1s\n"
        "Traceback (most recent call last):\n"
        '  File "steps.py", line 4, in given\n'
        "KeyError: 'base'\n"
        "\n"
        "Errored scenarios:\n"
        "  f.feature:1  s\n"
        "\n"
        "0 features passed, 0 failed, 1 error, 0 skipped\n"
        "Took 0min 0.002s\n",
    )
    service = job_service(tmp_path, FakeJobLauncher(tmp_path))

    result = service.job_errors(JOB_ID).model_dump(mode="json")

    assert result["finished"] is True
    assert result["errors_total"] == 1
    (region,) = result["errors"]
    assert region["kind"] == "traceback"
    assert region["exception"] == "KeyError: 'base'"
    assert region["step"] == {
        "line": 1,
        "text": "Given a machine ... error in 0.1s",
    }
    assert result["summary"]["first_line"] == 6


# ---- listing ----


def listed(tmp_path, launcher, job_id, queued_at, state, **request):
    launched(
        tmp_path,
        job_id=job_id,
        queued_at=queued_at,
        launch=state != JobState.QUEUED,
        **request,
    )
    if state == JobState.RUNNING:
        launcher.running.add(job_id)
    elif state == JobState.FINISHED:
        launcher.finish(job_id)


def test_list_jobs_reads_every_job_off_disk(tmp_path):
    launcher = FakeJobLauncher(tmp_path)
    listed(tmp_path, launcher, "a-running", "T1", JobState.RUNNING)
    listed(tmp_path, launcher, "b-done", "T2", JobState.FINISHED)
    listed(tmp_path, launcher, "c-gone", "T3", JobState.INTERRUPTED)
    service = job_service(tmp_path, launcher)

    result = service.list_jobs()

    assert {(job.job_id, job.state) for job in result.jobs} == {
        ("a-running", JobState.RUNNING),
        ("b-done", JobState.FINISHED),
        ("c-gone", JobState.INTERRUPTED),
    }


def test_open_jobs_come_first_then_ended_ones_most_recent_first(tmp_path):
    launcher = FakeJobLauncher(tmp_path)
    listed(tmp_path, launcher, "old-done", "T1", JobState.FINISHED)
    listed(tmp_path, launcher, "running", "T2", JobState.RUNNING)
    listed(tmp_path, launcher, "new-done", "T3", JobState.FINISHED)
    listed(tmp_path, launcher, "queued", "T4", JobState.QUEUED)
    service = job_service(tmp_path, launcher)

    result = service.list_jobs()

    assert [job.job_id for job in result.jobs] == [
        "queued",
        "running",
        "new-done",
        "old-done",
    ]


def test_the_limit_caps_the_whole_list(tmp_path):
    launcher = FakeJobLauncher(tmp_path)
    listed(tmp_path, launcher, "running", "T0", JobState.RUNNING)
    for number in range(DEFAULT_JOB_LIST_LIMIT):
        listed(
            tmp_path,
            launcher,
            "done-{:02d}".format(number),
            "T{:02d}".format(number + 1),
            JobState.FINISHED,
        )
    service = job_service(tmp_path, launcher)

    result = service.list_jobs()

    assert result.jobs[0].job_id == "running"
    assert (len(result.jobs), result.total, result.truncated) == (
        DEFAULT_JOB_LIST_LIMIT,
        DEFAULT_JOB_LIST_LIMIT + 1,
        True,
    )


def test_list_jobs_is_not_truncated_under_the_limit(tmp_path):
    launcher = FakeJobLauncher(tmp_path)
    listed(tmp_path, launcher, "done", "T1", JobState.FINISHED)
    service = job_service(tmp_path, launcher)

    result = service.list_jobs(limit=5)

    assert (result.total, result.truncated) == (1, False)


def test_list_jobs_limit_is_clamped_when_too_high(tmp_path):
    service = job_service(tmp_path, FakeJobLauncher(tmp_path))

    result = service.list_jobs(limit=MAX_JOB_LIST_LIMIT + 1)

    assert result.limit_clamped is True


def test_list_jobs_rejects_a_non_positive_limit(tmp_path):
    service = job_service(tmp_path, FakeJobLauncher(tmp_path))

    with pytest.raises(JobServiceError):
        service.list_jobs(limit=0)


def test_list_jobs_shows_the_pools(tmp_path):
    service = job_service(tmp_path, FakeJobLauncher(tmp_path))

    result = service.list_jobs()

    assert [pool.pool for pool in result.pools] == [p.value for p in Pool]


def test_a_full_listing_has_full_rows(tmp_path):
    service = failed_job(tmp_path)

    result = service.list_jobs(full=True)

    assert result.jobs == [service.job_status(JOB_ID, full=True)]


def test_list_jobs_filters_by_job_id(tmp_path):
    launcher = FakeJobLauncher(tmp_path)
    listed(tmp_path, launcher, JOB_ID, "T1", JobState.FINISHED)
    listed(tmp_path, launcher, OTHER_JOB_ID, "T2", JobState.FINISHED)
    service = job_service(tmp_path, launcher)

    result = service.list_jobs(job_ids=[JOB_ID])

    assert [r.job_id for r in result.jobs] == [JOB_ID]


def test_list_jobs_filters_by_feature_file_newest_first(tmp_path):
    launcher = FakeJobLauncher(tmp_path)
    for job_id, feature, queued in [
        ("older", "features/a.feature", "T1"),
        ("newer", "features/a.feature", "T2"),
        ("other", "features/b.feature", "T3"),
    ]:
        listed(
            tmp_path,
            launcher,
            job_id,
            queued,
            JobState.FINISHED,
            feature=feature,
        )
    service = job_service(tmp_path, launcher)

    result = service.list_jobs(feature="features/a.feature")

    assert [r.job_id for r in result.jobs] == ["newer", "older"]


def test_list_jobs_filters_by_state(tmp_path):
    launcher = FakeJobLauncher(tmp_path)
    launched(tmp_path, job_id=JOB_ID)
    launched(tmp_path, job_id=OTHER_JOB_ID)
    launcher.running.add(OTHER_JOB_ID)
    service = job_service(tmp_path, launcher)

    result = service.list_jobs(state="interrupted")

    assert [r.job_id for r in result.jobs] == [JOB_ID]


def test_list_jobs_rejects_an_invalid_state(tmp_path):
    service = job_service(tmp_path, FakeJobLauncher(tmp_path))

    with pytest.raises(JobServiceError):
        service.list_jobs(state="bogus")


def test_list_jobs_refuses_a_value_neither_catalog_nor_job_has(tmp_path):
    launched(tmp_path)
    service = job_service(tmp_path, FakeJobLauncher(tmp_path))

    with pytest.raises(JobServiceError):
        service.list_jobs(release="nobel")


def test_list_jobs_accepts_a_value_only_a_job_has(tmp_path):
    # A job run from another checkout names a feature this one lacks.
    launched(tmp_path, feature="features/elsewhere.feature")
    service = job_service(tmp_path, FakeJobLauncher(tmp_path))

    result = service.list_jobs(feature="features/elsewhere.feature")

    assert [r.job_id for r in result.jobs] == [JOB_ID]


def test_list_jobs_refuses_a_file_that_cannot_be_parsed(tmp_path):
    service = unreadable_checkout(tmp_path)

    with pytest.raises(UnreadableFeatureError) as error:
        service.list_jobs(feature=BROKEN.path)

    assert error.value.feature == BROKEN


def test_list_jobs_filters_by_a_broken_file_a_job_ran(tmp_path):
    # The job ran before the file broke, so its results are still there.
    launched(tmp_path, feature=BROKEN.path)
    service = unreadable_checkout(tmp_path)

    result = service.list_jobs(feature=BROKEN.path)

    assert [r.job_id for r in result.jobs] == [JOB_ID]


def test_list_jobs_accepts_a_catalog_value_no_job_has(tmp_path):
    repo_root = _make_repo_with_outline(tmp_path)
    service = _make_service(
        FakeWorkspace(repo_root=repo_root, jobs_dir=tmp_path / "jobs"),
        launcher=FakeJobLauncher(tmp_path / "jobs"),
    )

    result = service.list_jobs(release="resolute")

    assert result.jobs == []


# Every read of one job, by its id.
JOB_READS = {
    "status": lambda service: service.job_status(JOB_ID, full=True),
    "wait": lambda service: service.wait_for_jobs(
        [JOB_ID], max_wait_seconds=1, full=True
    ),
    "list": lambda service: service.list_jobs(full=True),
    "errors": lambda service: service.job_errors(JOB_ID),
    "logs": lambda service: service.job_logs(JOB_ID),
}


@pytest.mark.parametrize("read", JOB_READS.values(), ids=list(JOB_READS))
def test_no_job_read_names_a_path_in_the_state_directory(tmp_path, read):
    # A job's contents are reached by its id, never by a path to open.
    jobs_dir = tmp_path / "state" / "jobs"
    launched(jobs_dir)
    launcher = FakeJobLauncher(jobs_dir)
    launcher.finish(JOB_ID, Outcome.FAILED, log="it broke\n")
    service = job_service(jobs_dir, launcher)

    response = read(service).model_dump_json()

    assert str(jobs_dir) not in response


# -- several jobs in one call -------------------------------------------

# Two combos of the unit fixture's scenario, both in the lxd pool.
JAMMY_CONTAINER = Combo(release="jammy", machine_type="lxd-container")
NOBLE_VM = Combo(release="noble", machine_type="lxd-vm")
# A combo the unit fixture's scenario does not run on.
FOCAL_CONTAINER = Combo(release="focal", machine_type="lxd-container")


def job_dirs(jobs_dir, *besides):
    """Every job's directory under ``jobs_dir``, leaving out ``besides``."""
    return sorted(
        path.name for path in jobs_dir.iterdir() if path.name not in besides
    )


def test_run_jobs_queues_one_job_per_combo_in_order(tmp_path):
    service = queue_service(tmp_path, FakeJobLauncher(tmp_path), ["j1", "j2"])

    started = service.run_jobs(
        ATTACH_PATH, UNIT_SCENARIO, [JAMMY_CONTAINER, NOBLE_VM]
    )

    # The lxd pool has one lane, so the second job waits for the first.
    assert started == RunJobsResponse(
        jobs=[
            StartedJob(job_id="j1", state=JobState.RUNNING),
            StartedJob(job_id="j2", state=JobState.QUEUED, queue_position=1),
        ]
    )
    assert [
        (row.job_id, row.release, row.machine_type)
        for row in (service.job_status("j1"), service.job_status("j2"))
    ] == [("j1", "jammy", "lxd-container"), ("j2", "noble", "lxd-vm")]


@pytest.mark.parametrize(
    "combos",
    [
        pytest.param(
            [JAMMY_CONTAINER, FOCAL_CONTAINER], id="a combo of no unit"
        ),
        pytest.param(
            [JAMMY_CONTAINER, JAMMY_CONTAINER], id="a repeated combo"
        ),
        pytest.param([], id="no combo"),
    ],
)
def test_run_jobs_refuses_a_bad_list_and_queues_nothing(tmp_path, combos):
    launcher = FakeJobLauncher(tmp_path)
    service = queue_service(tmp_path, launcher, ["j1", "j2"])

    with pytest.raises(JobServiceError):
        service.run_jobs(ATTACH_PATH, UNIT_SCENARIO, combos)

    assert (launcher.calls, job_dirs(tmp_path, "repo")) == ([], [])


# More combos than one call takes, each different, so only the limit
# refuses them.
TOO_MANY_COMBOS = [
    Combo(release="r{}".format(n), machine_type="lxd-container")
    for n in range(MAX_JOBS_PER_CALL + 1)
]


def test_run_jobs_refuses_too_many_combos_before_reading_the_feature(
    tmp_path,
):
    service = unreadable_checkout(tmp_path)

    with pytest.raises(JobServiceError) as error:
        service.run_jobs(BROKEN.path, UNIT_SCENARIO, TOO_MANY_COMBOS)

    # Refused for the list itself: reading the broken feature would raise
    # UnreadableFeatureError instead.
    assert type(error.value) is JobServiceError


class SecondInvocationBreaks(FakeFramework):
    """A feature file that parses for the catalog and for the first job,
    then breaks before the second job reads it."""

    def __init__(self, error, **kwargs):
        super().__init__(**kwargs)
        self._error = error
        self._invocations = 0

    def invocation(self, repo_root, unit, report):
        self._invocations += 1
        if self._invocations == 2:
            raise self._error
        return super().invocation(repo_root, unit, report)


# The catalog's attach feature, on both lxd combos.
ATTACH_ON_TWO_COMBOS = dataclasses.replace(
    ATTACH,
    scenarios=[
        dataclasses.replace(
            ATTACH.scenarios[0],
            combos=[
                catalog.Combo("jammy", "lxd-container"),
                catalog.Combo("noble", "lxd-vm"),
            ],
        )
    ],
)


def test_run_jobs_queues_nothing_when_the_feature_breaks_midway(tmp_path):
    broke = catalog.UnreadableFeature(path=ATTACH_PATH, error=PARSE_ERROR)
    launcher = FakeJobLauncher(tmp_path)
    issued = iter(["j1", "j2"])
    service = _make_service(
        FakeWorkspace(repo_root=tmp_path, jobs_dir=tmp_path),
        framework=SecondInvocationBreaks(
            FeatureParseError(broke), catalog=[ATTACH_ON_TWO_COMBOS]
        ),
        launcher=launcher,
        new_job_id=lambda: next(issued),
    )

    with pytest.raises(UnreadableFeatureError) as error:
        service.run_jobs(
            ATTACH_PATH, UNIT_SCENARIO, [JAMMY_CONTAINER, NOBLE_VM]
        )

    assert error.value.feature == broke
    # Neither the first job nor the one whose invocation broke is left.
    assert (launcher.calls, job_dirs(tmp_path)) == ([], [])


class SecondRequestFails(LocalJobResultStore):
    """A job store that cannot write the second job's request."""

    def __init__(self, jobs_dir):
        super().__init__(jobs_dir)
        self._requests = 0

    def write_request(self, job_id, request):
        self._requests += 1
        if self._requests == 2:
            raise OSError("disk full")
        super().write_request(job_id, request)


class SecondRequestFailsFactory:
    def __init__(self):
        self.store = None

    def bind(self, jobs_dir):
        # One store for the whole call, so its count spans every job.
        if self.store is None:
            self.store = SecondRequestFails(jobs_dir)
        return self.store


def test_run_jobs_queues_nothing_when_a_request_cannot_be_written(tmp_path):
    launcher = FakeJobLauncher(tmp_path)
    service = queue_service(
        tmp_path,
        launcher,
        ["j1", "j2"],
        ports=dict(results=SecondRequestFailsFactory()),
    )

    with pytest.raises(JobServiceError):
        service.run_jobs(
            ATTACH_PATH, UNIT_SCENARIO, [JAMMY_CONTAINER, NOBLE_VM]
        )

    assert (launcher.calls, job_dirs(tmp_path, "repo")) == ([], [])


# A clock that moves 10 seconds each time it is read, so every wait in
# these tests reaches its deadline rather than hanging.
def ticking_clock():
    return itertools.count(step=10).__next__


def two_running_jobs(tmp_path, launcher, **ports):
    """A service with jobs j1 and j2 both running, and its clock
    ticking."""
    ports.setdefault("monotonic", ticking_clock())
    service = queue_service(
        tmp_path, launcher, ["j1", "j2"], ports=ports, lxd=2
    )
    service.run_jobs(ATTACH_PATH, UNIT_SCENARIO, [JAMMY_CONTAINER, NOBLE_VM])
    return service


def states(waited):
    return [(row.job_id, row.state) for row in waited.jobs], waited.timed_out


def test_a_wait_until_any_returns_once_one_job_ends(tmp_path):
    launcher = FakeJobLauncher(tmp_path)
    service = two_running_jobs(
        tmp_path, launcher, sleep=lambda seconds: launcher.finish("j2")
    )

    # Long enough for one sleep, not two.
    waited = service.wait_for_jobs(
        ["j1", "j2"], WaitUntil.ANY, max_wait_seconds=15
    )

    assert states(waited) == (
        [("j1", JobState.RUNNING), ("j2", JobState.FINISHED)],
        False,
    )


def test_a_wait_until_all_returns_once_every_job_ends(tmp_path):
    launcher = FakeJobLauncher(tmp_path)
    ending = iter(["j1", "j2"])
    service = two_running_jobs(
        tmp_path,
        launcher,
        sleep=lambda seconds: launcher.finish(next(ending)),
    )

    # Long enough for two sleeps, not three.
    waited = service.wait_for_jobs(
        ["j1", "j2"], WaitUntil.ALL, max_wait_seconds=25
    )

    assert states(waited) == (
        [("j1", JobState.FINISHED), ("j2", JobState.FINISHED)],
        False,
    )


def test_a_job_that_had_already_ended_counts_for_any(tmp_path):
    launcher = FakeJobLauncher(tmp_path)
    sleeps = []
    service = two_running_jobs(tmp_path, launcher, sleep=sleeps.append)
    launcher.finish("j1")

    waited = service.wait_for_jobs(["j1", "j2"], WaitUntil.ANY)

    assert (states(waited), sleeps) == (
        ([("j1", JobState.FINISHED), ("j2", JobState.RUNNING)], False),
        [],
    )


def test_a_wait_until_all_that_runs_out_returns_every_job(tmp_path):
    launcher = FakeJobLauncher(tmp_path)
    service = two_running_jobs(tmp_path, launcher)
    launcher.finish("j1")

    waited = service.wait_for_jobs(
        ["j1", "j2"], WaitUntil.ALL, max_wait_seconds=5
    )

    assert states(waited) == (
        [("j1", JobState.FINISHED), ("j2", JobState.RUNNING)],
        True,
    )


def ended_jobs(tmp_path, job_ids):
    """A service over ``job_ids``, each killed before it started."""
    store = LocalJobResultStore(tmp_path)
    for job_id in job_ids:
        store.write_request(
            job_id, JobRequest(job_id=job_id, machine_type="lxd-container")
        )
        store.write_result(job_id, killed_result("T1"))
    return job_service(tmp_path, FakeJobLauncher(tmp_path))


AT_THE_LIMIT = ["job-{}".format(n) for n in range(MAX_JOBS_PER_CALL)]


def test_a_wait_takes_as_many_jobs_as_the_limit(tmp_path):
    service = ended_jobs(tmp_path, AT_THE_LIMIT)

    waited = service.wait_for_jobs(AT_THE_LIMIT)

    assert [row.job_id for row in waited.jobs] == AT_THE_LIMIT


def test_a_job_named_more_times_than_the_limit_is_returned_once(tmp_path):
    service = ended_jobs(tmp_path, [JOB_ID])

    waited = service.wait_for_jobs([JOB_ID] * (MAX_JOBS_PER_CALL + 1))

    assert [row.job_id for row in waited.jobs] == [JOB_ID]


def test_one_unknown_job_refuses_the_whole_wait(tmp_path):
    sleeps = []
    service = two_running_jobs(
        tmp_path, FakeJobLauncher(tmp_path), sleep=sleeps.append
    )

    with pytest.raises(UnknownJobError):
        service.wait_for_jobs(["j1", "nope"])

    assert sleeps == []


@pytest.mark.parametrize(
    "job_ids",
    [
        pytest.param([], id="no job"),
        pytest.param(
            ["j{}".format(n) for n in range(MAX_JOBS_PER_CALL + 1)],
            id="too many jobs",
        ),
    ],
)
def test_a_wait_refuses_a_bad_list(tmp_path, job_ids):
    service = two_running_jobs(tmp_path, FakeJobLauncher(tmp_path))

    with pytest.raises(JobServiceError) as error:
        service.wait_for_jobs(job_ids)

    # Refused for the list itself, before any job is looked up.
    assert type(error.value) is JobServiceError

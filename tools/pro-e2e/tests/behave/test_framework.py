"""behave as the test framework: the catalog it reads, mapped for the tool."""

import signal

import pytest

from pro_e2e.behave import parser
from pro_e2e.behave.command import build_command
from pro_e2e.behave.framework import BehaveFramework, to_feature
from pro_e2e.jobs.domain import catalog
from pro_e2e.jobs.domain.jobs import Stopping, Unit
from pro_e2e.jobs.messages import Instance
from pro_e2e.jobs.ports import FeatureParseError

SAMPLE_FEATURE = """\
@uses.config.contract_token
Feature: Sample feature

  Scenario Outline: Attach on a machine
    Given a `<release>` `<machine_type>` machine with \
ubuntu-advantage-tools installed
    When I attach

    Examples: ubuntu release
      | release  | machine_type  |
      | jammy    | lxd-container |
      | resolute | lxd-vm        |
"""


def test_the_catalog_is_the_parsed_feature_files(tmp_path):
    (tmp_path / "features").mkdir()
    (tmp_path / "features" / "sample.feature").write_text(SAMPLE_FEATURE)

    features = BehaveFramework().catalog(tmp_path).features

    assert [feature.path for feature in features] == [
        "features/sample.feature"
    ]
    assert features[0].title == "Sample feature"
    assert [s.name for s in features[0].scenarios] == ["Attach on a machine"]


# Not Gherkin: behave finds no feature in it.
NOT_GHERKIN = "not gherkin\n"


def test_a_file_that_cannot_be_parsed_is_in_the_catalog_with_why(tmp_path):
    (tmp_path / "features").mkdir()
    (tmp_path / "features" / "broken.feature").write_text(NOT_GHERKIN)

    found = BehaveFramework().catalog(tmp_path)

    assert found.features == []
    assert [file.path for file in found.unreadable] == [
        "features/broken.feature"
    ]
    assert found.unreadable[0].error


def test_the_invocation_of_a_file_that_cannot_be_parsed_raises(tmp_path):
    (tmp_path / "features").mkdir()
    (tmp_path / "features" / "broken.feature").write_text(NOT_GHERKIN)
    unit = Unit("./features/broken.feature", "Any", "jammy", "lxd-container")

    with pytest.raises(FeatureParseError) as error:
        BehaveFramework().invocation(tmp_path, unit, tmp_path / "report.json")

    assert error.value.feature.path == "features/broken.feature"


def test_every_field_of_a_parsed_feature_reaches_the_catalog():
    parsed = parser.FeatureDetail(
        path="features/cli/attach.feature",
        title="CLI attach",
        tags=["uses.config.contract_token"],
        requires_config=["contract_token"],
        scenarios=[
            parser.ScenarioSummary(
                name="Attach on a machine",
                line=4,
                type="scenario_outline",
                tags=["slow"],
                requires_config=["contract_token"],
                example_columns=["release", "machine_type"],
                combos=[parser.Combo("jammy", "lxd-container")],
                examples=[
                    parser.ExamplesRow(
                        line=10,
                        release="jammy",
                        machine_type="lxd-container",
                        cells=["jammy", "lxd-container"],
                    )
                ],
            )
        ],
    )

    mapped = to_feature(parsed)

    assert mapped == catalog.FeatureDetail(
        path="features/cli/attach.feature",
        title="CLI attach",
        tags=["uses.config.contract_token"],
        requires_config=["contract_token"],
        scenarios=[
            catalog.ScenarioSummary(
                name="Attach on a machine",
                line=4,
                type="scenario_outline",
                tags=["slow"],
                requires_config=["contract_token"],
                example_columns=["release", "machine_type"],
                combos=[catalog.Combo("jammy", "lxd-container")],
                examples=[
                    catalog.ExamplesRow(
                        line=10,
                        combo=catalog.Combo("jammy", "lxd-container"),
                        cells=["jammy", "lxd-container"],
                    )
                ],
            )
        ],
    )


def test_the_invocation_names_the_unit_s_own_instances(tmp_path):
    (tmp_path / "features").mkdir()
    (tmp_path / "features" / "sample.feature").write_text(SAMPLE_FEATURE)
    unit = Unit(
        "./features/sample.feature",
        "Attach on a machine",
        "jammy",
        "lxd-container",
    )

    invocation = BehaveFramework().invocation(
        tmp_path, unit, tmp_path / "report.json"
    )

    assert invocation.instances == [
        Instance(
            id="features/sample.feature:10",
            name="Attach on a machine -- @1.1 ubuntu release",
        )
    ]
    assert invocation.command == build_command(unit, tmp_path / "report.json")


FIVE_MINUTES = 300.0


def test_behave_is_interrupted_and_given_time_to_clean_up():
    stopping = BehaveFramework().stopping()

    # KeyboardInterrupt is how behave aborts a run and still runs its after
    # hooks and cleanups.
    assert stopping == Stopping(
        signal=signal.SIGINT, grace_seconds=FIVE_MINUTES
    )

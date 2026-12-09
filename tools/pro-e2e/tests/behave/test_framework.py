"""behave as the test framework: the catalog it reads through the suite
reader, mapped for the tool."""

import os
import signal
from dataclasses import dataclass

import pytest

from pro_e2e.behave.framework import BehaveFramework, to_feature
from pro_e2e.behave.suite import ReaderError, no_reader
from pro_e2e.jobs.domain import catalog
from pro_e2e.jobs.domain.jobs import Stopping, Unit
from pro_e2e.jobs.messages import Instance
from pro_e2e.jobs.ports import FeatureParseError
from tests.conftest import behave_framework, repo_reader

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

# Valid Gherkin that breaks the suite's conventions: every scenario is an
# outline.
PLAIN_SCENARIO = """\
Feature: Plain

  Scenario: Not an outline
    Given a `jammy` `lxd-container` machine
"""

# Valid Gherkin that breaks the suite's conventions: scenario names are
# unique in a feature.
SHARED_NAME = SAMPLE_FEATURE + SAMPLE_FEATURE.split("\n", 2)[2]

# Rows off the combo on each axis, and rows on it in two tables.
ROWS_ON_SEVERAL_COMBOS = """\
Feature: Sample feature

  Scenario Outline: Attach on a machine
    Given a `<release>` `<machine_type>` machine with \
ubuntu-advantage-tools installed
    When I attach

    Examples: ubuntu release
      | release | machine_type  | service |
      | jammy   | lxd-container | esm     |
      | jammy   | lxd-vm        | esm     |
      | noble   | lxd-container | esm     |
      | jammy   | lxd-container | fips    |

    Examples: proxied
      | release | machine_type  | service   |
      | jammy   | lxd-container | livepatch |
"""

# Not Gherkin: behave finds no feature in it.
NOT_GHERKIN = "not gherkin\n"


class CountingReader:
    """The repository's suite reader, recording each file it reads. It
    lists ``listed`` when given, else what the repository's reader finds."""

    def __init__(self, listed=None):
        self.reads = []
        self._listed = listed

    def feature_paths(self, repo_root):
        if self._listed is not None:
            return list(self._listed)
        return repo_reader().feature_paths(repo_root)

    def read_feature(self, repo_root, path):
        self.reads.append(path)
        return repo_reader().read_feature(repo_root, path)


def write_feature(repo_root, name, text):
    path = repo_root / "features" / name
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text)
    return path


def test_the_catalog_is_the_feature_files_the_reader_reads(tmp_path):
    write_feature(tmp_path, "sample.feature", SAMPLE_FEATURE)

    features = behave_framework().catalog(tmp_path).features

    assert [feature.path for feature in features] == [
        "features/sample.feature"
    ]
    assert features[0].title == "Sample feature"
    assert [s.name for s in features[0].scenarios] == ["Attach on a machine"]


def test_a_file_that_is_not_gherkin_is_in_the_catalog_with_why(tmp_path):
    write_feature(tmp_path, "broken.feature", NOT_GHERKIN)

    found = behave_framework().catalog(tmp_path)

    assert found.features == []
    assert [file.path for file in found.unreadable] == [
        "features/broken.feature"
    ]
    assert found.unreadable[0].error


def test_a_file_the_reader_rejects_is_unreadable_with_one_line_why(tmp_path):
    write_feature(tmp_path, "plain.feature", PLAIN_SCENARIO)

    found = behave_framework().catalog(tmp_path)

    assert found.features == []
    [unreadable] = found.unreadable
    assert unreadable.path == "features/plain.feature"
    # The reader's diagnostic, located by its line in the file.
    assert unreadable.error.startswith("line 3: ")
    assert "\n" not in unreadable.error


def test_a_feature_whose_scenarios_share_a_name_is_unreadable(tmp_path):
    write_feature(tmp_path, "shared.feature", SHARED_NAME)

    found = behave_framework().catalog(tmp_path)

    assert found.features == []
    assert [file.path for file in found.unreadable] == [
        "features/shared.feature"
    ]


def test_an_unchanged_file_is_not_read_again(tmp_path):
    write_feature(tmp_path, "sample.feature", SAMPLE_FEATURE)
    reader = CountingReader()
    framework = BehaveFramework(lambda: reader)
    framework.catalog(tmp_path)

    framework.catalog(tmp_path)

    assert reader.reads == ["features/sample.feature"]


def test_a_listed_file_that_is_gone_is_left_out(tmp_path):
    reader = CountingReader(listed=["features/gone.feature"])

    found = BehaveFramework(lambda: reader).catalog(tmp_path)

    assert found == catalog.Catalog(features=[], unreadable=[])


def test_an_edited_file_is_read_again(tmp_path):
    path = write_feature(tmp_path, "sample.feature", SAMPLE_FEATURE)
    framework = behave_framework()
    framework.catalog(tmp_path)

    path.write_text(SAMPLE_FEATURE.replace("Sample feature", "Renamed"))
    # A later modification time, however coarse the filesystem's clock.
    os.utime(path, (1, path.stat().st_mtime + 10))

    [feature] = framework.catalog(tmp_path).features

    assert feature.title == "Renamed"


def test_a_new_file_is_found_on_the_next_read(tmp_path):
    write_feature(tmp_path, "sample.feature", SAMPLE_FEATURE)
    framework = behave_framework()
    framework.catalog(tmp_path)

    write_feature(tmp_path, "cli/other.feature", SAMPLE_FEATURE)

    assert [f.path for f in framework.catalog(tmp_path).features] == [
        "features/cli/other.feature",
        "features/sample.feature",
    ]


def test_the_invocation_of_an_unreadable_file_raises(tmp_path):
    write_feature(tmp_path, "broken.feature", NOT_GHERKIN)
    unit = Unit("./features/broken.feature", "Any", "jammy", "lxd-container")

    with pytest.raises(FeatureParseError) as error:
        behave_framework().invocation(tmp_path, unit, tmp_path / "report.json")

    assert error.value.feature.path == "features/broken.feature"


def test_the_invocation_names_the_unit_s_own_instances(tmp_path):
    write_feature(tmp_path, "sample.feature", SAMPLE_FEATURE)
    unit = Unit(
        "./features/sample.feature",
        "Attach on a machine",
        "jammy",
        "lxd-container",
    )

    invocation = behave_framework().invocation(
        tmp_path, unit, tmp_path / "report.json"
    )

    assert invocation.instances == [
        Instance(
            id="features/sample.feature:10",
            name="Attach on a machine -- @1.1 ubuntu release",
        )
    ]


def test_the_invocation_holds_every_row_on_the_unit_s_combo(tmp_path):
    write_feature(tmp_path, "sample.feature", ROWS_ON_SEVERAL_COMBOS)
    unit = Unit(
        "features/sample.feature",
        "Attach on a machine",
        "jammy",
        "lxd-container",
    )

    invocation = behave_framework().invocation(
        tmp_path, unit, tmp_path / "report.json"
    )

    assert invocation.instances == [
        Instance(
            id="features/sample.feature:9",
            name="Attach on a machine -- @1.1 ubuntu release",
        ),
        Instance(
            id="features/sample.feature:12",
            name="Attach on a machine -- @1.4 ubuntu release",
        ),
        Instance(
            id="features/sample.feature:16",
            name="Attach on a machine -- @2.1 proxied",
        ),
    ]


def test_a_framework_without_a_reader_reads_no_feature_files(tmp_path):
    with pytest.raises(ReaderError):
        BehaveFramework(no_reader).catalog(tmp_path)


# Stand-ins for the suite model's objects, with only the fields the adapter
# reads.


@dataclass(frozen=True)
class Source:
    line: int


@dataclass(frozen=True)
class Parameter:
    name: str
    value: str


@dataclass(frozen=True)
class Target:
    release: str
    machine_type: str


@dataclass(frozen=True)
class Case:
    source: Source
    parameters: tuple[Parameter, ...]
    target: Target


@dataclass(frozen=True)
class Group:
    columns: tuple[str, ...]
    cases: tuple[Case, ...]


@dataclass(frozen=True)
class Scenario:
    name: str
    source: Source
    tags: tuple[str, ...]
    parameter_groups: tuple[Group, ...]


@dataclass(frozen=True)
class Feature:
    title: str
    tags: tuple[str, ...]
    scenarios: tuple[Scenario, ...]


def case(line, release, machine_type, **more):
    values = {"release": release, "machine_type": machine_type, **more}
    return Case(
        source=Source(line),
        parameters=tuple(Parameter(k, v) for k, v in values.items()),
        target=Target(release, machine_type),
    )


def test_every_field_of_a_read_feature_reaches_the_catalog():
    read = Feature(
        title="CLI attach",
        tags=("uses.config.contract_token",),
        scenarios=(
            Scenario(
                name="Attach on a machine",
                source=Source(4),
                tags=("slow", "uses.config.contract_url"),
                parameter_groups=(
                    Group(
                        columns=("release", "machine_type"),
                        cases=(
                            case(10, "jammy", "lxd-container"),
                            case(11, "noble", "lxd-vm"),
                        ),
                    ),
                    Group(
                        columns=("release", "machine_type", "proxy"),
                        cases=(
                            case(15, "jammy", "lxd-container", proxy="squid"),
                        ),
                    ),
                ),
            ),
        ),
    )

    mapped = to_feature("features/cli/attach.feature", read)

    jammy = catalog.Combo("jammy", "lxd-container")
    noble = catalog.Combo("noble", "lxd-vm")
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
                tags=["slow", "uses.config.contract_url"],
                # The feature's config tags count for its scenarios.
                requires_config=["contract_token", "contract_url"],
                # The union of the tables' columns; a row lacking one has
                # an empty cell.
                example_columns=["release", "machine_type", "proxy"],
                combos=[jammy, noble],
                examples=[
                    catalog.ExamplesRow(
                        line=10,
                        combo=jammy,
                        cells=["jammy", "lxd-container", ""],
                    ),
                    catalog.ExamplesRow(
                        line=11, combo=noble, cells=["noble", "lxd-vm", ""]
                    ),
                    catalog.ExamplesRow(
                        line=15,
                        combo=jammy,
                        cells=["jammy", "lxd-container", "squid"],
                    ),
                ],
            )
        ],
    )


FIVE_MINUTES = 300.0


def test_behave_is_interrupted_and_given_time_to_clean_up():
    stopping = BehaveFramework(no_reader).stopping()

    # KeyboardInterrupt is how behave aborts a run and still runs its after
    # hooks and cleanups.
    assert stopping == Stopping(
        signal=signal.SIGINT, grace_seconds=FIVE_MINUTES
    )

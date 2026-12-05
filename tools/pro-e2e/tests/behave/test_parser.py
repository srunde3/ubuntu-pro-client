"""Unit tests for ``pro_e2e.behave.parser``."""

import dataclasses
import os

import pytest

from pro_e2e.behave import parser


class _Step:
    def __init__(self, name):
        self.name = name


class _Table:
    def __init__(self, headings, rows):
        self.headings = headings
        self.rows = [
            row if isinstance(row, _Row) else _Row(row) for row in rows
        ]


class _Row:
    def __init__(self, cells, line=None):
        self.cells = cells
        self.line = line


class _Example:
    def __init__(self, headings, rows, tags=None, name=""):
        self.table = _Table(headings, rows)
        self.tags = tags or []
        self.name = name


class _Scenario:
    def __init__(self, name, type_, tags, steps, examples=None):
        self.name = name
        self.type = type_
        self.tags = tags
        self.steps = [_Step(step) for step in steps]
        self.examples = examples or []


class _Feature:
    def __init__(self, name, tags, scenarios):
        self.name = name
        self.tags = tags
        self.scenarios = scenarios


_MACHINE_STEP = (
    "a `<release>` `<machine_type>` machine with"
    " ubuntu-advantage-tools installed"
)


def _outline(name, headings, rows, tags=None):
    return _Scenario(
        name,
        "scenario_outline",
        tags or [],
        [_MACHINE_STEP, "When I attach"],
        [_Example(headings, rows)],
    )


def _combo_dicts(combos):
    return [dataclasses.asdict(combo) for combo in combos]


def test_requires_config_from_tags_extracts_and_sorts():
    tags = [
        "uses.config.contract_token",
        "arm64",
        "uses.config.contract_token_staging_expired",
    ]
    assert parser.requires_config_from_tags(tags) == [
        "contract_token",
        "contract_token_staging_expired",
    ]


def test_combos_from_outline_examples():
    scenario = _outline(
        "Attach",
        ["release", "machine_type"],
        [["jammy", "lxd-container"], ["resolute", "lxd-vm"]],
    )
    assert _combo_dicts(parser.combos_from_scenario(scenario)) == [
        {"release": "jammy", "machine_type": "lxd-container"},
        {"release": "resolute", "machine_type": "lxd-vm"},
    ]


def test_hardcoded_step_overrides_example_release():
    scenario = _Scenario(
        "Override",
        "scenario_outline",
        [],
        [
            "a `jammy` `<machine_type>` machine with"
            " ubuntu-advantage-tools installed"
        ],
        [_Example(["release", "machine_type"], [["noble", "lxd-vm"]])],
    )
    assert _combo_dicts(parser.combos_from_scenario(scenario)) == [
        {"release": "jammy", "machine_type": "lxd-vm"}
    ]


# Where two Examples tables' rows are in their feature file.
FIRST_ROW = 10
SECOND_ROW = 14


def test_example_rows_hold_each_table_s_cells_in_column_order():
    scenario = _Scenario(
        "Check pro version",
        "scenario_outline",
        [],
        [_MACHINE_STEP],
        [
            _Example(
                ["release", "machine_type", "service"],
                [_Row(["jammy", "lxd-container", "esm-apps"], FIRST_ROW)],
            ),
            _Example(
                ["machine_type", "release"],
                [_Row(["aws.pro", "noble"], SECOND_ROW)],
            ),
        ],
    )

    rows = parser.example_rows(
        scenario, ["release", "machine_type", "service"]
    )

    assert rows == [
        parser.ExamplesRow(
            line=FIRST_ROW,
            release="jammy",
            machine_type="lxd-container",
            cells=["jammy", "lxd-container", "esm-apps"],
        ),
        # The second table has no service column.
        parser.ExamplesRow(
            line=SECOND_ROW,
            release="noble",
            machine_type="aws.pro",
            cells=["noble", "aws.pro", ""],
        ),
    ]


@pytest.mark.parametrize(
    "step, headings, cells, combo",
    [
        pytest.param(
            _MACHINE_STEP,
            ["release", "machine_type"],
            ["noble", "lxd-vm"],
            ("noble", "lxd-vm"),
            id="from-the-row",
        ),
        pytest.param(
            "a `jammy` `<machine_type>` machine with"
            " ubuntu-advantage-tools installed",
            ["release", "machine_type"],
            ["noble", "lxd-vm"],
            ("jammy", "lxd-vm"),
            id="the-step-overrides-the-row",
        ),
        pytest.param(
            _MACHINE_STEP,
            ["machine_type"],
            ["lxd-vm"],
            ("", "lxd-vm"),
            id="a-column-the-row-lacks",
        ),
    ],
)
def test_an_example_row_runs_on_the_combo_its_step_and_cells_name(
    step, headings, cells, combo
):
    scenario = _Scenario(
        "Any",
        "scenario_outline",
        [],
        [step],
        [_Example(headings, [_Row(cells, FIRST_ROW)])],
    )

    (row,) = parser.example_rows(scenario, headings)

    assert (row.release, row.machine_type) == combo


def test_summarize_feature_shapes_scenarios():
    feature = _Feature(
        "CLI attach",
        ["uses.config.contract_token"],
        [
            _outline(
                "Attach",
                ["release", "machine_type", "landscape"],
                [["jammy", "lxd-container", "disabled"]],
                tags=["arm64"],
            )
        ],
    )
    summary = dataclasses.asdict(parser.summarize_feature(feature))
    assert summary["title"] == "CLI attach"
    assert summary["requires_config"] == ["contract_token"]
    scenario = summary["scenarios"][0]
    assert scenario["tags"] == ["arm64"]
    assert scenario["requires_config"] == ["contract_token"]
    assert scenario["example_columns"] == [
        "release",
        "machine_type",
        "landscape",
    ]
    assert scenario["combos"] == [
        {"release": "jammy", "machine_type": "lxd-container"}
    ]
    assert [row["cells"] for row in scenario["examples"]] == [
        ["jammy", "lxd-container", "disabled"]
    ]


_SAMPLE_FEATURE = """\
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


def test_discover_features_parses_scenarios(tmp_path):
    (tmp_path / "features" / "cli").mkdir(parents=True)
    (tmp_path / "features" / "cli" / "sample.feature").write_text(
        _SAMPLE_FEATURE, encoding="utf-8"
    )

    details = parser.discover_features(tmp_path).features

    assert len(details) == 1
    assert details[0].path == "features/cli/sample.feature"
    assert details[0].title == "Sample feature"
    assert _combo_dicts(details[0].scenarios[0].combos) == [
        {"release": "jammy", "machine_type": "lxd-container"},
        {"release": "resolute", "machine_type": "lxd-vm"},
    ]


def test_discover_features_records_where_scenarios_and_rows_are(tmp_path):
    (tmp_path / "features").mkdir()
    (tmp_path / "features" / "sample.feature").write_text(
        _SAMPLE_FEATURE, encoding="utf-8"
    )

    (detail,) = parser.discover_features(tmp_path).features

    (scenario,) = detail.scenarios
    # The outline's line, then its rows' lines, in _SAMPLE_FEATURE (whose
    # Given step is one line in the file).
    assert (scenario.line, [row.line for row in scenario.examples]) == (
        4,
        [10, 11],
    )


# behave's own words for the broken line, without the absolute path its
# exception's str() adds.
NOT_GHERKIN = "This is not gherkin\n"
NOT_GHERKIN_ERROR = (
    'Parser failure in state=initial at line 1: "This is not gherkin" '
    "REASON: No feature found."
)


def test_discover_features_lists_an_unparseable_file_with_its_error(
    tmp_path,
):
    (tmp_path / "features").mkdir(parents=True)
    (tmp_path / "features" / "broken.feature").write_text(
        NOT_GHERKIN, encoding="utf-8"
    )

    found = parser.discover_features(tmp_path)

    assert found == parser.Catalog(
        features=[],
        unreadable=[
            parser.UnreadableFeature(
                path="features/broken.feature", error=NOT_GHERKIN_ERROR
            )
        ],
    )


def test_a_file_that_is_not_text_is_unreadable(tmp_path):
    (tmp_path / "features").mkdir(parents=True)
    (tmp_path / "features" / "binary.feature").write_bytes(b"\xff\xfe")

    found = parser.discover_features(tmp_path)

    assert [file.path for file in found.unreadable] == [
        "features/binary.feature"
    ]


def test_an_empty_file_has_no_feature_and_is_not_listed(tmp_path):
    (tmp_path / "features").mkdir(parents=True)
    (tmp_path / "features" / "empty.feature").write_text("")

    found = parser.discover_features(tmp_path)

    assert found == parser.Catalog(features=[], unreadable=[])


def test_discover_features_uses_mtime_cache(tmp_path):
    features_dir = tmp_path / "features"
    features_dir.mkdir(parents=True)
    feature_path = features_dir / "sample.feature"
    feature_path.write_text(_SAMPLE_FEATURE, encoding="utf-8")
    parser.discover_features(tmp_path)
    stat = feature_path.stat()
    feature_path.write_text("Feature: Changed\n", encoding="utf-8")
    os.utime(feature_path, (stat.st_atime, stat.st_mtime))

    cached = parser.discover_features(tmp_path).features

    assert cached[0].title == "Sample feature"


# Two outlines share a name; their rows cover different combos, and the
# first runs twice on jammy lxd-container.
SHARED_NAME_FEATURE = """\
Feature: Shared names

  Scenario Outline: Shared
    Given a `<release>` `<machine_type>` machine with \
ubuntu-advantage-tools installed

    Examples: ubuntu release
      | release | machine_type  | service |
      | jammy   | lxd-container | esm     |
      | jammy   | lxd-container | fips    |
      | noble   | lxd-vm        | esm     |

  Scenario Outline: Shared
    Given a `<release>` `<machine_type>` machine with \
ubuntu-advantage-tools installed

    Examples: ubuntu release
      | release | machine_type  |
      | focal   | lxd-container |

  Scenario: Pinned
    Given a `jammy` `lxd-vm` machine with ubuntu-advantage-tools installed
"""


def _shared(tmp_path):
    path = tmp_path / "shared.feature"
    path.write_text(SHARED_NAME_FEATURE, encoding="utf-8")
    return path


def test_instances_of_are_the_rows_on_the_combo(tmp_path):
    runs = parser.instances_of(
        _shared(tmp_path), "Shared", "jammy", "lxd-container"
    )

    assert [(run.line, run.name) for run in runs] == [
        (8, "Shared -- @1.1 ubuntu release"),
        (9, "Shared -- @1.2 ubuntu release"),
    ]


def test_instances_of_keep_same_named_outlines_apart_by_line(tmp_path):
    runs = parser.instances_of(
        _shared(tmp_path), "Shared", "focal", "lxd-container"
    )

    assert [(run.line, run.name) for run in runs] == [
        (17, "Shared -- @1.1 ubuntu release")
    ]


def test_a_plain_scenario_is_its_own_instance(tmp_path):
    runs = parser.instances_of(_shared(tmp_path), "Pinned", "jammy", "lxd-vm")

    assert [(run.line, run.name) for run in runs] == [(19, "Pinned")]


def test_a_combo_the_scenario_lacks_has_no_instances(tmp_path):
    assert (
        parser.instances_of(_shared(tmp_path), "Shared", "xenial", "lxd-vm")
        == []
    )


def test_instances_of_an_unparseable_file_raise_its_error(tmp_path):
    path = tmp_path / "broken.feature"
    path.write_text(NOT_GHERKIN, encoding="utf-8")

    with pytest.raises(parser.FeatureParseError) as error:
        parser.instances_of(path, "Shared", "jammy", "lxd-container")

    assert error.value.error == NOT_GHERKIN_ERROR

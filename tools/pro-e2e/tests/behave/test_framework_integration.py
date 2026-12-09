"""The repository's real feature files, read through its suite reader into
the catalog."""

import pytest

from tests.conftest import REPO_ROOT, behave_framework

pytestmark = pytest.mark.integration


def test_every_real_feature_file_reaches_the_catalog():
    paths = list((REPO_ROOT / "features").rglob("*.feature"))

    found = behave_framework().catalog(REPO_ROOT)

    assert found.unreadable == []
    assert len(found.features) == len(paths)
    assert all(feature.title for feature in found.features)


def test_every_real_scenario_has_combos_and_rows_on_them():
    features = behave_framework().catalog(REPO_ROOT).features

    offenders = [
        (feature.path, scenario.name)
        for feature in features
        for scenario in feature.scenarios
        if not scenario.combos
        or {row.combo for row in scenario.examples} != set(scenario.combos)
    ]
    assert features and offenders == []


def test_config_tags_of_real_features_are_read():
    features = behave_framework().catalog(REPO_ROOT).features
    by_path = {feature.path: feature for feature in features}

    assert by_path["features/cli/attach.feature"].requires_config == [
        "contract_token"
    ]

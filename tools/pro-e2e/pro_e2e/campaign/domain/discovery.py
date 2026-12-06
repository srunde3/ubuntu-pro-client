"""The units a campaign covers, from the scenarios a checkout's catalog offers.

The catalog is the one the job service validates units against, so a
campaign covers exactly the combinations each scenario supports rather than
a Cartesian product.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Mapping, Sequence

from pro_e2e.campaign.domain.records import (
    CampaignError,
    Scope,
    Unit,
    reject_unknown,
)


@dataclass(frozen=True)
class CatalogScenario:
    """One scenario of a feature, and the ``(release, machine_type)``
    combos it supports."""

    feature: str
    scenario: str
    combos: tuple[tuple[str, str], ...]


class UnreadableFeaturesError(CampaignError):
    """Raised when feature files in a campaign's scope cannot be parsed, so
    its units cannot be known. ``unreadable`` maps each file to why."""

    def __init__(self, unreadable: Mapping[str, str]) -> None:
        super().__init__(
            "{} feature file(s) in scope cannot be parsed: {}. Fix them, or "
            "leave them out of the features in scope".format(
                len(unreadable),
                "; ".join(
                    "{}: {}".format(path, error)
                    for path, error in sorted(unreadable.items())
                ),
            )
        )
        self.unreadable = dict(unreadable)


def discover_units(
    features: Sequence[str],
    scenarios: Sequence[CatalogScenario],
    unreadable: Mapping[str, str],
    scope: Scope,
) -> list[Unit]:
    """Every unit the catalog offers in ``scope``.

    ``unreadable`` maps each feature file that cannot be parsed to why.
    Raises UnreadableFeaturesError when ``scope`` covers one of them, and
    CampaignError for a release, machine type or feature the catalog does
    not have, or a scenario the features in scope do not have, rather than
    silently matching nothing.
    """
    unreadable_in_scope = {
        path: error
        for path, error in unreadable.items()
        if not scope.features or path in scope.features
    }
    if unreadable_in_scope:
        raise UnreadableFeaturesError(unreadable_in_scope)
    reject_unknown(
        scope.releases,
        {release for s in scenarios for release, _ in s.combos},
        "release",
    )
    reject_unknown(
        scope.machine_types,
        {machine_type for s in scenarios for _, machine_type in s.combos},
        "machine_type",
    )
    reject_unknown(scope.features, set(features), "feature")
    reject_unknown(
        scope.scenarios,
        {
            s.scenario
            for s in scenarios
            if not scope.features or s.feature in scope.features
        },
        "scenario in the features in scope" if scope.features else "scenario",
    )

    # Which scenarios offer each unit. A unit is keyed by its scenario's
    # name, so two scenarios sharing a name and a combo leave a key that
    # names both; one scenario listing a combo twice is still one.
    sources: dict[Unit, set[int]] = {}
    for index, scenario in enumerate(scenarios):
        for release, machine_type in scenario.combos:
            unit = Unit(
                feature=scenario.feature,
                scenario=scenario.scenario,
                release=release,
                machine_type=machine_type,
            )
            if scope.matches_unit(unit):
                sources.setdefault(unit, set()).add(index)

    ambiguous = sorted(
        unit for unit, found in sources.items() if len(found) > 1
    )
    if ambiguous:
        raise CampaignError(
            "{} unit(s) in scope are named by more than one scenario of the "
            "same name, so no job can select exactly one: {}. Rename those "
            "scenarios, or narrow the scope".format(
                len(ambiguous),
                "; ".join(
                    " ".join(
                        [u.feature, u.scenario, u.release, u.machine_type]
                    )
                    for u in ambiguous
                ),
            )
        )
    return sorted(sources)

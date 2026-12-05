"""The units a campaign covers, from the scenarios a checkout's catalog offers.

The catalog is the one the job service validates units against, so a
campaign covers exactly the combinations each scenario supports rather than
a Cartesian product.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Sequence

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


def discover_units(
    features: Sequence[str],
    scenarios: Sequence[CatalogScenario],
    scope: Scope,
) -> list[Unit]:
    """Every unit the catalog offers in ``scope``.

    Raises CampaignError for a release, machine type or feature the catalog
    does not have, rather than silently matching nothing.
    """
    reject_unknown(
        scope.release,
        {release for s in scenarios for release, _ in s.combos},
        "release",
    )
    reject_unknown(
        scope.machine_type,
        {machine_type for s in scenarios for _, machine_type in s.combos},
        "machine_type",
    )
    reject_unknown(scope.feature, set(features), "feature")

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

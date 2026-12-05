"""behave as the test framework: the ``Framework`` port's adapter."""

from pathlib import Path
from typing import Mapping, Sequence

from pro_e2e.behave import parser
from pro_e2e.behave.command import STOPPING, build_command
from pro_e2e.behave.environment import job_environment
from pro_e2e.behave.logs import digest_log
from pro_e2e.behave.report import observe
from pro_e2e.jobs.domain import catalog
from pro_e2e.jobs.domain.jobs import Invocation, Stopping, Unit
from pro_e2e.jobs.domain.logs import LogDigest
from pro_e2e.jobs.domain.results import ObservedInstance
from pro_e2e.jobs.messages import Instance
from pro_e2e.jobs.ports import FeatureParseError


def to_combo(combo: parser.Combo) -> catalog.Combo:
    return catalog.Combo(
        release=combo.release, machine_type=combo.machine_type
    )


def to_examples_row(row: parser.ExamplesRow) -> catalog.ExamplesRow:
    return catalog.ExamplesRow(
        line=row.line,
        combo=catalog.Combo(
            release=row.release, machine_type=row.machine_type
        ),
        cells=list(row.cells),
    )


def to_scenario(scenario: parser.ScenarioSummary) -> catalog.ScenarioSummary:
    return catalog.ScenarioSummary(
        name=scenario.name,
        line=scenario.line,
        type=scenario.type,
        tags=list(scenario.tags),
        requires_config=list(scenario.requires_config),
        example_columns=list(scenario.example_columns),
        combos=[to_combo(combo) for combo in scenario.combos],
        examples=[to_examples_row(row) for row in scenario.examples],
    )


def to_feature(detail: parser.FeatureDetail) -> catalog.FeatureDetail:
    return catalog.FeatureDetail(
        path=detail.path,
        title=detail.title,
        tags=list(detail.tags),
        requires_config=list(detail.requires_config),
        scenarios=[to_scenario(scenario) for scenario in detail.scenarios],
    )


def to_unreadable(
    unreadable: parser.UnreadableFeature,
) -> catalog.UnreadableFeature:
    return catalog.UnreadableFeature(
        path=unreadable.path, error=unreadable.error
    )


class BehaveFramework:
    """Feature files under ``features/``, run with behave under ``uv run``."""

    def catalog(self, repo_root: Path) -> catalog.Catalog:
        found = parser.discover_features(repo_root)
        return catalog.Catalog(
            features=[to_feature(detail) for detail in found.features],
            unreadable=[to_unreadable(file) for file in found.unreadable],
        )

    def invocation(
        self, repo_root: Path, unit: Unit, report: Path
    ) -> Invocation:
        feature = catalog.normalize_feature_arg(unit.feature)
        try:
            runs = parser.instances_of(
                repo_root / feature,
                unit.scenario,
                unit.release,
                unit.machine_type,
            )
        except parser.FeatureParseError as exc:
            raise FeatureParseError(
                catalog.UnreadableFeature(path=feature, error=exc.error)
            ) from exc
        return Invocation(
            command=build_command(unit, report),
            instances=[
                Instance(id="{}:{}".format(feature, run.line), name=run.name)
                for run in runs
            ],
        )

    def environment(
        self,
        inherited: Mapping[str, str],
        options: Mapping[str, str],
        install_from: str,
    ) -> dict[str, str]:
        return job_environment(inherited, options, install_from)

    def stopping(self) -> Stopping:
        return STOPPING

    def observe(
        self, report: Path, log: Path
    ) -> list[ObservedInstance] | None:
        return observe(report, log)

    def digest_log(self, lines: Sequence[str]) -> LogDigest:
        return digest_log(lines)

"""behave as the test framework: the ``Framework`` port's adapter."""

from collections.abc import Callable
from pathlib import Path
from typing import Mapping, Sequence

from behave.parser import parse_file

from pro_e2e.behave import suite
from pro_e2e.behave.command import STOPPING, build_command
from pro_e2e.behave.environment import job_environment
from pro_e2e.behave.logs import digest_log
from pro_e2e.behave.report import observe
from pro_e2e.jobs.domain.catalog import (
    Catalog,
    Combo,
    ExamplesRow,
    FeatureDetail,
    ScenarioSummary,
    UnreadableFeature,
    normalize_feature_arg,
)
from pro_e2e.jobs.domain.jobs import Invocation, Stopping, Unit
from pro_e2e.jobs.domain.logs import LogDigest
from pro_e2e.jobs.domain.results import ObservedInstance
from pro_e2e.jobs.messages import Instance
from pro_e2e.jobs.ports import FeatureParseError

_CONFIG_TAG_PREFIX = "uses.config."
# Every scenario the suite reader accepts is an outline.
_SCENARIO_TYPE = "scenario_outline"


def requires_config_from_tags(tags: Sequence[str]) -> list[str]:
    """Sorted config requirements from ``uses.config.*`` tags."""
    return sorted(
        {
            tag[len(_CONFIG_TAG_PREFIX) :]
            for tag in tags
            if tag.startswith(_CONFIG_TAG_PREFIX)
            and tag[len(_CONFIG_TAG_PREFIX) :]
        }
    )


def to_scenario(
    scenario: suite.Scenario, feature_tags: Sequence[str]
) -> ScenarioSummary:
    """A scenario as the catalog keeps it: its example columns are the
    union of its tables' columns, and a row lacking one has an empty
    cell."""
    columns: list[str] = []
    for group in scenario.parameter_groups:
        columns.extend(c for c in group.columns if c not in columns)
    examples: list[ExamplesRow] = []
    combos: list[Combo] = []
    for group in scenario.parameter_groups:
        for case in group.cases:
            values = {p.name: p.value for p in case.parameters}
            combo = Combo(
                release=case.target.release,
                machine_type=case.target.machine_type,
            )
            examples.append(
                ExamplesRow(
                    line=case.source.line,
                    combo=combo,
                    cells=[values.get(column, "") for column in columns],
                )
            )
            if combo not in combos:
                combos.append(combo)
    tags = list(scenario.tags)
    return ScenarioSummary(
        name=scenario.name,
        line=scenario.source.line,
        type=_SCENARIO_TYPE,
        tags=tags,
        requires_config=requires_config_from_tags([*feature_tags, *tags]),
        example_columns=columns,
        combos=combos,
        examples=examples,
    )


def to_feature(path: str, feature: suite.Feature) -> FeatureDetail:
    tags = list(feature.tags)
    return FeatureDetail(
        path=path,
        title=feature.title,
        tags=tags,
        requires_config=requires_config_from_tags(tags),
        scenarios=[
            to_scenario(scenario, tags) for scenario in feature.scenarios
        ],
    )


def run_names(path: Path, scenario: str) -> dict[int, str]:
    """The name behave gives each run of the outline ``scenario``, by the
    line of its Examples row."""
    feature = parse_file(str(path))
    for candidate in getattr(feature, "scenarios", None) or []:
        if candidate.name == scenario:
            return {run.line: run.name for run in candidate.scenarios}
    return {}


class BehaveFramework:
    """Feature files under ``features/``, read with the suite reader that
    ``reader`` gives and run with behave under ``uv run``."""

    def __init__(self, reader: Callable[[], suite.SuiteReader]) -> None:
        self._reader = reader
        # Each file's modification time and what it read as, by path.
        self._read: dict[
            Path,
            tuple[float, FeatureDetail | UnreadableFeature],
        ] = {}

    def catalog(self, repo_root: Path) -> Catalog:
        reader = self._reader()
        features: list[FeatureDetail] = []
        unreadable: list[UnreadableFeature] = []
        for path in reader.feature_paths(repo_root):
            found = self._read_file(reader, repo_root, path)
            if isinstance(found, FeatureDetail):
                features.append(found)
            elif found is not None:
                unreadable.append(found)
        return Catalog(features=features, unreadable=unreadable)

    def _read_file(
        self, reader: suite.SuiteReader, repo_root: Path, path: str
    ) -> FeatureDetail | UnreadableFeature | None:
        """What the file at ``path`` reads as, or None if it is gone."""
        full = repo_root / path
        try:
            mtime = full.stat().st_mtime
        except OSError:
            return None
        cached = self._read.get(full)
        if cached is not None and cached[0] == mtime:
            return cached[1]
        found: FeatureDetail | UnreadableFeature
        try:
            found = to_feature(path, reader.read_feature(repo_root, path))
        except suite.UnreadableFile as exc:
            found = UnreadableFeature(path=path, error=exc.error)
        self._read[full] = (mtime, found)
        return found

    def invocation(
        self, repo_root: Path, unit: Unit, report: Path
    ) -> Invocation:
        feature = normalize_feature_arg(unit.feature)
        try:
            parsed = self._reader().read_feature(repo_root, feature)
        except suite.UnreadableFile as exc:
            raise FeatureParseError(
                UnreadableFeature(path=feature, error=exc.error)
            ) from exc
        combo = (unit.release, unit.machine_type)
        lines = [
            case.source.line
            for scenario in parsed.scenarios
            if scenario.name == unit.scenario
            for group in scenario.parameter_groups
            for case in group.cases
            if (case.target.release, case.target.machine_type) == combo
        ]
        names = run_names(repo_root / feature, unit.scenario) if lines else {}
        return Invocation(
            command=build_command(unit, report),
            instances=[
                Instance(
                    id="{}:{}".format(feature, line),
                    name=names.get(line, unit.scenario),
                )
                for line in lines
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

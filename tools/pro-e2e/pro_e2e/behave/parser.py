#!/usr/bin/env python3
"""Parse Pro client ``behave`` feature files into typed, structured data.

This module provides structures for testing conventions used in the Pro client
that cannot be expressed by native ``behave``. For example, Pro client tests
are frequently executed on combos of ``<release>`` and ``<machine_type>``.
This module provides a structured way to parse those facts from feature files.

It imports only ``behave`` and the standard library, so it can be lifted out
as a library; the behave adapter maps its types onto the tool's catalog.
"""

import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

from behave.parser import ParserError, parse_file


@dataclass
class Combo:
    """A single valid ``(release, machine_type)`` pair for a scenario."""

    release: str
    machine_type: str


@dataclass
class ExamplesRow:
    """One row of a Scenario Outline's ``Examples:`` tables.

    ``line`` is the row's line in its feature file. ``release`` and
    ``machine_type`` are the combo it runs on, empty when the row does not
    name one. ``cells`` holds the row's values in the order of the
    scenario's ``example_columns``, empty for a column its table lacks.
    """

    line: int
    release: str
    machine_type: str
    cells: List[str]


@dataclass
class ScenarioSummary:
    """A scenario's browse/select metadata (no step text).

    ``line`` is the scenario's line in its feature file. ``examples`` lists
    an outline's rows; ``combos`` and ``example_columns`` are unioned
    across its ``Examples:`` tables.
    """

    name: str
    line: int
    type: str
    tags: List[str]
    requires_config: List[str]
    example_columns: List[str]
    combos: List[Combo]
    examples: List[ExamplesRow] = field(default_factory=list)


@dataclass
class FeatureDetail:
    """Full parsed metadata for one feature file."""

    path: str
    title: str
    tags: List[str]
    requires_config: List[str]
    scenarios: List[ScenarioSummary]


@dataclass
class UnreadableFeature:
    """A feature file that cannot be parsed, and why."""

    path: str
    error: str


@dataclass
class Catalog:
    """Every feature file under ``features/``: those that parse, and those
    that do not."""

    features: List[FeatureDetail]
    unreadable: List[UnreadableFeature]


class FeatureParseError(Exception):
    """Raised when a feature file cannot be parsed. ``error`` says why."""

    def __init__(self, error: str) -> None:
        super().__init__(error)
        self.error = error


@dataclass
class ScenarioInstance:
    """One run behave makes of a scenario: an Examples row of an outline,
    or a plain scenario itself. ``line`` is where it is in its feature
    file, which behave reports as its location."""

    line: int
    name: str


_CONFIG_TAG_PREFIX = "uses.config."
_GIVEN_MACHINE_STEP_RE = re.compile(
    r"a `(.*)` `(.*)` machine with ubuntu-advantage-tools installed"
)


def requires_config_from_tags(tags: List[str]) -> List[str]:
    """Return sorted config requirements from ``uses.config.*`` tags."""
    requirements: List[str] = []
    for tag in tags:
        if tag.startswith(_CONFIG_TAG_PREFIX):
            remainder = tag[len(_CONFIG_TAG_PREFIX) :]
            if remainder and remainder not in requirements:
                requirements.append(remainder)
    return sorted(requirements)


def _is_placeholder(value: str) -> bool:
    return value.startswith("<") and value.endswith(">")


def _literal_or_none(value: str) -> Optional[str]:
    if not value or _is_placeholder(value):
        return None
    return value


def _step_machine_override(
    scenario: Any,
) -> Tuple[Optional[str], Optional[str]]:
    steps = getattr(scenario, "steps", None) or []
    if not steps:
        return None, None
    match = _GIVEN_MACHINE_STEP_RE.match(getattr(steps[0], "name", "") or "")
    if not match:
        return None, None
    return _literal_or_none(match.group(1)), _literal_or_none(match.group(2))


def _add_combo(
    combos: List[Combo],
    seen: set,
    release: Optional[str],
    machine_type: Optional[str],
) -> None:
    if not release or not machine_type:
        return
    if _is_placeholder(release) or _is_placeholder(machine_type):
        return
    key = (release, machine_type)
    if key in seen:
        return
    seen.add(key)
    combos.append(Combo(release=release, machine_type=machine_type))


def _combos_from_table(
    table: Any,
    step_release: Optional[str],
    step_machine_type: Optional[str],
) -> List[Combo]:
    combos: List[Combo] = []
    seen: set = set()
    headings = list(getattr(table, "headings", []) or [])
    for row in getattr(table, "rows", []) or []:
        row_map = dict(zip(headings, list(getattr(row, "cells", []))))
        _add_combo(
            combos,
            seen,
            step_release or row_map.get("release"),
            step_machine_type or row_map.get("machine_type"),
        )
    return combos


def combos_from_scenario(scenario: Any) -> List[Combo]:
    """Return distinct combos for a scenario, unioned across examples."""
    step_release, step_machine_type = _step_machine_override(scenario)
    combos: List[Combo] = []
    seen: set = set()

    examples = getattr(scenario, "examples", None) or []
    if examples:
        for example in examples:
            table = getattr(example, "table", None)
            if table is None:
                continue
            for combo in _combos_from_table(
                table, step_release, step_machine_type
            ):
                _add_combo(combos, seen, combo.release, combo.machine_type)
    else:
        _add_combo(combos, seen, step_release, step_machine_type)

    return combos


def example_rows(scenario: Any, columns: List[str]) -> List[ExamplesRow]:
    """Return every row of the scenario's ``Examples:`` tables, its cells
    in the order of ``columns``."""
    step_release, step_machine_type = _step_machine_override(scenario)
    rows: List[ExamplesRow] = []
    for example in getattr(scenario, "examples", None) or []:
        table = getattr(example, "table", None)
        if table is None:
            continue
        headings = list(getattr(table, "headings", []) or [])
        for row in getattr(table, "rows", []) or []:
            cells = dict(zip(headings, list(getattr(row, "cells", []))))
            rows.append(
                ExamplesRow(
                    line=getattr(row, "line", 0),
                    release=_literal_or_none(
                        step_release or cells.get("release", "")
                    )
                    or "",
                    machine_type=_literal_or_none(
                        step_machine_type or cells.get("machine_type", "")
                    )
                    or "",
                    cells=[cells.get(column, "") for column in columns],
                )
            )
    return rows


def _example_columns(scenario: Any) -> List[str]:
    columns: List[str] = []
    for example in getattr(scenario, "examples", None) or []:
        table = getattr(example, "table", None)
        if table is None:
            continue
        for heading in getattr(table, "headings", []) or []:
            if heading not in columns:
                columns.append(heading)
    return columns


def summarize_feature(feature: Any) -> FeatureDetail:
    """Turn a parsed behave ``Feature`` into a ``FeatureDetail``."""
    feature_tags = [str(tag) for tag in (getattr(feature, "tags", []) or [])]
    scenarios: List[ScenarioSummary] = []
    for scenario in getattr(feature, "scenarios", []) or []:
        scenario_tags = [
            str(tag) for tag in (getattr(scenario, "tags", []) or [])
        ]
        effective_tags = feature_tags + scenario_tags
        columns = _example_columns(scenario)
        scenarios.append(
            ScenarioSummary(
                name=getattr(scenario, "name", "") or "",
                line=getattr(scenario, "line", 0),
                type=getattr(scenario, "type", "scenario"),
                tags=scenario_tags,
                requires_config=requires_config_from_tags(effective_tags),
                example_columns=columns,
                combos=combos_from_scenario(scenario),
                examples=example_rows(scenario, columns),
            )
        )
    return FeatureDetail(
        path="",
        title=getattr(feature, "name", "") or "",
        tags=feature_tags,
        requires_config=requires_config_from_tags(feature_tags),
        scenarios=scenarios,
    )


_detail_cache: Dict[str, Tuple[float, FeatureDetail]] = {}


def discover_features(repo_root: Path) -> Catalog:
    """Return parsed metadata for every feature file, and every file that
    cannot be parsed, each sorted by path."""
    features_dir = repo_root / "features"
    if not features_dir.exists():
        return Catalog(features=[], unreadable=[])

    details: List[FeatureDetail] = []
    unreadable: List[UnreadableFeature] = []
    for path in sorted(features_dir.rglob("*.feature")):
        rel_path = str(path.relative_to(repo_root)).replace("\\", "/")
        try:
            summary = _read_feature_detail(path)
        except FeatureParseError as exc:
            unreadable.append(
                UnreadableFeature(path=rel_path, error=exc.error)
            )
            continue
        if summary is None:
            continue
        details.append(_with_path(summary, rel_path))
    return Catalog(
        features=sorted(details, key=lambda detail: detail.path),
        unreadable=unreadable,
    )


def _with_path(detail: FeatureDetail, path: str) -> FeatureDetail:
    return FeatureDetail(
        path=path,
        title=detail.title,
        tags=detail.tags,
        requires_config=detail.requires_config,
        scenarios=detail.scenarios,
    )


def _parse(path: Path) -> Any:
    """The behave ``Feature`` in the file at ``path``, or None for a file
    with no feature. Raises FeatureParseError if it cannot be parsed."""
    try:
        return parse_file(str(path))
    except ParserError as exc:
        # str() would add the absolute path; the caller names the file.
        raise FeatureParseError(_one_line(str(exc.args[0]))) from exc
    except Exception as exc:
        raise FeatureParseError(
            _one_line(str(exc)) or type(exc).__name__
        ) from exc


def _one_line(message: str) -> str:
    return " ".join(
        line.strip() for line in message.splitlines() if line.strip()
    )


def _read_feature_detail(path: Path) -> Optional[FeatureDetail]:
    try:
        mtime = path.stat().st_mtime
    except OSError:
        return None

    cache_key = str(path)
    cached = _detail_cache.get(cache_key)
    if cached is not None and cached[0] == mtime:
        return cached[1]

    feature = _parse(path)
    if feature is None:
        return None

    summary = summarize_feature(feature)
    _detail_cache[cache_key] = (mtime, summary)
    return summary


def instances_of(
    path: Path, scenario: str, release: str, machine_type: str
) -> List[ScenarioInstance]:
    """Each run behave makes of the scenarios named ``scenario`` in the
    feature file at ``path`` on one ``(release, machine_type)``.

    An outline runs once per Examples row on that combo, and behave names
    each run after its row. Raises FeatureParseError if the file cannot be
    parsed.
    """
    feature = _parse(path)
    found: List[ScenarioInstance] = []
    for candidate in getattr(feature, "scenarios", []) or []:
        if getattr(candidate, "name", "") != scenario:
            continue
        step_release, step_machine_type = _step_machine_override(candidate)
        examples = getattr(candidate, "examples", None) or []
        if not examples:
            if (step_release, step_machine_type) == (release, machine_type):
                found.append(
                    ScenarioInstance(line=candidate.line, name=candidate.name)
                )
            continue
        names = {run.line: run.name for run in candidate.scenarios}
        for example in examples:
            table = getattr(example, "table", None)
            if table is None:
                continue
            headings = list(table.headings)
            for row in table.rows:
                cells = dict(zip(headings, list(row.cells)))
                combo = (
                    step_release or cells.get("release"),
                    step_machine_type or cells.get("machine_type"),
                )
                if combo == (release, machine_type):
                    found.append(
                        ScenarioInstance(
                            line=row.line,
                            name=names.get(row.line, candidate.name),
                        )
                    )
    return found

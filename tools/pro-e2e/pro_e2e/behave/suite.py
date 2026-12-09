"""The suite reader a checkout ships, loaded from that checkout.

The reader (``features/tools/suite/reader.py``) reads feature files into a
framework-neutral model and enforces the suite's conventions. Nothing here
imports it by name: ``load_reader`` loads the checkout's ``features``
package from its file, without adding the checkout to the search path, and
the protocols below name the parts of its model the adapter reads.

One process holds one reader, since its modules are registered under the
name ``features``.
"""

import importlib
import importlib.util
import sys
import threading
from collections.abc import Sequence
from pathlib import Path
from types import ModuleType
from typing import Protocol, cast

PACKAGE = "features"
READER_FILE = Path("features", "tools", "suite", "reader.py")
_READER_MODULE = "features.tools.suite.reader"
_MODEL_MODULE = "features.tools.suite.model"
# The version of the suite model the adapter maps.
MODEL_VERSION = 1


class ReaderError(ValueError):
    """The checkout's suite reader cannot be loaded or used."""


class UnreadableFile(Exception):
    """A feature file the reader cannot represent. ``error`` says why, on
    one line."""

    def __init__(self, error: str) -> None:
        super().__init__(error)
        self.error = error


# The parts of the suite model the adapter reads. The reader's objects are
# frozen dataclasses; nothing here sets them.


class SourceRef(Protocol):
    line: int


class Parameter(Protocol):
    name: str
    value: str


class Target(Protocol):
    release: str
    machine_type: str


class Case(Protocol):
    source: SourceRef
    parameters: Sequence[Parameter]
    target: Target


class ParameterGroup(Protocol):
    columns: Sequence[str]
    cases: Sequence[Case]


class Scenario(Protocol):
    name: str
    source: SourceRef
    tags: Sequence[str]
    parameter_groups: Sequence[ParameterGroup]


class Feature(Protocol):
    title: str
    tags: Sequence[str]
    scenarios: Sequence[Scenario]


class SuiteReader:
    """A checkout's suite reader, as the adapter uses it."""

    def __init__(self, checkout: Path, reader: ModuleType) -> None:
        self.checkout = checkout
        self._reader = reader

    def feature_paths(self, repo_root: Path) -> list[str]:
        """Repository-relative paths of every feature file, sorted."""
        return list(self._reader.discover_feature_paths(str(repo_root)))

    def read_feature(self, repo_root: Path, path: str) -> Feature:
        """The feature file at ``path``, relative to ``repo_root``. Raises
        UnreadableFile when the reader rejects it, or fails on it."""
        try:
            return cast(
                Feature, self._reader.read_feature(str(repo_root), path)
            )
        except self._reader.SuiteReadError as error:
            raise UnreadableFile(
                "; ".join(
                    "line {}: {}".format(d.source.line, _one_line(d.message))
                    for d in error.diagnostics
                )
            ) from error
        except Exception as error:
            # The reader is checkout code an agent may be editing.
            raise UnreadableFile(
                "the suite reader failed: {}".format(
                    _one_line(str(error)) or type(error).__name__
                )
            ) from error


def _one_line(message: str) -> str:
    return " ".join(
        line.strip() for line in message.splitlines() if line.strip()
    )


class ReaderLoader:
    """Loads the suite reader of one checkout, once, and refuses any
    other checkout's."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._loaded: SuiteReader | None = None

    def load(self, checkout: Path) -> SuiteReader:
        """The suite reader ``checkout`` ships.

        Raises ReaderError if the checkout has none, it cannot be loaded,
        its model is not the version the adapter maps, or this loader has
        already loaded another checkout's reader.
        """
        root = checkout.resolve()
        with self._lock:
            if self._loaded is None:
                self._loaded = SuiteReader(root, _import(root))
            elif self._loaded.checkout != root:
                raise ReaderError(
                    "this process reads feature files with the suite "
                    "reader of {}; it cannot also load the one in {}".format(
                        self._loaded.checkout, root
                    )
                )
            return self._loaded


# The process's one loader: a reader's modules are registered under the
# name ``features``, so a process holds one.
load_reader = ReaderLoader().load


def no_reader() -> SuiteReader:
    """For a process that never reads feature files."""
    raise ReaderError("this process reads no feature files")


def _import(root: Path) -> ModuleType:
    if not (root / READER_FILE).is_file():
        raise ReaderError(
            "{} has no suite reader ({}): rebase it onto main".format(
                root, READER_FILE
            )
        )
    if PACKAGE in sys.modules:
        raise ReaderError(
            "a package named {!r} is already imported, from {}".format(
                PACKAGE, getattr(sys.modules[PACKAGE], "__file__", None)
            )
        )
    package_dir = root / PACKAGE
    spec = importlib.util.spec_from_file_location(
        PACKAGE,
        package_dir / "__init__.py",
        submodule_search_locations=[str(package_dir)],
    )
    assert spec is not None and spec.loader is not None
    package = importlib.util.module_from_spec(spec)
    sys.modules[PACKAGE] = package
    try:
        spec.loader.exec_module(package)
        reader = importlib.import_module(_READER_MODULE)
        model = importlib.import_module(_MODEL_MODULE)
        _check(reader, model)
    except Exception as error:
        _forget()
        if isinstance(error, ReaderError):
            raise ReaderError("{}: {}".format(root, error)) from error
        raise ReaderError(
            "cannot load the suite reader of {}: {}".format(
                root, _one_line(str(error)) or type(error).__name__
            )
        ) from error
    return reader


def _check(reader: ModuleType, model: ModuleType) -> None:
    missing = [
        name
        for name in (
            "read_feature",
            "discover_feature_paths",
            "SuiteReadError",
        )
        if not hasattr(reader, name)
    ]
    if missing:
        raise ReaderError(
            "its suite reader lacks {}".format(", ".join(missing))
        )
    version = getattr(model, "MODEL_VERSION", None)
    if version != MODEL_VERSION:
        raise ReaderError(
            "its suite model is version {}; pro-e2e reads version {}".format(
                version, MODEL_VERSION
            )
        )


def _forget() -> None:
    for name in [
        name
        for name in sys.modules
        if name == PACKAGE or name.startswith(PACKAGE + ".")
    ]:
        del sys.modules[name]

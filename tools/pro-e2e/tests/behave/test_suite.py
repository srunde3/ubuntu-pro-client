"""Loading a checkout's suite reader, and reading with it."""

import sys
import types
from types import SimpleNamespace

import pytest

from pro_e2e.behave.suite import (
    ReaderError,
    ReaderLoader,
    SuiteReader,
    UnreadableFile,
)
from tests.conftest import REPO_ROOT

# A minimal suite reader, by the names the loader checks for.
READER_PARTS = {
    "SuiteReadError": "class SuiteReadError(Exception):\n    pass\n",
    "discover_feature_paths": (
        "def discover_feature_paths(repo_root):\n"
        "    return ['features/from-the-checkout.feature']\n"
    ),
    "read_feature": (
        "def read_feature(repo_root, path):\n"
        "    raise SuiteReadError(path)\n"
    ),
}
READER = "\n\n".join(READER_PARTS.values())
MODEL = "MODEL_VERSION = 1\n"
READER_FILE = ("features", "tools", "suite", "reader.py")


def build_checkout(root, reader=READER, model=MODEL):
    """A checkout whose ``features`` package holds a suite reader."""
    package = root / "features" / "tools" / "suite"
    package.mkdir(parents=True)
    for directory in (root / "features", root / "features" / "tools", package):
        (directory / "__init__.py").write_text("")
    (package / "reader.py").write_text(reader)
    (package / "model.py").write_text(model)
    (root / "tox.ini").write_text("[tox]\n")
    return root


def loaded_features_modules():
    return sorted(
        name
        for name in sys.modules
        if name == "features" or name.startswith("features.")
    )


@pytest.fixture
def fresh_process():
    """A process with no ``features`` package imported. The repository's,
    which other tests share, is put back afterwards."""
    saved = {name: sys.modules.pop(name) for name in loaded_features_modules()}
    yield
    for name in loaded_features_modules():
        del sys.modules[name]
    sys.modules.update(saved)


def test_a_checkout_s_own_reader_is_loaded(fresh_process, tmp_path):
    checkout = build_checkout(tmp_path)

    reader = ReaderLoader().load(checkout)

    assert reader.feature_paths(checkout) == [
        "features/from-the-checkout.feature"
    ]
    assert sys.modules["features"].__file__ == str(
        checkout / "features" / "__init__.py"
    )
    # The checkout is reached through its package, never the search path.
    assert str(checkout) not in sys.path


def test_a_loaded_reader_is_loaded_once(fresh_process, tmp_path):
    checkout = build_checkout(tmp_path)
    loader = ReaderLoader()
    first = loader.load(checkout)

    again = loader.load(checkout)

    assert again is first


def test_a_second_checkout_s_reader_is_refused(fresh_process, tmp_path):
    loader = ReaderLoader()
    loader.load(build_checkout(tmp_path / "first"))

    with pytest.raises(ReaderError):
        loader.load(build_checkout(tmp_path / "second"))


def test_a_checkout_without_a_reader_is_refused(fresh_process, tmp_path):
    checkout = build_checkout(tmp_path)
    checkout.joinpath(*READER_FILE).unlink()

    with pytest.raises(ReaderError):
        ReaderLoader().load(checkout)

    assert loaded_features_modules() == []


def test_a_reader_that_fails_to_import_is_refused(fresh_process, tmp_path):
    checkout = build_checkout(
        tmp_path, reader="raise ImportError('half edited')\n"
    )

    with pytest.raises(ReaderError):
        ReaderLoader().load(checkout)

    # Nothing half loaded is left behind for the next attempt.
    assert loaded_features_modules() == []


@pytest.mark.parametrize("missing", READER_PARTS, ids=str)
def test_a_reader_that_lacks_a_part_is_refused(
    fresh_process, tmp_path, missing
):
    reader = "\n\n".join(
        part for name, part in READER_PARTS.items() if name != missing
    )
    checkout = build_checkout(tmp_path, reader=reader)

    with pytest.raises(ReaderError):
        ReaderLoader().load(checkout)

    assert loaded_features_modules() == []


def test_a_reader_of_another_model_version_is_refused(fresh_process, tmp_path):
    checkout = build_checkout(tmp_path, model="MODEL_VERSION = 2\n")

    with pytest.raises(ReaderError):
        ReaderLoader().load(checkout)


def test_a_features_package_already_imported_is_refused(
    fresh_process, tmp_path
):
    imported = types.ModuleType("features")
    # fresh_process removes it afterwards.
    sys.modules["features"] = imported

    with pytest.raises(ReaderError):
        ReaderLoader().load(build_checkout(tmp_path))

    assert sys.modules["features"] is imported


class SuiteReadError(Exception):
    """What the reader raises for a file it rejects."""

    def __init__(self, diagnostics):
        super().__init__("\n".join(str(d) for d in diagnostics))
        self.diagnostics = diagnostics


def reader_module(read_feature):
    """A loaded reader module, as SuiteReader sees one."""
    return SimpleNamespace(
        SuiteReadError=SuiteReadError, read_feature=read_feature
    )


def diagnostic(line, message):
    return SimpleNamespace(source=SimpleNamespace(line=line), message=message)


def test_a_rejected_file_s_diagnostics_become_one_line():
    def read_feature(repo_root, path):
        raise SuiteReadError(
            [diagnostic(3, "first"), diagnostic(9, "second\nwrapped")]
        )

    reader = SuiteReader(REPO_ROOT, reader_module(read_feature))

    with pytest.raises(UnreadableFile) as error:
        reader.read_feature(REPO_ROOT, "features/a.feature")

    assert error.value.error == "line 3: first; line 9: second wrapped"


def test_a_reader_that_fails_on_a_file_makes_it_unreadable():
    def read_feature(repo_root, path):
        raise KeyError("release")

    reader = SuiteReader(REPO_ROOT, reader_module(read_feature))

    with pytest.raises(UnreadableFile):
        reader.read_feature(REPO_ROOT, "features/a.feature")

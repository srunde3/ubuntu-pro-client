import pytest

from pro_e2e.mcp.settings import (
    ConfigError,
    Settings,
    ignored_behave_settings,
    load_settings,
)
from tests.conftest import make_repo_with_feature


@pytest.fixture
def outside(tmp_path):
    """A working directory in no checkout."""
    directory = tmp_path / "outside"
    directory.mkdir()
    return directory


@pytest.fixture
def served(tmp_path):
    """The environment naming a checkout to serve."""
    return {"UBUNTU_PRO_CLIENT_REPO": str(make_repo_with_feature(tmp_path))}


def test_load_settings_defaults(served, outside, tmp_path):
    settings = load_settings(served, outside)
    assert settings == Settings(
        poll_timeout=60,
        host="127.0.0.1",
        port=21000,
        repo_root=(tmp_path / "repo").resolve(),
    )


def test_with_no_checkout_named_the_server_serves_the_one_it_starts_in(
    tmp_path,
):
    repo = make_repo_with_feature(tmp_path)
    started_in = repo / "tools" / "pro-e2e"
    started_in.mkdir(parents=True)

    assert load_settings({}, started_in).repo_root == repo.resolve()


def test_a_named_checkout_wins_over_the_one_the_server_starts_in(tmp_path):
    named = make_repo_with_feature(tmp_path, name="named")
    started_in = make_repo_with_feature(tmp_path, name="started-in")
    environ = {"UBUNTU_PRO_CLIENT_REPO": str(named)}

    assert load_settings(environ, started_in).repo_root == named.resolve()


def test_a_server_started_outside_any_checkout_is_refused(outside):
    with pytest.raises(ConfigError, match="UBUNTU_PRO_CLIENT_REPO"):
        load_settings({}, outside)


def test_a_server_whose_checkout_is_not_one_is_refused(tmp_path, outside):
    # As a path seen only from inside a container would be.
    environ = {"UBUNTU_PRO_CLIENT_REPO": str(tmp_path / "project")}

    with pytest.raises(ConfigError, match="not an ubuntu-pro-client checkout"):
        load_settings(environ, outside)


def test_behave_settings_in_the_environment_are_reported_as_ignored():
    environ = {"PATH": "/bin", "UACLIENT_BEHAVE_CONTRACT_TOKEN": "x"}

    assert ignored_behave_settings(environ) == [
        "UACLIENT_BEHAVE_CONTRACT_TOKEN"
    ]


def test_load_settings_host_override(served, outside):
    environ = {**served, "PRO_E2E_MCP_HOST": "0.0.0.0"}

    assert load_settings(environ, outside).host == "0.0.0.0"


def test_load_settings_port_override(served, outside):
    environ = {**served, "PRO_E2E_MCP_PORT": "9001"}

    assert load_settings(environ, outside).port == 9001


def test_load_settings_port_non_integer_raises(served, outside):
    with pytest.raises(ConfigError, match="PRO_E2E_MCP_PORT"):
        load_settings({**served, "PRO_E2E_MCP_PORT": "abc"}, outside)


def test_load_settings_port_out_of_range_raises(served, outside):
    with pytest.raises(ConfigError, match="PRO_E2E_MCP_PORT"):
        load_settings({**served, "PRO_E2E_MCP_PORT": "70000"}, outside)
    with pytest.raises(ConfigError, match="PRO_E2E_MCP_PORT"):
        load_settings({**served, "PRO_E2E_MCP_PORT": "0"}, outside)


def test_poll_timeout_is_configurable(served, outside):
    environ = {**served, "PRO_E2E_MCP_POLL_TIMEOUT": "90"}

    assert load_settings(environ, outside).poll_timeout == 90


@pytest.mark.parametrize("value", ["0", "-1", "121", "soon", "1.5"])
def test_an_unusable_poll_timeout_is_rejected(value, served, outside):
    # The ceiling exists because the client's own request timeout is the
    # real limit; a value above it would hang rather than return.
    with pytest.raises(ConfigError) as error:
        load_settings({**served, "PRO_E2E_MCP_POLL_TIMEOUT": value}, outside)

    assert "PRO_E2E_MCP_POLL_TIMEOUT" in str(error.value)

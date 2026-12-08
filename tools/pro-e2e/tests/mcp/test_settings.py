import pytest

from pro_e2e.mcp.settings import (
    ConfigError,
    Settings,
    ignored_behave_settings,
    load_settings,
)
from tests.conftest import make_repo_with_feature


@pytest.fixture
def served(tmp_path):
    """The environment naming a checkout to serve, which every server
    needs."""
    return {"UBUNTU_PRO_CLIENT_REPO": str(make_repo_with_feature(tmp_path))}


def test_load_settings_defaults(served, tmp_path):
    settings = load_settings(served)
    assert settings == Settings(
        poll_timeout=60,
        host="127.0.0.1",
        port=21000,
        repo_root=(tmp_path / "repo").resolve(),
    )


def test_a_server_with_no_checkout_to_serve_is_refused():
    with pytest.raises(ConfigError, match="UBUNTU_PRO_CLIENT_REPO"):
        load_settings({})


def test_a_server_whose_checkout_is_not_one_is_refused(tmp_path):
    # As a path seen only from inside a container would be.
    with pytest.raises(ConfigError, match="not an ubuntu-pro-client checkout"):
        load_settings({"UBUNTU_PRO_CLIENT_REPO": str(tmp_path / "project")})


def test_behave_settings_in_the_environment_are_reported_as_ignored():
    environ = {"PATH": "/bin", "UACLIENT_BEHAVE_CONTRACT_TOKEN": "x"}

    assert ignored_behave_settings(environ) == [
        "UACLIENT_BEHAVE_CONTRACT_TOKEN"
    ]


def test_load_settings_host_override(served):
    settings = load_settings({**served, "PRO_E2E_MCP_HOST": "0.0.0.0"})

    assert settings.host == "0.0.0.0"


def test_load_settings_port_override(served):
    settings = load_settings({**served, "PRO_E2E_MCP_PORT": "9001"})

    assert settings.port == 9001


def test_load_settings_port_non_integer_raises(served):
    with pytest.raises(ConfigError, match="PRO_E2E_MCP_PORT"):
        load_settings({**served, "PRO_E2E_MCP_PORT": "abc"})


def test_load_settings_port_out_of_range_raises(served):
    with pytest.raises(ConfigError, match="PRO_E2E_MCP_PORT"):
        load_settings({**served, "PRO_E2E_MCP_PORT": "70000"})
    with pytest.raises(ConfigError, match="PRO_E2E_MCP_PORT"):
        load_settings({**served, "PRO_E2E_MCP_PORT": "0"})


def test_poll_timeout_is_configurable(served):
    settings = load_settings({**served, "PRO_E2E_MCP_POLL_TIMEOUT": "90"})

    assert settings.poll_timeout == 90


@pytest.mark.parametrize("value", ["0", "-1", "121", "soon", "1.5"])
def test_an_unusable_poll_timeout_is_rejected(value, served):
    # The ceiling exists because the client's own request timeout is the
    # real limit; a value above it would hang rather than return.
    with pytest.raises(ConfigError) as error:
        load_settings({**served, "PRO_E2E_MCP_POLL_TIMEOUT": value})

    assert "PRO_E2E_MCP_POLL_TIMEOUT" in str(error.value)

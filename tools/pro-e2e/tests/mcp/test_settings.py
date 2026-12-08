import pytest

from pro_e2e.mcp.settings import (
    ConfigError,
    Settings,
    ignored_behave_settings,
    load_settings,
)


def test_load_settings_defaults():
    settings = load_settings({})
    assert settings == Settings(
        poll_timeout=60,
        host="127.0.0.1",
        port=21000,
    )


def test_behave_settings_in_the_environment_are_reported_as_ignored():
    environ = {"PATH": "/bin", "UACLIENT_BEHAVE_CONTRACT_TOKEN": "x"}

    assert ignored_behave_settings(environ) == [
        "UACLIENT_BEHAVE_CONTRACT_TOKEN"
    ]


def test_load_settings_host_override():
    assert load_settings({"PRO_E2E_MCP_HOST": "0.0.0.0"}).host == "0.0.0.0"


def test_load_settings_port_override():
    assert load_settings({"PRO_E2E_MCP_PORT": "9001"}).port == 9001


def test_load_settings_port_non_integer_raises():
    with pytest.raises(ConfigError, match="PRO_E2E_MCP_PORT"):
        load_settings({"PRO_E2E_MCP_PORT": "abc"})


def test_load_settings_port_out_of_range_raises():
    with pytest.raises(ConfigError, match="PRO_E2E_MCP_PORT"):
        load_settings({"PRO_E2E_MCP_PORT": "70000"})
    with pytest.raises(ConfigError, match="PRO_E2E_MCP_PORT"):
        load_settings({"PRO_E2E_MCP_PORT": "0"})


def test_poll_timeout_is_configurable():
    settings = load_settings({"PRO_E2E_MCP_POLL_TIMEOUT": "90"})

    assert settings.poll_timeout == 90


@pytest.mark.parametrize("value", ["0", "-1", "121", "soon", "1.5"])
def test_an_unusable_poll_timeout_is_rejected(value):
    # The ceiling exists because the client's own request timeout is the
    # real limit; a value above it would hang rather than return.
    with pytest.raises(ConfigError) as error:
        load_settings({"PRO_E2E_MCP_POLL_TIMEOUT": value})

    assert "PRO_E2E_MCP_POLL_TIMEOUT" in str(error.value)

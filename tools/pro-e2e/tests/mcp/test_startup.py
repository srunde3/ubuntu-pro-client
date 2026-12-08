"""Process-level startup behavior: config must fail loudly but cleanly.

These spawn a real subprocess because the failure happens at module import
time, before any test could exercise it via an already-imported module.
"""

import os
import subprocess
import sys

import pytest

pytestmark = pytest.mark.integration


def _run_import(env_overrides: dict[str, str]) -> subprocess.CompletedProcess:
    env = {**os.environ, **env_overrides}
    return subprocess.run(
        [sys.executable, "-c", "from pro_e2e.mcp import server"],
        env=env,
        capture_output=True,
        text=True,
    )


def test_invalid_config_exits_nonzero_with_clean_message():
    result = _run_import({"PRO_E2E_MCP_PORT": "notanumber"})

    assert result.returncode == 1
    assert result.stderr.strip() == (
        "pro-e2e mcp: invalid configuration: "
        "PRO_E2E_MCP_PORT must be a valid port number, got 'notanumber'"
    )
    assert "Traceback" not in result.stderr


def test_a_server_started_outside_any_checkout_exits_with_a_clean_message(
    tmp_path,
):
    env = {
        name: value
        for name, value in os.environ.items()
        if name != "UBUNTU_PRO_CLIENT_REPO"
    }
    result = subprocess.run(
        [sys.executable, "-c", "from pro_e2e.mcp import server"],
        env=env,
        cwd=tmp_path,
        capture_output=True,
        text=True,
    )

    assert result.returncode == 1
    assert result.stderr.strip() == (
        "pro-e2e mcp: invalid configuration: no checkout to serve: "
        f"{tmp_path} is not in an ubuntu-pro-client checkout. Start the "
        "server in one, pass --repo-root or set UBUNTU_PRO_CLIENT_REPO"
    )


def test_valid_config_imports_cleanly():
    result = _run_import({"PRO_E2E_MCP_PORT": "8001"})

    assert result.returncode == 0
    assert result.stderr == ""

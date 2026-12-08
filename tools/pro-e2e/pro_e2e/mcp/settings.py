"""The MCP server's own settings, read from its environment.

Settings are parsed and validated once, when the server starts. Invalid
values raise ``ConfigError`` loudly rather than degrading at request time.
"""

from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path

from pro_e2e.behave.environment import BEHAVE_ENV_PREFIX
from pro_e2e.jobs.adapters import find_checkout, validated_repo_root
from pro_e2e.jobs.domain.layout import REPO_ENV_VAR

HOST_ENV_VAR = "PRO_E2E_MCP_HOST"
PORT_ENV_VAR = "PRO_E2E_MCP_PORT"
_DEFAULT_HOST = "127.0.0.1"
_DEFAULT_PORT = 21000

POLL_TIMEOUT_ENV_VAR = "PRO_E2E_MCP_POLL_TIMEOUT"


# How long a waiting tool (wait_for_jobs, await_campaign_events) may hold a
# request open. The real ceiling is the client's own request timeout, which
# varies per host and is not ours to set, so this is configurable and capped
# conservatively.
DEFAULT_POLL_TIMEOUT = 60


MAX_POLL_TIMEOUT = 120


class ConfigError(Exception):
    """Raised when environment configuration is invalid at startup."""


@dataclass(frozen=True)
class Settings:
    """Validated server settings parsed once at startup."""

    poll_timeout: int
    host: str
    port: int
    # The one checkout the server serves: every tool lists, runs and keeps
    # its state in it.
    repo_root: Path


def load_settings(environ: Mapping[str, str], cwd: Path) -> Settings:
    """Parse and validate settings from ``environ``, and from ``cwd`` for
    the checkout when the environment names none.

    Raises ConfigError if any value is unusable, or if there is no checkout
    to serve.
    """
    return Settings(
        poll_timeout=_parse_poll_timeout(environ),
        host=environ.get(HOST_ENV_VAR, "").strip() or _DEFAULT_HOST,
        port=_parse_port(environ),
        repo_root=_parse_repo_root(environ, cwd),
    )


def ignored_behave_settings(environ: Mapping[str, str]) -> list[str]:
    """The behave settings in ``environ``, which no job will see.

    A job gets behave settings only from the service's config, so it is the
    same whoever starts it.
    """
    return sorted(
        name for name in environ if name.startswith(BEHAVE_ENV_PREFIX)
    )


def _parse_poll_timeout(environ: Mapping[str, str]) -> int:
    raw = environ.get(POLL_TIMEOUT_ENV_VAR, "").strip()
    if not raw:
        return DEFAULT_POLL_TIMEOUT

    try:
        value = int(raw)
    except ValueError:
        raise ConfigError(
            f"{POLL_TIMEOUT_ENV_VAR} must be an integer "
            f"between 1 and {MAX_POLL_TIMEOUT}, got {raw!r}"
        )

    if not 0 < value <= MAX_POLL_TIMEOUT:
        raise ConfigError(
            f"{POLL_TIMEOUT_ENV_VAR} must be an integer "
            f"between 1 and {MAX_POLL_TIMEOUT}, got {raw!r}"
        )

    return value


def _parse_port(environ: Mapping[str, str]) -> int:
    raw = environ.get(PORT_ENV_VAR, "").strip()
    if not raw:
        return _DEFAULT_PORT

    try:
        value = int(raw)
    except ValueError:
        raise ConfigError(
            f"{PORT_ENV_VAR} must be a valid port number, got {raw!r}"
        )

    if not 0 < value < 65536:
        raise ConfigError(
            f"{PORT_ENV_VAR} must be a valid port number, got {raw!r}"
        )

    return value


def _parse_repo_root(environ: Mapping[str, str], cwd: Path) -> Path:
    raw = environ.get(REPO_ENV_VAR, "").strip()
    if raw:
        try:
            return validated_repo_root(Path(raw).expanduser())
        except ValueError as error:
            raise ConfigError(f"{REPO_ENV_VAR}: {error}") from None

    found = find_checkout(cwd)
    if found is None:
        raise ConfigError(
            f"no checkout to serve: {cwd} is not in an ubuntu-pro-client "
            f"checkout. Start the server in one, pass --repo-root or set "
            f"{REPO_ENV_VAR}"
        )
    return found

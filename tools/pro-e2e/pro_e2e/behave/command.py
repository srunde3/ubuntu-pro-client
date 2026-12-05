"""The behave run for one unit."""

import re
from pathlib import Path
from signal import Signals

from pro_e2e.jobs.domain.jobs import Stopping, Unit

# behave's dependencies. uv installs them into an environment in its own
# cache, which it never changes in place, so jobs side by side share it.
REQUIREMENTS = Path(__file__).with_name("requirements.txt")

# The host's interpreter. A path, because uv takes a name such as
# ``python3`` to mean a uv-managed Python or the active virtualenv first.
PYTHON = "/usr/bin/python3"

# behave takes SIGINT as KeyboardInterrupt: it marks the run aborted and
# still runs the after hooks and the context cleanups, which delete the
# machines a scenario made. uv, with no terminal on its stdin, passes a
# SIGINT it receives on to behave once. The grace covers the slowest
# cleanup the hooks do (collecting logs, then waiting for the WSL host VM
# to shut down) with room to spare: a run still going after it is killed,
# and only then can a machine be left behind.
STOPPING = Stopping(signal=Signals.SIGINT, grace_seconds=300.0)


def exact_name_pattern(scenario: str) -> str:
    """A behave ``--name`` regex matching this scenario and nothing else.

    behave names each Scenario Outline row ``<name> -- @<row> <examples>``,
    so the row suffix is allowed; any other longer name is not.
    """
    return "^{}(?: -- @.*)?$".format(re.escape(scenario))


def build_command(unit: Unit, json_report_path: Path) -> list[str]:
    """behave under ``uv run``, selecting exactly ``unit`` and writing its
    JSON report to ``json_report_path``.

    ``--isolated`` keeps the host's site-packages out, and behave imports
    the checkout it runs in from its working directory.
    """
    command = ["uv", "run", "--no-project", "--isolated"]
    command.extend(["--python", PYTHON])
    command.extend(["--with-requirements", str(REQUIREMENTS)])
    command.extend(["--", "behave", "-v", unit.feature])
    command.extend(["--name", exact_name_pattern(unit.scenario)])
    command.extend(["-D", f"releases={unit.release}"])
    command.extend(["-D", f"machine_types={unit.machine_type}"])
    command.extend(["-f", "json", "-o", str(json_report_path)])
    command.extend(["-f", "plain"])
    return command

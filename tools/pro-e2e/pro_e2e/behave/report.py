"""Reading a behave job: each run its JSON report shows, and its log's
skip reasons, hook errors and the failures the report has no text for."""

import json
import re
from collections import defaultdict, deque
from pathlib import Path
from typing import Any, Sequence

from pro_e2e.behave.logs import FailingStep, digest_log, failing_steps
from pro_e2e.jobs.domain.results import ObservedInstance
from pro_e2e.jobs.messages import Failure, InstanceStatus

# behave's scenario statuses: a failing step is a failure of the product;
# anything else that is not a pass or a skip means the test machinery broke.
STATUS_OF = {
    "passed": InstanceStatus.PASSED,
    "failed": InstanceStatus.FAILED,
    "error": InstanceStatus.FAILED,
    "skipped": InstanceStatus.SKIPPED,
}

# The step statuses a failing step reports.
FAILING_STEP_STATUSES = frozenset({"failed", "error", "undefined"})

_TRACEBACK_START = "Traceback (most recent call last):"

_FRAME = '  File "'

# behave logs why it skipped each run: "SKIP Scenario <name>: <reason>".
_SKIP_LINE = re.compile(r"SKIP Scenario (?P<rest>.*)$")


def read_report(path: Path) -> list[Any] | None:
    """behave's JSON report, or None if it is missing or unreadable."""
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    return data if isinstance(data, list) else None


def read_log(path: Path) -> list[str]:
    try:
        text = path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return []
    return text.rstrip("\n").split("\n") if text else []


def _skip_reasons(
    log: Sequence[str], names: Sequence[str]
) -> dict[str, deque[str]]:
    """Each run's skip reasons, in the order behave logged them."""
    reasons: dict[str, deque[str]] = defaultdict(deque)
    known = sorted(set(names), key=len, reverse=True)
    for line in log:
        match = _SKIP_LINE.search(line)
        if not match:
            continue
        rest = match.group("rest")
        for name in known:
            if rest.startswith(name + ": "):
                reasons[name].append(rest[len(name) + 2 :])
                break
    return reasons


def split_failure(text: str) -> tuple[str, str]:
    """A failure's text as its message and its traceback's frames.

    The traceback runs from its first line to the end of its last frame,
    chained exceptions included. The message is the text before the
    traceback, such as behave's ``ASSERT FAILED`` block, or else the
    exception raised after the last frame. Either way the final exception
    line repeats the message, so it is not kept twice.
    """
    lines = text.split("\n")
    start = next(
        (
            i
            for i, line in enumerate(lines)
            if line.startswith(_TRACEBACK_START)
        ),
        None,
    )
    if start is None:
        return text.strip(), ""
    end = start + 1
    for position in range(start, len(lines)):
        if lines[position].startswith(_FRAME):
            end = position + 1
            while end < len(lines) and lines[end].startswith(" "):
                end += 1
    before = "\n".join(lines[:start]).strip()
    raised = "\n".join(lines[end:]).strip()
    return before or raised, "\n".join(lines[start:end])


class _LogSteps:
    """The log's failing steps, taken in order as the report's steps
    claim them."""

    def __init__(self, steps: Sequence[FailingStep]) -> None:
        self._steps = list(steps)
        self._next = 0

    def claim(self, keyword: str, name: str, status: str) -> list[str]:
        """The region under the next log step that is this one, or []."""
        text = "{} {} ... {} in ".format(keyword, name, status)
        for position in range(self._next, len(self._steps)):
            if self._steps[position].step.text.startswith(text):
                self._next = position + 1
                return self._steps[position].region
        return []


def _failures(
    instance: str, element: dict[str, Any], log: _LogSteps
) -> list[Failure]:
    """Each failing step. behave writes a message only for a failed
    assertion; any other exception's text is read from the log."""
    failures = []
    for step in element.get("steps") or []:
        result = step.get("result") or {}
        status = str(result.get("status", ""))
        if status not in FAILING_STEP_STATUSES:
            continue
        name = str(step.get("name", ""))
        text = _error_message(result)
        if not text:
            text = "\n".join(
                log.claim(str(step.get("keyword", "")), name, status)
            )
        message, traceback = split_failure(text)
        failures.append(
            Failure(
                instance=instance,
                step=name,
                status=status,
                message=message,
                message_omitted=0,
                traceback=traceback,
            )
        )
    return failures


def _error_message(result: dict[str, Any]) -> str:
    """A step's error. behave's JSON report writes it as a list of lines."""
    message = result.get("error_message", "")
    if isinstance(message, list):
        return "\n".join(str(line) for line in message)
    return str(message)


def observe(report: Path, log: Path) -> list[ObservedInstance] | None:
    """Every run the report shows, as the tool's observations.

    A run is identified by its location, ``<feature>:<line>``. A run whose
    status says the test machinery broke takes its reason from the log's
    first hook error, when it shows one. A failing step's message and
    traceback are kept whole.
    """
    data = read_report(report)
    if data is None:
        return None
    elements = [
        element
        for feature in data
        if isinstance(feature, dict)
        for element in feature.get("elements") or []
        if isinstance(element, dict) and element.get("type") == "scenario"
    ]
    lines = read_log(log)
    log_steps = _LogSteps(failing_steps(lines))
    skips = _skip_reasons(lines, [str(e.get("name", "")) for e in elements])
    hook_errors = [
        region.exception
        for region in digest_log(lines).errors
        if region.kind == "hook_error"
    ]
    observed = []
    for element in elements:
        name = str(element.get("name", ""))
        id = str(element.get("location", "")).removeprefix("./")
        raw = element.get("status")
        status = STATUS_OF.get(str(raw), InstanceStatus.ERROR)
        reason = ""
        if status == InstanceStatus.SKIPPED and skips[name]:
            reason = skips[name].popleft()
        elif status == InstanceStatus.ERROR:
            reason = (
                hook_errors[0]
                if hook_errors
                else "behave status {}".format(raw)
            )
        observed.append(
            ObservedInstance(
                id=id,
                name=name,
                status=status,
                reason=reason,
                failures=tuple(_failures(id, element, log_steps)),
            )
        )
    return observed

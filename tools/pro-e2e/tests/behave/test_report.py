"""Reading a behave job's report and log into observations."""

import json
from pathlib import Path

import pytest

from pro_e2e.behave.report import STATUS_OF, observe, split_failure
from pro_e2e.jobs.messages import Failure, InstanceStatus

# Real reports and logs, trimmed to the failing rows, with the checkout's
# path replaced by /repo.
FIXTURES = Path(__file__).parent / "fixtures"

FEATURE = "features/cli/attach.feature"
ROW = "Attach -- @1.1 ubuntu release"
OTHER_ROW = "Attach -- @1.2 ubuntu release"


def element(name, line, status, steps=(), type="scenario"):
    return {
        "type": type,
        "keyword": "Scenario Outline",
        "name": name,
        "tags": [],
        "location": "{}:{}".format(FEATURE, line),
        "steps": list(steps),
        "status": status,
    }


def step(name, status, error_message=None, keyword="Then"):
    result = {"status": status, "duration": 0.1}
    if error_message is not None:
        result["error_message"] = error_message
    return {
        "keyword": keyword,
        "step_type": "then",
        "name": name,
        "result": result,
    }


def write(tmp_path, elements, log=""):
    report = tmp_path / "report.json"
    report.write_text(json.dumps([{"name": "Attach", "elements": elements}]))
    stdout = tmp_path / "stdout.log"
    stdout.write_text(log)
    return report, stdout


# Every scenario status behave writes, and what it says about the unit.
BEHAVE_STATUSES = {
    "passed": InstanceStatus.PASSED,
    "failed": InstanceStatus.FAILED,
    "error": InstanceStatus.FAILED,
    "skipped": InstanceStatus.SKIPPED,
    "hook_error": InstanceStatus.ERROR,
    "cleanup_error": InstanceStatus.ERROR,
    "undefined": InstanceStatus.ERROR,
    "pending": InstanceStatus.ERROR,
    "untested": InstanceStatus.ERROR,
    None: InstanceStatus.ERROR,
}


def test_every_status_is_reached():
    assert set(BEHAVE_STATUSES.values()) == set(InstanceStatus)


def test_every_mapped_status_has_an_expectation():
    assert set(STATUS_OF) <= set(BEHAVE_STATUSES)


@pytest.mark.parametrize("raw, expected", BEHAVE_STATUSES.items(), ids=str)
def test_each_behave_status(tmp_path, raw, expected):
    report, log = write(tmp_path, [element(ROW, 10, raw)])

    (observed,) = observe(report, log)

    assert observed.status == expected


def test_a_run_is_identified_by_its_location(tmp_path):
    report, log = write(tmp_path, [element(ROW, 10, "passed")])

    (observed,) = observe(report, log)

    assert (observed.id, observed.name) == ("{}:10".format(FEATURE), ROW)


def test_backgrounds_are_not_runs(tmp_path):
    report, log = write(
        tmp_path,
        [
            element("", 3, "passed", type="background"),
            element(ROW, 10, "passed"),
        ],
    )

    observed = observe(report, log)

    assert [o.name for o in observed] == [ROW]


# behave's JSON report writes a step's error as a list of lines.
ERROR_LINES = ["ASSERT FAILED: Expected release", "  bionic", "  got focal"]
JOINED_ERROR = "ASSERT FAILED: Expected release\n  bionic\n  got focal"


def test_failing_steps_are_the_failures(tmp_path):
    report, log = write(
        tmp_path,
        [
            element(
                ROW,
                10,
                "failed",
                [
                    step("it attaches", "passed"),
                    step("it works", "failed", ERROR_LINES),
                ],
            )
        ],
    )

    (observed,) = observe(report, log)

    assert observed.failures == (
        Failure(
            instance="{}:10".format(FEATURE),
            step="it works",
            status="failed",
            message=JOINED_ERROR,
            message_omitted=0,
            traceback="",
        ),
    )


@pytest.mark.parametrize(
    "error_message",
    [
        pytest.param(ERROR_LINES, id="list-of-lines"),
        pytest.param(JOINED_ERROR, id="one-string"),
    ],
)
def test_a_failure_s_message_reads_as_lines(tmp_path, error_message):
    report, log = write(
        tmp_path,
        [
            element(
                ROW, 10, "failed", [step("it works", "failed", error_message)]
            )
        ],
    )

    (observed,) = observe(report, log)

    (failure,) = observed.failures
    assert failure.message == JOINED_ERROR


FRAMES = [
    "Traceback (most recent call last):",
    '  File "behave/model.py", line 1991, in run',
    "    match.run(runner.context)",
    '  File "features/steps/shell.py", line 45, in when_i_run',
    "    assert_that(returncode, equal_to(0))",
    "    ^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^",
]
CAUSE_FRAMES = [
    "Traceback (most recent call last):",
    '  File "features/util.py", line 311, in build_debs',
    "    subprocess.run(",
    "KeyError: 'base'",
    "",
    "The above exception was the direct cause of the following exception:",
    "",
]
ASSERTION = "ASSERT FAILED: \nExpected: <0>\n     but: was <100>"
RAISED = "AssertionError: \nExpected: <0>\n     but: was <100>"
EXCEPTION = "subprocess.CalledProcessError: Command 'sbuild' returned 1."

# A failure's text, and the message and traceback it splits into.
SPLITS = [
    pytest.param(
        "\n".join([ASSERTION, "", *FRAMES, RAISED, ""]),
        (ASSERTION, "\n".join(FRAMES)),
        id="assertion-then-traceback",
    ),
    pytest.param(
        "\n".join([*FRAMES, EXCEPTION]),
        (EXCEPTION, "\n".join(FRAMES)),
        id="exception-only",
    ),
    pytest.param(
        "\n".join([*CAUSE_FRAMES, *FRAMES, EXCEPTION]),
        (EXCEPTION, "\n".join([*CAUSE_FRAMES, *FRAMES])),
        id="chained",
    ),
    pytest.param(ASSERTION, (ASSERTION, ""), id="no-traceback"),
    pytest.param("", ("", ""), id="empty"),
]


@pytest.mark.parametrize("text, expected", SPLITS)
def test_a_failure_splits_into_its_message_and_frames(text, expected):
    split = split_failure(text)

    assert split == expected


# The real failures' message and frames; frames are shared by both rows of
# the exception fixture.
SBUILD_FAILED = (
    "subprocess.CalledProcessError: Command '['sbuild', '--no-run-lintian', "
    "'--resolve-alternatives', '--no-clean-source', '--build-dir', "
    "'/tmp/uaclient-behave/sbuild', '--arch', 'amd64', '-d', 'bionic', "
    "'/tmp/uaclient-behave/behave-ua-src']' returned non-zero exit status 1."
)
BEHAVE_FRAMES = (
    "Traceback (most recent call last):\n"
    '  File "/repo/.tox/behave/lib/python3.12/site-packages/behave/model.py"'
    ", line 1991, in run\n"
    "    match.run(runner.context)\n"
    '  File "/repo/.tox/behave/lib/python3.12/site-packages/behave/'
    'matchers.py", line 105, in run\n'
    "    self.func(context, *args, **kwargs)\n"
)
SBUILD_FRAMES = BEHAVE_FRAMES + (
    '  File "features/steps/machines.py", line 212, in given_a_sut_machine\n'
    "    build_debs(\n"
    '  File "/repo/features/util.py", line 330, in build_debs\n'
    "    raise e\n"
    '  File "/repo/features/util.py", line 311, in build_debs\n'
    "    subprocess.run(\n"
    '  File "/usr/lib/python3.12/subprocess.py", line 571, in run\n'
    "    raise CalledProcessError(retcode, process.args,"
)
EXCEPTION_FEATURE = "features/api/unattended_upgrades.feature"
SBUILD_STEP = (
    "a `bionic` `lxd-container` machine with ubuntu-advantage-tools installed"
)


def sbuild_failure(line):
    return Failure(
        instance="{}:{}".format(EXCEPTION_FEATURE, line),
        step=SBUILD_STEP,
        status="error",
        message=SBUILD_FAILED,
        message_omitted=0,
        traceback=SBUILD_FRAMES,
    )


def test_an_exception_s_message_and_frames_come_from_the_log():
    # behave writes no text into its report for an exception in a step.
    fixture = FIXTURES / "exception"

    observed = observe(fixture / "report.json", fixture / "stdout.log")

    assert [o.failures for o in observed] == [
        (sbuild_failure(251),),
        (sbuild_failure(252),),
    ]


APT_INSTALL_FRAMES = BEHAVE_FRAMES + (
    '  File "/repo/features/steps/packages.py", line 133, in '
    "when_i_apt_install\n"
    "    when_i_retry_run_command(\n"
    '  File "/repo/features/steps/shell.py", line 45, in '
    "when_i_retry_run_command\n"
    "    assert_that(context.process.returncode, equal_to(0))\n"
    '  File "/repo/.tox/behave/lib/python3.12/site-packages/hamcrest/core/'
    'assert_that.py", line 58, in assert_that\n'
    "    _assert_match(actual=actual_or_assertion, matcher=matcher, "
    "reason=reason)\n"
    '  File "/repo/.tox/behave/lib/python3.12/site-packages/hamcrest/core/'
    'assert_that.py", line 73, in _assert_match\n'
    "    raise AssertionError(description)"
)


def test_an_assertion_s_message_and_frames_come_from_the_report():
    fixture = FIXTURES / "assertion"

    (observed,) = observe(fixture / "report.json", fixture / "stdout.log")

    assert observed.failures == (
        Failure(
            instance="features/cli/security_status.feature:1302",
            step="I apt install `base-files=9.4ubuntu4 wget=1.17.1-1ubuntu1`",
            status="failed",
            message=ASSERTION,
            message_omitted=0,
            traceback=APT_INSTALL_FRAMES,
        ),
    )


def errored_row(name, exception):
    return [
        "  Scenario Outline: {}".format(name),
        "    Given a machine ... error in 0.1s",
        *FRAMES,
        exception,
        "",
    ]


FIRST_EXCEPTION = "KeyError: 'base'"
SECOND_EXCEPTION = "ValueError: no lane"


def test_errored_steps_take_the_log_s_failures_in_run_order(tmp_path):
    # Both rows' steps read the same in the log; only order tells them apart.
    log = "\n".join(
        [
            *errored_row(ROW, FIRST_EXCEPTION),
            *errored_row(OTHER_ROW, SECOND_EXCEPTION),
        ]
    )
    errored = [step("a machine", "error", keyword="Given")]
    report, stdout = write(
        tmp_path,
        [
            element(ROW, 10, "error", errored),
            element(OTHER_ROW, 11, "error", errored),
        ],
        log,
    )

    observed = observe(report, stdout)

    assert [o.failures[0].message for o in observed] == [
        FIRST_EXCEPTION,
        SECOND_EXCEPTION,
    ]


def test_an_errored_step_the_log_does_not_show_has_no_message(tmp_path):
    errored = [step("a machine", "error", keyword="Given")]
    report, stdout = write(tmp_path, [element(ROW, 10, "error", errored)])

    (observed,) = observe(report, stdout)

    assert (observed.failures[0].message, observed.failures[0].traceback) == (
        "",
        "",
    )


def test_skip_reasons_come_from_the_log_in_order(tmp_path):
    # Two outlines may share a name; behave logs their skips in run order.
    log = (
        "WARNING:behave:SKIP Scenario {}: release is bionic - skipping.\n"
        "WARNING:behave:SKIP Scenario {}: release is focal - skipping.\n"
    ).format(ROW, ROW)
    report, stdout = write(
        tmp_path,
        [element(ROW, 10, "skipped"), element(ROW, 40, "skipped")],
        log,
    )

    observed = observe(report, stdout)

    assert [o.reason for o in observed] == [
        "release is bionic - skipping.",
        "release is focal - skipping.",
    ]


def test_a_broken_run_takes_its_reason_from_the_log_s_hook_error(tmp_path):
    log = "HOOK-ERROR in after_scenario: InstanceNotFoundError\n\n"
    report, stdout = write(tmp_path, [element(ROW, 10, "hook_error")], log)

    (observed,) = observe(report, stdout)

    assert (
        observed.reason
        == "HOOK-ERROR in after_scenario: InstanceNotFoundError"
    )


def test_a_broken_run_with_nothing_in_the_log_names_its_status(tmp_path):
    report, log = write(tmp_path, [element(ROW, 10, "cleanup_error")])

    (observed,) = observe(report, log)

    assert observed.reason == "behave status cleanup_error"


@pytest.mark.parametrize("text", ["", "not json", "{}"], ids=repr)
def test_no_readable_report_is_none(tmp_path, text):
    report = tmp_path / "report.json"
    if text:
        report.write_text(text)

    assert observe(report, tmp_path / "stdout.log") is None


def test_rows_of_other_combos_are_observed_too(tmp_path):
    # Deciding which runs are the unit's is the rules' job, not the reader's.
    report, log = write(
        tmp_path,
        [element(ROW, 10, "passed"), element(OTHER_ROW, 11, "skipped")],
    )

    observed = observe(report, log)

    assert [o.name for o in observed] == [ROW, OTHER_ROW]

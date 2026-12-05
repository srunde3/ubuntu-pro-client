"""What an ended job established for its unit."""

import pytest

from pro_e2e.campaign.domain.classify import (
    DIED,
    INTERRUPTIONS,
    JOB_UNREADABLE,
    MAX_RECORD_MESSAGE_CHARS,
    JobStatus,
    classify_result,
)
from pro_e2e.campaign.domain.records import (
    Failure,
    FinishedRecord,
    InstanceResult,
    InstanceStatus,
    InterruptedRecord,
    Outcome,
    Unit,
)

AT = "2026-09-12T12:00:00Z"


UNIT_A = Unit("features/a.feature", "A", "jammy", "lxd-container")

ROW = InstanceResult(
    id="features/a.feature:10",
    name="A -- @1.1 ubuntu release",
    status=InstanceStatus.FAILED,
)

# Why the job decided its outcome, as its result says.
JOB_REASON = "the command exited 2"


def finished(outcome, job_id="job1", reason="", failures=()):
    return JobStatus(
        state="finished",
        job_id=job_id,
        outcome=outcome,
        reason=reason,
        instances=(ROW,),
        failures=tuple(failures),
    )


TRACEBACK = 'Traceback (most recent call last):\n  File "steps.py", line 1'


def failure(n, message="it did not", truncated=False):
    return Failure(
        instance=ROW.id,
        step="step {}".format(n),
        status="failed",
        message=message,
        truncated=truncated,
        traceback=TRACEBACK,
    )


# Each outcome a job can decide is the attempt's outcome.
CLASSIFY_CASES = [
    pytest.param(finished(o.value), o, id=o.value) for o in Outcome
]


def test_every_outcome_is_reached_by_a_case():
    assert {case.values[1] for case in CLASSIFY_CASES} == set(Outcome)


@pytest.mark.parametrize("status, outcome", CLASSIFY_CASES)
def test_the_attempt_takes_the_job_s_outcome(status, outcome):
    classified = classify_result(UNIT_A, status, AT)

    assert classified.outcome == outcome


def test_the_attempt_keeps_the_job_s_reason_and_instances():
    classified = classify_result(
        UNIT_A, finished("error", reason=JOB_REASON), AT
    )

    assert (classified.reason, classified.instances) == (JOB_REASON, (ROW,))


# Any number above one: every failing step is kept, however many.
FAILING_STEPS = 5


def test_the_attempt_keeps_every_failing_step():
    failures = [failure(n) for n in range(FAILING_STEPS)]

    classified = classify_result(
        UNIT_A, finished("failed", failures=failures), AT
    )

    assert classified.failures == tuple(failures)


def test_a_long_message_is_cut_to_an_excerpt_marked_truncated():
    message = "x" * (MAX_RECORD_MESSAGE_CHARS + 1)

    classified = classify_result(
        UNIT_A, finished("failed", failures=[failure(1, message)]), AT
    )

    assert classified.failures == (
        failure(1, "x" * MAX_RECORD_MESSAGE_CHARS, truncated=True),
    )


def test_a_message_within_the_bound_is_whole():
    message = "x" * MAX_RECORD_MESSAGE_CHARS

    classified = classify_result(
        UNIT_A, finished("failed", failures=[failure(1, message)]), AT
    )

    assert classified.failures == (failure(1, message),)


@pytest.mark.parametrize("outcome", ["bogus", None], ids=repr)
def test_a_finish_the_campaign_cannot_read_is_an_error_that_says_so(outcome):
    classified = classify_result(UNIT_A, finished(outcome), AT)

    assert classified.outcome == Outcome.ERROR
    assert classified.reason.startswith(
        "the campaign could not read the job's status"
    )


def test_an_unreadable_job_is_an_error_that_says_why():
    status = JobStatus(
        state=JOB_UNREADABLE, job_id="job1", error="result: not JSON"
    )

    closed = classify_result(UNIT_A, status, AT)

    assert closed == FinishedRecord(
        unit=UNIT_A,
        job_id="job1",
        outcome=Outcome.ERROR,
        at=AT,
        reason="the job cannot be read: result: not JSON",
    )


@pytest.mark.parametrize("reason", INTERRUPTIONS)
def test_an_interrupted_job_is_an_interrupted_attempt(reason):
    status = JobStatus(state="interrupted", job_id="job1", interruption=reason)

    closed = classify_result(UNIT_A, status, AT)

    assert closed == InterruptedRecord(
        unit=UNIT_A, job_id="job1", at=AT, reason=reason
    )


def test_an_interruption_with_no_known_reason_is_a_death():
    status = JobStatus(state="interrupted", job_id="job1")

    closed = classify_result(UNIT_A, status, AT)

    assert closed.reason == DIED


def test_a_classified_result_keeps_the_job_id_and_time():
    classified = classify_result(UNIT_A, finished("passed"), AT)

    assert (classified.job_id, classified.at) == ("job1", AT)

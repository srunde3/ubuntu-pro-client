"""What an ended job established for its unit."""

from __future__ import annotations

from dataclasses import dataclass

from pro_e2e.campaign.domain.records import (
    Failure,
    FinishedRecord,
    InstanceResult,
    InterruptedRecord,
    Outcome,
    Unit,
)

JOB_FINISHED = "finished"


# The record log is replayed on every campaign read and reconcile, so a
# failure's record holds at most this much of its message.
MAX_RECORD_MESSAGE_CHARS = 2000


# A job that ended without a result: it was killed, or its process died.
JOB_INTERRUPTED = "interrupted"


# A job one of whose files cannot be read: its ``error`` says why.
JOB_UNREADABLE = "unreadable"


# The states of a job that has ended.
JOB_ENDED = (JOB_FINISHED, JOB_INTERRUPTED, JOB_UNREADABLE)


# Why an attempt is interrupted: its job was killed, or its process died.
KILLED = "killed"
DIED = "died"
INTERRUPTIONS = (KILLED, DIED)


@dataclass(frozen=True)
class JobStatus:
    """A job as a campaign sees it when it looks.

    ``outcome``, ``reason``, ``instances`` and ``failures`` are the result a
    finished job decided; ``interruption`` says why an interrupted one has
    none, and ``error`` why an unreadable one cannot be read.
    """

    state: str
    job_id: str
    started_at: str = ""
    outcome: str | None = None
    reason: str = ""
    interruption: str = ""
    error: str = ""
    instances: tuple[InstanceResult, ...] = ()
    failures: tuple[Failure, ...] = ()

    @property
    def ended(self) -> bool:
        return self.state in JOB_ENDED


def classify_result(
    unit: Unit, status: JobStatus, at: str = ""
) -> FinishedRecord | InterruptedRecord:
    """The record that closes an ended job's attempt.

    A job that was killed, or whose process died, established nothing, so
    its attempt is interrupted and the unit may be queued again. A finished
    job's attempt takes the result the job decided. A job whose files
    cannot be read decided nothing the campaign can use, so its attempt is
    an ``error`` naming why. Never raises: a scheduler has nobody to raise
    at.
    """
    if status.state == JOB_UNREADABLE:
        return FinishedRecord(
            unit=unit,
            job_id=status.job_id,
            outcome=Outcome.ERROR,
            at=at,
            reason="the job cannot be read: {}".format(status.error),
        )
    if status.state == JOB_INTERRUPTED:
        return InterruptedRecord(
            unit=unit,
            job_id=status.job_id,
            at=at,
            reason=(
                status.interruption
                if status.interruption in INTERRUPTIONS
                else DIED
            ),
        )
    try:
        outcome = Outcome(status.outcome)
    except ValueError:
        return FinishedRecord(
            unit=unit,
            job_id=status.job_id,
            outcome=Outcome.ERROR,
            at=at,
            reason=(
                "the campaign could not read the job's status: "
                "outcome {!r}".format(status.outcome)
            ),
        )
    return FinishedRecord(
        unit=unit,
        job_id=status.job_id,
        outcome=outcome,
        at=at,
        reason=status.reason,
        instances=status.instances,
        failures=tuple(
            failure.cut(MAX_RECORD_MESSAGE_CHARS)
            for failure in status.failures
        ),
    )

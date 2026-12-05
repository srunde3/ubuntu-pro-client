"""How a job row's failure messages are cut for a bounded answer."""

import pytest

from pro_e2e.jobs.messages import FailureSummary, JobRow, JobState
from pro_e2e.jobs.views import capped_row

JOB_ID = "job0001"
# Any command name: the marker repeats it.
ERRORS_COMMAND = "show-errors"
# Any cap, and messages either side of it.
CHARS = 5
SHORT = "boom"
LONG = "kaboom!"


def row_failing_with(message):
    return JobRow(
        job_id=JOB_ID,
        state=JobState.FINISHED,
        failures=[
            FailureSummary(
                instance="features/a.feature:9",
                step="Then it works",
                status="failed",
                message=message,
                truncated=False,
            )
        ],
    )


@pytest.mark.parametrize(
    "message, shown",
    [
        pytest.param(SHORT, (SHORT, False), id="within-the-cap"),
        pytest.param(
            LONG,
            (
                "kaboo… [truncated: show-errors job0001 shows the rest]",
                True,
            ),
            id="over-the-cap",
        ),
    ],
)
def test_a_message_over_the_cap_is_cut_and_names_the_rest(message, shown):
    row = row_failing_with(message)

    capped = capped_row(row, CHARS, ERRORS_COMMAND)

    (failure,) = capped.failures
    assert (failure.message, failure.truncated) == shown

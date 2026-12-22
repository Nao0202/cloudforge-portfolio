"""Plan notifications for one probe stream; no transport or persistence."""
from collections.abc import Callable
from enum import Enum

from .observation import Assessment, State


class Notice(str, Enum):
    PROBE_TIMEOUT = "probe_timeout"
    PROBE_RECOVERED = "probe_recovered"


def plan_notice(assessment: Assessment, *, timeout_notified: bool) -> Notice | None:
    """Use the latest assessment and whether a timeout notice remains open.

    The caller changes timeout_notified only after confirmed delivery.
    Missing evidence neither opens nor closes a timeout notice.
    """
    if assessment.state is State.DEGRADED and not timeout_notified:
        return Notice.PROBE_TIMEOUT
    if assessment.state is State.OK and timeout_notified:
        return Notice.PROBE_RECOVERED
    return None


def attempt_notice(
    assessment: Assessment,
    *,
    timeout_notified: bool,
    confirm_delivery: Callable[[Notice], bool],
) -> bool:
    """Return the next delivery state for a single, serial probe stream.

    The callback must return True only on confirmed delivery of this notice.
    False (rejected or unconfirmed) preserves the prior state; a later tick
    reevaluates the latest observation instead of blindly sending old work.
    Exceptions propagate, so the caller must not persist a new state on error.
    This is not an exactly-once guarantee when an acknowledgement is lost.
    """
    notice = plan_notice(assessment, timeout_notified=timeout_notified)
    if notice is None or confirm_delivery(notice) is not True:
        return timeout_notified
    return notice is Notice.PROBE_TIMEOUT

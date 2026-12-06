"""Verification and failure taxonomies shared by all adapters.

Semantics:
  * verification_status describes how thoroughly the *adapter path* has been
    exercised, independent of whether a single task succeeded.
  * failure_kind describes a single episode. ``task_fail`` means the agent ran
    and the native protocol judged the task unsuccessful; ``unknown`` is used
    when the evidence is insufficient — never guess.
"""

from __future__ import annotations

UNVERIFIED = "UNVERIFIED"
UNIT_TESTED = "UNIT_TESTED"
PARTIAL = "PARTIAL"
E2E_VERIFIED = "E2E_VERIFIED"

VERIFICATION_STATUSES = (UNVERIFIED, UNIT_TESTED, PARTIAL, E2E_VERIFIED)

INFRA = "infra"
AGENT_ERROR = "agent_error"
SCORING_ERROR = "scoring_error"
TASK_FAIL = "task_fail"
UNKNOWN = "unknown"

FAILURE_KINDS = (INFRA, AGENT_ERROR, SCORING_ERROR, TASK_FAIL, UNKNOWN)


def classify_failure(
    *,
    success: bool | None,
    infra_error: bool = False,
    agent_error: bool = False,
    scoring_error: bool = False,
    native_reported_failure: bool = False,
) -> str | None:
    """Ordered classification; returns ``None`` for a successful episode.

    Order matters: infrastructure faults can masquerade as agent failures, so
    they are checked first. If nothing is conclusive the result is ``UNKNOWN``.
    """
    if success is True:
        return None
    if infra_error:
        return INFRA
    if scoring_error:
        return SCORING_ERROR
    if agent_error:
        return AGENT_ERROR
    if native_reported_failure or success is False:
        return TASK_FAIL
    return UNKNOWN
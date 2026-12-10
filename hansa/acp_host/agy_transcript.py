"""What Hansa knows of `agy`'s private `transcript.jsonl` layout, in one place.

`agy` offers no command for its own transcript, so the handoff recap (handoff.py) and the hidden-error tailer
(session_driver.py) read the file as `agy` happens to write it. Both read the record kinds listed here; when none
of them turns up in a transcript that has lines, the layout has probably changed and the host warns that the
recap comes back empty and quota errors go unnoticed.
"""

from __future__ import annotations

from typing import Any

# record kind ("type" or "role", any letter case) -> the recap's role
MESSAGE_ROLES = {"user": "user", "user_message": "user", "user_input": "user", "assistant": "assistant",
                 "model": "assistant", "agent_message": "assistant", "planner_response": "assistant"}
# the record kind of an error `agy` hides from the ACP stream (quota, upstream failures)
ERROR_KIND = "ERROR_MESSAGE"

RECAP_EMPTY_WARNING = ("hansa: agy's transcript of session {sid} has lines but none Hansa recognises (its format "
                       "may have changed); the handoff recap comes back empty")
TAILER_BLIND_WARNING = ("hansa: agy's transcript of session {sid} has no record Hansa recognises after a finished "
                        "turn (its format may have changed); quota errors are not noticed, so inbox delivery does "
                        "not pause on them")


def message_role(record: Any) -> str | None:
    """The recap role ("user" or "assistant") of a transcript record, or None when it is no message Hansa knows."""
    if not isinstance(record, dict):
        return None
    role = record.get("role") or record.get("type")
    if role in (None, "message") and isinstance(record.get("message"), dict):
        role = record["message"].get("role")
    return MESSAGE_ROLES.get(role.lower()) if isinstance(role, str) else None


def is_error_record(record: Any) -> bool:
    return isinstance(record, dict) and record.get("type") == ERROR_KIND


def known_record(record: Any) -> bool:
    """A record of a kind the recap or the error tailer reads."""
    return is_error_record(record) or message_role(record) is not None

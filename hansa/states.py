"""Task states, their meanings and the groups hansa uses."""

# The description of each task state, as shown by hansa show.
STATES = {
    "queued": "waiting for a free lane and a ready provider",
    "running": "a worker is on it, or hansa is running the lane's check on its work",
    "done": "the worker finished; waiting for the coordinator's review (hansa show / hansa merge / hansa retry)",
    "merging": ("hansa merge is checking it, as the base's tip is not in the task's recorded head or the lane has a "
                "merge_check of its own: merged onto the base as it is now, with that merge_check (else the lane's "
                "check) run there; it merges if that passes. Or it needs no check (a task with no commits never does) "
                "and waits behind other merges on the same repository and base, or a release running there"),
    "failed": ("the run ended with an error; hansa show says why. hansa retry sends it back; hansa close puts it "
               "away (a task becomes cancelled, a verification stays failed), and hansa show still says why it failed"),
    "merged": "merged into the lane's base branch",
    "cancelled": "stopped or closed on request",
    "replaced": "a follow-up task took its place",
    "blocked": ("its provider's safety check stopped the run: it is over, nothing tries it again, its output is set "
                "aside where this session does not read, and a to-do is open for the principal"),
}

# The task is over.
ENDED = ("merged", "cancelled", "failed", "replaced", "blocked")

# The task's run has yet to end.
UNFINISHED = ("queued", "running")

# Hansa is still handling the task.
IN_PROGRESS = ("queued", "running", "merging")

# A worker, a check or a merge is on the task.
STARTED = ("running", "merging")

# The work is finished and still to be merged.
REVIEW = ("done", "merging")

# A retry replaces tasks in these states.
REPLACEABLE = ("done", "failed", "cancelled", "blocked")


# Finished work awaiting review, excluding verifications.
def awaiting_review(m: dict) -> bool:
    return m.get("state") == "done" and m.get("kind") != "verify"


# A merge check is starting or running.
def merge_check_running(m: dict) -> bool:
    return m.get("state") == "merging" and (m.get("merge_check") or {}).get("phase") in ("starting", "running")


# Whether a task holds a lane's worktree.
def lane_occupied(m: dict) -> bool:
    """Whether this task holds its lane's worktree now: a worker or check on it, its merge check, or a task
    that failed while hansa could not look for its worker, until that process is known to be gone."""
    return (m["state"] == "running" or bool(m.get("lane_wait_since")) or
            (m["state"] == "merging" and (m.get("merge_check") or {}).get("phase") in ("starting", "running")))


# The lane the task or its merge check uses.
def occupied_lane(m: dict):
    """The lane a task holds; a running merge check holds its recorded lane, even if unmarked meanwhile."""
    return ((m.get("merge_check") or {}).get("lane") or m.get("lane")) if m["state"] == "merging" else m.get("lane")


def task_uses_lane(m: dict, lane: str) -> bool:
    """Whether the task belongs to this lane or currently holds its worktree."""
    return m.get("lane") == lane or (lane_occupied(m) and occupied_lane(m) == lane)

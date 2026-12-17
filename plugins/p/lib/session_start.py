"""Evaluate external follow-up state at SessionStart without adding guidance."""

def handle(event, store, harness):
    from workflow_badge import read_nudge
    read_nudge(store)
    return None

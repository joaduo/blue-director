"""blue-agent — orchestrator library for Devin + Claude CLI sessions.

`BlueBroker` is the normalized core: create sessions by project
directory + agent, address them by `blue_id`, subscribe to live events,
read the `.blue_agent` JSONL journals for history/state. An optional
FastAPI server (`blue_agent.api`) and Typer CLI (`blue_agent.cli`)
expose the same surface to non-Python clients.
"""
from .broker import BlueBroker, BlueError, normalize_turn_result
from .journal import (
    JournalStore,
    SessionIndex,
    blue_agent_dir,
    derive_state,
    journal_path,
    list_journals,
    make_blue_id,
    read_events,
)

__all__ = [
    "BlueBroker",
    "BlueError",
    "JournalStore",
    "SessionIndex",
    "blue_agent_dir",
    "derive_state",
    "journal_path",
    "list_journals",
    "make_blue_id",
    "normalize_turn_result",
    "read_events",
]

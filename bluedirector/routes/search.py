"""Deep-search routes — ``/search/*``.

Opt-in body search behind the web client's global search drawer:
each scope is its own endpoint so the slow scan only runs when
asked for. Name/queue hits are client-side; these cover content.
"""

from fastapi import APIRouter

from ..app_state import state

router = APIRouter()


@router.get("/search/conversations")
def search_conversations(q: str = "", limit: int = 20):
    """Grep message events inside every stored secretary
    conversation — ``{ref, title, hits:[{id, type, snippet}]}``
    ordered MRU-first."""
    results = state.sessions.search(
        q.strip(),
        {"user_message", "agent_message", "event_message", "notice"},
    )
    order = {
        e["ref"]: i for i, e in enumerate(state.sessions.recent())
    }
    results.sort(key=lambda r: order.get(r["ref"], len(order)))
    return {"results": results[: max(0, min(int(limit), 50))]}


@router.get("/search/agent-sessions")
def search_agent_sessions(q: str = "", limit: int = 20):
    """Grep coding-agent session journals — session headers + hits
    as ``{seq, kind, snippet}``; one events fetch per session on the
    sidecar."""
    return {
        "results": state.runner.search_sessions(
            q, limit=max(1, min(int(limit), 50))
        )
    }

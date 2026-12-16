"""Tool routes — ``/tools``, ``/tools/{name}``."""

from typing import Optional

from fastapi import APIRouter, Header

from ..app_state import state

router = APIRouter()


@router.get("/tools")
def list_tools():
    """Machine-readable tool surface (name/doc/params) — consumed by
    the home's scripts/secretary-tools so agents discover what's callable."""
    import inspect

    sec = state.secretary
    tools = []
    for attr in sorted(dir(sec)):
        if not attr.startswith("_tool_"):
            continue
        name = attr[len("_tool_"):]
        fn = getattr(sec, attr)
        sig = inspect.signature(fn)
        params = {}
        for pname, p in sig.parameters.items():
            d = None if p.default is inspect.Parameter.empty else p.default
            params[pname] = {"default": d}
        tools.append(
            {
                "name": name,
                "doc": (fn.__doc__ or "").strip().split("\n")[0],
                "params": params,
            }
        )
    return {"tools": tools}


@router.post("/tools/{name}")
def run_tool(
    name: str,
    args: Optional[dict] = None,
    x_blue_conversation: Optional[str] = Header(default=None),
):
    """Run a secretary tool by name — the same dispatch the LLM
    backends use, exposed for agent CLIs (scripts/secretary-tools). The
    call+result lands in the conversation journal like a native tool
    call does. ``X-Blue-Conversation`` (the session's
    BLUE_CONVERSATION_ID, forwarded by secretary-tools) scopes the call
    to that conversation instead of the active one."""
    return state.secretary.run_tool(
        name, args or {}, conv=x_blue_conversation
    )

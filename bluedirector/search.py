"""Shared text-search helpers — the web client's opt-in deep search.

Two backends grep for the same query: the secretary's conversation
store (``SessionStore.search``) and the coding-agent sidecar's
session journals (``BlueRunner.search_sessions``). Each returns
snippets produced here so both clients of a hit look alike.
"""


def text_hit(text: str, needle: str, chars: int = 160) -> "str | None":
    """Case-insensitive substring search returning a snippet.

    ``needle`` must already be lowercased. The match sits centered in
    a ~``chars``-long window, whitespace folded, ellipsized on each
    side that was clipped. ``None`` on no match.
    """
    i = text.lower().find(needle)
    if i < 0:
        return None
    start = max(0, i - (chars - len(needle)) // 2)
    end = min(len(text), start + chars)
    start = max(0, end - chars)
    snippet = " ".join(text[start:end].split())
    return (
        ("…" if start else "")
        + snippet
        + ("…" if end < len(text) else "")
    )

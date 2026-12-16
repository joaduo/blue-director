"""Loop guard — detects a runaway streak of consecutive no-op shell
tool calls inside one agent turn.

An agent session can degenerate into a no-op loop (the model re-emitting
``exec true`` hundreds of times), burning tokens and wall time with zero
progress. The broker installs a LoopGuard on every session's event
adapter so the detector covers every backend and every agent; on trip it
records a ``loop_guard`` journal event and interrupts the session.
"""
import collections
import re
import time

#: Tool names that execute a shell command — devin-acp ``execute``,
#: claude ``Bash``, plus the generic spellings.
SHELL_TOOLS = frozenset({"execute", "exec", "bash", "shell"})

#: Commands that by definition do nothing — a consecutive streak is a
#: degenerate loop, never progress.
NOOP_COMMANDS = frozenset({"true", ":", "exit 0", "true;"})

#: Mirrors broker._TERMINAL_KINDS — kept local so the guard stays
#: importable without the broker module.
TERMINAL_KINDS = frozenset({"turn_result", "interrupted", "error"})

_WS = re.compile(r"\s+")


def noop_command(data: dict) -> "str | None":
    """The normalized command when this ``tool_call`` frame is a no-op
    shell invocation, else None."""
    name = str(data.get("name") or "").lower()
    if name not in SHELL_TOOLS:
        return None
    inp = data.get("input")
    if not isinstance(inp, dict):
        return None
    cmd = _WS.sub(" ", str(inp.get("command") or "").strip())
    return cmd if cmd in NOOP_COMMANDS else None


class LoopGuard:
    """Per-session streak detector: ``max_noops`` consecutive no-op
    shell calls within ``window_s`` trips ``observe`` exactly once per
    turn. Every journal ``(kind, data)`` pair passes through it: a
    non-no-op ``tool_call`` breaks the streak, ``user_message`` and
    terminal kinds reset the whole turn state (``fired`` included) so
    a later turn can trip again."""

    def __init__(
        self,
        *,
        max_noops: int = 5,
        window_s: float = 60.0,
        clock=time.monotonic,
    ) -> None:
        self.max_noops = max(1, int(max_noops))
        self.window_s = float(window_s)
        self._clock = clock
        self._streak: "collections.deque[float]" = collections.deque()
        self.fired = False

    def reset(self) -> None:
        self._streak.clear()
        self.fired = False

    def observe(self, kind: str, data: dict) -> "dict | None":
        """Fold one journal event into the streak. Returns the fire
        payload on the one tripping call, else None."""
        if kind == "user_message" or kind in TERMINAL_KINDS:
            self.reset()
            return None
        if kind != "tool_call":
            return None
        cmd = noop_command(data)
        if cmd is None:
            # Any other tool call breaks the consecutive streak.
            self._streak.clear()
            return None
        now = self._clock()
        self._streak.append(now)
        while self._streak and now - self._streak[0] > self.window_s:
            self._streak.popleft()
        if self.fired or len(self._streak) < self.max_noops:
            return None
        self.fired = True
        return {
            "command": cmd,
            "count": len(self._streak),
            "window_s": self.window_s,
            "action": "interrupt",
        }

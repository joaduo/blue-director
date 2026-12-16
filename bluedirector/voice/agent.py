"""AgentClient (REST bits to bluedirector) + SentenceChunker.

stdlib ``urllib`` on purpose: the voice side stays dependency-light
at startup — the director side's httpx lives in
``sidecar_client.BlueClient`` (convention documented in
``docs/project-features/bluedirector.md``).
"""

import json
import re
import urllib.request
from typing import Optional


class AgentClient:
    """REST client for the secretary — prompts go over the bus
    (BusClient.submit_prompt); this only fetches the last reply for
    the /repeat endpoint after a restart."""

    def __init__(self, cfg: dict) -> None:
        self.enabled = cfg.get("enabled", False)
        self.url = (cfg.get("url") or "http://127.0.0.1:8766").rstrip("/")
        self.timeout = float(cfg.get("timeout_s", 120))
        #: Secretary access token — set by the server lifespan from the
        #: PortKeeper grant (None → unauthenticated, dev mode).
        self.token: "str | None" = None

    def last_reply(self) -> Optional[str]:
        """Last agent message from GET /conversation/last; None when
        the secretary is unreachable or has no reply yet."""
        headers = (
            {"Authorization": f"Bearer {self.token}"}
            if self.token
            else {}
        )
        try:
            with urllib.request.urlopen(
                urllib.request.Request(
                    f"{self.url}/conversation/last", headers=headers
                ),
                timeout=5,
            ) as resp:
                payload = json.loads(resp.read())
        except Exception:
            return None
        return payload.get("text")


class SentenceChunker:
    """Splits a streamed LLM reply into speakable chunks.

    The first chunk flushes early (first sentence end, else first
    clause, else 15 words) to minimize TTS time-to-first-audio;
    later chunks group up to ~3 sentences / ~40 words for prosody.
    """

    FIRST_MAX_WORDS = 15
    GROUP_MAX_SENTENCES = 3
    GROUP_MAX_WORDS = 40
    _SENTENCE_END = re.compile(r"[.!?…]+[\"'”’)\]]*\s+|\n+")
    _CLAUSE_END = re.compile(r"[,;:]\s+")
    _TAIL_TOKEN = re.compile(r"[\w.]+$")
    _DOTTED = re.compile(r"[A-Za-z](?:\.[A-Za-z])+")
    _ABBREVS = frozenset(
        {
            "mr", "mrs", "ms", "dr", "st", "jr", "sr", "prof", "rev",
            "hon", "pres", "gen", "sgt", "lt", "col", "capt", "sen", "rep",
            "vs", "etc", "no", "fig", "cf", "ca", "approx", "est", "misc",
            "inc", "ltd", "co", "corp", "dept", "univ", "assn", "bros",
            "jan", "feb", "mar", "apr", "jun", "jul", "aug", "sep", "sept",
            "oct", "nov", "dec",
            "mon", "tue", "wed", "thu", "fri", "sat", "sun",
            "sra", "srta", "dra", "lic", "ing", "mtro", "mtra", "ud", "uds",
            "ej", "núm", "pág", "cap", "sec", "art", "tel", "av", "ed", "gob",
        }
    )

    def __init__(self) -> None:
        self._buf = ""
        self._first = True

    def feed(self, delta: str) -> "list[str]":
        self._buf += delta
        out = []
        while True:
            cut = self._cut_point()
            if cut is None:
                return out
            chunk, self._buf = self._buf[:cut].strip(), self._buf[cut:]
            if chunk:
                self._first = False
                out.append(chunk)

    def flush(self) -> "list[str]":
        chunk, self._buf = self._buf.strip(), ""
        return [chunk] if chunk else []

    def _cut_point(self) -> Optional[int]:
        ends = [
            m.end()
            for m in self._SENTENCE_END.finditer(self._buf)
            if not self._is_abbrev(m)
        ]
        if self._first:
            if ends:
                return ends[0]
            clause = self._CLAUSE_END.search(self._buf)
            if clause:
                return clause.end()
            return self._word_cut(self.FIRST_MAX_WORDS)
        if not ends:
            return self._word_cut(self.GROUP_MAX_WORDS)
        for i, end in enumerate(ends):
            if (
                i + 1 >= self.GROUP_MAX_SENTENCES
                or len(self._buf[:end].split()) >= self.GROUP_MAX_WORDS
            ):
                return end
        if len(self._buf.split()) >= self.GROUP_MAX_WORDS:
            return ends[-1]
        return None

    def _word_cut(self, n: int) -> Optional[int]:
        words = list(re.finditer(r"\S+", self._buf))
        return words[n - 1].end() if len(words) >= n else None

    def _is_abbrev(self, m: "re.Match") -> bool:
        """A lone '.' after an abbreviation, initial or list marker is not a boundary."""
        punct = m.group()
        if punct[0] != "." or punct[1:2] in ".!?…":
            return False
        tok = self._TAIL_TOKEN.search(self._buf[: m.start()])
        if not tok:
            return False
        word = tok.group()
        return (
            word.lower() in self._ABBREVS
            or (len(word) == 1 and word.isalpha())
            or word.isdigit()
            or bool(self._DOTTED.fullmatch(word))
        )

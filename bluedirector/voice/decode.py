"""Compressed-audio intake decode — the stack's single ffmpeg path.

Uploaded takes arrive compressed (webm/ogg/mp4/wav/…): the director
brokers them verbatim and the shared STT service decodes here, so no
other host needs ffmpeg. ``needs_decode`` splits an upload body into
"a media container" (declared content type or container magic) vs the
raw f32le 16 kHz mono contract the service's programmatic callers
post as ``application/octet-stream``; ``decode_f32`` runs the actual
ffmpeg conversion. ``blob_extension`` names a stored blob from the
same sniff table (the take_store's ``*.upload.<ext>`` files, temp files
headed to Groq).

ffmpeg must exist on whichever host runs this — the STT service host
for live intake, the operator's machine for corpus replay. A missing
binary surfaces as a decode failure (None), never a silent fallback.
"""

import logging
import shutil
import subprocess
import tempfile
from pathlib import Path
from typing import Optional

import numpy as np

from . import config

logger = logging.getLogger(__name__)

#: Content-type (sans parameters) → stored blob extension. The same
#: table doubles as the intake's declared-format check.
_EXT_BY_TYPE = {
    "audio/ogg": ".ogg",
    "audio/opus": ".ogg",
    "application/ogg": ".ogg",
    "audio/webm": ".webm",
    "video/webm": ".webm",
    "audio/mp4": ".mp4",
    "audio/m4a": ".mp4",
    "audio/x-m4a": ".mp4",
    "audio/aac": ".aac",
    "audio/wav": ".wav",
    "audio/wave": ".wav",
    "audio/x-wav": ".wav",
    "audio/vnd.wave": ".wav",
    "audio/mpeg": ".mp3",
    "audio/flac": ".flac",
}


def blob_extension(content_type: Optional[str], data: bytes) -> str:
    """Blob file extension: the content type first, else the magic
    bytes (callers that post ``application/octet-stream``), else
    ``.bin``."""
    ct = (content_type or "").split(";")[0].strip().lower()
    if ct in _EXT_BY_TYPE:
        return _EXT_BY_TYPE[ct]
    head = data[:12]
    if head.startswith(b"OggS"):
        return ".ogg"
    if head.startswith(b"\x1aE\xdf\xa3"):
        return ".webm"
    if head.startswith(b"RIFF") and head[8:12] == b"WAVE":
        return ".wav"
    if head[4:8] == b"ftyp":
        return ".mp4"
    if head.startswith(b"fLaC"):
        return ".flac"
    if head.startswith(b"ID3") or head[:2] in (b"\xff\xfb", b"\xff\xf3", b"\xff\xf2"):
        return ".mp3"
    return ".bin"


def needs_decode(content_type: Optional[str], data: bytes) -> bool:
    """True when the body is a media container to run through ffmpeg —
    any declared content type that is not ``application/octet-stream``,
    or container magic on an undeclared body. False = the raw f32le
    16 kHz mono contract (frombuffer, no decode)."""
    ct = (content_type or "").split(";")[0].strip().lower()
    if ct and ct != "application/octet-stream":
        return True
    return blob_extension(None, data) != ".bin"


def decode_f32(data: bytes) -> "Optional[np.ndarray]":
    """Decode any ffmpeg-readable audio to 16 kHz mono float32 —
    None when ffmpeg is missing or the blob is not decodable."""
    ffmpeg = shutil.which("ffmpeg")
    if ffmpeg is None:
        logger.error("ffmpeg not found; cannot decode uploaded audio")
        return None
    with tempfile.NamedTemporaryFile(
        suffix=".audio", delete=False
    ) as tmp:
        tmp.write(data)
        tmp_path = Path(tmp.name)
    try:
        proc = subprocess.run(
            [
                ffmpeg, "-v", "error", "-i", str(tmp_path),
                "-f", "f32le", "-ac", "1",
                "-ar", str(config.SAMPLE_RATE), "-",
            ],
            capture_output=True,
            timeout=60,
        )
        if proc.returncode != 0:
            logger.error(
                "audio decode failed: %s",
                proc.stderr.decode("utf-8", "replace")[:200],
            )
            return None
        audio = np.frombuffer(proc.stdout, dtype=np.float32)
        return audio if audio.size else None
    finally:
        tmp_path.unlink(missing_ok=True)

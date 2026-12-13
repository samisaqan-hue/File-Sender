"""The alert sounds, played by the PC itself.

Browsers stay silent until someone clicks the page. The PC has no such rule, so
the host page asks the server to play the sound when the browser may not.
"""

from __future__ import annotations

import io
import math
import struct
import sys
import wave
from functools import lru_cache

RATE = 44100

# Same notes as CHIMES in public/app.js: (frequency, start, length) in seconds.
CHIMES = {
    "join": [(523, 0.0, 0.5), (392, 0.2, 0.7)],
    "file": [(660, 0.0, 0.3), (880, 0.15, 0.4), (660, 0.55, 0.3), (880, 0.7, 0.4)],
}

available = sys.platform == "win32"


@lru_cache
def chime_wav(kind: str) -> bytes:
    notes = CHIMES[kind]
    samples = [0.0] * int(RATE * max(start + length for _, start, length in notes))
    for frequency, start, length in notes:
        first = int(start * RATE)
        for i in range(min(int(length * RATE), len(samples) - first)):
            t = i / RATE
            volume = 0.35 * min(1.0, t / 0.02) * math.exp(-6 * t / length)
            samples[first + i] += volume * math.sin(2 * math.pi * frequency * t)
    buffer = io.BytesIO()
    with wave.open(buffer, "wb") as out:
        out.setnchannels(1)
        out.setsampwidth(2)
        out.setframerate(RATE)
        out.writeframes(
            struct.pack(
                f"<{len(samples)}h",
                *(int(max(-1.0, min(1.0, s)) * 32767) for s in samples),
            )
        )
    return buffer.getvalue()


def play(kind: str) -> None:
    """Play a chime on this PC; returns when it has finished."""
    import winsound

    winsound.PlaySound(chime_wav(kind), winsound.SND_MEMORY | winsound.SND_NODEFAULT)

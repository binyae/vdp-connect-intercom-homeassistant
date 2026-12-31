"""Speech level for talk-back.

The intercom runs a noise gate on our voice: speech below an RMS of about 2600 (of 32768) is not heard at
the door at all, and a flattened signal is treated as noise. Phones deliver 1100 to 3000. So bring speech
to an RMS of about 6000 with one slowly moving gain that ignores pauses, and limit peaks.
"""

from __future__ import annotations

import math

_BIAS = 0x84
_CLIP = 8159
_SEG_END = (0x3F, 0x7F, 0xFF, 0x1FF, 0x3FF, 0x7FF, 0xFFF, 0x1FFF)


def ulaw2lin(u: int) -> int:
    """G.711 mu-law byte -> 16-bit linear (max |32124|)."""
    u = ~u & 0xFF
    t = ((u & 0x0F) << 3) + _BIAS
    t <<= (u & 0x70) >> 4
    return (_BIAS - t) if (u & 0x80) else (t - _BIAS)


def lin2ulaw(v: int) -> int:
    """16-bit linear -> G.711 mu-law byte (Sun g711.c linear2ulaw)."""
    v >>= 2
    if v < 0:
        v = -v
        mask = 0x7F
    else:
        mask = 0xFF
    if v > _CLIP:
        v = _CLIP
    v += _BIAS >> 2
    seg = 8
    for i, end in enumerate(_SEG_END):
        if v <= end:
            seg = i
            break
    if seg >= 8:
        return 0x7F ^ mask
    return ((seg << 4) | ((v >> (seg + 1)) & 0x0F)) ^ mask


DEC = [ulaw2lin(b) for b in range(256)]
_ABS = [abs(v) for v in DEC]
_SQ = [v * v for v in DEC]


def gain_table(g: float) -> bytes:
    """256-byte translate table applying gain g (clamped at full scale as a last resort)."""
    out = bytearray(256)
    for b in range(256):
        v = int(DEC[b] * g)
        if v > 32124:
            v = 32124
        elif v < -32124:
            v = -32124
        out[b] = lin2ulaw(v)
    return bytes(out)


class TalkLevel:
    """One gain per utterance: fast down, slow up, unchanged in pauses."""

    TARGET_RMS = 6000.0     # the vendor app is heard at 4000-9500
    MAX_GAIN = 6.0
    MIN_GAIN = 1.0
    START_GAIN = 2.5        # gain right after a Talk press 
    SPEECH_MIN = 500.0      # packet rms above this counts as speech (pauses are 0-300)
    PEAK_MAX = 30000        # never let a packet peak go above this (limiter instead of hard clipping)
    UP_PER_PKT = 1.03       # +0.26 dB per 20 ms packet when speech is too quiet (1x -> 3x in ~0.75 s)
    DOWN_PER_PKT = 0.70     # -3.1 dB per packet when speech is too loud
    LVL_ALPHA = 0.25        # smoothing of the speech level estimate (~80 ms)

    def __init__(self) -> None:
        self.gain = self.START_GAIN
        self.lvl = 0.0
        self._tables: dict[int, bytes] = {}

    def process(self, pay: bytes) -> bytes:
        if not pay:
            return pay
        sq = _SQ
        a = _ABS
        peak = 0
        acc = 0
        for b in pay:
            acc += sq[b]
            if a[b] > peak:
                peak = a[b]
        rms = math.sqrt(acc / len(pay))
        g = self.gain
        if rms >= self.SPEECH_MIN:
            self.lvl = rms if self.lvl <= 0 else self.lvl + self.LVL_ALPHA * (rms - self.lvl)
            want = self.TARGET_RMS / self.lvl
            if want < g:
                g = max(want, g * self.DOWN_PER_PKT)
            elif want > g:
                g = min(want, g * self.UP_PER_PKT)
            g = min(self.MAX_GAIN, max(self.MIN_GAIN, g))
        self.gain = g
        if peak * g > self.PEAK_MAX:          # peak limiter: this packet would overshoot -> pull the gain down now
            g = self.PEAK_MAX / peak
            if g < self.gain:
                self.gain = max(self.MIN_GAIN, g)
        q = int(g * 16 + 0.5)                  # 1/16 steps
        gq = q / 16
        if q == 16:
            return pay
        tbl = self._tables.get(q)
        if tbl is None:
            tbl = self._tables[q] = gain_table(gq)
        return pay.translate(tbl)

    def reset(self) -> None:
        self.gain = self.START_GAIN
        self.lvl = 0.0

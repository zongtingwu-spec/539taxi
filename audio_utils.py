"""Audio utilities for Twilio Media Streams (mulaw 8kHz)."""
import audioop
import numpy as np
from scipy.signal import resample_poly


def mulaw_to_linear16(mulaw_bytes: bytes) -> bytes:
    """G.711 mu-law -> 16-bit linear PCM."""
    return audioop.ulaw2lin(mulaw_bytes, 2)


def linear16_to_mulaw(linear_bytes: bytes) -> bytes:
    """16-bit linear PCM -> G.711 mu-law."""
    return audioop.lin2ulaw(linear_bytes, 2)


def resample(audio_bytes: bytes, src_rate: int, dst_rate: int) -> bytes:
    """High-quality resample of 16-bit linear PCM with proper anti-alias filter."""
    samples = np.frombuffer(audio_bytes, dtype=np.int16).astype(np.float32)
    # Find smallest integer ratio
    from math import gcd
    g = gcd(src_rate, dst_rate)
    up = dst_rate // g
    down = src_rate // g
    out = resample_poly(samples, up, down)
    out = np.clip(out, -32768, 32767).astype(np.int16)
    return out.tobytes()


def rms_energy(mulaw_bytes: bytes) -> float:
    """RMS energy of a mulaw audio chunk, for VAD."""
    if not mulaw_bytes:
        return 0.0
    linear = mulaw_to_linear16(mulaw_bytes)
    samples = np.frombuffer(linear, dtype=np.int16)
    if len(samples) == 0:
        return 0.0
    return float(np.sqrt(np.mean(samples.astype(np.float64) ** 2)))


def make_wav(mulaw_bytes: bytes) -> bytes:
    """Wrap mulaw 8kHz audio in a WAV container for Whisper."""
    import struct
    linear = mulaw_to_linear16(mulaw_bytes)
    data_len = len(linear)
    riff_size = 36 + data_len
    header = b"RIFF" + struct.pack("<I", riff_size) + b"WAVE"
    fmt = b"fmt " + struct.pack("<IHHIIHH", 16, 1, 1, 8000, 16000, 2, 16)
    data = b"data" + struct.pack("<I", data_len) + linear
    return header + fmt + data

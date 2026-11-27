"""Make a synthetic aircraft flyover recording for testing."""
import numpy as np

from app.dsp import SPEED_OF_SOUND


def flyover(f0=800.0, v=70.0, d=300.0, t0=15.0, dur=30.0, sr=22050, c=SPEED_OF_SOUND,
            harmonics=(1.0, 0.5, 0.3), noise=0.3, seed=0):
    """Return (audio, sr). Exact retarded-time phase, 1/R amplitude, plus broadband noise."""
    rng = np.random.default_rng(seed)
    tr = np.arange(int(dur * sr)) / sr
    a = tr - t0
    c2, v2 = c * c, v * v
    u = (c2 * a - np.sqrt(c2 * v2 * a * a + (c2 - v2) * d * d)) / (c2 - v2)
    te = t0 + u
    R = c * (a - u)
    amp = d / R
    x = np.zeros_like(tr)
    for k, h in enumerate(harmonics, start=1):
        x += h * amp * np.sin(2 * np.pi * k * f0 * te)
    # broadband "jet roar" that also gets louder near the closest point
    x += noise * (0.3 + amp) * rng.standard_normal(len(tr))
    # constant mains hum that should NOT be picked as the Doppler line
    x += 0.2 * np.sin(2 * np.pi * 120 * tr)
    return (x / np.abs(x).max() * 0.9).astype(np.float32), sr

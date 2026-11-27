"""Signal processing for Doppler Analyzer.

Pipeline:
  decode audio -> spectrogram -> tonal ridge tracking -> Doppler curve fit -> timing.

The Doppler model is a source moving in a straight line at constant speed past a
stationary listener, including the sound travel delay (so the curve is slightly
asymmetric, as it is in real recordings).
"""
from __future__ import annotations

import base64
import json
import math
import subprocess
from dataclasses import dataclass

import numpy as np
from scipy import ndimage, optimize, signal

DEFAULT_SR = 22050
SPEED_OF_SOUND = 343.0  # m/s at about 20 C


def speed_of_sound(temp_c: float | None) -> float:
    if temp_c is None:
        return SPEED_OF_SOUND
    return 331.3 * math.sqrt(1.0 + temp_c / 273.15)


# --------------------------------------------------------------------------- decode

def decode_audio(path: str, sr: int = DEFAULT_SR, max_seconds: float = 1800) -> np.ndarray:
    """Decode any audio/video file ffmpeg understands to mono float32."""
    cmd = ["ffmpeg", "-nostdin", "-v", "error", "-i", path, "-t", str(max_seconds),
           "-vn", "-ac", "1", "-ar", str(sr), "-f", "f32le", "-"]
    out = subprocess.run(cmd, capture_output=True, check=False)
    if out.returncode != 0 or not out.stdout:
        raise ValueError("Could not decode audio: " + out.stderr.decode(errors="replace")[-400:])
    return np.frombuffer(out.stdout, dtype=np.float32).copy()


def probe_metadata(path: str) -> dict:
    """Return duration and any creation_time tag (useful as the recording start time)."""
    cmd = ["ffprobe", "-v", "error", "-print_format", "json", "-show_format", "-show_streams", path]
    out = subprocess.run(cmd, capture_output=True, check=False)
    meta: dict = {}
    try:
        info = json.loads(out.stdout or b"{}")
    except json.JSONDecodeError:
        return meta
    fmt = info.get("format", {})
    if "duration" in fmt:
        meta["duration"] = float(fmt["duration"])
    tags = {k.lower(): v for k, v in (fmt.get("tags") or {}).items()}
    for s in info.get("streams", []):
        for k, v in (s.get("tags") or {}).items():
            tags.setdefault(k.lower(), v)
    for key in ("creation_time", "com.apple.quicktime.creationdate", "date"):
        if key in tags:
            meta["creation_time"] = tags[key]
            break
    for key in ("location", "com.apple.quicktime.location.iso6709"):
        if key in tags:
            meta["location_iso6709"] = tags[key]
            break
    return meta


# --------------------------------------------------------------------------- spectrogram

@dataclass
class Spectrogram:
    times: np.ndarray   # frame centre times, s
    freqs: np.ndarray   # bin frequencies, Hz
    db: np.ndarray      # [T, F] magnitude in dB
    hop_s: float
    df: float


def compute_spectrogram(x: np.ndarray, sr: int, fmax: float = 5000.0,
                        nperseg: int = 4096, max_frames: int = 6000) -> Spectrogram:
    hop = max(512, int(math.ceil(len(x) / max_frames)))
    hop = min(hop, nperseg)
    if len(x) < nperseg:
        x = np.pad(x, (0, nperseg - len(x)))
    f, t, Z = signal.stft(x, fs=sr, window="hann", nperseg=nperseg, noverlap=nperseg - hop,
                          boundary=None, padded=False)
    keep = f <= fmax
    mag = np.abs(Z[keep]).T  # [T, F]
    db = 20 * np.log10(mag + 1e-9)
    return Spectrogram(times=t, freqs=f[keep], db=db.astype(np.float32), hop_s=hop / sr, df=sr / nperseg)


def tonal_salience(db: np.ndarray, width_bins: int = 31, suppress_steady: bool = True) -> np.ndarray:
    """How far each bin stands above its local spectral floor (dB). Tones stand out, noise doesn't.

    suppress_steady removes tones that sit at one frequency for most of the recording
    (mains hum, a generator, a camera whine). A passing aircraft's tone keeps moving, so it survives.
    """
    floor = ndimage.median_filter(db, size=(1, width_bins), mode="nearest")
    sal = db - floor
    if suppress_steady and sal.shape[0] > 20:
        steady = np.percentile(np.clip(sal, 0, None), 40, axis=0)
        sal = sal - steady[None, :]
    # light smoothing along time helps steady tones beat random spikes
    sal = ndimage.uniform_filter1d(sal, size=3, axis=0)
    return np.clip(sal, 0, None)


def spectrogram_image(spec: Spectrogram, max_cols: int = 1600, max_rows: int = 640) -> dict:
    """Downsample to a compact uint8 image for the browser (rows = freq low->high)."""
    db = spec.db
    T, F = db.shape
    tstep = max(1, int(math.ceil(T / max_cols)))
    fstep = max(1, int(math.ceil(F / max_rows)))
    Tc, Fc = T // tstep, F // fstep
    d = db[: Tc * tstep, : Fc * fstep].reshape(Tc, tstep, Fc, fstep).max(axis=(1, 3))
    lo, hi = np.percentile(d, 5), np.percentile(d, 99.7)
    img = np.clip((d - lo) / max(hi - lo, 1e-6) * 255, 0, 255).astype(np.uint8)
    return {
        "width": int(Tc), "height": int(Fc),
        "t0": float(spec.times[0]), "t1": float(spec.times[min(Tc * tstep, T) - 1]),
        "f0": float(spec.freqs[0]), "f1": float(spec.freqs[min(Fc * fstep, F) - 1]),
        "data": base64.b64encode(img.tobytes()).decode(),  # row-major [time][freq]
    }


# --------------------------------------------------------------------------- tracking

def _follow(S: np.ndarray, t0: int, b0: int, max_jump: int, win: int = 2, min_db: float = 3.0) -> np.ndarray:
    """Follow one line outward from (t0, b0), predicting where it goes next from its recent slope.

    Each frame looks only a couple of bins around the prediction, so the path can't wander off
    to a stronger, different line. Where the line fades it coasts along the predicted slope.
    """
    T, F = S.shape
    path = np.zeros(T, dtype=np.int64)
    lo, hi = max(0, b0 - win), min(F, b0 + win + 1)
    b0 = lo + int(np.argmax(S[t0, lo:hi]))
    path[t0] = b0
    for step in (1, -1):
        pos, slope = float(b0), 0.0
        t = t0 + step
        while 0 <= t < T:
            pred = pos + slope
            c = int(round(pred))
            lo, hi = max(0, c - win), min(F, c + win + 1)
            if lo >= hi:
                new = float(np.clip(pred, 0, F - 1))
            else:
                k = int(np.argmax(S[t, lo:hi]))
                new = float(lo + k) if S[t, lo + k] >= min_db else pred
            new = float(np.clip(new, 0, F - 1))
            slope = float(np.clip(0.85 * slope + 0.15 * (new - pos), -max_jump, max_jump))
            pos = new
            path[t] = int(round(pos))
            t += step
    return path


def _refine(db_row: np.ndarray, k: int) -> float:
    if 0 < k < len(db_row) - 1:
        a, b, c = db_row[k - 1], db_row[k], db_row[k + 1]
        den = a - 2 * b + c
        if den < 0:
            return k + 0.5 * (a - c) / den
    return float(k)


def track_tone(spec: Spectrogram, sal: np.ndarray, fmin: float, fmax: float,
               seed: tuple[float, float] | None = None, max_slope_hz_s: float = 600.0,
               min_salience_db: float = 6.0, exclude: np.ndarray | None = None) -> dict | None:
    """Follow one tonal line through the spectrogram.

    seed=(time_s, freq_hz) forces the line through a point the user clicked.
    exclude is a boolean [T,F] mask of bins to ignore (used to find a second/third line).
    """
    band = (spec.freqs >= fmin) & (spec.freqs <= fmax)
    idx = np.where(band)[0]
    if len(idx) < 5:
        return None
    S = sal[:, idx].copy()
    if exclude is not None:
        S[exclude[:, idx]] = 0
    T = S.shape[0]
    max_jump = max(1, int(math.ceil(max_slope_hz_s * spec.hop_s / spec.df)))
    if seed is None:
        # start from the strongest stretch of tone (smoothed over ~1 s so clicks don't win)
        sm2 = ndimage.uniform_filter(S, size=(max(3, int(1.0 / spec.hop_s)), 3))
        ti, fi = np.unravel_index(int(np.argmax(sm2)), sm2.shape)
        ti, fi = int(ti), int(fi)
    else:
        ts, fs = seed
        ti = int(np.clip(np.searchsorted(spec.times, ts), 0, T - 1))
        fi = int(np.clip(np.argmin(np.abs(spec.freqs[idx] - fs)), 0, len(idx) - 1))
    path = _follow(S, ti, fi, max_jump)
    strength = S[np.arange(T), path]
    # where is the tone really present? smooth the strength and keep the longest run
    sm = ndimage.uniform_filter1d(strength, size=max(3, int(0.5 / spec.hop_s)))
    present = sm >= min_salience_db
    gap = max(1, int(1.0 / spec.hop_s))
    present = ndimage.binary_closing(present, structure=np.ones(gap))
    labels, n = ndimage.label(present)
    if n == 0:
        return None
    if labels[ti]:
        lab = labels[ti]  # the run that contains the starting point
    else:
        sums = ndimage.sum(sm, labels, index=np.arange(1, n + 1))
        lab = int(np.argmax(sums)) + 1
    sel = np.where(labels == lab)[0]
    if len(sel) < max(5, int(2.0 / spec.hop_s)):
        return None
    bins = idx[path[sel]]
    freqs = np.array([np.interp(_refine(spec.db[t], b), np.arange(len(spec.freqs)), spec.freqs)
                      for t, b in zip(sel, bins)])
    return {
        "frames": sel, "bins": bins,
        "t": spec.times[sel], "f": freqs, "strength": strength[sel],
    }


# --------------------------------------------------------------------------- Doppler model

def doppler_curve(tr: np.ndarray, f0: float, v: float, d: float, t0: float, c: float = SPEED_OF_SOUND) -> np.ndarray:
    """Received frequency for a source passing at constant speed v, closest distance d,
    closest approach (emission time) t0. Includes sound travel delay."""
    a = np.asarray(tr, dtype=np.float64) - t0
    c2, v2 = c * c, v * v
    disc = c2 * v2 * a * a + (c2 - v2) * d * d
    u = (c2 * a - np.sqrt(disc)) / (c2 - v2)  # emission time relative to t0
    R = c * (a - u)
    vr = v2 * u / np.maximum(R, 1e-6)  # range rate (positive = receding)
    return f0 * c / (c + vr)


def fit_doppler(t: np.ndarray, f: np.ndarray, c: float = SPEED_OF_SOUND, weights: np.ndarray | None = None) -> dict | None:
    t = np.asarray(t, float)
    f = np.asarray(f, float)
    if len(t) < 8:
        return None
    w = np.ones_like(f) if weights is None else np.asarray(weights, float)
    fs = ndimage.median_filter(f, size=min(len(f) // 2 * 2 + 1, 15))
    f_hi, f_lo = np.percentile(fs, 97), np.percentile(fs, 3)
    f0g = 2 * f_hi * f_lo / (f_hi + f_lo)
    vg = float(np.clip(c * (f_hi - f_lo) / (f_hi + f_lo), 2.0, 0.85 * c))
    cross = int(np.argmin(np.abs(fs - f0g)))
    win = (t > t[cross] - 1.5) & (t < t[cross] + 1.5)
    slope = np.polyfit(t[win], fs[win], 1)[0] if win.sum() > 3 else (f_lo - f_hi) / max(t[-1] - t[0], 1)
    slope = min(slope, -1e-3)
    dg = float(np.clip(f0g * vg * vg / (c * abs(slope)), 20, 15000))
    t0g = float(t[cross]) - dg / c

    def resid(p):
        return (doppler_curve(t, p[0], p[1], p[2], p[3], c) - f) * w

    scale = max(1.0, 0.002 * f0g)
    lb = [f0g * 0.7, 0.5, 5.0, t[0] - 120]
    ub = [f0g * 1.3, 0.92 * c, 30000.0, t[-1] + 120]
    best = None
    for dm in (1.0, 0.35, 3.0):
        for vm in (1.0, 0.7):
            p0 = [f0g, vg * vm, float(np.clip(dg * dm, 6, 29000)), t0g]
            p0 = list(np.clip(p0, np.array(lb) + 1e-6, np.array(ub) - 1e-6))
            try:
                r = optimize.least_squares(resid, p0, bounds=(lb, ub), loss="soft_l1", f_scale=scale, max_nfev=400)
            except Exception:
                continue
            if best is None or r.cost < best.cost:
                best = r
    if best is None:
        return None
    p = best.x
    model = doppler_curve(t, *p, c)
    res = f - model
    # robust inlier set for statistics
    mad = np.median(np.abs(res - np.median(res))) * 1.4826 + 1e-9
    inl = np.abs(res) < max(4 * mad, 0.5)
    rms = float(np.sqrt(np.mean(res[inl] ** 2)))
    ss_tot = float(np.sum((f[inl] - f[inl].mean()) ** 2)) or 1.0
    r2 = 1 - float(np.sum(res[inl] ** 2)) / ss_tot
    sig = [math.nan] * 4
    try:
        J = best.jac
        dof = max(1, int(inl.sum()) - 4)
        cov = np.linalg.pinv(J[inl].T @ J[inl]) * (np.sum(res[inl] ** 2) / dof)
        sig = [float(math.sqrt(max(cov[i, i], 0))) for i in range(4)]
    except Exception:
        pass
    f0, v, d, t0 = map(float, p)
    return {
        "f0": f0, "v": v, "d": d, "t0_emit": t0, "c": c,
        "t_cpa": t0 + d / c,  # when the closest-approach sound reached the mic
        "sigma": {"f0": sig[0], "v": sig[1], "d": sig[2], "t_cpa": sig[3]},
        "rms_hz": rms, "r2": r2, "inlier_frac": float(inl.mean()),
        "mach": v / c,
        "f_approach": f0 / (1 - v / c), "f_recede": f0 / (1 + v / c),
    }


def describe_shape(fit: dict, t: np.ndarray, f: np.ndarray) -> dict:
    """Timing and shape facts that are easy to read."""
    c, f0, v, d, t0 = fit["c"], fit["f0"], fit["v"], fit["d"], fit["t0_emit"]
    tt = np.linspace(fit["t_cpa"] - 40 * d / max(v, 1), fit["t_cpa"] + 40 * d / max(v, 1), 20001)
    ff = doppler_curve(tt, f0, v, d, t0, c)
    fa, fr = ff[0], ff[-1]
    def cross(level):
        i = np.argmin(np.abs(ff - level))
        return float(tt[i])
    t_10 = cross(fa - 0.1 * (fa - fr))
    t_90 = cross(fa - 0.9 * (fa - fr))
    slope_ff = np.gradient(ff, tt)
    t_steep = float(tt[np.argmin(slope_ff)])
    covers_before = t[0] < fit["t_cpa"] - 0.5 * d / max(v, 1)
    covers_after = t[-1] > fit["t_cpa"] + 0.5 * d / max(v, 1)
    if covers_before and covers_after:
        coverage = "full pass"
    elif covers_before:
        coverage = "approach only (closest point is at or past the end)"
    elif covers_after:
        coverage = "departure only (closest point is at or before the start)"
    else:
        coverage = "too short to see the curve shape well"
    q = fit["r2"]
    quality = "good" if q > 0.97 and fit["inlier_frac"] > 0.8 else ("fair" if q > 0.85 else "poor")
    return {
        "transition_s": t_90 - t_10, "t_10": t_10, "t_90": t_90,
        "t_steepest": t_steep, "max_slope_hz_s": float(slope_ff.min()),
        "total_shift_hz": float(fa - fr), "shift_pct": float((fa - fr) / f0 * 100),
        "coverage": coverage, "fit_quality": quality,
        "track_start": float(t[0]), "track_end": float(t[-1]),
    }


def loudness_profile(x: np.ndarray, sr: int, fmin: float = 50, fmax: float = 5000, step_s: float = 0.1) -> dict:
    sos = signal.butter(4, [max(fmin, 10), min(fmax, sr / 2 - 100)], btype="band", fs=sr, output="sos")
    y = signal.sosfiltfilt(sos, x) if len(x) > 1000 else x
    hop = max(1, int(step_s * sr))
    n = len(y) // hop
    if n < 3:
        return {"t": [], "db": [], "t_peak": None}
    e = np.sqrt(np.mean(y[: n * hop].reshape(n, hop) ** 2, axis=1) + 1e-12)
    db = 20 * np.log10(e)
    sm = ndimage.uniform_filter1d(db, size=max(1, int(1.0 / step_s)))
    tt = (np.arange(n) + 0.5) * step_s
    return {"t": tt.round(3).tolist(), "db": sm.round(2).tolist(), "t_peak": float(tt[np.argmax(sm)])}


# --------------------------------------------------------------------------- top level

def analyze(x: np.ndarray, sr: int, fmin: float = 60, fmax: float = 4000,
            seed: tuple[float, float] | None = None, temp_c: float | None = None,
            n_tracks: int = 3, max_slope_hz_s: float = 600.0, suppress_steady: bool = True) -> dict:
    c = speed_of_sound(temp_c)
    spec = compute_spectrogram(x, sr, fmax=min(sr / 2, max(fmax * 1.25, 1000)))
    sal = tonal_salience(spec.db, suppress_steady=suppress_steady)
    tracks = []
    exclude = np.zeros_like(sal, dtype=bool)
    halfw = max(3, int(round(15 / spec.df)))
    for i in range(1 if seed else n_tracks):
        tr = track_tone(spec, sal, fmin, fmax, seed=seed, exclude=None if seed else exclude,
                        max_slope_hz_s=max_slope_hz_s)
        if tr is None:
            break
        for fr, b in zip(tr["frames"], tr["bins"]):
            exclude[fr, max(0, b - halfw): b + halfw + 1] = True
        fit = fit_doppler(tr["t"], tr["f"], c=c)
        shape = describe_shape(fit, tr["t"], tr["f"]) if fit else None
        score = 0.0
        if fit and shape:
            # prefer lines that actually bend (a Doppler pass) and fit well
            bend = min(abs(shape["shift_pct"]) / 2.0, 1.0)
            score = fit["r2"] * fit["inlier_frac"] * bend * min(len(tr["t"]) * spec.hop_s / 10, 1.0)
        tracks.append({
            "t": tr["t"].round(4).tolist(), "f": tr["f"].round(3).tolist(),
            "strength": tr["strength"].round(2).tolist(),
            "fit": fit, "shape": shape, "score": score,
        })
    best = int(np.argmax([tk["score"] for tk in tracks])) if tracks else None
    for tk in tracks:
        if tk["fit"]:
            tt = np.linspace(tk["t"][0], tk["t"][-1], 300)
            ff = doppler_curve(tt, tk["fit"]["f0"], tk["fit"]["v"], tk["fit"]["d"], tk["fit"]["t0_emit"], c)
            tk["fit_curve"] = {"t": tt.round(4).tolist(), "f": ff.round(3).tolist()}
    loud = loudness_profile(x, sr, fmin=max(30, fmin * 0.5), fmax=min(sr / 2 - 200, fmax * 1.5))
    return {
        "duration": len(x) / sr, "sr": sr, "speed_of_sound": c,
        "spectrogram": spectrogram_image(spec),
        "tracks": tracks, "best": best, "loudness": loud,
        "params": {"fmin": fmin, "fmax": fmax, "seed": seed, "temp_c": temp_c, "suppress_steady": suppress_steady},
    }

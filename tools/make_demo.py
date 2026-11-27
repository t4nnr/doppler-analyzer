"""Write a synthetic flyover recording plus a matching ADS-B track file into demo/.

    python -m tools.make_demo

Observer: 47.45000 N, 8.56000 E, 430 m. Recording starts 2026-11-27 15:00:00 UTC,
but the recorder's clock is 3 s slow, so the matcher should report a +3 s clock fix.
"""
import csv
import math
import wave
from pathlib import Path

import numpy as np

from tests.synth import flyover

OUT = Path(__file__).resolve().parent.parent / "demo"
LAT, LON, ELEV = 47.45, 8.56, 430.0
START = 1795791600.0  # 2026-11-27T15:00:00Z
CLOCK_ERR = 3.0


def write_wav(path, x, sr):
    with wave.open(str(path), "wb") as w:
        w.setnchannels(1); w.setsampwidth(2); w.setframerate(sr)
        w.writeframes((np.clip(x, -1, 1) * 32767).astype("<i2").tobytes())


def track_rows(icao, cs, t_cpa, v, height, offset_m, heading_deg):
    hd = math.radians(heading_deg)
    rows = []
    for dt in range(-300, 301, 5):
        along = v * dt
        e = along * math.sin(hd) + offset_m * math.cos(hd)
        n = along * math.cos(hd) - offset_m * math.sin(hd)
        rows.append({"time": round(t_cpa + dt, 1), "icao24": icao, "callsign": cs,
                     "lat": round(LAT + math.degrees(n / 6371000), 6),
                     "lon": round(LON + math.degrees(e / (6371000 * math.cos(math.radians(LAT)))), 6),
                     "geoaltitude": round(ELEV + height, 1)})
    return rows


def main():
    OUT.mkdir(exist_ok=True)
    v, h, off, t0 = 75.0, 280.0, 150.0, 22.0  # m/s, height above observer, sideways offset, s
    d = math.hypot(h, off)
    x, sr = flyover(f0=620, v=v, d=d, t0=t0, dur=45, noise=1.2, harmonics=(1.0, 0.6, 0.35, 0.2))
    write_wav(OUT / "flyover.wav", x, sr)
    t_emit = START + CLOCK_ERR + t0
    rows = (track_rows("4b1814", "SWR95K", t_emit, v, h, off, 140)
            + track_rows("3c6444", "DLH4AB", t_emit + 5, 230, 3500, 6000, 250)
            + track_rows("4b17e1", "HBSUN", t_emit - 60, 60, 300, 400, 20)
            + track_rows("44a8c1", "BEL7PC", t_emit, 120, 900, 2500, 300))
    with open(OUT / "adsb_tracks.csv", "w", newline="") as fh:
        w = csv.DictWriter(fh, fieldnames=list(rows[0]))
        w.writeheader(); w.writerows(rows)
    print(f"wrote {OUT}/flyover.wav and adsb_tracks.csv (true: v={v} m/s, d={d:.0f} m, closest heard at {t0 + d / 343:.2f} s)")


if __name__ == "__main__":
    main()

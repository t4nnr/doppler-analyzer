import json
import math

import numpy as np
import pytest

from app import adsb, dsp
from tests.synth import flyover

OBS = (47.0, 8.0, 400.0)


def _straight_track(icao, t_cpa_emit, v, d_up, east_offset=0.0, heading_east=True, span=300):
    """Aircraft flying east (or north) at constant speed; closest point overhead (+offset) at t_cpa_emit."""
    tk = adsb.Track(icao24=icao, callsign=icao.upper())
    for dt in np.arange(-span, span + 1, 2.0):
        along = v * dt
        e, n = (along, east_offset) if heading_east else (east_offset, along)
        lat = OBS[0] + math.degrees(n / 6371000)
        lon = OBS[1] + math.degrees(e / (6371000 * math.cos(math.radians(OBS[0]))))
        tk.add(t_cpa_emit + dt, lat, lon, OBS[2] + d_up)
    return tk


@pytest.mark.parametrize("kw", [
    dict(f0=800, v=70, d=300, t0=15, dur=30, noise=0.3),
    dict(f0=300, v=45, d=120, t0=8, dur=25, noise=2.0, harmonics=(1,)),
    dict(f0=150, v=60, d=200, t0=20, dur=40, noise=1.5, harmonics=(1, .8, .6, .5)),
    dict(f0=1200, v=110, d=600, t0=12, dur=30, noise=0.8),
])
def test_fit_recovers_pass(kw):
    x, sr = flyover(**kw)
    r = dsp.analyze(x, sr)
    fit = r["tracks"][r["best"]]["fit"]
    assert fit["v"] == pytest.approx(kw["v"], rel=0.05)
    assert fit["d"] == pytest.approx(kw["d"], rel=0.10)
    assert fit["t_cpa"] == pytest.approx(kw["t0"] + kw["d"] / dsp.SPEED_OF_SOUND, abs=0.3)


def test_seeded_tracking_follows_clicked_line():
    x, sr = flyover(f0=800, harmonics=(1.0, 0.6, 0.4))
    # click on the 3rd harmonic, a few Hz off the line, like a real click would be
    f_at_3s = float(dsp.doppler_curve(np.array([3.0]), 2400, 70, 300, 15)[0])
    r = dsp.analyze(x, sr, seed=(3.0, f_at_3s + 6))
    assert len(r["tracks"]) == 1
    assert r["tracks"][0]["fit"]["f0"] == pytest.approx(2400, rel=0.01)


def test_adsb_match_picks_right_aircraft_and_clock_offset():
    rec_start = 1_790_000_000.0
    clock_err = 4.0  # recording clock is 4 s behind true time
    v, d, t0 = 70.0, 300.0, 15.0
    x, sr = flyover(f0=800, v=v, d=d, t0=t0, dur=30)
    r = dsp.analyze(x, sr)
    tk = r["tracks"][r["best"]]
    true_emit = rec_start + clock_err + t0
    tracks = [
        _straight_track("target", true_emit, v, d),
        _straight_track("far", true_emit, v, 900, east_offset=3000),
        _straight_track("late", true_emit + 45, v, d),
        _straight_track("fast", true_emit, 160, d, heading_east=False),
    ]
    cands = adsb.match(tracks, *OBS, rec_start, tk["t"], tk["f"], r["speed_of_sound"], tk["fit"], max_offset_s=30)
    assert cands[0]["icao24"] == "target"
    assert cands[0]["clock_offset_s"] == pytest.approx(clock_err, abs=0.5)
    assert cands[0]["cpa_dist_m"] == pytest.approx(d, rel=0.02)
    assert cands[0]["speed_error_ms"] < 1.0
    assert cands[0]["likely"] and not any(c["likely"] for c in cands[1:])


def test_track_file_formats():
    csv_txt = b"time,icao24,callsign,lat,lon,geoaltitude\n1790000000,abc123,TEST1,47.0,8.0,1000\n1790000010,abc123,TEST1,47.01,8.0,1010\n"
    t = adsb.load_tracks_file("a.csv", csv_txt)
    assert t[0].icao24 == "abc123" and t[0].alt[0] == 1000
    osky = json.dumps({"icao24": "def456", "callsign": "X", "path": [[1790000000, 47, 8, 900, 90, False], [1790000005, 47, 8.01, 900, 90, False]]}).encode()
    assert len(adsb.load_tracks_file("t.json", osky)[0].t) == 2
    trace = json.dumps({"icao": "aaa111", "timestamp": 1790000000, "t": "A320", "trace": [[0, 47, 8, 3000, 200], [5, 47, 8.01, "ground", 0], [10, 47, 8.02, 3100, 200]]}).encode()
    tr = adsb.load_tracks_file("trace.json", trace)[0]
    assert len(tr.t) == 2 and tr.info["type"] == "A320" and tr.alt[0] == pytest.approx(914.4)


def test_live_rows_from_browser_load_as_tracks():
    rows = [{"time": 1790000000 + 5 * i, "hex": "4b1814", "flight": "SWR95K", "lat": 47.0 + 0.001 * i, "lon": 8.0,
             "alt_geom": 2000, "gs": 150, "track": 0, "rate": 0, "t": "BCS3", "r": "HB-JCA", "desc": None, "source": "adsb.fi"}
            for i in range(4)]
    rows.append({"time": 1790000000, "hex": "abc", "flight": "", "lat": 47, "lon": 8, "alt_geom": "ground"})
    tks = adsb.load_tracks_file("live", json.dumps(rows).encode())
    assert len(tks) == 1
    tk = tks[0]
    assert tk.callsign == "SWR95K" and tk.info["type"] == "BCS3" and len(tk.t) == 4
    assert tk.alt[0] == pytest.approx(2000 * 0.3048)

"""ADS-B track loading and matching against a measured Doppler curve.

A track is a list of points (unix time s, lat deg, lon deg, altitude m above sea level).
For each candidate aircraft we predict the Doppler curve the listener would have heard
(using the real flight path and sound travel delay), compare it with the measured tone,
and rank candidates by how well the shapes agree.
"""
from __future__ import annotations

import csv
import io
import json
import math
import os
import time
from dataclasses import dataclass, field
from datetime import datetime, timezone

import httpx
import numpy as np

FT = 0.3048
KT = 0.514444

# ---------------------------------------------------------------- geometry

_A = 6378137.0
_E2 = 6.69437999014e-3


def _ecef(lat, lon, h):
    lat, lon = np.radians(lat), np.radians(lon)
    n = _A / np.sqrt(1 - _E2 * np.sin(lat) ** 2)
    return np.stack([(n + h) * np.cos(lat) * np.cos(lon),
                     (n + h) * np.cos(lat) * np.sin(lon),
                     (n * (1 - _E2) + h) * np.sin(lat)], axis=-1)


def to_enu(lat, lon, h, lat0, lon0, h0):
    """East/North/Up metres of points relative to the observer."""
    d = _ecef(np.asarray(lat, float), np.asarray(lon, float), np.asarray(h, float)) - _ecef(lat0, lon0, h0)
    la, lo = math.radians(lat0), math.radians(lon0)
    R = np.array([[-math.sin(lo), math.cos(lo), 0],
                  [-math.sin(la) * math.cos(lo), -math.sin(la) * math.sin(lo), math.cos(la)],
                  [math.cos(la) * math.cos(lo), math.cos(la) * math.sin(lo), math.sin(la)]])
    return d @ R.T


def parse_time(v) -> float:
    """Unix seconds from a number, an ISO string, or a number in ms."""
    if v is None or v == "":
        raise ValueError("missing time")
    if isinstance(v, (int, float)) or (isinstance(v, str) and v.replace(".", "", 1).lstrip("-").isdigit()):
        x = float(v)
        return x / 1000 if x > 1e11 else x
    s = str(v).strip().replace("Z", "+00:00")
    dt = datetime.fromisoformat(s)
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.timestamp()


@dataclass
class Track:
    icao24: str
    callsign: str = ""
    t: list = field(default_factory=list)
    lat: list = field(default_factory=list)
    lon: list = field(default_factory=list)
    alt: list = field(default_factory=list)  # m MSL
    info: dict = field(default_factory=dict)  # type, registration, source...

    def add(self, t, lat, lon, alt):
        if None in (t, lat, lon, alt):
            return
        self.t.append(float(t)); self.lat.append(float(lat)); self.lon.append(float(lon)); self.alt.append(float(alt))

    def sorted(self):
        o = np.argsort(self.t)
        for k in ("t", "lat", "lon", "alt"):
            setattr(self, k, [getattr(self, k)[i] for i in o])
        return self


# ---------------------------------------------------------------- file import

_COLS = {
    "time": ["time", "timestamp", "ts", "unix", "datetime", "date_time", "seen_time", "utc"],
    "icao": ["icao24", "hex", "icao", "icao_address", "mode_s", "modes"],
    "callsign": ["callsign", "flight", "call_sign", "ident"],
    "lat": ["lat", "latitude"],
    "lon": ["lon", "lng", "long", "longitude"],
    "alt_m": ["geoaltitude", "geo_altitude", "alt_m", "altitude_m", "baroaltitude", "baro_altitude"],
    "alt_ft": ["alt_geom", "alt_baro", "altitude_ft", "alt_ft", "altitude", "alt"],
    "type": ["type", "t", "aircraft_type", "typecode"],
    "reg": ["r", "registration", "reg"],
    "desc": ["desc", "description"],
}


def _pick(row: dict, key: str):
    low = {k.lower().strip(): v for k, v in row.items()}
    for name in _COLS[key]:
        if name in low and low[name] not in (None, "", "ground"):
            return low[name]
    return None


def _alt_from_row(row, alt_unit: str | None):
    m = _pick(row, "alt_m")
    if m is not None:
        return float(m)
    ft = _pick(row, "alt_ft")
    if ft is not None:
        return float(ft) * (1.0 if alt_unit == "m" else FT)
    return None


def load_tracks_file(name: str, content: bytes, alt_unit: str | None = None) -> list[Track]:
    """Read CSV or JSON in a few common shapes:
    - CSV/JSON rows with time, icao24/hex, lat, lon, altitude columns
    - OpenSky /tracks JSON: {icao24, callsign, path: [[time, lat, lon, baro_alt_m, track, on_ground], ...]}
    - readsb / ADS-B Exchange trace JSON: {icao, timestamp, trace: [[dt, lat, lon, alt_ft|"ground", ...], ...]}
    """
    text = content.decode("utf-8-sig", errors="replace").strip()
    tracks: dict[str, Track] = {}

    def get(icao, cs=""):
        icao = (icao or "unknown").strip().lower()
        if icao not in tracks:
            tracks[icao] = Track(icao24=icao, callsign=(cs or "").strip(), info={"source": f"file:{name}"})
        elif cs and not tracks[icao].callsign:
            tracks[icao].callsign = cs.strip()
        return tracks[icao]

    def rows_in(rows):
        for row in rows:
            try:
                tk = get(_pick(row, "icao"), _pick(row, "callsign") or "")
                tk.add(parse_time(_pick(row, "time")), _pick(row, "lat"), _pick(row, "lon"), _alt_from_row(row, alt_unit))
                if _pick(row, "type"):
                    tk.info["type"] = _pick(row, "type")
                if _pick(row, "reg"):
                    tk.info["registration"] = _pick(row, "reg")
                if _pick(row, "desc"):
                    tk.info["description"] = _pick(row, "desc")
            except (ValueError, TypeError):
                continue

    if text[:1] in "[{":
        data = json.loads(text)
        items = data if isinstance(data, list) else [data]
        if isinstance(data, dict) and isinstance(data.get("aircraft"), list):  # dump1090 aircraft.json snapshot
            now = data.get("now")
            items = [dict(a, time=now) for a in data["aircraft"]]
        for it in items:
            if isinstance(it, dict) and "path" in it:  # OpenSky track
                tk = get(it.get("icao24"), it.get("callsign"))
                for p in it["path"]:
                    tk.add(p[0], p[1], p[2], p[3])
            elif isinstance(it, dict) and "trace" in it:  # readsb trace
                tk = get(it.get("icao"), "")
                base = float(it.get("timestamp", 0))
                for p in it["trace"]:
                    alt = p[3]
                    if alt == "ground" or alt is None:
                        continue
                    tk.add(base + p[0], p[1], p[2], float(alt) * FT)
                    if len(p) > 8 and isinstance(p[8], dict) and p[8].get("flight"):
                        tk.callsign = tk.callsign or p[8]["flight"].strip()
                for k_src, k_dst in (("t", "type"), ("r", "registration"), ("desc", "description")):
                    if it.get(k_src):
                        tk.info[k_dst] = it[k_src]
            elif isinstance(it, dict):
                rows_in([it])
    else:
        rows_in(csv.DictReader(io.StringIO(text)))
    out = [tk.sorted() for tk in tracks.values() if len(tk.t) >= 1]
    if not out:
        raise ValueError("No usable track points found. Need time, icao24/hex, lat, lon and altitude.")
    return out


# ---------------------------------------------------------------- live / API sources

OPENSKY = "https://opensky-network.org/api"
OPENSKY_TOKEN_URL = "https://auth.opensky-network.org/auth/realms/opensky-network/protocol/openid-connect/token"
_token_cache: dict = {}


def _opensky_headers() -> dict:
    cid, sec = os.environ.get("OPENSKY_CLIENT_ID"), os.environ.get("OPENSKY_CLIENT_SECRET")
    if not (cid and sec):
        return {}
    if _token_cache.get("exp", 0) > time.time() + 60:
        return {"Authorization": f"Bearer {_token_cache['tok']}"}
    r = httpx.post(OPENSKY_TOKEN_URL, data={"grant_type": "client_credentials", "client_id": cid, "client_secret": sec}, timeout=20)
    r.raise_for_status()
    j = r.json()
    _token_cache.update(tok=j["access_token"], exp=time.time() + j.get("expires_in", 1800))
    return {"Authorization": f"Bearer {j['access_token']}"}


def _dead_reckon(tk: Track, t_ref, lat, lon, alt_m, gs_ms, track_deg, vrate_ms, span=240, step=5):
    """Make a straight-line track from one position report (used when no full track is available)."""
    if None in (lat, lon, alt_m, gs_ms, track_deg):
        tk.add(t_ref, lat, lon, alt_m)
        return tk
    hd = math.radians(track_deg)
    for dt in np.arange(-span, span + step, step):
        dn = gs_ms * dt * math.cos(hd)
        de = gs_ms * dt * math.sin(hd)
        la = lat + math.degrees(dn / 6371000)
        lo = lon + math.degrees(de / (6371000 * math.cos(math.radians(lat))))
        tk.add(t_ref + dt, la, lo, alt_m + (vrate_ms or 0) * dt)
    tk.info["dead_reckoned"] = True
    return tk


def opensky_tracks(lat: float, lon: float, t_unix: float, radius_km: float = 25) -> list[Track]:
    """Aircraft near the observer at time t from OpenSky. Anonymous access only covers 'now';
    a free account (OPENSKY_CLIENT_ID/SECRET) reaches back about an hour."""
    dlat = radius_km / 111.0
    dlon = radius_km / (111.0 * max(math.cos(math.radians(lat)), 0.1))
    headers = _opensky_headers()
    params = {"lamin": lat - dlat, "lamax": lat + dlat, "lomin": lon - dlon, "lomax": lon + dlon}
    if abs(time.time() - t_unix) > 20:
        params["time"] = int(t_unix)
    with httpx.Client(timeout=25, headers=headers) as cli:
        r = cli.get(f"{OPENSKY}/states/all", params=params)
        if r.status_code in (401, 403):
            raise PermissionError("OpenSky refused the request. Historical data needs an OpenSky account (set OPENSKY_CLIENT_ID and OPENSKY_CLIENT_SECRET).")
        r.raise_for_status()
        states = (r.json() or {}).get("states") or []
        out = []
        for s in states:
            icao, cs = s[0], (s[1] or "").strip()
            tk = Track(icao24=icao, callsign=cs, info={"source": "OpenSky", "country": s[2]})
            got = False
            try:
                tr = cli.get(f"{OPENSKY}/tracks/all", params={"icao24": icao, "time": int(t_unix)})
                if tr.status_code == 200 and tr.json().get("path"):
                    for p in tr.json()["path"]:
                        if p[3] is not None:
                            tk.add(p[0], p[1], p[2], p[3])
                    got = len(tk.t) >= 2
            except Exception:
                pass
            if not got:
                alt = s[13] if s[13] is not None else s[7]
                _dead_reckon(tk, s[3] or s[4] or t_unix, s[6], s[5], alt, s[9], s[10], s[11])
            out.append(tk.sorted())
        return out


LIVE_SOURCES = {
    # Both serve readsb-format JSON for aircraft within N nautical miles of a point. Live data only.
    "adsbfi": ("adsb.fi", "https://opendata.adsb.fi/api/v3/lat/{lat:.5f}/lon/{lon:.5f}/dist/{nm}"),
    "adsblol": ("adsb.lol", "https://api.adsb.lol/v2/point/{lat:.5f}/{lon:.5f}/{nm}"),
}


def live_snapshot(source: str, lat: float, lon: float, radius_km: float = 25) -> list[dict]:
    """Current aircraft near a point, as flat rows (time, hex, flight, lat, lon, alt_geom ft, gs, track...)."""
    name, url = LIVE_SOURCES[source]
    nm = int(min(250, max(1, radius_km / 1.852)))
    r = httpx.get(url.format(lat=lat, lon=lon, nm=nm), timeout=20, headers={"User-Agent": "doppler-analyzer"})
    r.raise_for_status()
    j = r.json()
    now = float(j.get("now", time.time() * 1000))
    now = now / 1000 if now > 1e11 else now
    rows = []
    for a in j.get("ac") or j.get("aircraft") or []:
        alt = a.get("alt_geom", a.get("alt_baro"))
        if alt in (None, "ground") or a.get("lat") is None:
            continue
        rows.append({
            "time": round(now - float(a.get("seen_pos", 0) or 0), 2), "hex": a.get("hex", "?"),
            "flight": (a.get("flight") or "").strip(), "lat": a["lat"], "lon": a["lon"], "alt_geom": alt,
            "gs": a.get("gs"), "track": a.get("track"), "rate": a.get("geom_rate", a.get("baro_rate")),
            "t": a.get("t"), "r": a.get("r"), "desc": a.get("desc"), "source": name,
        })
    return rows


def live_tracks(source: str, lat: float, lon: float, radius_km: float = 25) -> list[Track]:
    """Aircraft near the observer right now, each turned into a straight-line track from its last report."""
    out = []
    for a in live_snapshot(source, lat, lon, radius_km):
        tk = Track(icao24=a["hex"], callsign=a["flight"],
                   info={"source": a["source"], "type": a["t"], "registration": a["r"], "description": a["desc"]})
        _dead_reckon(tk, a["time"], a["lat"], a["lon"], float(a["alt_geom"]) * FT, (a["gs"] or 0) * KT,
                     a["track"], (a["rate"] or 0) * FT / 60)
        out.append(tk.sorted())
    return out


# ---------------------------------------------------------------- matching

def predict_doppler(tk: Track, obs: tuple[float, float, float], c: float, t_lo: float, t_hi: float, step=0.2):
    """Return (received unix times, frequency ratio f/f0, geometry dict) for this track."""
    t = np.asarray(tk.t, float)
    if len(t) == 0:
        return None
    enu = to_enu(tk.lat, tk.lon, tk.alt, *obs)
    te = np.arange(t_lo - 90, t_hi + 30, step)
    if len(t) == 1:
        return None
    # linear interpolation inside the track, straight-line extrapolation up to 120 s outside it
    def interp(col):
        y = enu[:, col]
        out = np.interp(te, t, y)
        if t[-1] > t[0]:
            k0 = (y[1] - y[0]) / max(t[1] - t[0], 1e-3)
            k1 = (y[-1] - y[-2]) / max(t[-1] - t[-2], 1e-3)
            out = np.where(te < t[0], y[0] + k0 * (te - t[0]), out)
            out = np.where(te > t[-1], y[-1] + k1 * (te - t[-1]), out)
        return out
    ok = (te > t[0] - 120) & (te < t[-1] + 120)
    if ok.sum() < 10:
        return None
    te = te[ok]
    p = np.stack([interp(0), interp(1), interp(2)], axis=1)[ok]
    R = np.linalg.norm(p, axis=1)
    rate = np.gradient(R, te)
    ratio = c / (c + rate)
    trecv = te + R / c
    i = int(np.argmin(R))
    vel = np.gradient(p, te, axis=0)
    return trecv, ratio, {
        "cpa_dist_m": float(R[i]), "cpa_time_unix": float(trecv[i]),
        "cpa_alt_agl_m": float(p[i, 2]),
        "cpa_ground_dist_m": float(np.hypot(p[i, 0], p[i, 1])),
        "speed_ms": float(np.linalg.norm(vel[i])),
        "heading_deg": float((math.degrees(math.atan2(vel[i, 0], vel[i, 1])) + 360) % 360),
    }


def match(tracks: list[Track], obs_lat: float, obs_lon: float, obs_alt_m: float, rec_start_unix: float,
          meas_t: list, meas_f: list, c: float, fit: dict | None = None, max_offset_s: float = 30.0) -> list[dict]:
    """Rank tracks by agreement between the measured tone and each track's predicted Doppler curve.

    rec_start_unix: wall-clock time of the recording's first sample.
    max_offset_s: how far the recording clock may be wrong; we search this range.
    """
    mt = np.asarray(meas_t, float)
    mf = np.asarray(meas_f, float)
    obs = (obs_lat, obs_lon, obs_alt_m)
    t_lo, t_hi = rec_start_unix + mt.min() - max_offset_s, rec_start_unix + mt.max() + max_offset_s
    results = []
    offsets = np.arange(-max_offset_s, max_offset_s + 1e-9, 0.25)
    for tk in tracks:
        pr = predict_doppler(tk, obs, c, t_lo, t_hi)
        if pr is None:
            continue
        trecv, ratio, geo = pr
        if geo["cpa_dist_m"] > 40000:
            continue
        best = None
        for off in offsets:
            g = np.interp(rec_start_unix + mt + off, trecv, ratio, left=np.nan, right=np.nan)
            m = ~np.isnan(g)
            if m.mean() < 0.6:
                continue
            f0 = float(np.sum(mf[m] * g[m]) / np.sum(g[m] ** 2))
            res = mf[m] - f0 * g[m]
            res = res[np.abs(res) < np.percentile(np.abs(res), 90) * 3 + 1e-9]
            rms = float(np.sqrt(np.mean(res ** 2)))
            if best is None or rms < best[0]:
                best = (rms, off, f0, float(m.mean()))
        if best is None:
            continue
        rms, off, f0, cov = best
        verr = rms * c / f0  # residual expressed as radial-speed error, m/s
        shift_ms = (ratio.max() - ratio.min()) * c  # how much Doppler this track would produce
        item = {
            "icao24": tk.icao24, "callsign": tk.callsign, "info": tk.info,
            "rms_hz": rms, "speed_error_ms": verr, "clock_offset_s": off, "f0_hz": f0, "coverage": cov,
            "predicted_shift_ms": float(shift_ms), **geo,
            "cpa_time_in_recording_s": geo["cpa_time_unix"] - rec_start_unix - off,
        }
        if fit:
            item["delta_speed_ms"] = geo["speed_ms"] - fit["v"]
            item["delta_dist_m"] = geo["cpa_dist_m"] - fit["d"]
        # Lower is better: curve misfit plus a mild penalty for large clock offsets.
        item["score"] = verr + 0.05 * abs(off)
        g = np.interp(rec_start_unix + mt + off, trecv, ratio)
        item["curve"] = {"t": mt[:: max(1, len(mt) // 300)].round(3).tolist(),
                         "f": (f0 * g[:: max(1, len(mt) // 300)]).round(3).tolist()}
        results.append(item)
    results.sort(key=lambda r: r["score"])
    if results:
        best = results[0]["score"]
        for r in results:
            r["likely"] = bool(r["score"] < max(2.0, best * 1.5) and r["speed_error_ms"] < 8)
    return results

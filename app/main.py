"""Doppler Analyzer web server.

Run:  uvicorn app.main:app --host 0.0.0.0 --port 8000
"""
from __future__ import annotations

import ipaddress
import io
import os
import shutil
import socket
import tempfile
import time
import uuid
import wave
from collections import OrderedDict
from pathlib import Path
from urllib.parse import urlparse

import numpy as np
from fastapi import FastAPI, File, Form, HTTPException, UploadFile
from fastapi.responses import FileResponse, Response
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel

from . import adsb, dsp

ROOT = Path(__file__).resolve().parent.parent
MAX_UPLOAD_MB = int(os.environ.get("MAX_UPLOAD_MB", "500"))
MAX_SECONDS = float(os.environ.get("MAX_AUDIO_SECONDS", "1800"))
ALLOW_PRIVATE_URLS = os.environ.get("ALLOW_PRIVATE_URLS") == "1"

app = FastAPI(title="Doppler Analyzer")

# Small in-memory store of decoded recordings so the user can re-run analysis with new settings.
JOBS: "OrderedDict[str, dict]" = OrderedDict()
MAX_JOBS = int(os.environ.get("MAX_JOBS", "8"))


def _store(x: np.ndarray, sr: int, meta: dict) -> str:
    jid = uuid.uuid4().hex[:12]
    JOBS[jid] = {"x": x, "sr": sr, "meta": meta, "result": None, "created": time.time()}
    while len(JOBS) > MAX_JOBS:
        JOBS.popitem(last=False)
    return jid


def _job(jid: str) -> dict:
    if jid not in JOBS:
        raise HTTPException(404, "That recording is no longer in memory. Load it again.")
    JOBS.move_to_end(jid)
    return JOBS[jid]


def _run(jid: str, **kw) -> dict:
    job = _job(jid)
    res = dsp.analyze(job["x"], job["sr"], **kw)
    job["result"] = res
    return {"job_id": jid, "meta": job["meta"], **res}


def _decode_file(path: str, meta: dict) -> str:
    meta.update(dsp.probe_metadata(path))
    x = dsp.decode_audio(path, dsp.DEFAULT_SR, MAX_SECONDS)
    if len(x) < dsp.DEFAULT_SR:
        raise HTTPException(400, "Recording is shorter than one second.")
    return _store(x, dsp.DEFAULT_SR, meta)


def _params(fmin, fmax, temp_c, suppress_steady=True, max_slope_hz_s=600.0):
    return dict(fmin=float(fmin), fmax=float(fmax), temp_c=None if temp_c in (None, "") else float(temp_c),
                suppress_steady=bool(suppress_steady), max_slope_hz_s=float(max_slope_hz_s))


# ------------------------------------------------------------------ inputs

@app.post("/api/analyze")
def analyze_upload(file: UploadFile = File(...), fmin: float = Form(60), fmax: float = Form(4000),
                   temp_c: str = Form(""), source: str = Form("upload"), suppress_steady: bool = Form(True),
                   max_slope_hz_s: float = Form(600), start_time_unix: str = Form("")):
    suffix = Path(file.filename or "audio").suffix[:10]
    with tempfile.TemporaryDirectory() as td:
        p = os.path.join(td, "in" + suffix)
        size = 0
        with open(p, "wb") as fh:
            while chunk := file.file.read(1 << 20):
                size += len(chunk)
                if size > MAX_UPLOAD_MB << 20:
                    raise HTTPException(413, f"File is larger than {MAX_UPLOAD_MB} MB.")
                fh.write(chunk)
        try:
            meta = {"source": source, "name": file.filename}
            if start_time_unix:
                meta["start_time_unix"] = float(start_time_unix)  # e.g. when the browser started recording the mic
            jid = _decode_file(p, meta)
        except ValueError as e:
            raise HTTPException(400, str(e))
    return _run(jid, **_params(fmin, fmax, temp_c, suppress_steady, max_slope_hz_s))


class FetchReq(BaseModel):
    url: str
    fmin: float = 60
    fmax: float = 4000
    temp_c: float | None = None
    suppress_steady: bool = True
    max_slope_hz_s: float = 600


def _check_url(url: str):
    u = urlparse(url)
    if u.scheme not in ("http", "https") or not u.hostname:
        raise HTTPException(400, "Only http(s) links are supported.")
    if ALLOW_PRIVATE_URLS:
        return
    try:
        for info in socket.getaddrinfo(u.hostname, None):
            ip = ipaddress.ip_address(info[4][0])
            if ip.is_private or ip.is_loopback or ip.is_link_local or ip.is_reserved:
                raise HTTPException(400, "Links to private or local network addresses are blocked.")
    except socket.gaierror:
        pass  # can't resolve here (e.g. behind a proxy); let yt-dlp try and report its own error


@app.post("/api/fetch")
def fetch_url(req: FetchReq):
    """Download only the audio from a video/file-sharing link with yt-dlp, then analyze it.
    The user is responsible for having the right to download the content (see README)."""
    _check_url(req.url)
    import yt_dlp

    td = tempfile.mkdtemp(prefix="dl_")
    try:
        opts = {
            "format": "bestaudio/best", "outtmpl": os.path.join(td, "media.%(ext)s"),
            "noplaylist": True, "quiet": True, "no_warnings": True, "noprogress": True,
            "max_filesize": MAX_UPLOAD_MB << 20,
            "match_filter": yt_dlp.utils.match_filter_func(f"duration < {int(MAX_SECONDS) + 1} | !duration"),
            "socket_timeout": 30, "retries": 2,
        }
        try:
            with yt_dlp.YoutubeDL(opts) as ydl:
                info = ydl.extract_info(req.url, download=True)
        except yt_dlp.utils.DownloadError as e:
            raise HTTPException(400, "Could not get audio from that link: " + str(e).replace("ERROR: ", "")[:400])
        files = [f for f in os.listdir(td)]
        if not files:
            raise HTTPException(400, "Nothing was downloaded (the video may be too long, private or a live stream).")
        ts = info.get("timestamp") or info.get("release_timestamp")
        meta = {
            "source": "link", "url": req.url, "name": info.get("title"),
            "site": info.get("extractor_key"), "uploader": info.get("uploader"),
            "upload_time_unix": ts, "upload_date": info.get("upload_date"),
            "webpage_url": info.get("webpage_url"),
        }
        try:
            jid = _decode_file(os.path.join(td, files[0]), meta)
        except ValueError as e:
            raise HTTPException(400, str(e))
    finally:
        shutil.rmtree(td, ignore_errors=True)
    return _run(jid, **_params(req.fmin, req.fmax, req.temp_c, req.suppress_steady, req.max_slope_hz_s))


class ReanalyzeReq(BaseModel):
    job_id: str
    fmin: float = 60
    fmax: float = 4000
    temp_c: float | None = None
    seed_t: float | None = None
    seed_f: float | None = None
    suppress_steady: bool = True
    max_slope_hz_s: float = 600


@app.post("/api/reanalyze")
def reanalyze(req: ReanalyzeReq):
    seed = (req.seed_t, req.seed_f) if req.seed_t is not None and req.seed_f is not None else None
    return _run(req.job_id, fmin=req.fmin, fmax=req.fmax, temp_c=req.temp_c, seed=seed,
                suppress_steady=req.suppress_steady, max_slope_hz_s=req.max_slope_hz_s)


@app.get("/api/audio/{jid}")
def audio(jid: str):
    """Decoded mono audio as WAV, so the page can play along with the spectrogram."""
    job = _job(jid)
    x = np.clip(job["x"], -1, 1)
    buf = io.BytesIO()
    with wave.open(buf, "wb") as w:
        w.setnchannels(1); w.setsampwidth(2); w.setframerate(job["sr"])
        w.writeframes((x * 32767).astype("<i2").tobytes())
    return Response(buf.getvalue(), media_type="audio/wav")


# ------------------------------------------------------------------ ADS-B

@app.get("/api/config")
def config():
    return {"opensky_account": bool(os.environ.get("OPENSKY_CLIENT_ID") and os.environ.get("OPENSKY_CLIENT_SECRET")),
            "max_upload_mb": MAX_UPLOAD_MB, "max_seconds": MAX_SECONDS}


@app.post("/api/adsb/match")
def adsb_match(job_id: str = Form(...), track_index: int = Form(0), lat: float = Form(...), lon: float = Form(...),
               alt_m: float = Form(0.0), start_time: str = Form(...), source: str = Form("opensky"),
               radius_km: float = Form(25), max_offset_s: float = Form(30), alt_unit: str = Form(""),
               live_rows: str = Form(""), file: UploadFile | None = File(None)):
    job = _job(job_id)
    res = job["result"]
    if not res or not res["tracks"]:
        raise HTTPException(400, "No tone track to match yet. Analyze the recording first.")
    if not 0 <= track_index < len(res["tracks"]):
        raise HTTPException(400, "Unknown track.")
    tk = res["tracks"][track_index]
    try:
        t0 = adsb.parse_time(start_time)
    except Exception:
        raise HTTPException(400, "Recording start time is not a valid date/time.")
    fit = tk.get("fit")
    t_mid = t0 + (fit["t_cpa"] if fit else (tk["t"][0] + tk["t"][-1]) / 2)
    try:
        if source == "file":
            if file is None:
                raise HTTPException(400, "Choose an ADS-B track file to import.")
            tracks = adsb.load_tracks_file(file.filename or "file", file.file.read(), alt_unit or None)
        elif live_rows:
            # position reports the page collected from adsb.fi / adsb.lol while the mic was recording
            tracks = adsb.load_tracks_file("live recording", live_rows.encode())
            for tk in tracks:
                tk.info["source"] = "recorded live"
        elif source in adsb.LIVE_SOURCES:
            if abs(time.time() - t_mid) > 600:
                raise HTTPException(400, f"{adsb.LIVE_SOURCES[source][0]} only has live data. Use it within a few minutes of recording, or import a track file.")
            tracks = adsb.live_tracks(source, lat, lon, radius_km)
        else:
            tracks = adsb.opensky_tracks(lat, lon, t_mid, radius_km)
    except HTTPException:
        raise
    except PermissionError as e:
        raise HTTPException(403, str(e))
    except ValueError as e:
        raise HTTPException(400, str(e))
    except Exception as e:  # network problems etc.
        raise HTTPException(502, f"Could not get ADS-B data: {e}")
    cands = adsb.match(tracks, lat, lon, alt_m, t0, tk["t"], tk["f"], res["speed_of_sound"], fit, max_offset_s)
    return {"n_aircraft": len(tracks), "candidates": cands[:15], "cpa_unix_estimate": t_mid}


@app.get("/api/adsb/snapshot")
def adsb_snapshot(lat: float, lon: float, source: str = "adsbfi", radius_km: float = 25):
    """Live aircraft near a point. The page calls this every few seconds while the mic records."""
    if source not in adsb.LIVE_SOURCES:
        raise HTTPException(400, "Unknown live source.")
    try:
        return {"rows": adsb.live_snapshot(source, lat, lon, radius_km)}
    except Exception as e:
        raise HTTPException(502, f"Could not reach {adsb.LIVE_SOURCES[source][0]}: {e}")


app.mount("/", StaticFiles(directory=ROOT / "static", html=True), name="static")

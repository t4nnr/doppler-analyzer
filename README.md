# Doppler Analyzer

Work out an aircraft's pass from its sound, then find which aircraft it was.

You give it a recording of a plane (or helicopter, train, car) going past: an audio or video file, a link from a video or file-sharing site, or the live microphone. It finds the engine or propeller tone in the spectrogram, follows it as the pitch drops, and fits the Doppler curve to estimate:

- **when** the aircraft was closest (in the recording, and on the clock if you give a start time)
- **how fast** it was going
- **how close** it passed (straight-line distance at the closest point)
- the curve's shape and timing: the tone before and after, how long the pitch drop took, the steepest point, where the loudest moment was, and how good the fit is

Then, with your location and the recording's start time, it pulls ADS-B flight data for that time and place, predicts the pitch curve each nearby aircraft would have produced, and ranks them by how well they match yours. It also works out how far off your recording's clock was.

## Run it

### Option 1: Docker (easiest to move to a server later)

```bash
cp .env.example .env        # optional: add OpenSky credentials
docker compose up --build
```

Open http://localhost:8000.

### Option 2: Plain Python

Needs Python 3.11+ and ffmpeg (`brew install ffmpeg`, `apt install ffmpeg`, or `winget install ffmpeg`).

```bash
python -m venv .venv && source .venv/bin/activate   # Windows: .venv\Scripts\activate
pip install -r requirements.txt
uvicorn app.main:app --port 8000
```

For YouTube links, yt-dlp also needs a JavaScript runtime. Install [Deno](https://deno.com) (the Docker image already includes it).

### Moving to a cheap server

The Docker image is self-contained: copy the folder to any VPS with Docker and run `docker compose up -d --build`. Put it behind a reverse proxy with HTTPS (for example Caddy). Browsers only allow the microphone on HTTPS pages or on localhost. It uses about 300 MB of RAM while it's working on a 30-minute recording.

## Settings (environment variables)

| Variable | What it does |
|---|---|
| `OPENSKY_CLIENT_ID`, `OPENSKY_CLIENT_SECRET` | OpenSky API client. Without one, OpenSky only returns live positions. With a free account you get about an hour of history. |
| `MAX_UPLOAD_MB` | Largest upload or download (default 500). |
| `MAX_AUDIO_SECONDS` | Only the first this-many seconds are analyzed (default 1800). |
| `ALLOW_PRIVATE_URLS` | Set to `1` to allow links to local network addresses. These are blocked by default so a public server can't be used to probe your network. |

## ADS-B data sources

- **OpenSky Network**: positions near you at the closest-approach time, plus each aircraft's track where OpenSky has one. Anonymous use only covers "now". A free account covers about the last hour. Older data needs OpenSky's research access or a track file.
- **adsb.fi** (default) and **adsb.lol**: free live data that includes aircraft type and registration. While the live microphone is recording, the page asks for nearby aircraft every 5 seconds, so matching uses their real flight paths. For uploaded files, these sources only work within a few minutes of the pass. Neither one has a history API.
- **Track file import** (CSV or JSON), for recordings of any age:
  - CSV with columns for time (unix seconds or ISO), `icao24`/`hex`, `lat`, `lon`, and altitude (`geoaltitude` in metres, or `alt_geom`/`alt_baro`/`altitude` in feet). `callsign`, `type` and `registration` are optional.
  - OpenSky `/tracks` JSON (`{"icao24", "path": [[time, lat, lon, alt_m, ...]]}`)
  - ADS-B Exchange / readsb trace JSON (`{"icao", "timestamp", "trace": [...]}`)
  - dump1090 `aircraft.json` snapshots

## Getting good results

- Record from a little before the aircraft is overhead until well after it has passed. Seeing both sides of the pitch drop gives the best speed and distance.
- If it picks the wrong line, tick **Click to pick a tone line** and click on the tone you want. Any harmonic works, since speed and distance come from the shape of the curve, not the pitch itself.
- Steady tones like mains hum and camera whine are ignored by default.
- The start time matters for matching. Phones often store the file's creation time as the *end* of the recording, and video sites only know the upload time. The matcher will absorb clock errors up to the limit you set (30 s by default).

## Limits

- The fit assumes a straight, level pass at constant speed and still air. Wind changes the speed estimate by about the wind component along the flight path. ADS-B gives ground speed, so expect a few m/s difference on windy days.
- Turning, climbing or accelerating aircraft (and helicopters with several rotor tones) fit less well. The fit-quality number tells you when.
- Very distant or very fast passes may be "approach only" or "departure only", which makes the distance less certain.

## Downloading from websites

Links are fetched with [yt-dlp](https://github.com/yt-dlp/yt-dlp), and only the audio is kept. Make sure you have the right to download the content and that the site's terms allow it. Many sites' terms forbid downloading without permission. If you run this publicly, consider turning link downloads off or limiting who can use them.

## Project layout

```
app/dsp.py      spectrogram, tone tracking, Doppler fit, timing
app/adsb.py     ADS-B sources, track file import, matching
app/main.py     web server (FastAPI)
static/         the web page (plain HTML/CSS/JS, no build step)
tests/          tests with synthetic flyovers (python -m pytest)
tools/make_demo.py   writes demo/flyover.wav + demo/adsb_tracks.csv to try the app
```

## How it works (short version)

1. **Spectrogram**: a 4096-point short-time FFT (about 5 Hz resolution at 22 kHz).
2. **Tone tracking**: each bin's height above the local noise floor shows how tonal it is. Steady tones are removed, and a tracker follows the strongest moving line, predicting its slope so it can't jump to a different line. Up to three lines are tracked, and the one that looks most like a Doppler pass is selected.
3. **Doppler fit**: the model is a source flying a straight line at speed *v*, passing at distance *d* at time *t₀*, including the time sound takes to reach you: f(t) = f₀·c / (c + dR/dt). A robust least-squares fit gives *f₀, v, d, t₀* with uncertainties.
4. **ADS-B match**: each aircraft's track is converted to positions relative to you. The program predicts the pitch curve you'd have heard, scales it to your tone, and slides it in time to absorb clock error. The leftover difference, shown as a speed error in m/s, ranks the candidates.

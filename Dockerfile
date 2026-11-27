FROM python:3.12-slim

# ffmpeg decodes audio/video; deno lets yt-dlp handle sites (like YouTube) that need a JavaScript runtime
RUN apt-get update && apt-get install -y --no-install-recommends ffmpeg ca-certificates \
    && rm -rf /var/lib/apt/lists/*
COPY --from=denoland/deno:bin-2.5.6 /deno /usr/local/bin/deno

WORKDIR /app
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt
COPY app ./app
COPY static ./static

ENV PYTHONUNBUFFERED=1
EXPOSE 8000
# one worker: recordings are kept in memory between "analyze" and "re-analyze" calls
CMD ["uvicorn", "app.main:app", "--host", "0.0.0.0", "--port", "8000", "--workers", "1"]

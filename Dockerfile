# The DJ: analyses the music folder and streams a live, beat-matched DJ mix on :9150
FROM python:3.12.16-slim-trixie@sha256:df5f432ededef71dda688441d1e57f631b2427541ac6cce5cf65da41745d3f76

# ffmpeg: decoding every format (mp3, m4a/aac, alac, flac, opus, ogg, wav...), Rubber Band
# time-stretch, MP3 encoding of the live stream
RUN apt-get update \
 && apt-get install -y --no-install-recommends ffmpeg tini \
 && rm -rf /var/lib/apt/lists/* \
 && ffmpeg -hide_banner -filters | grep -q " rubberband " || echo "WARNING: ffmpeg has no rubberband filter (falls back to atempo)"

WORKDIR /app
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt
COPY app ./app
COPY web ./web
# the page shows the newest version in it
COPY CHANGELOG.md .

# owned by the app user, so new named volumes start writable
RUN mkdir -p /data /stems /imports && chown 1000:1000 /data /stems /imports
ENV MUSIC_DIR=/music DATA_DIR=/data WEB_DIR=/app/web PORT=9150 \
    PYTHONUNBUFFERED=1 PYTHONDONTWRITEBYTECODE=1
USER 1000:1000
EXPOSE 9150
HEALTHCHECK --interval=30s --timeout=5s --start-period=30s --retries=3 \
  CMD python -c "import urllib.request; urllib.request.urlopen('http://127.0.0.1:9150/api/health', timeout=4)"
ENTRYPOINT ["/usr/bin/tini", "--"]
CMD ["python", "-m", "app.server"]

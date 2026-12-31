# Downloads the audio of one YouTube video at a time for the DJ (yt-dlp). Only the DJ container talks to it.
FROM denoland/deno:bin-2.9.10@sha256:dcadea25f8b10026c9242f00d966e51563ef3adaee5d25cc9d2ae416835980c6 AS deno

FROM python:3.12.16-slim-trixie@sha256:df5f432ededef71dda688441d1e57f631b2427541ac6cce5cf65da41745d3f76
RUN apt-get update \
 && apt-get install -y --no-install-recommends ffmpeg tini \
 && rm -rf /var/lib/apt/lists/*
# yt-dlp needs a JavaScript runtime for YouTube
COPY --from=deno /deno /usr/local/bin/deno
# the version in the image; newer ones go to the /ytdlp volume (see importer.py)
RUN pip install --no-cache-dir --target /opt/ytdlp "yt-dlp[default]"
WORKDIR /app
COPY importer.py ./
RUN mkdir -p /ytdlp /imports && chown 1000:1000 /ytdlp /imports
ENV PYTHONUNBUFFERED=1 PYTHONDONTWRITEBYTECODE=1 HOME=/tmp DENO_DIR=/tmp/deno XDG_CACHE_HOME=/tmp/cache
USER 1000:1000
ENTRYPOINT ["/usr/bin/tini", "--"]
CMD ["python", "importer.py"]

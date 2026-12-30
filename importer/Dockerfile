# Downloads the audio of one YouTube video at a time for the DJ (yt-dlp). Only the DJ container talks to it.
FROM denoland/deno:bin AS deno

FROM python:3.12-slim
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

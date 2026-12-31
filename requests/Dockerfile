# The guests' song request page. Reaches only the DJ's guest functions; no music, no database.
FROM python:3.12.16-slim-trixie@sha256:df5f432ededef71dda688441d1e57f631b2427541ac6cce5cf65da41745d3f76
RUN pip install --no-cache-dir "starlette>=0.37,<2" "uvicorn>=0.29,<1" "httpx>=0.27,<1"
WORKDIR /srv
COPY server.py door.py ./
COPY web ./web
ENV PYTHONUNBUFFERED=1 PYTHONDONTWRITEBYTECODE=1
USER 1000:1000
EXPOSE 9160
HEALTHCHECK --interval=30s --timeout=5s --start-period=10s --retries=3 \
  CMD python -c "import urllib.request; urllib.request.urlopen('http://127.0.0.1:9160/healthz', timeout=4)"
CMD ["python", "server.py"]

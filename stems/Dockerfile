# syntax=docker/dockerfile:1
# dj-stems: the DJ's GPU worker: genre listening (PANNs CNN14), Demucs (htdemucs) 4-part separation and
# the song maps (Beat This! beats + LarsNet drum split + songmap.py).
FROM python:3.12.16-slim-bookworm

ENV PIP_NO_CACHE_DIR=1 PIP_ROOT_USER_ACTION=ignore PYTHONUNBUFFERED=1 PYTHONDONTWRITEBYTECODE=1 \
    MODEL_DIR=/models HF_HOME=/models/hf HF_HUB_DISABLE_TELEMETRY=1

# PyTorch with its CUDA libraries, the big download. cu126 fits NVIDIA cards up to the RTX 40 series;
# the RTX 50 series needs cu130.
ARG TORCH_CUDA=cu126
RUN pip install --index-url "https://download.pytorch.org/whl/${TORCH_CUDA:-cu126}" "torch==2.14.1"

# ---- from here on: dj-stems only
RUN apt-get update && apt-get install -y --no-install-recommends ffmpeg && rm -rf /var/lib/apt/lists/*
# 3. Demucs and its small helpers; the constraint keeps this CUDA torch. Demucs and
#    openunmix without their dependencies: they would pull torchaudio, which separation doesn't use.
RUN echo "torch==2.14.1" > /tmp/constraints.txt \
 && pip install -c /tmp/constraints.txt "numpy<3" einops "julius>=0.2.3" \
      "lameenc>=1.2" pyyaml tqdm dora-search \
 && pip install --no-deps "demucs==4.0.1" openunmix
# Beat This! (beat/downbeat tracker, MIT) and its small helpers, also without torchaudio; gdown fetches
# the LarsNet weights from Google Drive.
RUN pip install -c /tmp/constraints.txt soxr gdown \
 && pip install --no-deps beat-this rotary-embedding-torch
# torchaudio: Demucs only uses it for file loading (we decode with ffmpeg) and Beat This! only for its
# mel spectrogram. A stand-in that Python finds only if the real one is missing: it computes
# MelSpectrogram exactly like torchaudio and raises a clear error for anything else.
COPY shim /opt/shim
RUN echo /opt/shim > "$(python -c 'import site; print(site.getsitepackages()[0])')/zz_shim.pth" \
 && chmod -R a+rX /opt/shim

# The models are not in the image: weights.py downloads them at the first start into the /models volume.
ENV TORCH_HOME=/models/torch TAGGER_DIR=/models/panns LARSNET_DIR=/models/larsnet

WORKDIR /app
COPY worker.py tagger.py songmap.py models.py weights.py ./
RUN mkdir -p /data /stems /imports /models && chown 1000:1000 /data /stems /imports /models

USER 1000:1000
ENV HOME=/tmp MALLOC_ARENA_MAX=2 DATA_DIR=/data
CMD ["python", "worker.py"]

"""The AI models are not part of the image: they are downloaded once from their authors into the models
volume, and checked. Each one keeps its own licence, see NOTICES.md."""
import hashlib
import logging
import os
import shutil
import urllib.request
import zipfile

log = logging.getLogger("dj-stems")
ROOT = os.environ.get("MODEL_DIR", "/models")
HUB = "torch/hub/checkpoints/"
LARSNET_DRIVE_ID = "1U8-5924B1ii1cjv9p0MTPzayb00P4qoL"
# (file under ROOT, address, checksum). Needed for any stems at all:
NEEDED = [
    (HUB + "955717e8-8726e21a.th", "https://dl.fbaipublicfiles.com/demucs/hybrid_transformer/955717e8-8726e21a.th",
     "sha256:8726e21a993978c7ba086d3872e7608d7d5bfca646ca4aca459ffda844faa8b4"),
    (HUB + "beat_this-final0.ckpt", "https://cloud.cp.jku.at/public.php/dav/files/7ik4RrBKTS273gp/final0.ckpt",
     "sha256:8c328b45f59d8dd3dff219253ff6a8d6482be57d0133a29140e2febbf8eb8331"),
    ("panns/class_labels_indices.csv", "https://raw.githubusercontent.com/qiuqiangkong/audioset_tagging_cnn/"
     "d2f4b8c18eab44737fcc0de1248ae21eb43f6aa4/metadata/class_labels_indices.csv",
     "sha256:cdd1049833c4b86127c2773ac0d14a2754b6a6d0d1798002ed5c66e699708429"),
]
PANNS = ("https://zenodo.org/records/3987831/files/Cnn14_mAP%3D0.431.pth?download=1", "md5:541141fa2ee191a88f24a3219fff024e")
LARSNET_CODE = ("https://raw.githubusercontent.com/polimi-ispl/larsnet/17d631fd18e77ee2f1d23ee7b3fc0fb46ae629e2/unet.py",
                "sha256:8e9742c77e9b1c2c678b7bc017c0619d88134eb18f9e83c87803d1823796d43a")
LARSNET_SUM = "sha256:dd785d77f66413c5acbd3a4cedac02951578c838496d059930c43f159647c907"


def _check(path: str, want: str):
    kind, digest = want.split(":")
    with open(path, "rb") as f:
        got = hashlib.file_digest(f, kind).hexdigest()
    if got != digest:
        os.remove(path)
        raise OSError(f"{os.path.basename(path)} arrived damaged or has changed")


def _get(url: str, dest: str, want: str):
    """dest appears only when it is complete and correct."""
    os.makedirs(os.path.dirname(dest), exist_ok=True)
    log.info("downloading %s", os.path.basename(dest))
    part = dest + ".part"
    req = urllib.request.Request(url, headers={"User-Agent": "djnotfound"})
    with urllib.request.urlopen(req, timeout=60) as r, open(part, "wb") as f:
        shutil.copyfileobj(r, f, 1 << 20)
    _check(part, want)
    os.replace(part, dest)


def _panns():
    """Keeps only the network of the published checkpoint, in the shape tagger.py loads."""
    out = os.path.join(ROOT, "panns", "cnn14.pt")
    if os.path.exists(out):
        return
    import torch
    raw = os.path.join(ROOT, "panns", "Cnn14.pth")
    _get(PANNS[0], raw, PANNS[1])
    ck = torch.load(raw, map_location="cpu", weights_only=False)  # safe: the checksum above pins the published file
    sd = ck.get("model", ck)
    keep = {k: v for k, v in sd.items() if not k.startswith(("spectrogram_extractor.", "logmel_extractor.", "spec_augmenter."))}
    keep["melW"] = sd["logmel_extractor.melW"].detach().clone().float()
    keep["window"] = torch.hann_window(1024)
    torch.save(keep, out + ".part")
    os.replace(out + ".part", out)
    os.remove(raw)


def fetch():
    """Everything the worker can't do without. Raises when a download fails; what is already there stays."""
    for name, url, want in NEEDED:
        if not os.path.exists(os.path.join(ROOT, name)):
            _get(url, os.path.join(ROOT, name), want)
    _panns()


def fetch_drums():
    """LarsNet (CC BY-NC 4.0). Optional: without it the song maps split the drums by frequency."""
    base = os.path.join(ROOT, "larsnet")
    if not os.path.exists(os.path.join(base, "unet.py")):
        _get(LARSNET_CODE[0], os.path.join(base, "unet.py"), LARSNET_CODE[1])
    done = os.path.join(base, "weights")
    if os.path.isdir(done):
        return
    import gdown
    z, tmp = os.path.join(base, "larsnet.zip"), done + ".part"
    log.info("downloading larsnet.zip")
    gdown.download(id=LARSNET_DRIVE_ID, output=z, quiet=True)
    if not os.path.exists(z):
        raise OSError("Google Drive refused the drum model")
    _check(z, LARSNET_SUM)
    shutil.rmtree(tmp, ignore_errors=True)
    with zipfile.ZipFile(z) as f:
        f.extractall(tmp)
    os.replace(tmp, done)
    os.remove(z)

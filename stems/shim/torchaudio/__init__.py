"""Stand-in for torchaudio in dj-stems (the real one has no build for this torch). Python finds it only if
the real torchaudio is missing. It provides the one piece the models need, transforms.MelSpectrogram
(Beat This!'s input), computed exactly as torchaudio does; anything else raises a clear error."""
from . import transforms  # noqa: F401


def __getattr__(name):
    raise RuntimeError(f"torchaudio.{name} is not available in dj-stems (only transforms.MelSpectrogram)")

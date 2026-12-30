# Software and models from others

DJ Not Found itself is under the [GNU AGPL 3.0](LICENSE). What it is built on keeps its own licences.

## AI models

These are not part of DJ Not Found and not in its images. With the extra `stems` on, your computer downloads them once from their authors.

| Model | What it does | Licence |
| --- | --- | --- |
| [Demucs](https://github.com/facebookresearch/demucs) htdemucs, Meta | splits songs into stems | The code is MIT. [Its author says](https://github.com/adefossez/demucs#license) the licence of the trained model is not clear, because some of the training songs were for research only. |
| [Beat This!](https://github.com/CPJKU/beat_this), JKU Linz | finds the beats | MIT |
| [PANNs](https://zenodo.org/records/3987831) CNN14, Kong et al. | hears the genre | CC BY 4.0. Changed: only the network weights are kept. |
| [LarsNet](https://github.com/polimi-ispl/larsnet), Politecnico di Milano | splits the drums | CC BY-NC 4.0, **no commercial use** |

So treat stem mixes as something for home, and leave them off in a business.

## In the images

- [FFmpeg](https://ffmpeg.org) and [Rubber Band](https://breakfastquality.com/rubberband/), GPL version 2 or later, run as a separate program. They are Debian's unchanged packages; their source is at <https://sources.debian.org> and <https://snapshot.debian.org>.
- Debian and Python. Each package's licence is inside the image, under `/usr/share/doc` and next to each Python package.
- [PyTorch](https://pytorch.org), BSD, with NVIDIA's CUDA libraries, under the [NVIDIA CUDA licence](https://docs.nvidia.com/cuda/eula/). Only in the stems image.
- [yt-dlp](https://github.com/yt-dlp/yt-dlp), Unlicense, and [Deno](https://deno.com), MIT. Only in the YouTube image.

**Additional permission under section 7 of the AGPL 3.0:** you may combine DJ Not Found with NVIDIA's CUDA libraries and with the AI models listed above, and pass on the result, although their licences differ from the AGPL. The AGPL still covers all other parts.

## Downloaded only if you switch them on

- [gluetun](https://github.com/qdm12/gluetun), MIT: the VPN.
- [cloudflared](https://github.com/cloudflare/cloudflared), Apache 2.0: the Cloudflare tunnel.

## In the pages

- The [Barlow](https://github.com/jpt/barlow) typeface, SIL Open Font License.
- The globe is inspired by [filipz on CodePen](https://codepen.io/filipz/pen/yyyRgry), MIT.

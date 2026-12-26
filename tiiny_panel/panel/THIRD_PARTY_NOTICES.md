# Third-party notices

Tiiny Control Panel is released under the [MIT License](LICENSE). It includes the following
libraries in `static/vendor/`, unchanged, so that the panel works without an internet connection.

| Library | Version | Used for | License | Files |
|---|---|---|---|---|
| [xterm.js](https://github.com/xtermjs/xterm.js) and its fit addon | 5.5.0 | The terminal inside the page | MIT | `static/vendor/xterm/` ([LICENSE](static/vendor/xterm/LICENSE)) |
| [model-viewer](https://github.com/google/model-viewer) by Google | 4.4.0 | Showing 3D models in the Studio and Gallery | Apache-2.0 | `static/vendor/model-viewer/` ([LICENSE](static/vendor/model-viewer/LICENSE)) |
| ↳ [Lit](https://github.com/lit/lit), bundled inside model-viewer | | | BSD-3-Clause | license headers kept in `model-viewer.min.js` |
| ↳ [three.js](https://github.com/mrdoob/three.js), bundled inside model-viewer | | | MIT | license headers kept in `model-viewer.min.js` |
| [qrcode-generator](https://github.com/kazuhikoarase/qrcode-generator) by Kazuhiko Arase | 2.0.4 | The QR code for pairing a phone | MIT | `static/vendor/qrcode/` ([LICENSE](static/vendor/qrcode/LICENSE)) |

One file of [tiiny-export](https://github.com/Tiiny-AI/tiiny-export) 0.2.0 (Copyright Tiiny Inc., Apache-2.0) is part of the
program that runs converted models: `tiinyui/convert/server/ports.py`, unchanged but for its first line. How pictures are
prepared for a model (`tiinyui/convert/server/sees/pictures.py`) follows Tiiny's examples in the same package, written
anew. The licence is beside them: [LICENSE-tiiny-export](tiinyui/convert/server/LICENSE-tiiny-export).

## Downloaded when you convert a model

The panel doesn't contain these. When somebody converts their first model, it downloads them from their makers' own places, in fixed versions with
fixed checksums. `tiinyui/convert/parts.json` lists every file. In its copy of the converter, the panel then changes two places so
that it needs less memory; what it makes stays the same (`tiinyui/convert/lean.py`).

| What | From | License |
|---|---|---|
| [tiiny-export](https://github.com/Tiiny-AI/tiiny-export) 0.2.0, Tiiny's converter | GitHub | Apache-2.0 |
| `tiiny-export-env` and `tiiny-export-toolchain` 0.2.0, Tiiny's compiler | PyPI | Proprietary, by Tiiny. The panel never passes them on. |
| [Python](https://github.com/astral-sh/python-build-standalone) 3.12 | GitHub | PSF License |
| [PyTorch](https://pytorch.org), [Transformers](https://github.com/huggingface/transformers), [NumPy](https://numpy.org), [ONNX](https://onnx.ai) and the packages they need | PyTorch, PyPI | BSD, Apache-2.0, MIT and similar |
| Headers of Linux and of the GNU C and C++ libraries | conda-forge | GPL with exceptions for programs that use them, LGPL |

The program that runs a converted model on the Tiiny is put together from:

| What | From | License |
|---|---|---|
| [Debian with Python 3.13](https://hub.docker.com/_/python), the official image | Docker Hub | Debian's packages keep their own licenses |
| `tiiny-runtime-base` 0.2.0, Tiiny's runtime | PyPI | Apache-2.0 |
| [NumPy](https://numpy.org), [tokenizers](https://github.com/huggingface/tokenizers), [Jinja2](https://jinja.palletsprojects.com), [MarkupSafe](https://markupsafe.palletsprojects.com) | PyPI | BSD, Apache-2.0 |
| [Pillow](https://python-pillow.github.io), for models that see pictures only | PyPI | MIT-CMU |
| [PyAV](https://github.com/PyAV-Org/PyAV) with [FFmpeg](https://ffmpeg.org), for speech models only | PyPI | BSD; its FFmpeg has parts under the GPL |

A model file (`….tiinymodel.tar.zst`) contains that program. If you pass one on, these licenses and the model's own go with it.

"QR Code" is a registered trademark of DENSO WAVE INCORPORATED.

"Tiiny" and TiinyOS are names of their respective owner. This project is an independent community
project and is not affiliated with or endorsed by Tiiny.

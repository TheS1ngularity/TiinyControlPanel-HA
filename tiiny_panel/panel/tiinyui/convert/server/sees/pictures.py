"""Pictures for a model that sees: out of the request, to the size the model looks at, through its eye on the NPU, and into the
places the text keeps for them. How the two families want their numbers follows Tiiny's examples (tiiny-export 0.2.0,
Copyright Tiiny Inc., Apache License 2.0), written anew without PyTorch."""
import base64, collections, hashlib, io, json, math, os

import numpy as np
from PIL import Image, ImageOps

from engine import NEVER, Net, Unsupported
from words import Refused

FORMATS = ("PNG", "JPEG", "WEBP", "GIF", "BMP", "TIFF")
LARGEST = 100_000_000   # pixels of a picture
KEPT = 32               # pictures the model remembers: a conversation sends its pictures again with every question
BLANK = "data:image/gif;base64,R0lGODlhAQABAIAAAP///wAAACH5BAAAAAAALAAAAAABAAEAAAICRAEAOw=="   # one white dot
Image.MAX_IMAGE_PIXELS = None   # LARGEST says it, before anything is unpacked


def eight(im):
    """A grey picture that has more than 8 bits for each dot, with 8."""
    a = np.nan_to_num(np.asarray(im, np.float64), posinf=0, neginf=0)
    low, high = a.min(), a.max()
    for top in {"F": (1, 255, 65535), "I": (255, 65535)}.get(im.mode, (65535,)):   # what the picture seems to count to
        if low >= 0 and high <= top:
            low, high = 0, top
            break
    return Image.fromarray(((a - low) / ((high - low) or 1) * 255).round().astype(np.uint8))


class Shot:
    """One picture of a request: what the eye gets, or already what it saw; and which places in the text it takes."""

    def __init__(self, name, grid, inputs=None, vectors=None):
        self.name, self.grid, self.inputs, self.vectors, self.at = name, grid, inputs, vectors, 0
        self.count = grid[0] * grid[1]

    @property
    def end(self):
        return self.at + self.count


class Eyes:
    """What all families share. A family says how large a picture gets, and which numbers its graph wants."""

    MANY = 32                # pictures in one request
    before, after = (), ()   # signs around a picture that the chat template leaves out

    def __init__(self, root, graph, ports, weights, words, sign):
        self.net, self.sign, self.seen = Net(root, graph, ports, weights), sign, collections.OrderedDict()
        self.mark = words.tokenizer.id_to_token(sign)

    def plain(self, text):
        """Text that happens to contain the model's own sign for a picture mustn't count as one."""
        return text.replace(self.mark, self.mark[0] + " " + self.mark[1:])

    def open(self, source):
        """A picture as it stands in a request, made ready for the eye."""
        if isinstance(source, dict):   # {"url": …}, or the way Anthropic writes it
            source = source.get("url") or source.get("data")
        if not isinstance(source, str) or not source:
            raise Refused("A picture is missing.")
        if source[:8].lower().startswith(("http://", "https://")):
            raise Refused("This model doesn't fetch pictures from the internet. Send the picture itself, as a data: address.")
        data = source.partition(",")[2] if source.startswith("data:") else source
        name = hashlib.sha256(data.encode()).hexdigest()
        known = self.seen.get(name)
        if known:
            return Shot(name, known[0], vectors=known[1])
        try:
            with Image.open(io.BytesIO(base64.b64decode(data)), formats=FORMATS) as im:
                if im.width * im.height > LARGEST:
                    raise Refused(f"A picture of {im.width} × {im.height} is too large for this model. {LARGEST // 1_000_000} million pixels are the most.")
                im.draft("RGB", (2 * max(self.size(im.width, im.height)),) * 2)   # a large photo needn't be unpacked at full size
                try:
                    im = ImageOps.exif_transpose(im)
                except Exception:   # noqa: BLE001: what it says about how to hold it is damaged, the picture isn't
                    im.load()
                if im.mode[0] in "IF":
                    im = eight(im)
                if im.has_transparency_data:
                    im = Image.alpha_composite(Image.new("RGBA", im.size, "white"), im.convert("RGBA"))
                im = im.convert("RGB")
                size = self.size(*im.size)
                im = im if im.size == size else im.resize(size, Image.Resampling.BICUBIC)
        except Refused:
            raise
        except Exception as e:   # noqa: BLE001: a broken file breaks in many ways
            raise Refused(f"A picture can't be read ({type(e).__name__}). This model takes PNG, JPEG, WebP, GIF, BMP and TIFF.")
        grid, inputs = self.numbers(np.asarray(im, np.float32) / 255)
        return Shot(name, grid, inputs)

    def place(self, ids, shots):
        """The chat template writes one sign for each picture. Keep as many places in the text as the picture needs."""
        if ids.count(self.sign) != len(shots):
            raise Refused("The model's chat template can't take pictures there.")
        out, left = [], iter(shots)
        for t in ids:
            if t != self.sign:
                out.append(t)
                continue
            shot = next(left)
            out += self.before
            shot.at = len(out)
            out += [t] * shot.count
            out += self.after
        return out

    def see(self, shot):
        """Look at a picture, unless it's one the model remembers."""
        if shot.vectors is None:
            for name, value in shot.inputs.items():
                self.net.put(name, value)
            self.net.m.run()
            self.net.m.sync()
            out = self.net.result("image_embeds")
            shot.vectors, shot.inputs = np.array(out.reshape(-1, out.shape[-1])[:shot.count]), None
            if not np.isfinite(shot.vectors).all():
                raise RuntimeError("The NPU returned no usable numbers for a picture.")
        self.seen[shot.name] = (shot.grid, shot.vectors)
        self.seen.move_to_end(shot.name)
        while len(self.seen) > KEPT:
            self.seen.popitem(last=False)

    def close(self):
        self.net.m.close()

    def filled(self, name, value, rest=0):
        """An input of the graph's own size: the picture's part, and `rest` behind it."""
        out = np.full(self.net.shapes[name], rest, self.net.dtypes[name])
        out[..., :len(value)] = value
        return out

    def turns(self, a, b, head, base, rest=0):
        """Where each patch stands, as angles (rotary positions): the first half of them for `a`, the second for `b`."""
        half, wide = head // 2, self.net.shapes["rope_cos"][-1]
        speeds = 1.0 / base ** (np.arange(0, half, 2, dtype=np.float32) / half)
        angles = np.concatenate([a[:, None] * speeds, b[:, None] * speeds], 1).astype(np.float32)
        angles = np.pad(angles, ((0, 0), (0, wide // 2 - angles.shape[1])))
        angles, out = np.concatenate([angles, angles], 1), {}
        for name, value, fill in (("rope_cos", np.cos(angles), rest), ("rope_sin", np.sin(angles), 0)):
            out[name] = np.full(self.net.shapes[name], fill, np.float32)
            out[name][0, 0, :len(value)] = value
        return out


class QwenEyes(Eyes):
    """Qwen3.5: patches of 16 pixels, four of them make one token. Up to 768 × 768 pixels, in any shape."""

    def __init__(self, root, config, weights, words):
        v = config["dynamic_vision"]
        super().__init__(root, v["hmm_vision_path"], v["ports_path"], weights, words, config["image_token_id"])
        self.patch, self.merge = int(config["vision_patch_size"]), int(config["spatial_merge_size"])
        self.head, self.side = int(config["vision_head_dim"]), int(config["models"][0]["num_grid_per_side"])
        about = os.path.join(root, config.get("tokenizer_dir") or ".", "preprocessor_config.json")
        about = json.load(open(about, encoding="utf-8")) if os.path.exists(about) else {}
        self.least = int((about.get("size") or {}).get("shortest_edge") or 65536)
        self.most = int(v["max_patch_tokens"]) * self.patch ** 2
        self.mean, self.std = (np.array(about.get(k) or [0.5] * 3, np.float32) for k in ("image_mean", "image_std"))

    def size(self, width, height):
        unit = self.patch * self.merge
        if max(width, height) > 200 * min(width, height):
            raise Refused(f"A picture of {width} × {height} is too long and narrow for this model.")
        h, w = (max(unit, round(x / unit) * unit) for x in (height, width))
        if h * w > self.most:
            by = math.sqrt(height * width / self.most)
            h, w = (max(unit, math.floor(x / by / unit) * unit) for x in (height, width))
        elif h * w < self.least:
            by = math.sqrt(self.least / (height * width))
            h, w = (math.ceil(x * by / unit) * unit for x in (height, width))
        return w, h

    def numbers(self, pixels):
        p, m = self.patch, self.merge
        rows, columns = pixels.shape[0] // p, pixels.shape[1] // p
        x = ((pixels - self.mean) / self.std).reshape(rows // m, m, p, columns // m, m, p, 3).transpose(0, 3, 1, 4, 6, 2, 5)   # block by block; in each: its patches, colour first
        n = rows * columns
        x = np.repeat(x[:, :, :, :, :, None], 2, 5).reshape(n, -1)   # a still picture is a film of two equal frames
        row, column = (np.broadcast_to(a, (rows // m, columns // m, m, m)).ravel() for a in (np.arange(rows).reshape(-1, 1, m, 1), np.arange(columns).reshape(1, -1, 1, m)))
        near = []
        for count, at in ((rows, row), (columns, column)):   # the model learned places on a grid of its own: blend the four around each patch
            place = np.linspace(0, self.side - 1, count, dtype=np.float32)
            low = place.astype(np.int32)
            near.append((low[at], np.minimum(low + 1, self.side - 1)[at], (place - low)[at]))
        (r0, r1, dr), (c0, c1, dc) = near
        pixel_values = np.zeros(self.net.shapes["pixel_values"], self.net.dtypes["pixel_values"])
        pixel_values[:n] = x
        return (rows // m, columns // m), {
            "pixel_values": pixel_values,
            "pos_indices": self.filled("pos_indices", np.stack([r0 * self.side + c0, r0 * self.side + c1, r1 * self.side + c0, r1 * self.side + c1], 1).ravel()),
            "pos_weights": self.filled("pos_weights", np.stack([(1 - dr) * (1 - dc), (1 - dr) * dc, dr * (1 - dc), dr * dc], 1).ravel()),
            **self.turns(row, column, self.head, 10000.0),
            "attention_mask": self.filled("attention_mask", np.zeros(n), NEVER),
            "valid_patch_mask": self.filled("valid_patch_mask", np.ones(n)),
            "active_patches": [n]}


class GemmaEyes(Eyes):
    """Gemma 4: every picture is scaled to about the same size, 140 tokens of 48 × 48 pixels at most."""

    def __init__(self, root, config, weights, words):
        v = self.v = config["vision"]
        super().__init__(root, v["hmm_path"], v["ports_path"], weights, words, v["image_token_id"])
        self.unit = int(v["patch_size"]) * (1 if v.get("architecture") == "unified" else int(v["pooling_kernel_size"]))   # pixels of one token
        self.most = int(v["max_soft_tokens"])
        self.patch = math.isqrt(self.net.shapes["pixel_values"][-1] // 3)
        if self.unit % self.patch:
            raise Unsupported("This model cuts its pictures in a way this server doesn't know.")
        self.before, self.after = ([words.tokenizer.token_to_id(words.config[k])] for k in ("boi_token", "eoi_token"))

    def size(self, width, height):
        by = math.sqrt(self.most * self.unit ** 2 / (height * width))
        h, w = (math.floor(by * x / self.unit) for x in (height, width))
        if not h:
            h, w = 1, min(width // height, self.most)
        elif not w:
            h, w = min(height // width, self.most), 1
        return w * self.unit, h * self.unit

    def numbers(self, pixels):
        p, k = self.patch, self.unit // self.patch
        rows, columns = pixels.shape[0] // p, pixels.shape[1] // p
        n, grid = rows * columns, (rows // k, columns // k)
        x, y = np.tile(np.arange(columns), rows), np.repeat(np.arange(rows), columns)
        pixel_values = np.zeros(self.net.shapes["pixel_values"], self.net.dtypes["pixel_values"])
        pixel_values[:n] = pixels.reshape(rows, p, columns, p, 3).transpose(0, 2, 1, 3, 4).reshape(n, -1)
        out = {"pixel_values": pixel_values, "pos_x": self.filled("pos_x", x), "pos_y": self.filled("pos_y", y),
               "valid_patch_mask": self.filled("valid_patch_mask", np.ones(n)), "active_patches": [n]}
        if "rope_cos" in self.net.ports:
            pool = np.zeros(self.net.shapes["pooling_weights"], np.float32)
            pool[0, x // k + grid[1] * (y // k), np.arange(n)] = 1 / k ** 2
            out.update(self.turns(x, y, int(self.v["head_dim"]), float(self.v["rope_theta"]), rest=1), pooling_weights=pool,
                       attention_mask=self.filled("attention_mask", np.zeros(n), NEVER))
        return grid, out


def eyes(root, config, weights, words):
    """The eyes of this model, if it has any."""
    if config.get("vision"):
        return GemmaEyes(root, config, weights, words)
    if (config.get("dynamic_vision") or {}).get("family") == "qwen_vl":
        return QwenEyes(root, config, weights, words)
    return None

"""What this panel changes in its own copy of the converter, so that computers with little memory can convert large models too.
The result stays the same, byte for byte. inside.py puts this file among the converter's own when it sets it up.

As it comes, the converter keeps its last 64 finished lists of numbers in memory although each is needed only once, and while it
copies a model's list of words, it holds it there several times over: ten bytes for each number. Ministral 3 3B took 6.1 GB that
way and takes 2.9 with this; with Gemma 4 E2B, where such lists are most of the model, it would be more than 25."""

import json
import math
import os

KEEP = 4             # finished lists that stay in memory: each is asked for twice, right after another
SLICE = 1 << 23      # numbers of the list of words at a time

CHANGES = {
    "exporters/common/craft/weights.py": [
        ("        self._cache_size = max(0, cache_size)\n",
         "        self._cache_size = min(max(0, cache_size), {KEEP})   # changed by Tiiny Control Panel, see tiiny_export/lean.py\n")],
    "exporters/common/craft/artifacts.py": [
        ("        if asset.tensors:\n            payload: dict[str, torch.Tensor] = {}\n",
         "        from tiiny_export import lean   # changed by Tiiny Control Panel, see there\n"
         "        if lean.table(resolver, asset, root / name):\n            pass\n"
         "        elif asset.tensors:\n            payload: dict[str, torch.Tensor] = {}\n")],
}


def change(src: str):
    """Make the changes in the converter's folder `src`. Each place must be there exactly once: the converter's version is fixed."""
    with open(__file__, encoding="utf-8") as f:
        todo = {os.path.join(src, "tiiny_export", "lean.py"): f.read()}
    for name, places in CHANGES.items():
        path = os.path.join(src, "tiiny_export", *name.split("/"))
        with open(path, encoding="utf-8") as f:
            text = f.read()
        for old, new in places:
            if text.count(old) != 1:
                raise ValueError(f"{name} isn't the one this panel knows")
            text = text.replace(old, new.replace("{KEEP}", str(KEEP)))
        todo[path] = text
    for path, text in todo.items():
        with open(path, "w", encoding="utf-8") as f:
            f.write(text)


def table(resolver, asset, to) -> bool:
    """Copy a model's list of words to a file of its own, in 16 bits, a slice at a time. False: it isn't such a simple one, the
    converter does it its own way."""
    import torch
    from safetensors import safe_open
    kinds = {"float16": ("F16", torch.float16), "bfloat16": ("BF16", torch.bfloat16)}
    kind = kinds.get(asset.dtype.replace("torch.", ""))
    if asset.tensors or asset.prepend_zeros or not kind or len(asset.shape) != 2:
        return False
    if asset.scale is not None and not (math.isfinite(asset.scale) and asset.scale > 0):
        return False
    path, name = resolver._checkpoint_location(asset.source)
    if not path.is_file():
        return False
    rows, width = asset.shape
    with safe_open(str(path), framework="pt", device="cpu") as f:
        part = f.get_slice(name)
        if list(part.get_shape()) != [rows, width] or part.get_dtype() not in ("F32", "F16", "BF16"):
            return False
        head = json.dumps({asset.target_key: {"dtype": kind[0], "shape": [rows, width], "data_offsets": [0, rows * width * 2]}}, separators=(",", ":")).encode()
        head += b" " * (-len(head) % 8)
        with open(to, "wb") as out:
            out.write(len(head).to_bytes(8, "little") + head)
            step = max(1, SLICE // width)
            for a in range(0, rows, step):
                x = part[a:a + step].to(kind[1]).contiguous()
                if asset.scale is not None:
                    x = x * torch.tensor(asset.scale, dtype=kind[1])
                if not torch.isfinite(x).all():
                    raise ValueError(f"{asset.source}: it holds numbers that aren't finite")
                out.write(memoryview(x.view(torch.uint8).numpy()))
    return True

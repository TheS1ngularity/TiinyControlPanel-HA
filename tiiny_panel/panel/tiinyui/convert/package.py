"""Building the file a Tiiny imports, run by the converter's own Python (never by the panel's):
  package.py look MODEL                          what the model's own files say about it, as JSON
  package.py fill MODEL OUT ROWS                 a view of the model whose word lists are filled up to ROWS words
  package.py even MODEL OUT                      a view of the model that loses less on the chip, and is the same model
  package.py image PARTS.json STORE KIND OUT     the program that runs the model on the Tiiny, as an image (docker load)
  package.py pack MODEL IMAGE OUT ABOUT.json     all of it in one file (*.tiinymodel.tar.zst)
Lines that begin with @ are progress."""

import glob
import gzip
import hashlib
import io
import json
import os
import sys
import tarfile
import time
import zipfile

HERE = os.path.dirname(os.path.abspath(__file__))
WHEN = 1766361600          # one date for everything inside: the same parts always give the same file
SITE = "usr/local/lib/python3.13/site-packages/"
NEEDS = {"chat": ("numpy", "tokenizers", "jinja2", "markupsafe", "tiiny-runtime-base"),
         "speech": ("numpy", "tokenizers", "av", "tiiny-runtime-base"),
         "sees": ("numpy", "tokenizers", "jinja2", "markupsafe", "pillow", "tiiny-runtime-base")}
WHAT = {"chat": "Runs a language model that Tiiny's converter made", "speech": "Runs a speech recognition model that Tiiny's converter made",
        "sees": "Runs a language model that sees pictures, made by Tiiny's converter"}
# What the program needs of the model's own small files. The converter takes along every .json and .txt it finds, and somebody's own folder may hold more than a model.
OWN = {"config.json", "generation_config.json", "preprocessor_config.json", "processor_config.json", "tokenizer.json", "tokenizer_config.json", "special_tokens_map.json",
       "added_tokens.json", "normalizer.json", "chat_template.jinja", "chat_template.json"}
FILLED, EVENED = "z-filled.safetensors", "z-evened.safetensors"   # last in the alphabet: some programs read every file, and the last one wins
say = lambda share, what="": print(f"@{share:.2f} {what}", flush=True)   # noqa: E731
sha = lambda b: hashlib.sha256(b).hexdigest()   # noqa: E731


def app_files(kind):
    """The program itself: its own folder, and what all kinds share."""
    found = {os.path.basename(p): p for p in glob.glob(os.path.join(HERE, "server", "*.py")) + glob.glob(os.path.join(HERE, "server", kind, "*.py"))}
    if kind == "sees":
        found = {**{os.path.basename(p): p for p in glob.glob(os.path.join(HERE, "server", "chat", "*.py"))}, **found}
    return {n: open(p, "rb").read() for n, p in sorted(found.items())}


def tag(kind, parts):
    """A name that changes whenever anything inside does."""
    h = hashlib.sha256(json.dumps([parts["server"]["base"], [parts["server"]["wheels"][n]["sha256"] for n in NEEDS[kind]]], sort_keys=True).encode())
    for n, b in app_files(kind).items():
        h.update(n.encode() + b"\0" + b)
    return f"tiiny-panel/{kind}:{h.hexdigest()[:12]}"


def fetch_list(parts, kind):
    """The public parts of that program: Docker's Python image in layers, and the packages."""
    base = parts["server"]["base"]
    where = f"https://registry-1.docker.io/v2/{base['image'].split(':')[0]}/blobs/"
    out = [{"url": where + x["digest"], "at": x["digest"].replace(":", "-"), "size": x["size"], "sha256": x["digest"].split(":")[1], "docker": True} for x in base["parts"]]
    for n in NEEDS[kind]:
        w = parts["server"]["wheels"][n]
        out.append({"url": w["url"], "at": w["file"], "size": w["size"], "sha256": w["sha256"], "docker": False})
    return out


def docker_token(open_url, repo="library/python"):
    """Docker Hub gives everybody a pass for reading public images; it asks for no account."""
    with open_url(f"https://auth.docker.io/token?service=registry.docker.io&scope=repository:{repo}:pull", timeout=20) as r:
        return str(json.loads(r.read(1 << 20)).get("token") or "")


def image(about, store, kind, out):
    """An image for the Tiiny's processor, put together without Docker: Debian with Python as Docker publishes it, layer by
    layer, and one layer of ours with the packages and the program."""
    import zstandard
    parts = json.load(open(about, encoding="utf-8"))
    base, name = parts["server"]["base"], tag(kind, parts)
    say(0.05, "Building the program for your Tiiny")
    blobs = []
    for x in base["parts"]:
        b = open(os.path.join(store, x["digest"].replace(":", "-")), "rb").read()
        if "sha256:" + sha(b) != x["digest"]:
            sys.exit("A part of the program for the Tiiny is damaged.")
        blobs.append(b)
    conf, layers = json.loads(blobs[0]), []
    for want, b in zip(conf["rootfs"]["diff_ids"], blobs[1:]):
        layers.append(gzip.decompress(b))
        if "sha256:" + sha(layers[-1]) != want:
            sys.exit("A part of the program for the Tiiny is damaged.")
    buf, made = io.BytesIO(), {"usr", "usr/local", "usr/local/lib", "usr/local/lib/python3.13", SITE.rstrip("/")}
    with tarfile.open(fileobj=buf, mode="w", format=tarfile.PAX_FORMAT) as t:
        def folder(path):
            bits = path.strip("/").split("/")
            for n in range(1, len(bits) + 1):
                p = "/".join(bits[:n])
                if p and p not in made:
                    made.add(p)
                    i = tarfile.TarInfo(p)
                    i.type, i.mode, i.mtime = tarfile.DIRTYPE, 0o755, WHEN
                    t.addfile(i)

        def put(path, data, mode=0o644):
            folder(os.path.dirname(path))
            i = tarfile.TarInfo(path)
            i.size, i.mode, i.mtime = len(data), mode, WHEN
            t.addfile(i, io.BytesIO(data))
        for n in sorted(NEEDS[kind]):
            w = parts["server"]["wheels"][n]
            z = zipfile.ZipFile(os.path.join(store, w["file"]))
            for m in sorted(z.namelist()):
                if m.endswith("/") or "/tests/" in m:
                    continue
                if m.startswith("/") or ".." in m.split("/") or ".data/" in m:
                    sys.exit(f"The package {n} is laid out in a way this doesn't know ({m[:80]}).")
                put(SITE + m, z.read(m), 0o755 if ".so" in m else 0o644)
        for n, b in app_files(kind).items():
            put("app/" + n, b)
    layers.append(buf.getvalue())
    say(0.35)
    c = conf["config"]
    c.update({"Entrypoint": ["python3", "-u", "/app/server.py"], "Cmd": None, "WorkingDir": "/app", "ExposedPorts": {"8080/tcp": {}},
              "Env": c["Env"] + ["PYTHONDONTWRITEBYTECODE=1", "PYTHONUNBUFFERED=1"],
              "Labels": {"org.opencontainers.image.title": name.split(":")[0], "org.opencontainers.image.version": name.split(":")[1], "org.opencontainers.image.description": WHAT[kind],
                         "org.opencontainers.image.source": "https://github.com/0xStian/tiiny-control-panel"}})
    day = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(WHEN))
    conf["rootfs"]["diff_ids"].append("sha256:" + sha(layers[-1]))
    conf["history"].append({"created": day, "created_by": "Tiiny Control Panel: packages and program"})
    conf["created"] = day
    cj = json.dumps(conf, separators=(",", ":")).encode()
    cid = sha(cj)
    paths = [d.split(":")[1] + "/layer.tar" for d in conf["rootfs"]["diff_ids"]]
    with open(out + ".new", "wb") as f, zstandard.ZstdCompressor(level=9, threads=-1, write_checksum=True).stream_writer(f, closefd=False) as z, \
            tarfile.open(fileobj=z, mode="w|", format=tarfile.USTAR_FORMAT) as o:
        def add(path, data):
            i = tarfile.TarInfo(path)
            i.size, i.mode, i.mtime = len(data), 0o644, WHEN
            o.addfile(i, io.BytesIO(data))
        for n, (p, l) in enumerate(zip(paths, layers)):
            d = tarfile.TarInfo(os.path.dirname(p))
            d.type, d.mode, d.mtime = tarfile.DIRTYPE, 0o755, WHEN
            o.addfile(d)
            add(p, l)
            say(0.4 + 0.55 * (n + 1) / len(layers))
        add(cid + ".json", cj)
        add("manifest.json", json.dumps([{"Config": cid + ".json", "RepoTags": [name], "Layers": paths}]).encode())
        add("repositories", json.dumps({name.split(":")[0]: {name.split(":")[1]: paths[-1].split("/")[0]}}).encode())
    os.replace(out + ".new", out)
    print("the program:", name, os.path.getsize(out) // 1000000, "MB")
    say(1.0)


def pack(model, picture, out, about):
    """The file: what the model is, the program, the model. ABOUT.json: {"manifest": {...}, "server": {...}, "beside": [files of its licence]}."""
    import zstandard
    about = json.load(open(about, encoding="utf-8"))
    todo, own = [], json.load(open(os.path.join(model, "config.json"), encoding="utf-8")).get("tokenizer_dir") or ""
    for d, dirs, files in os.walk(model, followlinks=True):
        dirs.sort()
        r = os.path.relpath(d, model)
        todo.append(("model" if r == "." else "model/" + r, None))
        for f in sorted(files):
            if f in ("artifacts.json", "server.json") or f.endswith(".onnx"):   # the converter's own notes, with this computer's paths; and what only it needs
                continue
            if own and r == own and f not in OWN:
                continue
            todo.append(("model/" + (f if r == "." else r + "/" + f), os.path.join(d, f)))
        if own and r == own:
            todo += [(f"model/{r}/{os.path.basename(p)}", p) for p in about.get("beside") or ()]
    total, done, told = sum(os.path.getsize(p) for _, p in todo if p) or 1, 0, time.time()

    class Watched(io.RawIOBase):
        def __init__(self, path):
            self.f = open(path, "rb")

        def read(self, n=-1):
            nonlocal done, told
            b = self.f.read(n)
            done += len(b)
            if time.time() - told > 0.5:
                told = time.time()
                say(done / total)
            return b

        def close(self):
            self.f.close()

    class Hashed(io.RawIOBase):
        def __init__(self, path):
            self.f, self.h = open(path, "wb"), hashlib.sha256()

        def writable(self):
            return True

        def write(self, b):
            self.h.update(b)
            return self.f.write(b)
    h = Hashed(out + ".new")
    with zstandard.ZstdCompressor(level=3, threads=-1, write_checksum=True).stream_writer(h, closefd=False) as z, tarfile.open(fileobj=z, mode="w|", format=tarfile.PAX_FORMAT) as t:
        def info(name, size=0, folder=False):
            i = tarfile.TarInfo(name)
            i.size, i.type, i.mode, i.mtime = size, tarfile.DIRTYPE if folder else tarfile.REGTYPE, 0o755 if folder else 0o644, WHEN
            return i

        def data(name, b):
            t.addfile(info(name, len(b)), io.BytesIO(b))
        data("tiiny-model.json", json.dumps(about["manifest"], indent=1, ensure_ascii=False).encode())
        with open(picture, "rb") as f:
            t.addfile(info("image.tar.zst", os.path.getsize(picture)), f)
        for name, path in todo:
            if path is None:
                t.addfile(info(name, folder=True))
                if name == "model":
                    data("model/server.json", json.dumps(about["server"], indent=1, ensure_ascii=False).encode())
            else:
                f = Watched(path)
                t.addfile(info(name, os.path.getsize(path)), f)
                f.close()
    h.f.flush()
    os.fsync(h.f.fileno())
    h.f.close()
    os.replace(out + ".new", out)
    print(json.dumps({"bytes": os.path.getsize(out), "sha256": h.h.hexdigest()}))


def fill(model, out, rows):
    """Some fine-tunes know a few words more or less than the converter can count (it wants a multiple of 32). Their word lists
    are filled up with empty rows here; the rest of the model is only linked to. The program on the Tiiny never picks one."""
    rows = int(rows)
    os.makedirs(out, exist_ok=True)
    where = weight_map(model)
    lists = [k for k in where if k.endswith(("embed_tokens.weight", "lm_head.weight"))]
    head, at, take = {}, 0, []
    for k in lists:
        with open(os.path.join(model, where[k]), "rb") as f:
            size = int.from_bytes(f.read(8), "little")
            t = json.loads(f.read(size))[k]
        (n, *rest), (a, b) = t["shape"], t["data_offsets"]
        if n > rows:
            sys.exit(f"{k} has {n} rows, more than {rows}.")
        row = (b - a) // n
        head[k] = {"dtype": t["dtype"], "shape": [rows, *rest], "data_offsets": [at, at + rows * row]}
        at += rows * row
        take.append((where[k], 8 + size + a, b - a, (rows - n) * row))
        where[k] = FILLED
    h = json.dumps(head).encode()
    h += b" " * (-len(h) % 8)
    with open(os.path.join(out, FILLED), "wb") as o:
        o.write(len(h).to_bytes(8, "little") + h)
        for shard, start, length, more in take:
            with open(os.path.join(model, shard), "rb") as f:
                f.seek(start)
                while length:
                    b = f.read(min(1 << 24, length))
                    if not b:
                        sys.exit(f"{shard} is shorter than it says: it's damaged.")
                    o.write(b)
                    length -= len(b)
            o.write(bytes(more))
    c = json.load(open(os.path.join(model, "config.json"), encoding="utf-8"))
    for d in (c, c.get("text_config")):
        if isinstance(d, dict) and "vocab_size" in d:
            d["vocab_size"] = rows
    view(model, out, where, c)
    print("filled up:", ", ".join(lists), "to", rows, "rows")


def even(model, out):
    """The chip keeps what a model has read ("keys") in 8 bits, and 32 neighbouring numbers share one scale. Many models have a
    few keys that are many times larger than their neighbours, which then lose their precision; Qwen3-0.6B has some 40 times
    larger, where the other side ("queries") is zero, so they don't even do anything. An answer only depends on the products
    query x key. So the size is shared out evenly between the two, number by number: queries times s, keys divided by s. s is
    a power of two, so no digit is lost and it stays exactly the same model. On a real Tiiny, Qwen3-0.6B came out two to three
    times closer to the original (2026-12-23). Qwen3.5 and Gemma 4 have no such numbers and gain nothing, so models that see don't get this."""
    import torch
    from safetensors import safe_open
    from safetensors.torch import save_file
    c = json.load(open(os.path.join(model, "config.json"), encoding="utf-8"))
    t = c.get("text_config") or c
    heads, kv = t["num_attention_heads"], t.get("num_key_value_heads") or t["num_attention_heads"]
    where = weight_map(model)
    files, changed, most = {}, {}, 1.0

    def read(name):
        f = where[name]
        if f not in files:
            files[f] = safe_open(os.path.join(model, f), framework="pt")
        return files[f].get_tensor(name)
    for name in sorted(n for n in where if n.endswith(".self_attn.k_proj.weight") and "vision" not in n and "visual" not in n and "audio" not in n):
        at = name[:-len("k_proj.weight")]
        layer = at[:-len("self_attn.")]
        k, q, g = read(name), read(at + "q_proj.weight"), read(layer + "input_layernorm.weight").float()
        normed = at + "k_norm.weight" in where
        each = read(at + "k_norm.weight").numel() if normed else k.shape[0] // kv
        kh, qh = k.shape[0] // each, q.shape[0] // each
        # how large each number of a head typically gets: from the weights alone, as if every input was as lively as its scale says
        size = lambda w, n: (w.float() * g).pow(2).sum(1).reshape(n, each)   # noqa: E731
        ks, qs = size(k, kh), size(q, qh)
        if normed:   # a head's numbers are brought to one size first, then each gets its own scale, the same one in every head
            scale = lambda x, w: ((x / x.mean(1, keepdim=True)).mean(0) * read(at + w).float().pow(2))[None]   # noqa: E731
            ks, qs = scale(ks, "k_norm.weight"), scale(qs, "q_norm.weight")
        else:        # several query heads share the keys of one
            qs = qs.reshape(kh, qh // kh, each).mean(1)
        turned = turning(t, each)   # numbers that are turned into each other (positions) need the same s: pairs that are "turned" / 2 apart
        pair = lambda x: torch.cat([x[:, :turned].reshape(-1, 2, turned // 2).sum(1, keepdim=True).expand(-1, 2, -1).reshape(-1, turned), x[:, turned:]], 1)   # noqa: E731
        ks, qs = pair(ks), pair(qs)
        top = 1e-6 * (ks * qs).sqrt().amax(1, keepdim=True).clamp_min(1e-30)   # zeros: as small as can be, not infinite
        s = torch.exp2((0.25 * torch.log2((ks + top) / (qs + top))).round().clamp(-7, 7))
        most = max(most, float(s.max()), float(1 / s.min()))
        if normed:
            for n, x in (("k_norm.weight", 1 / s[0]), ("q_norm.weight", s[0])):
                w = read(at + n)
                changed[at + n] = (w.float() * x).to(w.dtype).contiguous()
        else:
            changed[name] = (k.float() / s.reshape(-1, 1)).to(k.dtype).contiguous()
            changed[at + "q_proj.weight"] = (q.float() * s.repeat_interleave(qh // kh, 0).reshape(-1, 1)).to(q.dtype).contiguous()
            for n, x in (("k_proj.bias", 1 / s.reshape(-1)), ("q_proj.bias", s.repeat_interleave(qh // kh, 0).reshape(-1))):
                if at + n in where:
                    w = read(at + n)
                    changed[at + n] = (w.float() * x).to(w.dtype).contiguous()
    os.makedirs(out, exist_ok=True)
    save_file(changed, os.path.join(out, EVENED))
    where.update({n: EVENED for n in changed})
    view(model, out, where, c)
    print(f"evened out: {len(changed)} lists of numbers, by up to {most:g}")


def turning(t, each):
    """How many of a head's numbers are turned by the position, from the front. Gemma turns pairs over the whole head."""
    r = t.get("rope_parameters") or t.get("rope_scaling") or {}
    return each if "gemma" in str(t.get("model_type")) else int(each * float(r.get("partial_rotary_factor") or t.get("partial_rotary_factor") or 1))


def weight_map(model):
    """Which file each list of numbers is in."""
    index = os.path.join(model, "model.safetensors.index.json")
    if os.path.exists(index):
        return json.load(open(index, encoding="utf-8"))["weight_map"]
    where = {}
    for s in sorted(f for f in os.listdir(model) if f.endswith(".safetensors")):
        with open(os.path.join(model, s), "rb") as f:
            where.update({k: s for k in json.loads(f.read(int.from_bytes(f.read(8), "little"))) if k != "__metadata__"})
    return where


def view(model, out, where, config):
    """The rest of a changed model: links to the original's files, with a list that says which numbers come from where. A file
    called model.safetensors gets another name: programs take that one without looking at the list."""
    other = lambda f: "unchanged.safetensors" if f == "model.safetensors" else f   # noqa: E731
    for f in os.listdir(model):
        if f not in ("config.json", "model.safetensors.index.json") and os.path.isfile(os.path.join(model, f)) and not os.path.lexists(os.path.join(out, other(f))):
            os.symlink(os.path.realpath(os.path.join(model, f)), os.path.join(out, other(f)))
    where = {n: other(f) for n, f in where.items()}
    json.dump({"metadata": {}, "weight_map": where}, open(os.path.join(out, "model.safetensors.index.json"), "w", encoding="utf-8"))
    json.dump(config, open(os.path.join(out, "config.json"), "w", encoding="utf-8"), indent=1)   # last: its presence says the view is whole


def look(model):
    """What only the model's own files know: does its chat template work with our program, and does it think?"""
    sys.path.insert(0, os.path.join(HERE, "server", "chat"))
    out = {"template": False, "thinking": {"supported": False}, "error": ""}
    try:
        from words import Words
        w = Words(model)
        out["vocab"] = w.tokenizer.get_vocab_size(with_added_tokens=True)
        out["template"] = w.template is not None
        if w.template:
            out["thinking"], out["tools"] = w.about_thinking(), w.begins is not None
            out["example"] = w.tokenizer.decode(w.prompt([{"role": "user", "content": "Hi"}]), skip_special_tokens=False)[-300:]
    except Exception as e:   # noqa: BLE001
        out["error"] = f"{type(e).__name__}: {e}"[:300]
    print(json.dumps(out, ensure_ascii=False))


if __name__ == "__main__":
    {"image": image, "pack": pack, "fill": fill, "even": even, "look": look}[sys.argv[1]](*sys.argv[2:])

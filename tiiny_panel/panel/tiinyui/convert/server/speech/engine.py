"""A converted Whisper on the Tiiny's NPU: the ear, which takes 30 seconds of sound at once, and the writing half as two graphs,
one that reads the first few tokens and one that writes a token at a time. What was heard stays on the NPU: the writing half
reads it where the ear put it, so nothing large goes back and forth."""
import json, os, time

import numpy as np
import tiiny_runtime

from ports import PortMap

HEARD = ("cross_key", "cross_value")
ENDING = "_graph.strip.hmm"


class Unsupported(Exception):
    """The package isn't one this server can run."""


class Graph:
    def __init__(self, root, path, weights, lent=()):
        """`lent`: which of its memories (by role) another graph lends it; they get no memory of their own."""
        folder, name = os.path.split(path)
        if not name.endswith(ENDING):
            raise Unsupported(f"Unknown kind of graph: {name}")
        self.map = PortMap.from_file(os.path.join(root, folder, "ports", name[:-len(ENDING)] + ".json"))
        if self.map.state_output_pairs:
            raise Unsupported("This model carries state this server doesn't know.")
        option = tiiny_runtime.Option(weights)
        option.set_dummy_tensors([n for role, n, _ in self.map.cache_ports if role in lent])
        self.m = tiiny_runtime.load(os.path.join(root, path), option=option)
        # Every layer has inputs of its own for the position. Those of the same kind get one memory between them, so that
        # a few writes do for each word instead of many.
        self.first = {}
        for name, copies in self.map.shared_input_map.items():
            kinds = {}
            for n in copies:
                kinds.setdefault(self.layout(n), []).append(n)
            for first, *others in kinds.values():
                for n in others:
                    self.m.set_dev_input(n, self.m.get_dev_input(first))
            self.first[name] = [k[0] for k in kinds.values()]
        # Fresh NPU memory still holds what the model before left there: start from zeros, or its remains can spoil the words.
        for n in [*self.map.scratch_ports, *(n for role, n, _ in self.map.cache_ports if role not in lent)]:
            self.m.zero_input(n)

    def memories(self, role):
        return [n for r, n, _ in self.map.cache_ports if r == role]

    def put(self, name, value):
        for n in self.first.get(name) or (self.map.resolve_input(name),):
            self.m.set_input(n, value)

    def layout(self, name, out=False):
        i = self.m.get_output_info(name) if out else self.m.get_input_info(name)
        return tuple(i.shape), str(i.dtype), i.mem_size, str(i.format)

    def lend(self, other, role):
        """Give `other` this graph's memory of this role, layer by layer."""
        mine, theirs = self.memories(role), other.memories(role)
        if len(mine) != len(theirs):
            raise Unsupported(f"The two writing graphs differ in {role}.")
        for a, b in zip(mine, theirs):
            other.m.set_dev_input(b, self.m.get_dev_input(a))


def tensor(path, name="weight"):
    """One tensor of a safetensors file, read from disk as it is needed."""
    with open(path, "rb") as f:
        size = int.from_bytes(f.read(8), "little")
        head = json.loads(f.read(size))[name]
    kinds = {"F16": np.float16, "F32": np.float32}
    if head["dtype"] not in kinds:
        raise Unsupported(f"The token embedding is stored as {head['dtype']}, which this server can't read.")
    return np.memmap(path, kinds[head["dtype"]], "r", 8 + size + head["data_offsets"][0], tuple(head["shape"]))


class Engine:
    def __init__(self, root):
        with open(os.path.join(root, "config.json"), encoding="utf-8") as f:
            c = self.config = json.load(f)
        if c.get("runtime_type") != "whisper_asr":
            raise Unsupported(f"This server runs Whisper models from tiiny-export, not {c.get('runtime_type') or 'this one'}.")
        self.weights = tiiny_runtime.WeightManager(0)
        for manifest in c["weight_manifests"].values():
            with tiiny_runtime.WeightPackage(os.path.join(root, manifest)) as package:
                package.install(self.weights)
        self.ear = Graph(root, c["encoder_model_path"], self.weights)
        self.reader = Graph(root, c["decoder_prefill_path"], self.weights, lent=HEARD)
        self.writer = Graph(root, c["decoder_decode_path"], self.weights, lent=("key", "value") + HEARD)
        for role in ("key", "value"):
            self.reader.lend(self.writer, role)
        for role in HEARD:
            for g in (self.reader, self.writer):
                for i, name in enumerate(g.memories(role)):
                    source = self.ear.map.resolve_output(f"{role}_{i}")
                    (*a, size, form), (*b, least, wanted) = self.ear.layout(source, out=True), g.layout(name)
                    if a != b or form != wanted or size < least:
                        raise Unsupported(f"What the ear writes ({a}, {size}, {form}) isn't what the writing half reads ({b}, {least}, {wanted}).")
                    g.m.set_dev_input(name, self.ear.m.get_dev_output(source))
        self.vectors = tensor(os.path.join(root, c["token_embedding_path"]))
        self.room = min(int(c["cache_length"]), int(c["max_target_positions"]))   # tokens at most, the first few included
        self.sound = self.ear.map.resolve_input("input_features")
        mask = np.zeros((1, 1, 1, int(c["encoder_positions"])), np.float16)
        mask[..., int(c["encoder_valid_positions"]):] = -65504.0   # the ear is a little wider than 30 seconds: never look there
        self.ear.put("attention_mask", mask)
        for g in (self.reader, self.writer):
            g.put("cross_mask", mask)
            shape, kind, _, _ = g.layout(g.map.resolve_input("hidden"))
            g.blank = np.zeros(shape, np.dtype(kind))
            g.out = g.map.physical_outputs[0]
        self.window = np.zeros(self.ear.layout(self.sound)[0], np.float16)
        self.spent = {"ear": 0.0, "put": 0.0, "npu": 0.0, "take": 0.0}   # seconds, for the log

    def hear(self, picture):
        """Listen to one window: its picture is (frequencies, frames)."""
        began = time.perf_counter()
        self.window[0, :, :picture.shape[1]] = picture
        self.ear.m.set_input(self.sound, self.window)
        self.ear.m.run()
        self.ear.m.sync()
        self.spent["ear"] += time.perf_counter() - began

    def _run(self, g, ids, past):
        a = time.perf_counter()
        g.blank[0, :len(ids)] = self.vectors[ids]
        g.blank[0, len(ids):] = 0
        g.put("hidden", g.blank)
        g.put("valid", np.array([past], np.int32))
        g.put("current", np.array([len(ids)], np.int32))
        b = time.perf_counter()
        g.m.run()
        g.m.sync()
        c = time.perf_counter()
        out = g.m.get_output(g.out).numpy()
        out = out.reshape(-1, out.shape[-1])[-1].astype(np.float32)
        for part, took in (("put", b - a), ("npu", c - b), ("take", time.perf_counter() - c)):
            self.spent[part] += took
        return out

    def read(self, ids, past):
        """Read a few tokens after `past` earlier ones; the scores for the token that follows."""
        if not past:   # a new window. The NPU looks at its memory in blocks: words of the one before would get into this one
            for role in ("key", "value"):
                for n in self.reader.memories(role):
                    self.reader.m.zero_input(n)
        return self._run(self.reader, ids, past)

    def write(self, token, past):
        """Take the token just chosen; the scores for the one after it."""
        return self._run(self.writer, [token], past)

    def close(self):
        for g in ("writer", "reader", "ear"):   # who borrowed goes first
            if getattr(self, g, None):
                getattr(self, g).m.close()
        self.weights.close()

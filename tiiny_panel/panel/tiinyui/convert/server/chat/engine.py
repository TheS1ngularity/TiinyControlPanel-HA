"""One converted language model on the Tiiny's NPU: a graph that reads up to 256 tokens at once, and one that writes a token
at a time. Both share the memory of what was read so far (the KV cache), which stays on the NPU between requests."""
import json, os

import numpy as np
import tiiny_runtime

from ports import PortMap

AXES = ("time_position_ids", "height_position_ids", "width_position_ids")
KNOWN = {"hidden", "valid", "current", *AXES, "linear_mask", "attention_mask", "per_layer_embeddings"}
NEVER = np.finfo(np.float16).min   # in a mask: don't look there


class Unsupported(Exception):
    """The package isn't one this server can run."""


class Net:
    """One compiled graph on the NPU, and what its inputs and results are called."""

    def __init__(self, root, graph, ports, weights, lent=False):
        self.map = PortMap.from_file(os.path.join(root, ports))
        option = tiiny_runtime.Option(weights)
        if lent:   # memory it gets from another graph, so none is set aside for it
            option.set_dummy_tensors([name for _, name, _ in self.map.cache_ports])
        self.m = tiiny_runtime.load(os.path.join(root, graph), option=option)
        self.ports = {n: self.map.shared_input_map.get(n) or (self.map.resolve_input(n),) for n in self.map.positional_inputs}
        self.shapes = {n: tuple(self.m.get_input_info(p[0]).shape) for n, p in self.ports.items()}
        self.dtypes = {n: np.dtype(str(self.m.get_input_info(p[0]).dtype)) for n, p in self.ports.items()}
        for name in self.map.scratch_ports:
            self.m.zero_input(name)

    def put(self, name, value):
        value = np.ascontiguousarray(value, self.dtypes[name])
        for port in self.ports[name]:
            self.m.set_input(port, value)

    def result(self, name):
        return self.m.get_output(self.map.output_map.get(name) or self.map.physical_outputs[0]).numpy()


class Graph(Net):
    """A graph that reads or writes: it takes tokens as vectors and keeps what they mean in the cache."""

    def __init__(self, root, graph, ports, weights, share=None):
        super().__init__(root, graph, ports, weights, lent=share is not None)
        odd = set(self.ports) - KNOWN
        if odd:
            raise Unsupported("This model wants to be told something this server doesn't know: " + ", ".join(sorted(odd)))
        # Some models carry state that moves: each run reads it in one place and writes it to another. Then the two swap.
        self.moving = self.map.state_output_pairs
        self.own = [(out, self.m.get_dev_output(out)) for _, out in self.moving]
        if share:
            share.lend(self)
        else:   # fresh NPU memory still holds what the model before left there: its remains can spoil the words
            self.forget()
        self.length = self.shapes["hidden"][1]

    def forget(self):
        for _, name, _ in self.map.cache_ports:
            self.m.zero_input(name)

    def trim(self, start, end):
        """Clear the memory from token `start` to `end` only; False if it isn't built for that. Its numbers share a scale in groups:
        the values of 64 tokens in a row, so what is left of old ones there would spoil the new ones beside them; and the keys
        within one token, where nothing old is looked at any more."""
        try:
            for _, name, spec in self.map.cache_ports:
                layout = self.map.cache_layouts.get(name) or spec
                shape, together = layout["shape"], layout.get("pack_axis")
                if together == 3:
                    continue
                if len(shape) != 4 or together not in (None, 2) or start % 64:
                    return False
                last = min(-(-end // 64) * 64, shape[2])
                for at in range(start, last, 1024):
                    self.m.set_input_slice(name, 2, at, np.zeros((*shape[:2], min(1024, last - at), shape[3]), layout["dtype"]))
        except Exception as e:   # noqa: BLE001: another kind of memory, or another runtime. Reading all anew always works
            print(f"This memory can't be cleared in part ({type(e).__name__}): everything is read anew.", flush=True)
            return False
        return True

    def lend(self, other):
        """The other graph goes on with the memory this one filled."""
        for out, buffer in other.own:
            other.m.set_dev_output(out, buffer)
        for mine, theirs in self.map.cache_bindings(other.map):
            other.m.set_dev_input(theirs, self.m.get_dev_input(mine))

    def run(self, vectors, past, more):
        """Read these tokens (their vectors) after `past` earlier ones; the scores for the token that follows."""
        n = len(vectors)
        x = np.zeros(self.shapes["hidden"], self.dtypes["hidden"])
        x[0, :n] = vectors
        for name, value in {"hidden": x, "valid": [past], "current": [n], **more}.items():
            self.put(name, value)
        self.m.run()
        self.m.sync()
        for name, out in self.moving:
            before, now = self.m.get_dev_input(name), self.m.get_dev_output(out)
            self.m.set_dev_input(name, now)
            self.m.set_dev_output(out, before)
        out = self.result("logits")
        return out.reshape(-1, out.shape[-1])[-1]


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
        self.root = root
        with open(os.path.join(root, "config.json"), encoding="utf-8") as f:
            c = self.config = json.load(f)
        missing = [k for k in ("prefill_path", "decode_path", "prefill_ports_path", "decode_ports_path", "embedding_path", "weight_manifests") if not c.get(k)]
        if missing:
            raise Unsupported("This isn't a language model from tiiny-export: its config.json has no " + ", ".join(missing) + ".")
        self.context = int(c["context_length"])
        self.weights = tiiny_runtime.WeightManager(0)
        for manifest in c["weight_manifests"].values():
            with tiiny_runtime.WeightPackage(os.path.join(root, manifest)) as package:
                package.install(self.weights)
        self.reader = Graph(root, c["prefill_path"], c["prefill_ports_path"], self.weights)
        self.writer = Graph(root, c["decode_path"], c["decode_ports_path"], self.weights, share=self.reader)
        if self.writer.length != 1:
            raise Unsupported("The writing graph doesn't take one token at a time.")
        self.vectors = tensor(os.path.join(root, c["embedding_path"]))
        self.second = tensor(os.path.join(root, c["per_layer_embedding_path"])) if c.get("per_layer_embedding_path") else None   # some models have a second vector for each token
        vision = c.get("vision") or {}
        self.blank = vision.get("pad_token_id", c.get("image_token_id"))   # the token that stands in a picture's place
        self.whole = bool(vision.get("bidirectional_attention"))           # every part of a picture looks at all of it
        self.carries = bool(self.reader.moving or self.writer.moving)      # state from token to token: there is no way back to an earlier one
        self.held = []       # what the KV cache holds now: tokens, and in a picture's place its name
        self.used = 0        # how far it was ever written since it was cleared
        self.reused = 0      # of the latest prompt: tokens that were still there
        self.next = 0        # where the next token stands (a picture takes less room than it has tokens)

    def clear(self):
        """Forget everything, also on the NPU. It looks at its memory in blocks: what an earlier conversation left behind the
        tokens in use would get into the next answer."""
        self.reader.forget()
        self.held, self.used = [], 0

    def places(self, n, pictures):
        """Where each token stands, for models that count in three directions: text goes on in all of them at once, a picture
        spreads over rows and columns. And where the text goes on after all that."""
        p, at, after = np.zeros((3, n), np.int32), 0, 0
        for x in pictures:
            p[:, at:x.at] = np.arange(after, after + x.at - at)
            after += x.at - at
            rows, columns = x.grid
            p[:, x.at:x.end] = after + np.stack([np.zeros(x.count, np.int32), np.repeat(np.arange(rows), columns), np.tile(np.arange(columns), rows)])
            after, at = after + max(rows, columns), x.end
        p[:, at:] = np.arange(after, after + n - at)
        return p, after + n - at

    def more(self, graph, past, tokens, places, pictures=()):
        """What some models want to be told besides the tokens themselves."""
        n, out = len(tokens), {}
        if AXES[0] in graph.ports:
            p = np.zeros((3, graph.length), np.int32)
            p[:, :n] = places
            out.update(zip(AXES, p))
        if "linear_mask" in graph.ports:
            out["linear_mask"] = (np.arange(graph.length) < n)[None]
        if "attention_mask" in graph.ports:   # some layers see the latest tokens only
            window = int(self.config["sliding_window"])
            rows = np.arange(past, past + graph.length)[:, None]
            columns = np.arange(graph.shapes["attention_mask"][-1])[None] + max(0, past - window + 1)
            seen = (columns <= rows) & (columns > rows - window)
            for x in pictures if self.whole else ():
                seen |= (rows >= x.at) & (rows < x.end) & (columns >= x.at) & (columns < x.end)
            out["attention_mask"] = np.where(seen, 0, NEVER)[None, None]
        if "per_layer_embeddings" in graph.ports:
            v = np.zeros(graph.shapes["per_layer_embeddings"], np.float16)
            v[0, :n] = self.second[tokens].reshape(n, *v.shape[2:])
            out["per_layer_embeddings"] = v
        return out

    def pieces(self, at, end, pictures):
        """What is read in one go: as much as the graph takes, but no cut through a picture that has to be seen as a whole."""
        while at < end:
            to = min(at + self.reader.length, end)
            if self.whole:
                to = next((x.at for x in pictures if at < x.at < to < x.end), to)
            yield at, to
            at = to

    def read(self, ids, gone=lambda: False, anew=False, pictures=()):
        """Read a prompt; the scores for the first token of the answer, or None when nobody waits for it any more."""
        size, same, names, tokens = self.reader.length, 0, list(ids), np.array(ids)
        for x in pictures:   # by its name: another picture in the same place isn't the same prompt
            names[x.at:x.end] = [x.name] * x.count
            tokens[x.at:x.end] = self.blank
        for a, b in zip(self.held, names):
            if a != b:
                break
            same += 1
        # What is still there needn't be read again, in whole pieces. But anything old behind it (an answer's thinking, say) would get
        # into the next answer: unless the first piece that is read covers it, it's cleared. A lot of it for a short beginning: all anew.
        start = 0 if anew or self.carries else min(same, len(ids) - 1) // size * size
        if self.whole:
            start = next((x.at for x in pictures if x.at < start < x.end), start)
        if start and self.used > next(self.pieces(start, len(ids), pictures))[1]:
            if self.used - start < 32 * start and self.reader.trim(start, self.used):
                self.used = start
            else:
                start = 0
        if self.used and not start:
            self.clear()
        self.reused = start
        self.held = self.held[:start]
        places, self.next = self.places(len(ids), pictures) if AXES[0] in self.reader.ports else (None, len(ids))
        scores = None
        for a, b in self.pieces(start, len(ids), pictures):
            if gone():
                return None
            x = np.array(self.vectors[tokens[a:b]])
            for p in pictures:
                low, high = max(a, p.at), min(b, p.end)
                if low < high:
                    x[low - a:high - a] = p.vectors[low - p.at:high - p.at]
            self.used = max(self.used, b)
            scores = self.reader.run(x, a, self.more(self.reader, a, tokens[a:b], None if places is None else places[:, a:b], pictures))
            self.held = self.held + names[a:b]
        if self.carries:
            self.reader.lend(self.writer)
        return scores

    def write(self, token):
        """Take the token just chosen; the scores for the one after it."""
        self.used = max(self.used, len(self.held) + 1)
        scores = self.writer.run(self.vectors[[token]], len(self.held), self.more(self.writer, len(self.held), [token], self.next))
        self.held.append(token)
        self.next += 1
        return scores

    def close(self):
        for thing in (getattr(self, "writer", None), getattr(self, "reader", None)):
            if thing:
                thing.m.close()
        self.weights.close()

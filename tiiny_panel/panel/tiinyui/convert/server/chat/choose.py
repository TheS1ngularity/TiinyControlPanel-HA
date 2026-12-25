"""Choosing the next token from the model's scores."""
import numpy as np

MANY = 2048   # the likeliest ones are looked at first; all of them only when these aren't enough


def sure(scores, token, most):
    """How likely the model found this token, and the `most` likeliest ones: (logarithm, [(token, logarithm), …])."""
    x = np.nan_to_num(np.asarray(scores, np.float32), nan=-1e9, posinf=1e9, neginf=-1e9)
    top = x.max()
    x = x - top - np.log(np.exp(x - top).sum())
    at = np.argpartition(x, -most)[-most:] if most else []
    return float(x[token]), [(int(i), float(x[i])) for i in sorted(at, key=lambda i: -x[i])]


class Chooser:
    def __init__(self, temperature=1.0, top_k=0, top_p=1.0, min_p=0.0, repetition=1.0, presence=0.0, frequency=0.0, seed=None):
        self.temperature, self.top_k, self.top_p, self.min_p = temperature, top_k, top_p, min_p
        self.repetition, self.presence, self.frequency = repetition, presence, frequency
        self.rng = np.random.default_rng(seed)
        self.counts = {}

    def saw(self, tokens):
        for t in tokens:
            self.counts[t] = self.counts.get(t, 0) + 1

    def __call__(self, scores):
        x = np.array(scores, np.float32)
        if not np.isfinite(x).any():
            raise RuntimeError("The NPU returned no usable numbers.")
        x[~np.isfinite(x)] = -1e9
        if self.counts and (self.repetition != 1.0 or self.presence or self.frequency):
            seen = np.fromiter(self.counts, np.int64, len(self.counts))
            times = np.fromiter(self.counts.values(), np.float32, len(self.counts))
            s = x[seen]
            s = np.where(s > 0, s / self.repetition, s * self.repetition)
            x[seen] = s - self.presence - self.frequency * times
        if self.temperature <= 0:
            return int(x.argmax())
        x /= self.temperature
        x -= x.max()
        limited = 0 < self.top_k < len(x)
        n = self.top_k if limited else MANY
        while True:
            at = np.argpartition(x, -n)[-n:] if n < len(x) else np.arange(len(x))
            at = at[np.argsort(-x[at], kind="stable")]
            p = np.exp(x[at])
            whole = p.sum() if limited else np.exp(x).sum()
            p /= whole
            sums = np.cumsum(p)
            if limited or n >= len(x) or (self.top_p < 1 and sums[-1] >= self.top_p):
                break
            if self.top_p >= 1 and self.min_p > 0 and p[-1] < self.min_p * p[0]:
                break
            n = len(x)
        keep = np.ones(len(p), bool)
        if self.top_p < 1:
            keep &= sums - p < self.top_p
        if self.min_p > 0:
            keep &= p >= self.min_p * p[0]
        keep[0] = True
        at, p = at[keep], p[keep]
        return int(at[min(np.searchsorted(np.cumsum(p), self.rng.random() * p.sum(), side="right"), len(at) - 1)])

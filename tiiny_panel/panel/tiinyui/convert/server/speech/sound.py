"""From an uploaded file to 16 kHz mono sound, and from there to the picture of frequencies Whisper listens to."""
import io, struct

import numpy as np

RATE = 16000
LONGEST = 6 * 3600   # seconds of a recording
RAW = {"linear16": np.int16, "s16le": np.int16, "pcm_s16le": np.int16, "pcm16": np.int16, "pcm": np.int16, "l16": np.int16, "f32le": np.float32, "pcm_f32le": np.float32}


class Unreadable(Exception):
    """There is no sound in this file that can be read."""


def possible(rate, samples=0):
    """A damaged file can say anything about itself: values that no recording has would fill the memory."""
    if not 4000 <= rate <= 384000:
        raise Unreadable(f"This file is damaged, or no recording: it says that it has {rate} values a second.")
    if samples > LONGEST * rate:
        raise Unreadable(f"This recording is longer than {LONGEST // 3600} hours. Cut it into parts.")


def mono(x, channels):
    if channels > 1:
        x = x[:len(x) // channels * channels].reshape(-1, channels).mean(axis=1, dtype=np.float32)
    return x.astype(np.float32, copy=False)


def wave(data):
    """The sound of a plain WAV file as (samples, rate), or None when it holds something this can't read itself."""
    at, form = 12, None
    while at + 8 <= len(data):
        tag, size, at = data[at:at + 4], int.from_bytes(data[at + 4:at + 8], "little"), at + 8
        if tag == b"fmt " and size >= 16 and at + 16 <= len(data):
            kind, channels, rate, _, _, bits = struct.unpack_from("<HHIIHH", data, at)
            if kind == 0xFFFE and size >= 26:
                kind = int.from_bytes(data[at + 24:at + 26], "little")
            form = kind, channels, rate, bits
        elif tag == b"data":
            if not form or form[0] not in (1, 3) or not form[1] or not form[2]:
                return None
            kind, channels, rate, bits = form
            end = len(data) if size in (0, 0xFFFFFFFF) or at + size > len(data) else at + size   # a recorder that was cut off, or never knew
            possible(rate, (end - at) // max(1, bits // 8) // channels)
            b = data[at:at + (end - at) // max(1, bits // 8) * max(1, bits // 8)]
            if kind == 3 and bits in (32, 64):
                x = np.nan_to_num(np.frombuffer(b, "<f4" if bits == 32 else "<f8").astype(np.float32))
            elif kind == 1 and bits == 16:
                x = np.frombuffer(b, "<i2").astype(np.float32) / 32768
            elif kind == 1 and bits == 8:
                x = (np.frombuffer(b, np.uint8).astype(np.float32) - 128) / 128
            elif kind == 1 and bits == 32:
                x = np.frombuffer(b, "<i4").astype(np.float32) / 2147483648
            elif kind == 1 and bits == 24:
                t = np.frombuffer(b, np.uint8).reshape(-1, 3).astype(np.int32)
                x = ((t[:, 0] << 8 | t[:, 1] << 16 | t[:, 2] << 24) >> 8).astype(np.float32) / 8388608
            else:
                return None
            return mono(x, channels), rate
        at += size + (size & 1)
    return None


def resample(x, rate):
    possible(rate, len(x))
    if rate == RATE or not len(x):
        return x
    import av
    r, out = av.AudioResampler(format="flt", layout="mono", rate=RATE), []
    for i in range(0, len(x), 1 << 16):
        f = av.AudioFrame.from_ndarray(np.ascontiguousarray(x[None, i:i + (1 << 16)]), format="flt", layout="mono")
        f.sample_rate = rate
        out += [o.to_ndarray()[0] for o in r.resample(f)]
    return np.concatenate(out + [o.to_ndarray()[0] for o in r.resample(None)] or [np.zeros(0, np.float32)])


def anything(data):
    """MP3, M4A, Ogg, WebM, FLAC, a video's sound …: whatever FFmpeg reads."""
    import av
    new = lambda: av.AudioResampler(format="flt", layout="mono", rate=RATE)   # noqa: E731
    try:
        with av.open(io.BytesIO(data)) as c:
            if not c.streams.audio:
                raise Unreadable("There is no sound in this file.")
            packets, r, out, long, broken, p = c.demux(audio=0), new(), [], 0, None, True
            while p is not None:
                try:
                    p = next(packets, None)
                    frames = p.decode() if p is not None else [None]   # None: what the resampler still holds
                except av.error.InvalidDataError as e:   # one damaged place: go on behind it, as FFmpeg does
                    broken = e
                    continue
                for f in frames:
                    if f is not None:
                        possible(f.sample_rate)
                    try:
                        got = r.resample(f)
                    except ValueError:   # from here on it has another rate, or other channels. (Emptying the old one first crashes FFmpeg.)
                        r = new()
                        got = r.resample(f)
                    out += [o.to_ndarray()[0] for o in got]
                    long += sum(o.samples for o in got)
                    possible(RATE, long)
            if broken and not out:
                raise broken
            return np.concatenate(out or [np.zeros(0, np.float32)])
    except av.error.FFmpegError as e:
        raise Unreadable(f"This isn't a sound file that can be read ({e.strerror or type(e).__name__}).")


def read(data, name="", kind="", encoding=None, rate=None, channels=None):
    """An uploaded recording as 16 kHz mono sound."""
    encoding = (encoding or "").lower()
    looks_raw = name.lower().endswith((".pcm", ".raw")) or kind.split(";")[0].strip().lower() in ("audio/pcm", "audio/raw", "audio/l16")
    if data[:4] == b"RIFF" and data[8:12] == b"WAVE":
        got = wave(data)
        return resample(*got) if got else anything(data)
    if encoding or looks_raw:
        if encoding and encoding not in RAW:
            raise Unreadable(f"encoding can be linear16 (or leave it out for a normal sound file), not {encoding}.")
        t = np.dtype(RAW.get(encoding or "linear16")).newbyteorder("<")
        x = np.frombuffer(data[:len(data) // t.itemsize * t.itemsize], t)
        return resample(mono(x.astype(np.float32) / 32768 if t.kind == "i" else x, channels or 1), rate or RATE)
    return anything(data)


class Picture:
    """Whisper's picture of 30 seconds of sound: how strong each of 80 or 128 frequency bands is, every hundredth of a second."""

    def __init__(self, c):
        self.size, self.hop, self.frames = int(c["n_fft"]), int(c["hop_length"]), int(c["mel_frames"])
        self.samples, bands = self.frames * self.hop, int(c["num_mel_bins"])
        self.curve = (0.5 - 0.5 * np.cos(2 * np.pi * np.arange(self.size) / self.size)).astype(np.float32)
        # Slaney's scale: even steps up to 1000 Hz, then even steps of pitch; each band is a triangle of the same area
        step, start = np.log(6.4) / 27, 15.0
        up = lambda hz: np.where(hz >= 1000, start + np.log(np.maximum(hz, 1000) / 1000) / step, hz * 3 / 200)   # noqa: E731
        down = lambda m: np.where(m >= start, 1000 * np.exp(step * (m - start)), m * 200 / 3)   # noqa: E731
        edges = down(np.linspace(up(np.float64(c["mel_fmin"])), up(np.float64(c["mel_fmax"])), bands + 2))
        lines, wide = np.linspace(0, RATE / 2, self.size // 2 + 1), np.diff(edges)
        slopes = edges[:, None] - lines[None]
        self.bands = (np.maximum(0, np.minimum(-slopes[:-2] / wide[:-1, None], slopes[2:] / wide[1:, None])) * (2 / (edges[2:] - edges[:-2]))[:, None]).astype(np.float32)

    def __call__(self, x):
        x = np.pad(x[:self.samples], (0, max(0, self.samples - len(x))))
        x = np.pad(x, self.size // 2, mode="reflect")
        pieces = np.lib.stride_tricks.sliding_window_view(x, self.size)[::self.hop][:self.frames]
        strength = np.abs(np.fft.rfft(pieces * self.curve, axis=1).astype(np.complex64)) ** 2
        p = np.log10(np.maximum(self.bands @ strength.T, 1e-10))
        return (np.maximum(p, p.max() - 8) + 4) / 4

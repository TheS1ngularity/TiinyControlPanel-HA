"""Keeps the API key out of what the panel passes on from your Tiiny.

The page can ask the Tiiny for things through the panel (/api/dev), which adds the API key to the request. Some answers
have the key in them: TiinyOS 0.1.60 repeated it in its Tailscale status. Without this, a device with limited access could
have read it there, or in a file the panel saved from such an answer. So it's taken out of every answer on its way to
the page or into a file, whoever asks; the page only ever gets the key through Reveal.
"""

from __future__ import annotations

import json
import posixpath
import re
import urllib.parse

HIDDEN = "[API key hidden]"
SHORTEST = 8   # a shorter "key" isn't one, and would turn up in ordinary text
# What a device with limited access can't ask your Tiiny for, on top of LAN_FORBIDDEN: the account (its password, e-mail
# and keys), and Tailscale. The page doesn't ask for the account this way at all; Tailscale has routes of its own.
LIMITED_SERVICES = ("auth",)
LIMITED_PATHS = ("tailscale", "import/uploads", "import/local")   # the last two add a model file, with a program of its own


def in_text(text: str, *words) -> str:
    """A text without these words; each is a key, or a (word, what to put there) pair."""
    for w in words:
        word, instead = w if isinstance(w, tuple) else (w, HIDDEN)
        if word and len(word) >= SHORTEST and text:
            text = text.replace(json.dumps(word)[1:-1], instead).replace(word, instead)
    return text


class InPieces:
    """Takes the key out of a file that arrives in pieces, putting as many stars there, so that the file keeps its size."""

    def __init__(self, key: str):
        self.key = key.encode() if key and len(key) >= SHORTEST else b""
        self.held = b""

    def feed(self, piece: bytes) -> bytes:
        if not self.key:
            return piece
        data = (self.held + piece).replace(self.key, b"*" * len(self.key))
        keep = len(self.key) - 1   # this could be the beginning of a key: it waits for the next piece
        self.held = data[-keep:]
        return data[:-keep]

    def rest(self) -> bytes:
        out, self.held = self.held, b""
        return out


def refused(service: str, path: str) -> bool:
    """Is this something a device with limited access can't ask for? The path counts the way a web server reads it, so
    writing it as %74ailscale doesn't help."""
    p = path.split("?", 1)[0]
    for _ in range(5):
        plain = urllib.parse.unquote(p)
        if plain == p:
            break
        p = plain
    p = re.sub(r"[^a-z0-9/]", "", posixpath.normpath(re.sub(r"/+", "/", p)).lower())
    return service in LIMITED_SERVICES or any(word in p for word in LIMITED_PATHS)

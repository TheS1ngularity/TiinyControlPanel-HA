"""Fetching files in pieces, several at once. What has arrived stays: a download that was stopped, or broke off, goes on
where it was. A file only gets its name once its checksum is right."""

from __future__ import annotations

import errno
import hashlib
import http.client
import os
import ssl
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

PIECE = 16 << 20          # bytes asked for at a time
READ = 1 << 19
WAIT = 30                 # seconds without a byte: that connection is dead
TRIES = 7                 # for one piece, with longer and longer pauses (about two minutes in all)
GOOD_FOR = 40 * 60        # Hugging Face sends large files from an address that works for an hour
AGENT = "python-urllib"      # nothing about you or this panel


class FetchError(Exception):
    """A file couldn't be fetched. kind: offline | refused | missing | busy | broken | disk; status: what the server answered."""

    def __init__(self, kind: str, message: str, status: int = None, code: str = ""):
        super().__init__(message)
        self.kind, self.status, self.code = kind, status, code


class _Redirects(urllib.request.HTTPRedirectHandler):
    """A key for one host is never sent on to another one, and nobody leads us from https to http."""

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        old, new = urllib.parse.urlsplit(req.full_url), urllib.parse.urlsplit(newurl)
        if old.scheme == "https" and new.scheme != "https":
            raise urllib.error.HTTPError(newurl, code, "led to an address without encryption", headers, fp)
        if code == 308:   # older Pythons don't know it
            code = 307
        r = super().redirect_request(req, fp, code, msg, headers, newurl)
        if r is not None and (old.hostname, old.port) != (new.hostname, new.port):
            for store in (r.headers, r.unredirected_hdrs):
                for k in [k for k in store if k.lower() == "authorization"]:
                    del store[k]
        return r

    http_error_308 = urllib.request.HTTPRedirectHandler.http_error_302


_OPENER = urllib.request.build_opener(_Redirects)


def open_url(url: str, *, token: str = "", headers: dict = None, timeout: float = WAIT, method: str = "GET", data: bytes = None):
    """The answer to a request, or FetchError in words a person understands. `token` only goes to the host of `url`."""
    h = {"User-Agent": AGENT, "Accept-Encoding": "identity", **(headers or {})}
    if token:
        h["Authorization"] = "Bearer " + token
    host = urllib.parse.urlsplit(url).hostname or url
    try:
        return _OPENER.open(urllib.request.Request(url, headers=h, method=method, data=data), timeout=timeout)
    except urllib.error.HTTPError as e:
        code = (e.headers.get("X-Error-Code") or "") if e.headers else ""
        e.close()
        where = urllib.parse.urlsplit(e.url or url).hostname or host
        kind = "missing" if e.code in (404, 410) else "refused" if e.code in (401, 403, 407, 451) else "busy"
        words = {"missing": f"{where} doesn't have this file.", "refused": f"{where} refused to give this file.",
                 "busy": f"{where} is having trouble or asks for a pause (it answered {e.code})."}[kind]
        err = FetchError(kind, words, e.code, code)
        err.pause = _pause(e.headers)
        err.host = where
        raise err
    except (urllib.error.URLError, OSError, http.client.HTTPException) as e:
        why = getattr(e, "reason", None) or e
        if isinstance(why, ssl.SSLCertVerificationError):
            raise FetchError("offline", f"The encrypted connection to {host} can't be trusted ({why.verify_message}). Is this computer's clock right?")
        raise FetchError("offline", f"Couldn't reach {host} from this computer ({_short(why)}).")


def _short(why) -> str:
    text = "no answer in time" if isinstance(why, TimeoutError) or "timed out" in str(why) else str(getattr(why, "strerror", None) or why)
    return "its name isn't known: is this computer online?" if isinstance(why, OSError) and "getaddrinfo" in repr(type(why)).lower() or "Name or service not known" in text \
        or "name resolution" in text else text[:160]


def _pause(headers) -> float:
    try:
        return max(0.0, min(60.0, float(headers.get("Retry-After") or 0)))
    except (TypeError, ValueError, AttributeError):
        return 0.0


def checksum(path, how: str = "sha256", size: int = None, check=lambda: None) -> str:
    """The checksum of a file; how "git": the one Git (and so Hugging Face) keeps for small files."""
    h = hashlib.sha1(b"blob %d\0" % (os.path.getsize(path) if size is None else size)) if how == "git" else hashlib.sha256()
    with open(path, "rb") as f:
        while True:
            check()
            b = f.read(1 << 22)
            if not b:
                return h.hexdigest()
            h.update(b)


def right(f: dict, path, check=lambda: None) -> bool:
    """Is what lies at `path` the file that was asked for?"""
    if f.get("size") is not None and os.path.getsize(path) != f["size"]:
        return False
    for how in ("sha256", "git"):
        if f.get(how):
            return checksum(path, how, check=check) == f[how]
    return True


class Fetch:
    """files: [{"url", "path", "size", "sha256" or "git"}], all fetched, or an exception."""

    def __init__(self, files: list, *, token: str = "", check=lambda: None, tell=lambda done, total: None, streams: int = 8, opener=None):
        self.files, self.token, self.check, self.tell, self.streams = files, token, check, tell, streams
        self.open = opener or open_url
        self.total = sum(f["size"] or 0 for f in files)
        self.done, self.lock, self.over, self.error = 0, threading.Lock(), threading.Event(), None
        self.queue, self.at, self.left = [], {}, {}

    # ---- which pieces are still missing
    def _plan(self):
        for i, f in enumerate(self.files):
            path = Path(f["path"])
            if path.exists() and (f["size"] is None or path.stat().st_size == f["size"]):
                self.done += f["size"] or 0
                continue
            path.parent.mkdir(parents=True, exist_ok=True)
            size = f["size"]
            if not size or size <= PIECE:
                self.queue.append((i, 0, None))
                self.left[i] = 1
                continue
            part, notes = self._part(f), self._notes(f)
            have = set()
            if part.exists() and part.stat().st_size == size and notes.exists():
                have = {int(x) for x in notes.read_text().split() if x.isdigit()}
            else:
                notes.unlink() if notes.exists() else None
                with open(part, "wb") as o:
                    o.truncate(size)
            pieces = [(i, a, min(a + PIECE, size) - 1) for a in range(0, size, PIECE)]
            self.done += sum(b - a + 1 for _, a, b in pieces if a in have)
            want = [p for p in pieces if p[1] not in have]
            self.left[i] = len(want)
            self.queue += want or [(i, size, size)]   # nothing missing: only its checksum is left to look at
            if not want:
                self.left[i] = 1

    _part = staticmethod(lambda f: Path(str(f["path"]) + ".part"))
    _notes = staticmethod(lambda f: Path(str(f["path"]) + ".pieces"))

    def _count(self, n):
        with self.lock:
            self.done += n

    def _stop(self):
        """For the workers: somebody pressed Stop, or another piece failed for good."""
        if self.over.is_set():
            raise _Over

    # ---- one piece
    def _ask(self, i, a, b):
        """The answer for one piece: from the address Hugging Face led us to before, as long as that is good."""
        f = self.files[i]
        h = {} if b is None else {"Range": f"bytes={a}-{b}"}
        led = self.at.get(i)
        if led and time.time() - led[1] < GOOD_FOR:
            try:
                return self.open(led[0], headers=h)
            except FetchError as e:
                if e.kind not in ("refused", "missing"):
                    raise
                self.at.pop(i, None)
        r = self.open(f["url"], token=self.token, headers=h)
        if r.geturl() != f["url"]:
            self.at[i] = (r.geturl(), time.time())
        return r

    def _piece(self, i, a, b):
        f = self.files[i]
        part = self._part(f)
        got, tries = 0, 0
        while True:
            self._stop()
            try:
                with self._ask(i, a if b is None else a + got, b) as r:
                    whole = b is None or r.status == 200   # not every server gives pieces: then take it all from here
                    told = r.headers.get("Content-Length") or ""
                    if b is not None and whole and a + got:
                        raise FetchError("broken", "This server doesn't send files in pieces.")
                    with open(part, "wb" if b is None else "r+b") as o:
                        if b is None:
                            self._count(-got)
                            got = 0
                        else:
                            o.seek(a + got)
                        want = None if b is None else b - a + 1
                        while want is None or got < want:
                            self._stop()
                            x = r.read(READ if want is None else min(READ, want - got))
                            if not x:
                                break
                            o.write(x)
                            got += len(x)
                            self._count(len(x))
                if got != (want or f["size"] or (int(told) if told.isdigit() else got)):
                    raise FetchError("offline", "The connection broke off.")
                return
            except FetchError as e:
                err = e
            except OSError as e:
                if e.errno in (errno.ENOSPC, errno.EDQUOT, errno.EFBIG):
                    raise FetchError("disk", "This computer's disk is full.")
                err = FetchError("offline", f"The connection to {urllib.parse.urlsplit(f['url']).hostname} broke off ({_short(e)}).")
            except http.client.HTTPException:
                err = FetchError("offline", "The connection broke off.")
            tries += 1
            here = getattr(err, "host", None) in (None, urllib.parse.urlsplit(f["url"]).hostname)   # or the place it led us to?
            if err.kind == "broken" or (here and err.kind in ("refused", "missing")) or tries >= TRIES:
                self._count(-got)
                raise err
            self.over.wait(max(getattr(err, "pause", 0), min(40, 1.5 ** tries)))

    def _finish(self, i, again):
        """All pieces of a file are there: is it the right one?"""
        f = self.files[i]
        part, notes = self._part(f), self._notes(f)
        if right(f, part, self._stop):
            os.replace(part, f["path"])
            notes.unlink() if notes.exists() else None
            return
        part.unlink()
        notes.unlink() if notes.exists() else None
        self._count(-(f["size"] or 0))
        if again:
            raise FetchError("broken", f"{Path(f['path']).name} arrived damaged twice: its checksum is wrong.")
        size = f["size"]
        if size and size > PIECE:
            with open(part, "wb") as o:
                o.truncate(size)
        with self.lock:
            f["again"] = True
            pieces = [(i, a, min(a + PIECE, size) - 1) for a in range(0, size, PIECE)] if size and size > PIECE else [(i, 0, None)]
            self.left[i] = len(pieces)
            self.queue += pieces

    def _work(self):
        while not self.over.is_set():
            with self.lock:
                if not self.queue:
                    if not self.left:
                        return
                    job = None
                else:
                    job = self.queue.pop(0)
            if job is None:   # others are still at it, and one of their files may have to come again
                self.over.wait(0.2)
                continue
            i, a, b = job
            try:
                if b is None or a <= (b or 0) and a < (self.files[i]["size"] or 1):
                    self._piece(i, a, b)
                with self.lock:
                    if b is not None and a < self.files[i]["size"]:
                        with open(self._notes(self.files[i]), "a", encoding="ascii") as n:
                            n.write(f"{a}\n")
                    self.left[i] -= 1
                    last = self.left[i] == 0
                if last:
                    self._finish(i, self.files[i].get("again"))
                    with self.lock:
                        if self.left.get(i) == 0:
                            del self.left[i]
            except _Over:
                return
            except OSError as e:
                full = e.errno in (errno.ENOSPC, errno.EDQUOT)
                self._fail(FetchError("disk", "This computer's disk is full." if full else f"Couldn't write to this computer's disk ({_short(e)})."))
            except FetchError as e:
                self._fail(e)
            except Exception as e:   # noqa: BLE001
                self._fail(e)

    def _fail(self, e):
        with self.lock:
            self.error = self.error or e
        self.over.set()

    def run(self):
        self._plan()
        self.tell(self.done, self.total)
        workers = [threading.Thread(target=self._work, daemon=True, name=f"fetch-{n}") for n in range(min(self.streams, max(1, len(self.queue))))]
        for w in workers:
            w.start()
        try:
            while any(w.is_alive() for w in workers):
                self.check()
                self.tell(self.done, self.total)
                for w in workers:
                    w.join(0.25 / len(workers))
        finally:
            self.over.set()
            until = time.time() + 3
            for w in workers:
                w.join(max(0, until - time.time()))
        if self.error:
            raise self.error
        self.tell(self.total, self.total)


class _Over(Exception):
    pass


def fetch(files: list, **how) -> None:
    Fetch(files, **how).run()

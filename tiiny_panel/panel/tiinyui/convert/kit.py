"""Tiiny's converter on this computer: a private Python with the packages it needs, Tiiny's compiler, and the C++ library
that compiler wants. Everything in parts.json, with fixed versions and checksums, goes into one folder of the panel's own
data; nothing is installed in the system, and one button takes it all away again.

The converter is Tiiny's (github.com/Tiiny-AI/tiiny-export); its compiler is proprietary and always comes straight from
Tiiny's own package on PyPI."""

from __future__ import annotations

import contextlib
import json
import os
import platform
import re
import shutil
import subprocess
import sys
import tarfile
import tempfile
import threading
import time
from pathlib import Path

from ..common import BadRequest, atomic_write, data_dir, new_id
from ..jobs import Cancelled
from . import fetch

HERE = Path(__file__).resolve().parent
NEEDS_GLIBC = (2, 39)          # what Tiiny's compiler is built for
SIZE_ON_DISK = 2_310_000_000   # the finished converter, measured
ROOM = 600_000_000             # and this much should stay free
KIT_NAMES = r"python|bin|src|sysroot|cache|home|try|\.?installed\.json.*"   # what lies in the converter's folder, and in the one with its parts
PART_NAMES = r".+\.(whl|conda|tar\.gz)(\.part|\.pieces)?"


def parts() -> dict:
    return json.loads((HERE / "parts.json").read_text(encoding="utf-8"))


def base_dir() -> Path:
    d = data_dir() / "convert"
    try:
        d.mkdir(exist_ok=True)
    except OSError as e:
        raise BadRequest(f"The panel can't use its folder for converting, {d}: " + (f"it's a link to {os.readlink(d)}, which isn't there." if d.is_symlink() else f"{e.strerror or e}."))
    return d


def arch() -> str:
    m = platform.machine().lower()
    return {"amd64": "x86_64", "arm64": "aarch64"}.get(m, m)


def glibc():
    """(2, 41), or None where the C library is another one (Alpine) or can't be asked (macOS)."""
    try:
        m = re.fullmatch(r"glibc (\d+)\.(\d+).*", os.confstr("CS_GNU_LIBC_VERSION") or "")
    except (AttributeError, OSError, ValueError):
        return None
    return (int(m[1]), int(m[2])) if m else None


def os_name() -> str:
    try:
        for line in Path("/etc/os-release").read_text(encoding="utf-8", errors="replace").splitlines():
            if line.startswith("PRETTY_NAME="):
                return line.split("=", 1)[1].strip().strip('"')[:80]
    except OSError:
        pass
    return "this system"


def cant() -> str:
    """Why models can't be converted on this computer, or "" when they can."""
    if sys.platform == "darwin":
        return "Converting needs a computer with Linux for now; the panel runs on a Mac here."
    if not sys.platform.startswith("linux"):
        return "Converting needs a computer with Linux."
    if arch() not in ("x86_64", "aarch64"):
        return f"Tiiny's converter doesn't exist for this computer's processor ({platform.machine() or 'unknown'})."
    have = glibc()
    if have is None:
        return f"Tiiny's converter needs a Linux with the GNU C library, and {os_name()} uses another one."
    if have < NEEDS_GLIBC:
        return (f"Tiiny's converter needs a newer Linux than {os_name()}: one with glibc {NEEDS_GLIBC[0]}.{NEEDS_GLIBC[1]} or newer "
                f"(this one has {have[0]}.{have[1]}), such as Ubuntu 24.04, Debian 13 or Fedora 40.")
    d = data_dir()
    for p in (d, d / "convert", d / "convert" / "work", *(d / "convert").glob("converter-*")):   # each may be a link to a bigger disk
        try:
            at = p.resolve()
            if re.search(r"\s", str(at)):   # its compiler splits its options at spaces, and follows every link first (seen 2026-12-23)
                return f"Tiiny's converter can't work in a folder with a space in its name, and the panel's data is in “{at}”."
            if at.exists() and os.statvfs(at).f_flag & os.ST_NOEXEC:
                return f"Programs can't run from the panel's data folder ({at}): it's mounted with “noexec”."
        except (OSError, RuntimeError, AttributeError):
            pass
    return ""


class Kit:
    """The installed converter. Only one thing at a time happens to it."""

    def __init__(self, base: Path = None):
        self.lock = threading.Lock()
        self._base = base
        self._size = (None, 0)

    @property
    def base(self) -> Path:
        return self._base or base_dir()

    @property
    def dir(self) -> Path:
        """Where this version of the converter lives. It writes its own path into its files, so it is set up right here."""
        return self.base / f"converter-{parts()['kit']}"

    @property
    def python(self) -> Path:
        return self.dir / "python" / "bin" / "python3"

    def note(self, folder: Path = None) -> dict:
        """What the last step of an installation left behind; {} while there is no complete one."""
        folder = folder or self.dir
        try:
            n = json.loads((folder / "installed.json").read_text(encoding="utf-8"))
            return n if n.get("arch") == arch() and n.get("at") == str(folder) and (folder / "python/bin/python3").exists() else {}
        except (OSError, ValueError, AttributeError):
            return {}

    def ready(self) -> bool:
        return bool(self.note())

    def folders(self) -> list:
        """Every version that is or was here, whole or not."""
        return sorted(d for d in self.base.glob("converter-*") if d.is_dir())

    def status(self) -> dict:
        """For the page: can this computer convert, is the converter here, and what would installing it take?"""
        why = cant()
        p = parts()
        out = {"able": not why, "why": why, "ready": False, "old": False, "converter": p["converter"]["version"], "kit": p["kit"], "arch": arch(),
               "tried_here": arch() == "x86_64", "os": os_name() if not why else ""}
        if why:
            return out
        todo = p[arch()]
        out["download"] = sum(x["size"] for x in todo)
        out["disk"] = SIZE_ON_DISK
        n = self.note()
        out["ready"] = bool(n)
        out["old"] = not n and any(self.note(d) for d in self.folders())   # an older one is here: the panel was updated since
        out["left"] = 0 if n or out["old"] else sum(size_of(d) for d in [*self.folders(), self.base / "parts"])   # of one that wasn't finished
        if out["ready"]:
            out["installed"] = {"when": n.get("when"), "converter": n.get("converter"), "bytes": n.get("bytes")}
        return out

    def takes(self) -> int:
        """Bytes an installation needs on the disk for a while."""
        return sum(x.get("size") or 0 for x in parts().get(arch(), [])) + SIZE_ON_DISK

    @property
    def arch(self) -> str:
        return arch()

    # ---- installing
    def install(self, job, tell=None):
        """Fetch, unpack, set up, and see that it works. What was fetched stays until the end, so a second try is quick."""
        why = cant()
        if why:
            raise BadRequest(why)
        if not self.lock.acquire(blocking=False):
            raise BadRequest("The converter is being installed already.")
        try:
            self._install(job, tell or (lambda part, share, more="": job.update(message=part, progress=share)))
        finally:
            self.lock.release()

    def _install(self, job, tell):
        p = parts()
        todo = p[arch()]
        store, new = self.base / "parts", self.dir
        size = sum(x["size"] for x in todo)
        free = shutil.disk_usage(self.base).free
        missing = sum(x["size"] for x in todo if not (store / x["file"]).exists())
        if free < missing + SIZE_ON_DISK + ROOM:
            raise BadRequest(f"This computer's disk is too full: the converter needs {gb(missing + SIZE_ON_DISK + ROOM)} of free space, and there are {gb(free)}.")
        began = time.time()
        job.update(log=f"Fetching {len(todo)} parts, {size / 1e6:.0f} MB, with fixed versions and checksums")
        files = [{"url": x["url"], "path": str(store / x["file"]), "size": None if x["how"] == "source" else x["size"], "sha256": x.get("sha256")} for x in todo]
        rate = Rate(began)
        fetch.fetch(files, check=job.check, tell=lambda done, total: tell("Downloading the converter", 0.72 * done / size, rate(done, size)))
        job.check()
        take_away(new, KIT_NAMES, strict=True)
        new.mkdir(exist_ok=True)
        try:
            tell("Unpacking", 0.73)
            py = next(x for x in todo if x["how"] == "python")
            with tarfile.open(store / py["file"]) as t:
                unpack(t, new, job.check)
            job.check()
            tell("Installing", 0.77)
            self._inside(job, new, "setup", str(store), str(HERE / "parts.json"), arch(), tell=lambda share, what: tell(what, 0.77 + 0.22 * share))
            note = {"kit": p["kit"], "converter": p["converter"]["version"], "commit": p["converter"]["commit"], "arch": arch(), "at": str(new), "when": time.time(), "bytes": size_of(new)}
            atomic_write(new / "installed.json", json.dumps(note, indent=1))
        except BaseException:
            take_away(new, KIT_NAMES)
            for x in todo:
                if x["how"] == "source":   # the one part whose size nobody knows beforehand: should it be to blame, it comes anew
                    (store / x["file"]).unlink(missing_ok=True)
            raise
        for d in self.folders():
            if d != new:
                take_away(d, KIT_NAMES)
        take_away(store, PART_NAMES)
        job.update(log=f"The converter is installed: {note['bytes'] / 1e6:.0f} MB, after {time.time() - began:.0f} s")
        tell("Installed", 1.0)

    def _inside(self, job, root: Path, *args, tell):
        """Run a part of the setup with the converter's own Python. "mind" ends it when this panel goes away: it holds the other
        end of stdin."""
        mark, inside = new_id("k"), [str(root / "python/bin/python3"), "-I", "-B", str(HERE / "inside.py")]
        run = subprocess.Popen([*inside, "mind", *inside, args[0], str(root), *args[1:]], stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                               env=clean_env(root, **{MARK: mark}), start_new_session=True, cwd=str(root))
        last = []
        try:
            watch = threading.Thread(target=_stop_when, args=(job, run, mark), daemon=True)
            watch.start()
            for raw in run.stdout:
                line = raw.decode("utf-8", "replace").rstrip()
                m = re.fullmatch(r"@(\d\.\d+) (.*)", line)
                if m:
                    tell(float(m[1]), m[2])
                elif line:
                    last = (last + [line])[-12:]
                    job.update(log=line[:400])
            run.wait()
        finally:
            if run.poll() is None:
                end(run, mark)
            run.stdout.close()
            run.stdin.close()
        if job.cancel_event.is_set():
            raise Cancelled()
        if run.returncode:
            raise BadRequest("The converter couldn't be set up on this computer: " + (last[-1][:300] if last else f"it ended with {run.returncode}") + ". The log has more.")

    def remove(self):
        if not self.lock.acquire(blocking=False):
            raise BadRequest("The converter is being installed right now.")
        try:
            for d in self.folders():
                take_away(d, KIT_NAMES, strict=True)
            take_away(self.base / "parts", PART_NAMES)
        finally:
            self.lock.release()


def gb(n) -> str:
    return f"{n / 1e9:.1f} GB" if n >= 1e9 else f"{n / 1e6:.0f} MB"


class Rate:
    """How fast, and how much longer: from the last half minute, so it doesn't jump about."""

    def __init__(self, began=None):
        self.seen = []

    def __call__(self, done, total) -> dict:
        now = time.time()
        self.seen = [x for x in self.seen if now - x[0] < 30] + [(now, done)]
        (t0, d0), took = self.seen[0], now - self.seen[0][0]
        speed = (done - d0) / took if took > 1 else 0
        return {"done": done, "total": total, "speed": round(speed), "left": round((total - done) / speed) if speed > 0 else None}


def _stop_when(job, run, mark):
    """Stop pressed: end the program and everything it started."""
    while run.poll() is None:
        if job.cancel_event.wait(0.5):
            end(run, mark)
            return


MARK = "TIINY_PANEL_RUN"


def all_of(mark: str) -> list:
    """The numbers of a program and everything it started, however far down. They all carry the mark in their settings; some
    of the converter's helpers have a process group of their own, so the group alone would miss them."""
    want, out = f"{MARK}={mark}".encode(), []
    for p in os.listdir("/proc"):
        if p.isdigit():
            try:
                with open(f"/proc/{p}/environ", "rb") as f:
                    if want in f.read(65536).split(b"\0"):
                        out.append(int(p))
            except OSError:
                pass
    return out


def end(run, mark: str, grace: float = 4):
    """End a program and all it started."""
    import signal
    for how, wait in ((signal.SIGTERM, grace), (signal.SIGKILL, 5)):
        for pid in {run.pid, *all_of(mark)}:
            try:
                os.kill(pid, how)
            except (ProcessLookupError, PermissionError):
                pass
        t = time.time()
        while time.time() - t < wait:
            if run.poll() is not None and not all_of(mark):
                return
            time.sleep(0.15)


def clean_env(root: Path, **more) -> dict:
    """What the converter gets to know: its own folders, and nothing of this computer's or the panel's settings and keys."""
    tools = [str(root / "bin")]
    return {"PATH": os.pathsep.join([*tools, "/usr/bin", "/bin"]), "HOME": str(root / "home"), "LANG": "C.UTF-8", "LC_ALL": "C.UTF-8", "PYTHONNOUSERSITE": "1",
            "PYTHONDONTWRITEBYTECODE": "1", "TIINY_EXPORT_ENV_CACHE_DIR": str(root / "cache"), "XDG_CACHE_HOME": str(root / "cache"), "HF_HOME": str(root / "cache" / "hf"),
            "HF_HUB_OFFLINE": "1", "HF_HUB_DISABLE_TELEMETRY": "1", "TRANSFORMERS_OFFLINE": "1", "DO_NOT_TRACK": "1", "NO_COLOR": "1", "TERM": "dumb",
            "CCC_OVERRIDE_OPTIONS": f"# +--sysroot={root / 'sysroot'}", **more}


@contextlib.contextmanager
def short_way(to: Path):
    """A short path to a folder on the disk. The converter's helpers talk through sockets in there, and the path of a socket may
    have 107 characters at most: a long name of a user or a folder would be too much. (/tmp itself is often kept in memory.)"""
    base = next((d for d in (tempfile.gettempdir(), "/tmp", "/var/tmp") if len(d) < 40 and os.access(d, os.W_OK | os.X_OK)), None)
    if not base:
        yield str(to)
        return
    d = tempfile.mkdtemp(prefix="tiiny-", dir=base)
    try:
        os.symlink(to, os.path.join(d, "t"))
        yield os.path.join(d, "t")
    finally:
        shutil.rmtree(d, ignore_errors=True)    # the link, not what it leads to


def unpack(t: tarfile.TarFile, to: Path, check=lambda: None):
    """Unpack an archive whose checksum was right; still, nothing may land outside `to`."""
    root = str(to.resolve()) + os.sep
    for n, m in enumerate(t):
        if n % 200 == 0:
            check()
        at = os.path.normpath(os.path.join(root, m.name))
        inside = (at + os.sep).startswith(root)
        if m.issym() or m.islnk():
            aim = os.path.normpath(os.path.join(root if m.islnk() else os.path.dirname(at), m.linkname))
            inside = inside and not os.path.isabs(m.linkname) and (aim + os.sep).startswith(root)
        if not inside or m.isdev():
            raise BadRequest(f"An archive wants to put something outside its folder ({m.name[:120]}).")
        t.extract(m, root, set_attrs=not m.issym(), **({"filter": "fully_trusted"} if hasattr(tarfile, "fully_trusted_filter") else {}))


def take_away(folder: Path, ours: str, strict=False):
    """Delete one of the panel's own folders. One that's a link (to a bigger disk, say) stays, and so does whatever else lies in
    there: only what has a name of the panel's (`ours`, a pattern) goes. `strict`: what can't be deleted is an error."""
    if not folder.is_symlink():
        if folder.exists():
            shutil.rmtree(folder, ignore_errors=not strict)
        return
    try:
        inside = [p for p in folder.iterdir() if re.fullmatch(ours, p.name)]
    except OSError:   # the disk it leads to isn't there
        return
    for p in inside:
        if p.is_dir() and not p.is_symlink():
            shutil.rmtree(p, ignore_errors=not strict)
            continue
        try:
            p.unlink()
        except OSError:
            if strict:
                raise


def size_of(folder) -> int:
    """Bytes a folder takes on the disk."""
    total = 0
    for at, _, files in os.walk(folder):
        for f in files:
            try:
                total += os.lstat(os.path.join(at, f)).st_blocks * 512
            except OSError:
                pass
    return total

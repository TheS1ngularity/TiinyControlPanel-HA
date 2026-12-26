"""Setting up the converter, run by the converter's own Python (never by the panel's):
  inside.py setup ROOT STORE PARTS.json ARCH     lines that begin with @ are progress, the rest is the log
  inside.py mind PROGRAM ARGUMENTS...            run it politely, and end it when the panel is gone"""

import glob
import hashlib
import json
import os
import re
import shutil
import signal
import stat
import subprocess
import sys
import sysconfig
import tarfile
import threading
import time
import zipfile

say = lambda share, what: print(f"@{share:.2f} {what}", flush=True)   # noqa: E731


def run(*cmd, **how):
    r = subprocess.run([str(c) for c in cmd], stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, **how)
    out = r.stdout.decode("utf-8", "replace").strip()
    if r.returncode:
        print(out[-3000:])
        sys.exit(f"{os.path.basename(str(cmd[0]))} ended with {r.returncode}: {(out.splitlines() or [''])[-1][:200]}")
    return out


def packages(root, store, todo):
    """The packages, from the files that were fetched and checked; nothing is looked up on the internet."""
    wheels = [os.path.join(store, x["file"]) for x in todo if x["how"] == "wheel"]
    run(sys.executable, "-I", "-m", "pip", "install", "--no-index", "--no-deps", "--no-cache-dir", "--disable-pip-version-check", "--root-user-action=ignore",
        "--break-system-packages", "-q", *wheels, env={**os.environ, "PIP_CONFIG_FILE": os.devnull})


def source(root, store, part):
    """The converter itself, as its authors published it. GitHub may pack the same files differently one day, so the
    checksum is over the files, not over the archive."""
    rows, files = [], {}
    with tarfile.open(os.path.join(store, part["file"])) as t:
        for m in t:
            r = m.name.partition("/")[2]
            if m.isfile() and (r.startswith("tiiny_export/") or r in ("LICENSE", "NOTICE", "THIRD_PARTY_NOTICES.md")) and ".." not in r.split("/"):
                files[r] = t.extractfile(m).read()
                rows.append((r, hashlib.sha256(files[r]).hexdigest()))
    whole = hashlib.sha256("".join(f"{r}\0{s}\n" for r, s in sorted(rows)).encode()).hexdigest()
    if whole != part["tree"]:
        sys.exit("The converter's source isn't the one this panel knows (its checksum is wrong).")
    for r, data in files.items():
        p = os.path.join(root, "src", *r.split("/"))
        os.makedirs(os.path.dirname(p), exist_ok=True)
        with open(p, "wb") as f:
            f.write(data)
    sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
    import lean      # the few lines this panel changes, so that it needs less memory
    lean.change(os.path.join(root, "src"))
    sys.path.pop(0)
    with open(os.path.join(sysconfig.get_path("purelib"), "converter.pth"), "w") as f:   # found from here, wherever the folder lies
        f.write("../../../../src\n../../../../src/tiiny_export/vendor/tiiny_craft\n")


def library(root, store, todo, arch):
    """GNU's C and C++ library with their headers, laid out the way the compiler looks for them. Tiiny's compiler brings
    everything else, but takes these from the system, and many computers don't have them."""
    import io
    import zstandard
    conda, gcc = f"{arch}-conda-linux-gnu", f"usr/lib/gcc/{arch}-redhat-linux"
    rules = [(re.compile(a), b) for a, b in (
        (rf"{conda}/sysroot/usr/include/(.+)", r"usr/include/\1"),
        (rf"{conda}/sysroot/(?:usr/)?(lib64|lib)/([^/]+\.(?:o|a|so(?:\.[0-9.]+)?))", r"\1/\2"),
        (rf"lib/gcc/{conda}/([0-9.]+)/include/c\+\+/{conda}/(.+)", rf"usr/include/c++/\1/{arch}-redhat-linux/\2"),
        (rf"lib/gcc/{conda}/([0-9.]+)/include/c\+\+/(.+)", r"usr/include/c++/\1/\2"),
        (rf"lib/gcc/{conda}/([0-9.]+)/(.+)", gcc + r"/\1/\2"))]
    to = os.path.join(root, "sysroot")
    count = 0
    for x in todo:
        if x["how"] != "conda":
            continue
        with zipfile.ZipFile(os.path.join(store, x["file"])) as z:
            name = next(n for n in z.namelist() if n.startswith("pkg-") and n.endswith(".tar.zst"))
            with z.open(name) as packed, zstandard.ZstdDecompressor().stream_reader(packed) as plain, tarfile.open(fileobj=io.BufferedReader(plain, 1 << 20), mode="r|") as t:
                for m in t:
                    base = os.path.basename(m.name)
                    big = base.endswith(".a") and m.size > 8 and (("/lib64/" in "/" + m.name and base != "libc_nonshared.a") or base.startswith("libstdc++"))   # nothing here is built without shared libraries; the empty ones are for -lpthread and the like
                    if big or not (m.isfile() or m.issym() or m.islnk()):
                        continue
                    aim = next((a.sub(b, m.name) for a, b in rules if a.fullmatch(m.name)), None)
                    if not aim or ".." in aim.split("/"):
                        continue
                    p = os.path.join(to, *aim.split("/"))
                    os.makedirs(os.path.dirname(p), exist_ok=True)
                    if m.isfile():
                        with open(p, "wb") as f:
                            shutil.copyfileobj(t.extractfile(m), f)
                    elif "/" not in m.linkname and not os.path.lexists(p):
                        os.symlink(m.linkname, p)
                    count += 1
    os.makedirs(os.path.join(to, "lib64"), exist_ok=True)
    for name, aim in (("lib", "lib64"), ("usr/lib64", "../lib64"), ("usr/lib", "../lib")):   # /lib: where the C library of an ARM computer has its loader
        if not os.path.lexists(os.path.join(to, *name.split("/"))):
            os.symlink(aim, os.path.join(to, *name.split("/")))
    print(f"C++ library: {count} files")


def tools(root):
    """The names under which the converter looks for a compiler and a linker: all of them are in Tiiny's own package."""
    import tiiny_export_env
    import tiiny_export_toolchain
    where = tiiny_export_toolchain.runtime_root()
    if where is None:
        sys.exit("Tiiny's compiler couldn't be unpacked.")
    tiiny_export_env.main_init()
    for f in glob.glob(os.path.join(sysconfig.get_path("purelib"), "tiiny_export_toolchain_runtime.tar.zst")):
        open(f, "wb").close()   # unpacked now; its name has to stay
    os.makedirs(os.path.join(root, "bin"), exist_ok=True)
    for name, there in (("cc", "clang"), ("c++", "clang++"), ("ld", "ld.lld")):
        p = os.path.join(root, "bin", name)
        with open(p, "w") as f:
            f.write(f'#!/bin/sh\nexec "{where}/bin/{there}" "$@"\n')
        os.chmod(p, 0o755)
    print("Tiiny's compiler:", sum(os.path.isfile(os.path.join(where, "bin", f)) for f in os.listdir(os.path.join(where, "bin"))), "programs")


def native(root):
    """The one part of the converter that comes as C++: how weights are packed."""
    src = glob.glob(os.path.join(root, "src/tiiny_export/vendor/tiiny_craft/tiiny_craft/weights/_ssfp_native.cpp"))[0]
    out = src[:-4] + sysconfig.get_config_var("EXT_SUFFIX")
    run(os.path.join(root, "bin/c++"), "-O3", "-std=c++17", "-shared", "-fPIC", "-DNDEBUG", "-I" + sysconfig.get_path("include"), src, "-o", out)


def tryout(root):
    """Does all of it work here? A small program is compiled, linked and run, and the converter lists what it would do."""
    t = os.path.join(root, "try")
    os.makedirs(t, exist_ok=True)
    with open(os.path.join(t, "try.cpp"), "w") as f:
        f.write("#include <cassert>\n#include <iostream>\n#include <string>\n#include <unordered_map>\n"
                "int main(){ std::unordered_map<std::string,int> m; m[\"yes\"]=1; assert(m.size()==1); std::cout << m.begin()->first; }\n")
    run(os.path.join(root, "bin/c++"), "-std=c++20", "-O1", os.path.join(t, "try.cpp"), "-o", os.path.join(t, "try"))
    if run(os.path.join(t, "try")).splitlines()[-1:] != ["yes"]:
        sys.exit("A small test program didn't run on this computer.")
    out = run(sys.executable, "-I", "-B", "-c", "import tiiny_craft.weights._native_quantize as q, tiiny_craft.weights._ssfp_native, torch, transformers, onnx, onnxscript; "
              "print('works with', torch.__version__, transformers.__version__)")
    print(out.splitlines()[-1])
    out = run(sys.executable, "-I", "-B", "-m", "tiiny_export.cli", "--model-type", "qwen3_0.6b", "--model-dir", t, "--work-dir", t, "--output-dir", t, "list-stages")
    print("the converter's steps:", " ".join(out.split())[-200:])
    shutil.rmtree(t)


def setup(root, store, about, arch):
    began = time.time()
    with open(about, encoding="utf-8") as f:
        todo = json.load(f)[arch]
    os.makedirs(os.path.join(root, "home"), exist_ok=True)
    os.makedirs(os.path.join(root, "cache"), exist_ok=True)
    say(0.02, "Installing the packages")
    packages(root, store, todo)
    say(0.45, "Installing the converter")
    source(root, store, next(x for x in todo if x["how"] == "source"))
    say(0.48, "Laying out the C++ library")
    library(root, store, todo, arch)
    say(0.62, "Unpacking Tiiny’s compiler")
    tools(root)
    say(0.80, "Building the converter’s own part")
    native(root)
    say(0.86, "Trying it out")
    tryout(root)
    for at, dirs, files in os.walk(root):   # some archives bring folders nobody may write to: they couldn't be removed later
        for d in dirs:
            p = os.path.join(at, d)
            if not os.path.islink(p) and not os.stat(p).st_mode & stat.S_IWUSR:
                os.chmod(p, 0o755)
    print(f"set up in {time.time() - began:.0f} s")
    say(1.0, "Set up")


def mind(*cmd):
    """The computer's owner comes first: this work gets the processor when nobody else wants it, and goes first when memory
    runs out. The panel holds the other end of our input; when it goes away, however that happens, everything here ends."""
    os.nice(10)
    try:
        with open("/proc/self/oom_score_adj", "w") as f:
            f.write("700")
    except OSError:
        pass
    child = subprocess.Popen(cmd, stdin=subprocess.DEVNULL)
    mark = ("TIINY_PANEL_RUN=" + os.environ.get("TIINY_PANEL_RUN", "?")).encode()

    def everything(how):
        """Whatever carries our mark: some helpers have a process group of their own."""
        for p in os.listdir("/proc"):
            try:
                if p.isdigit() and int(p) != os.getpid() and mark in open(f"/proc/{p}/environ", "rb").read().split(b"\0"):
                    os.kill(int(p), how)
            except OSError:
                pass

    def watch():
        while os.read(0, 4096):
            pass
        everything(signal.SIGTERM)
        time.sleep(4)
        everything(signal.SIGKILL)
        os._exit(143)
    signal.signal(signal.SIGTERM, lambda *_: child.terminate())
    threading.Thread(target=watch, daemon=True).start()
    code = child.wait()
    sys.stdout.flush()
    os._exit(code if code >= 0 else 128 - code)


if __name__ == "__main__":
    {"setup": setup, "mind": mind}[sys.argv[1]](*sys.argv[2:])

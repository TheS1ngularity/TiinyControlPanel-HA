#!/usr/bin/env python3
"""Decide whether a panel update can be merged without a person, and write a summary of it.

  python3 tools/review_update.py --tests success                 # staged changes against HEAD (the workflow)
  python3 tools/review_update.py --tests success --head origin/panel-1.5.1   # an existing branch against HEAD

An update is merged automatically only when the tests passed AND it changes none of the code that signs in,
unlocks the device, serves the gateway, runs commands, touches files, or builds the image, adds or removes no
Python module, and names no web address host the panel did not already use. Everything else waits for a person.

This is a coarse filter, not a security review: it only decides where a person must look.
Writes the summary (Markdown) to --summary, and decision / reason to $GITHUB_OUTPUT when that is set.
"""
import argparse
import os
import re
import subprocess
import sys

PANEL = "tiiny_panel/panel/"

# Files where a change needs a person. Paths are relative to tiiny_panel/panel/.
SENSITIVE = {
    "tiiny_ui.py": "server entry point and sign-in",
    "tiinyui/gateway.py": "gateway for other apps (keys, LAN access)",
    "tiinyui/device.py": "device login and unlock",
    "tiinyui/browserauth.py": "browser sign-in",
    "tiinyui/pairing.py": "pairing",
    "tiinyui/httpbody.py": "request body handling (the Home Assistant proxy fix)",
    "tiinyui/firmware.py": "firmware updates",
    "tiinyui/clitools.py": "runs commands",
    "tiinyui/commands.py": "runs commands",
    "tiinyui/launcher.py": "starts programs",
    "tiinyui/mcp.py": "agent tools",
    "tiinyui/agenttools.py": "agent tools",
    "tiinyui/backup.py": "file access",
    "tiinyui/files.py": "file access",
    "Dockerfile.upstream": "what the image installs (copy changes into tiiny_panel/Dockerfile)",
    "docker/entrypoint.sh": "container start-up",
}

HOST = re.compile(r"https?://([A-Za-z0-9-]+(?:\.[A-Za-z0-9-]+)+)")
LOCAL = re.compile(r"^(localhost|127\.|0\.0\.0\.0|10\.|192\.168\.|172\.(1[6-9]|2\d|3[01])\.)")


def git(*args):
    return subprocess.run(["git", *args], check=True, capture_output=True, text=True).stdout


def diff_args(head):
    # Staged changes against HEAD by default; otherwise HEAD against another ref.
    return ["--cached", "HEAD"] if head is None else ["HEAD", head]


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--tests", required=True, help="outcome of the test step: success, failure, ...")
    ap.add_argument("--head", help="compare HEAD with this ref instead of with the staged changes")
    ap.add_argument("--summary", default="review-summary.md")
    args = ap.parse_args()
    d = diff_args(args.head)

    changes = []  # (status, path below the panel folder)
    for line in git("diff", "--name-status", "--no-renames", *d, "--", PANEL).splitlines():
        status, path = line.split("\t", 1)
        changes.append((status[0], path[len(PANEL):]))
    stat = git("diff", "--stat", *d, "--", PANEL).strip()

    reasons = []
    if args.tests != "success":
        reasons.append("the automated checks failed")
    flagged = [(p, SENSITIVE[p]) for s, p in changes if p in SENSITIVE]
    modules = [(s, p) for s, p in changes if s in "AD" and p.endswith(".py")]
    for p, why in flagged:
        reasons.append(f"`{p}` changed ({why})")
    for s, p in modules:
        reasons.append(f"Python module {'added' if s == 'A' else 'removed'}: `{p}`")

    known = set(HOST.findall(git("grep", "-hoIE", r"https?://[A-Za-z0-9.-]+", "HEAD", "--", PANEL)))
    added = "\n".join(l[1:] for l in git("diff", "-U0", *d, "--", PANEL).splitlines()
                      if l.startswith("+") and not l.startswith("+++"))
    new_hosts = sorted({h for h in HOST.findall(added) if h not in known and not LOCAL.match(h)})
    for h in new_hosts:
        reasons.append(f"new web address host: `{h}`")

    decision = "review" if reasons else "merge"
    if decision == "merge":
        short = f"{len(changes)} files changed, none sensitive"
    else:
        short = "; ".join(r.replace("`", "") for r in reasons[:3]) + (" …" if len(reasons) > 3 else "")

    out = ["## Automatic review", ""]
    if decision == "merge":
        out.append("**Merged automatically:** the checks passed and nothing sensitive changed.")
    else:
        out.append("**Needs a person** because:")
        out += [f"- {r}" for r in reasons]
    out += ["", "This is a file filter, not a security review: it only decides where a person must look.", "",
            "<details><summary>Files changed</summary>", "", "```", stat or "(none)", "```", "</details>", ""]
    with open(args.summary, "w", encoding="utf-8") as f:
        f.write("\n".join(out))

    gh_out = os.environ.get("GITHUB_OUTPUT")
    if gh_out:
        with open(gh_out, "a", encoding="utf-8") as f:
            f.write(f"decision={decision}\nreason={short}\n")
    print(f"decision={decision}\nreason={short}")


if __name__ == "__main__":
    sys.exit(main())

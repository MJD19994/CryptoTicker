"""
Make the two files a GitHub release needs. Run it on a computer, not on the board:

    python tools/make_release.py

It takes the files as they are in the last commit and writes to dist/:
  CryptoTicker-<version>.zip   everything a new user copies to the board
  update.json                  lets tickers that are already running find the update

Then create a GitHub release with the tag v<version> on that same commit and
attach both files. Tickers only see it once it is published as the latest release
(not a draft or pre-release).
"""
import hashlib
import json
import re
import subprocess
import sys
import zipfile
from pathlib import Path

# Oldest CircuitPython this version runs on. Tickers with an older one are told to update that first.
CIRCUITPYTHON = "10.1.3"

APP = ["boot.py", "code.py", "dashboard.html", "setup.html"]          # replaced by updates
STARTER = ["settings.toml", "coin_config.txt", "README.md", "LICENSE"]  # only in the zip; belong to the owner


def git(*args):
    return subprocess.run(["git", *args], check=True, capture_output=True, cwd=ROOT).stdout


ROOT = Path(__file__).resolve().parent.parent
tracked = git("ls-tree", "-r", "--name-only", "HEAD").decode().splitlines()
libraries = [p for p in tracked if p.startswith("lib/") and p.endswith((".py", ".mpy"))]
missing = [p for p in APP + STARTER if p not in tracked]
if missing:
    sys.exit(f"Not committed yet: {', '.join(missing)}")
# From the commit, not the folder: Windows may use other line endings there, and
# tickers check every file against what GitHub serves
contents = {p: git("show", f"HEAD:{p}") for p in APP + STARTER + libraries}

version = re.search(r'^VERSION = "(\d+\.\d+\.\d+)"', contents["code.py"].decode(), re.M).group(1)
for line in contents["settings.toml"].decode().splitlines():
    if re.match(r"\s*\w*(SSID|PASSWORD|KEY|TOKEN|SECRET)\w*\s*=", line):
        sys.exit("settings.toml has a WiFi name, password or key filled in. Put a # in front of it first.")

dist = ROOT / "dist"
dist.mkdir(exist_ok=True)
info = {
    "version": version,
    "circuitpython": CIRCUITPYTHON,
    "files": {p: [len(contents[p]), hashlib.sha256(contents[p]).hexdigest()] for p in APP + libraries},
}
(dist / "update.json").write_text(json.dumps(info), encoding="utf-8")
with zipfile.ZipFile(dist / f"CryptoTicker-{version}.zip", "w", zipfile.ZIP_DEFLATED) as z:
    for path, data in contents.items():
        z.writestr(path, data)
print(f"Version {version}: {len(contents)} files. Both release files are in {dist}")
print(f"Create the release with the tag v{version} on commit {git('rev-parse', '--short', 'HEAD').decode().strip()}.")

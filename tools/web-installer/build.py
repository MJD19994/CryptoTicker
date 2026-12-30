"""
Make the page that installs CryptoTicker on a new board from a browser. Run it on
a computer, not on the board (Python 3.11 or newer, nothing else to install):

    python tools/web-installer/build.py

It packs the files in this folder together with CircuitPython into docs/install.
GitHub Pages serves the page itself at https://mjd19994.github.io/CryptoTicker/install/
and the page offers two versions:

  Stable  docs/install as it was in the latest published release (its v<version> tag)
  Beta    docs/install as it is on the testing branch now

So run this and commit docs/install before every release, and whenever testing has
something worth trying. Until then the beta stays as it was.

Beta versions add a fourth number to the last release: 1.0.0.1, 1.0.0.2 and so on.
Tickers then see the next release (1.0.1 or 1.1.0) as newer and offer it under
Settings > Updates. With the same number they wouldn't.

To look at the page before pushing it:  python tools/web-installer/build.py --serve
"""
import argparse
import functools
import hashlib
import http.server
import json
import pathlib
import re
import shutil
import struct
import sys
import tomllib
import urllib.request
import zlib

import fatimage

HERE = pathlib.Path(__file__).resolve().parent
ROOT = HERE.parent.parent

# Change these only after testing the new version on a real board, WiFi setup included.
# 11.0.1 restarted over and over there during the hotspot setup (December 2026).
CIRCUITPYTHON = "10.1.3"
TINYUF2 = "0.36.0"
CIRCUITPYTHON_URL = (
    "https://downloads.circuitpython.org/bin/adafruit_matrixportal_s3/en_US/"
    "adafruit-circuitpython-adafruit_matrixportal_s3-en_US-{}.bin"
)
TINYUF2_URL = (
    "https://adafruit-circuit-python.s3.amazonaws.com/bootloaders/esp32/adafruit_matrixportal_s3/"
    "tinyuf2-adafruit_matrixportal_s3-{}-combined.bin"
)

# Only these leave the app folder. Everything else is listed as skipped.
TOP_LEVEL = ("*.py", "*.html", "coin_config.txt", "settings.toml")
REQUIRED = ("boot.py", "code.py", "dashboard.html", "setup.html", "settings.toml", "coin_config.txt", "lib/")
PRIVATE_KEY = re.compile(r"SSID|PASSWORD|KEY|TOKEN|SECRET", re.I)

# What CircuitPython adds when it formats its drive, to keep computers from cluttering it.
HOUSEKEEPING = {
    ".fseventsd/no_log": b"", ".metadata_never_index": b"", ".Trashes": b"", ".Trash-1000": b"",
    "sd/placeholder.txt": b"SD cards mounted at /sd will hide this file from Python.\n",
}


def clean_settings(text):
    """Drop every setting that could hold someone's WiFi details, password or key."""
    kept, dropped = [], []
    for line in text.splitlines():
        key = line.split("=", 1)[0].strip()
        if "=" in line and not key.startswith("#") and PRIVATE_KEY.search(key):
            dropped.append(key)
        else:
            kept.append(line)
    result = "\n".join(kept).rstrip() + "\n"
    left = [k for k in tomllib.loads(result) if PRIVATE_KEY.search(k)]
    if left:
        sys.exit(f"settings.toml still has private settings after cleaning: {left}")
    return result, dropped


def collect(app):
    files = {}
    for pattern in TOP_LEVEL:
        for path in app.glob(pattern):
            if path.is_file():
                files[path.name] = path.read_bytes().replace(b"\r\n", b"\n")  # Windows may add \r
    for path in (app / "lib").rglob("*"):
        if path.is_file() and path.suffix in (".py", ".mpy"):
            files[path.relative_to(app).as_posix()] = path.read_bytes()
    for need in REQUIRED:
        if not any(name.startswith(need) for name in files):
            sys.exit(f"{need} is missing from {app}")

    skipped = sorted(p.name for p in app.iterdir() if p.name not in files and p.name not in ("lib", ".git"))
    print("Left out:", ", ".join(skipped) or "nothing")
    if "settings.toml" in files:
        text, dropped = clean_settings(files["settings.toml"].decode())
        files["settings.toml"] = text.encode()
        print("Removed from settings.toml:", ", ".join(dropped) or "nothing")
    return files


def download(url):
    cache = ROOT / "dist"  # not in git
    cache.mkdir(exist_ok=True)
    path = cache / url.rsplit("/", 1)[1]
    if not path.exists():
        print("Downloading", url)
        with urllib.request.urlopen(url) as reply:
            path.write_bytes(reply.read())
    return path.read_bytes()


def partitions(image):
    table = {}
    for at in range(0x8000, 0x8C00, 32):
        magic, kind, sub, offset, size, name = struct.unpack_from("<HBBII16s", image, at)
        if magic != 0x50AA:
            break
        table[name.rstrip(b"\0").decode()] = (offset, size)
    return table


def boot_selector():
    """Tells the bootloader to start CircuitPython. Left blank, Adafruit's bootloader
    waits for a file instead of starting the ticker."""
    sequence = struct.pack("<I", 1)
    crc = zlib.crc32(sequence, 0xFFFFFFFF)
    entry = sequence + b"\xff" * 24 + struct.pack("<I", crc)
    return entry.ljust(0x2000, b"\xff")


def firmware(drive_files):
    """Return {file name: (flash offset, bytes)}."""
    python = download(CIRCUITPYTHON_URL.format(CIRCUITPYTHON))
    loader = download(TINYUF2_URL.format(TINYUF2))
    layout, loader_layout = partitions(python), partitions(loader)
    for name in ("otadata", "ota_0", "uf2"):
        if name not in layout or layout[name] != loader_layout.get(name):
            sys.exit(f"CircuitPython and the bootloader disagree about where {name} goes")
    drive_at, drive_size = layout["user_fs"]
    if loader_layout.get("ffat") != (drive_at, drive_size):
        sys.exit("CircuitPython and the bootloader disagree about where the drive goes")
    app_at, app_size = layout["ota_0"]
    uf2_at, uf2_size = layout["uf2"]
    app = python[app_at:]
    if len(app) > app_size:
        sys.exit("CircuitPython is too big for its slot")

    parts = {
        "bootloader.bin": (0, loader[:0x9000]),
        "boot-selector.bin": (layout["otadata"][0], boot_selector()),
        "circuitpython.bin": (app_at, app),
        "uf2.bin": (uf2_at, loader[uf2_at : uf2_at + uf2_size]),
        "drive.bin": (drive_at, fatimage.build(drive_files, drive_size)),
    }
    end = 0
    for name, (offset, data) in parts.items():
        if offset < end or offset % 0x1000:
            sys.exit(f"{name} overlaps the part before it")
        end = offset + len(data)
    return parts


class Handler(http.server.SimpleHTTPRequestHandler):
    # Windows can list .js as plain text, and browsers then refuse to run it
    extensions_map = {
        ".html": "text/html", ".js": "text/javascript", ".json": "application/json",
        ".txt": "text/plain", "": "application/octet-stream",
    }


def serve(site):
    print("Open http://localhost:8000 in Chrome or Edge. Press Ctrl+C here to stop.")
    handler = functools.partial(Handler, directory=site)
    http.server.ThreadingHTTPServer(("127.0.0.1", 8000), handler).serve_forever()


def main():
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--app", type=pathlib.Path, default=ROOT, help="folder with code.py in it")
    parser.add_argument("--version", help="default: the VERSION line in code.py")
    parser.add_argument("--out", type=pathlib.Path, default=ROOT / "docs" / "install")
    parser.add_argument("--serve", action="store_true", help="open the finished page on this computer only")
    args = parser.parse_args()

    files = collect(args.app)
    found = re.search(rb"""^VERSION\s*=\s*["']([\w.\-]+)["']""", files["code.py"], re.M)
    version = args.version or (found and found[1].decode())
    if not version or not re.fullmatch(r"[\w.\-]+", version):
        sys.exit('No version found. Add VERSION = "1.0.0" to code.py or pass --version.')

    parts = firmware({**HOUSEKEEPING, **files})

    site = args.out
    if site.exists():
        if not (site / "manifest.json").exists():
            sys.exit(f"{site} holds something else, so it was left alone")
        shutil.rmtree(site)
    shutil.copytree(HERE / "page", site)
    (site / "template.html").unlink()
    page = (HERE / "page" / "template.html").read_text(encoding="utf-8")
    (site / "index.html").write_text(page, encoding="utf-8", newline="\n")
    # A new folder name per build, so browsers never mix old and new files.
    digest = hashlib.sha256(b"".join(data for _, data in parts.values())).hexdigest()[:10]
    folder = site / "firmware" / digest
    folder.mkdir(parents=True)
    for name, (_, data) in parts.items():
        (folder / name).write_bytes(data)
    manifest = {
        "name": "CryptoTicker",
        "version": version,
        "circuitpython": CIRCUITPYTHON,  # shown on the page
        "new_install_prompt_erase": False,  # always a clean install
        "new_install_improv_wait_time": 0,  # WiFi is set up from a phone instead
        "builds": [{
            "chipFamily": "ESP32-S3",
            "parts": [{"path": f"firmware/{digest}/{n}", "offset": o} for n, (o, _) in parts.items()],
        }],
    }
    (site / "manifest.json").write_text(json.dumps(manifest, indent=2))

    print(f"\nCryptoTicker {version} on CircuitPython {CIRCUITPYTHON}")
    for name, (offset, data) in parts.items():
        print(f"  {offset:#08x}  {len(data) / 1024:7.0f} KB  {name}")
    print(f"Page: {site}")
    if args.serve:
        serve(site)


if __name__ == "__main__":
    main()

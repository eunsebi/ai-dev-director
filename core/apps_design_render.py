"""Render approved-format app design pages to PNG with a headless Chromium on the Mac.

The Mac has the real iPhone system fonts and spare memory, so the NAS sends the HTML here.
Pages are untrusted model output: no script, no network, a throwaway browser profile.
"""

import re
import struct
import subprocess
import tempfile
from pathlib import Path

PAGE = re.compile(r"(?:\d{2}|icon)\.html")
MAX_PAGES, MAX_PAGE, MAX_PNG = 12, 120_000, 6 * 1024 * 1024
BLOCKED = re.compile(rb"<\s*(?:script|iframe|object|embed|link|meta|base|img|video|audio)\b|javascript:|https?:|@import", re.I)
POLICY = (b'<!doctype html><html lang="ko"><head><meta charset="utf-8"><meta http-equiv="Content-Security-Policy" '
          b'content="default-src \'none\'; style-src \'unsafe-inline\'"></head><body>')


def png_size(data):
    if len(data) < 33 or not data.startswith(b"\x89PNG\r\n\x1a\n") or data[12:16] != b"IHDR":
        raise ValueError("invalid PNG")
    return struct.unpack(">II", data[16:24])


def render(browser, pages, folder, run=subprocess.run):
    """pages: [[name, width, height, scale]] with the HTML files in folder. Returns {name.png: bytes}."""
    browser = Path(browser)
    if not browser.is_absolute() or not browser.is_file():
        raise ValueError("local headless browser required")
    if not isinstance(pages, list) or not 0 < len(pages) <= MAX_PAGES or len({row[0] for row in pages}) != len(pages):
        raise ValueError("invalid design pages")
    shots = {}
    for name, width, height, scale in pages:
        if (not PAGE.fullmatch(name) or any(type(n) is not int for n in (width, height, scale))
                or not (100 <= width <= 1100 and 100 <= height <= 1100 and scale in (1, 2, 3))):
            raise ValueError("invalid design page")
        body = (folder / name).read_bytes()
        if not 0 < len(body) <= MAX_PAGE or BLOCKED.search(body):
            raise ValueError("unsafe design page")
        with tempfile.TemporaryDirectory(dir=folder) as scratch:
            page, shot = Path(scratch) / "page.html", Path(scratch) / "page.png"
            page.write_bytes(POLICY + body + b"</body></html>")
            run([str(browser), "--headless", "--no-first-run", "--disable-gpu", "--disable-extensions", "--disable-sync",
                 "--disable-background-networking", "--host-resolver-rules=MAP * ~NOTFOUND", "--hide-scrollbars",
                 f"--user-data-dir={scratch}/profile", f"--force-device-scale-factor={scale}", f"--window-size={width},{height}",
                 f"--screenshot={shot}", page.as_uri()],
                stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=60, check=True)
            data = shot.read_bytes()
        if len(data) > MAX_PNG or png_size(data) != (width * scale, height * scale):
            raise ValueError("unexpected capture size")
        shots[name.replace(".html", ".png")] = data
    return shots

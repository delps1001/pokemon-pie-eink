#!/usr/bin/env python3
"""
Read-only image server for ESP32 e-ink frames.

Renders today's Pokemon page with the same code the Raspberry Pi frame uses, as a
1-bit image, and serves it over HTTP. It exposes nothing else: no config,
no control endpoints. Put it behind a reverse proxy that only forwards /frame/*.

  GET /frame/today.bin   raw 1-bit buffer (see FORMAT below); 48,000 bytes at 800x480
  GET /frame/today.png   the same image as a PNG, for checking by eye
  GET /frame/firmware/<file>  ESP32 firmware updates (signed manifest + images), if FIRMWARE_DIR is set
  GET /health            liveness probe

Each frame can ask for its own panel size and border inset with query parameters:

  width=<px>&height=<px>&inset=<px>

Any that are left out come from the config file (display.width/height and
display.border_inset). Other query parameters (frame diagnostics) are ignored.

Each frame can also count from its own starting Pokemon (chosen on its setup page):

  start=<national dex number>&since=<YYYY-MM-DD>

The frame shows Pokemon #start on the day `since` and moves up one a day after that,
wrapping (or stopping) as pokemon.cycle_all_pokemon says. Leave `since` out to show
#start today: a newly set-up frame does that, then saves the X-Frame-Date of its first
picture as its `since`. Without `start` the config's pokemon section decides.
The content area (size minus the inset on every side) must be at least
MIN_CONTENT_W x MIN_CONTENT_H, or the request is answered with 400.

FORMAT of today.bin: width x height, row-major, 8 pixels per byte, most significant bit
first, bit 1 = white, bit 0 = black. No header. Each row is ceil(width / 8) bytes; when
width is not a multiple of 8 the unused low bits of the last byte in a row are padding.

"Today" is the server's local date, so set TZ for the container.

FIRMWARE: files published by pokeframe-esp32's scripts/publish.sh (manifest.txt, pokeframe-<n>.bin) are
served as-is from FIRMWARE_DIR (mount it read-only). Only plain file names in that one directory are served.
The server does not check them: frames verify the manifest's signature and the image hash themselves.
"""

import sys

# No panel here: make the app fall back to its simulation mode instead of
# trying (and failing) to drive Waveshare hardware at import time.
sys.modules["waveshare_epd"] = None

import hashlib
import logging
import os
import re
import threading
from datetime import date, datetime
from io import BytesIO
from pathlib import Path

import uvicorn
from fastapi import FastAPI, Request, Response
from fastapi.responses import FileResponse

from pokemon_eink_calendar import PokemonEInkCalendar

HERE = Path(__file__).resolve().parent
CONFIG_FILE = os.environ.get("FRAME_SERVER_CONFIG", str(HERE / "frame_server_config.json"))
CACHE_CONTROL = "public, max-age=600"
FIRMWARE_DIR = os.environ.get("FIRMWARE_DIR", "")
FIRMWARE_NAME = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$")
FIRMWARE_TYPES = {".txt": "text/plain; charset=utf-8", ".bin": "application/octet-stream"}

# Limits on what a frame may ask for. The layout needs at least 400x300 of content
# (see create_display_image) and the renderer clamps the inset to 0-100.
MIN_SIZE, MAX_WIDTH, MAX_HEIGHT = 200, 1600, 1200
MAX_INSET = 100
MIN_CONTENT_W, MIN_CONTENT_H = 400, 300
MAX_CACHED_SIZES = 32  # distinct (width, height, inset, pokemon) renders kept per day
MAX_POKEMON_ID = 1025


class BadFrameRequest(ValueError):
    """The requested size, inset or start is outside what the renderer can do."""


def frame_spec(params, default_width, default_height, default_inset):
    """(width, height, inset) from the request's query parameters, else the defaults."""

    def number(name, default, low, high):
        raw = params.get(name)
        if raw is None or raw == "":
            return default
        try:
            value = int(raw)
        except ValueError:
            raise BadFrameRequest(f"{name} must be a whole number of pixels, got {raw!r}")
        if not low <= value <= high:
            raise BadFrameRequest(f"{name} must be between {low} and {high}, got {value}")
        return value

    width = number("width", default_width, MIN_SIZE, MAX_WIDTH)
    height = number("height", default_height, MIN_SIZE, MAX_HEIGHT)
    inset = number("inset", default_inset, 0, MAX_INSET)
    if width - 2 * inset < MIN_CONTENT_W or height - 2 * inset < MIN_CONTENT_H:
        raise BadFrameRequest(
            f"{width}x{height} with a {inset}px inset leaves "
            f"{width - 2 * inset}x{height - 2 * inset} for the picture; "
            f"at least {MIN_CONTENT_W}x{MIN_CONTENT_H} is needed"
        )
    return width, height, inset


def frame_start(params):
    """(start_id, since_date or None) from the request's query parameters, or None for the config's start."""
    raw = params.get("start")
    if raw is None or raw == "":
        return None
    try:
        start = int(raw)
    except ValueError:
        raise BadFrameRequest(f"start must be a Pokedex number, got {raw!r}")
    if not 1 <= start <= MAX_POKEMON_ID:
        raise BadFrameRequest(f"start must be between 1 and {MAX_POKEMON_ID}, got {start}")
    raw = params.get("since")
    if raw is None or raw == "":
        return start, None
    try:
        since = date.fromisoformat(raw)
    except ValueError:
        raise BadFrameRequest(f"since must be a date like 2026-12-01, got {raw!r}")
    return start, since


class FrameRenderer:
    """Renders the day's image once per requested size and keeps it until the date changes."""

    def __init__(self, config_file):
        self.calendar = PokemonEInkCalendar(
            demo_mode=False, config_file=config_file, enable_web_server=False
        )
        if self.calendar.color_mode != "monochrome":
            raise RuntimeError("frame server config must use a monochrome display")
        inset_config = self.calendar.config.get("display", {}).get("border_inset", {})
        inset = inset_config.get("pixels", 0) if inset_config.get("enabled", True) else 0
        self.default_spec = frame_spec(
            {}, self.calendar.display_width, self.calendar.display_height,
            max(0, min(MAX_INSET, int(inset))),
        )
        self._lock = threading.Lock()
        self._day = None
        self._frames = {}  # (width, height, inset, pokemon id or None) -> frame, all for self._day

    def spec(self, params):
        """(width, height, inset) for a request; raises BadFrameRequest."""
        return frame_spec(params, *self.default_spec)

    def today(self, spec=None, start=None):
        """Return (day, bin_bytes, png_bytes, etag, pokemon_id) for the current local date at spec.

        start is frame_start()'s (start_id, since) for a frame that counts from its own Pokemon.
        """
        spec = spec or self.default_spec
        with self._lock:
            while True:
                day = datetime.now().date()
                if day != self._day:
                    self._frames = {}
                    self._day = day
                pokemon = None
                if start is not None:
                    start_id, since = start
                    pokemon = self.calendar.get_pokemon_info_for_date(day, start_id, since or day)
                key = spec + (pokemon["id"] if pokemon else None,)
                frame = self._frames.get(key)
                if frame is not None:
                    return frame
                frame = self._render(day, *spec, pokemon=pokemon)
                if datetime.now().date() != day:
                    continue  # midnight passed while rendering: render the new day
                if len(self._frames) >= MAX_CACHED_SIZES:
                    self._frames.pop(next(iter(self._frames)))  # drop the oldest size
                self._frames[key] = frame
                return frame

    def _render(self, day: date, width: int, height: int, inset: int, pokemon=None):
        # The configured Pokemon is chosen here too (not left to the calendar) so the response can name it
        pokemon = pokemon or self.calendar.get_pokemon_info_for_date(day)
        image = self.calendar.create_display_image(width=width, height=height, inset=inset, pokemon=pokemon)
        if image.size != (width, height):
            raise RuntimeError(f"unexpected image size {image.size}, expected {(width, height)}")
        if image.mode != "1":
            raise RuntimeError(f"unexpected image mode {image.mode}, expected 1-bit")
        raw = image.tobytes()  # 1-bit, MSB first, 1 = white, rows padded to whole bytes
        if len(raw) != (width + 7) // 8 * height:
            raise RuntimeError(f"unexpected buffer length {len(raw)}")
        png = BytesIO()
        image.save(png, format="PNG")
        etag = '"%s-%dx%d-i%d-p%d-%s"' % (
            day.isoformat(), width, height, inset, pokemon["id"], hashlib.sha1(raw).hexdigest()[:12]
        )
        logging.info("Rendered frame for %s at %dx%d inset %d, Pokemon #%d (%d bytes), etag %s",
                     day, width, height, inset, pokemon["id"], len(raw), etag)
        return (day, raw, png.getvalue(), etag, pokemon["id"])


def create_app(config_file=CONFIG_FILE, firmware_dir=FIRMWARE_DIR):
    renderer = FrameRenderer(config_file)
    # Docs and schema routes off: this server serves two images and a health check.
    app = FastAPI(docs_url=None, redoc_url=None, openapi_url=None)

    def serve(request: Request, png: bool):
        try:
            spec = renderer.spec(request.query_params)
            start = frame_start(request.query_params)
        except BadFrameRequest as e:
            return Response(content=str(e) + "\n", status_code=400, media_type="text/plain")
        day, raw, png_bytes, etag, pokemon_id = renderer.today(spec, start)
        width, height, inset = spec
        headers = {
            "ETag": etag,
            "Cache-Control": CACHE_CONTROL,
            "X-Frame-Date": day.isoformat(),
            "X-Frame-Width": str(width),
            "X-Frame-Height": str(height),
            "X-Frame-Inset": str(inset),
            "X-Frame-Pokemon": str(pokemon_id),
        }
        if request.headers.get("if-none-match") == etag:
            return Response(status_code=304, headers=headers)
        if png:
            return Response(content=png_bytes, media_type="image/png", headers=headers)
        return Response(content=raw, media_type="application/octet-stream", headers=headers)

    @app.get("/health")
    def health():
        return {"status": "ok"}

    @app.get("/frame/today.bin")
    def frame_bin(request: Request):
        return serve(request, png=False)

    @app.get("/frame/today.png")
    def frame_png(request: Request):
        return serve(request, png=True)

    @app.get("/frame/firmware/{name}")
    def firmware(name: str):
        not_found = Response(status_code=404)
        if not firmware_dir or not FIRMWARE_NAME.match(name):
            return not_found
        media_type = FIRMWARE_TYPES.get(Path(name).suffix)
        path = Path(firmware_dir) / name
        if media_type is None or not path.is_file():
            return not_found
        # no-cache: a new manifest must reach frames on their next wake
        return FileResponse(path, media_type=media_type, headers={"Cache-Control": "no-cache"})

    renderer.today()  # render at startup so the first request is fast and bad config fails early
    return app


if __name__ == "__main__":
    uvicorn.run(
        create_app(),
        host=os.environ.get("FRAME_SERVER_HOST", "0.0.0.0"),
        port=int(os.environ.get("FRAME_SERVER_PORT", "8100")),
        access_log=True,
    )

"""
Honest image metadata / EXIF extraction.

Open Omniscience - Global Intelligence Platform for Investigative Journalism
Copyright (C) 2026 Ideotion. GPL-3.0-or-later.

This is the genuine, honest piece revived from the quarantined Pillar 3 (see
docs/QUARANTINE_ARCHIVE.md). It reports the metadata that is *actually present* in an
image and raises plain, factual observations a journalist can verify themselves
(e.g. "an editing-software tag is present", "no capture timestamp", "GPS coords
present"). It does NOT claim to detect manipulation or output an "authenticity
score" -- metadata is evidence to weigh, not a verdict.
"""

from __future__ import annotations

import io
import re
from dataclasses import dataclass, field
from struct import error as StructError

from PIL import Image, UnidentifiedImageError
from PIL.ExifTags import GPSTAGS, TAGS

from src.monitoring.secret_scrub import record_text


class ImageError(ValueError):
    """The bytes could not be read as an image."""


# A few hundred KB of PNG can declare 13000 x 13000 pixels and decode to ~670 MB. The
# header gives the size before any pixel is decoded, so refuse past this many pixels
# (about 200 MB at four bytes a pixel; above any ordinary camera's 50 MP).
MAX_DECODE_PIXELS = 50_000_000


@dataclass
class ImageMetadata:
    format: str | None
    width: int
    height: int
    exif: dict
    gps: dict
    observations: list[str] = field(default_factory=list)

    def to_dict(self) -> dict:
        return {
            "format": self.format,
            "width": self.width,
            "height": self.height,
            "has_exif": bool(self.exif),
            "exif": self.exif,
            "gps": self.gps,
            "observations": self.observations,
            "note": (
                "Metadata is evidence to weigh, not proof. Absence of EXIF is common "
                "(many platforms strip it) and does not by itself indicate tampering."
            ),
        }


# A camera's MakerNote is kilobytes of vendor binary: decoded, it is a wall of replacement
# characters in the tag table. Past this length a bytes value is named, not printed.
_MAX_BYTES_SHOWN = 256
# tags that only point at another block of tags; never listed as tags themselves
_POINTERS = {"ExifOffset", "ExifInteroperabilityOffset", "GPSInfo"}


def _jsonable(value):
    """Coerce EXIF values (bytes, IFDRational, tuples) into JSON-safe forms."""
    if isinstance(value, bytes):
        if len(value) > _MAX_BYTES_SHOWN:
            return f"({len(value)} bytes of binary data, not shown)"
        return value.decode("utf-8", errors="replace")
    if isinstance(value, tuple):
        return [_jsonable(v) for v in value]
    try:
        # IFDRational and similar are float-able.
        return float(value) if hasattr(value, "numerator") else value
    except (TypeError, ValueError):
        return str(value)


def _parse_gps(gps_ifd: dict) -> dict:
    out = {}
    for key, val in gps_ifd.items():
        name = GPSTAGS.get(key, str(key))
        out[name] = _jsonable(val)
    return out


# The kinds of image this check reads, told apart by the file's own first bytes, never by its name (row 1340).
READ_FORMATS = ("JPEG", "PNG", "GIF", "BMP", "TIFF", "WEBP", "JPEG2000", "AVIF")  # a multi-picture JPEG (MPO) is read under JPEG

_OBJECT_ADDRESS = re.compile(r"<[^<>]* at 0x[0-9a-fA-F]+>")


def _reason(text: str) -> str:
    """An error's scrubbed text without Python object reprs (Pillow names the in-memory buffer)."""
    return _OBJECT_ADDRESS.sub("the uploaded bytes", text)


def _read_exif(img) -> tuple[dict, dict]:
    exif_raw = img.getexif()
    exif: dict = {}
    gps: dict = {}
    if exif_raw:
        for tag_id, value in exif_raw.items():
            name = TAGS.get(tag_id, str(tag_id))
            if name == "GPSInfo":
                try:
                    gps = _parse_gps(exif_raw.get_ifd(tag_id))
                except Exception:
                    gps = {}
            elif name not in _POINTERS:
                exif[name] = _jsonable(value)
        # Then the Exif sub-block, where the CAPTURE date (DateTimeOriginal), exposure and
        # lens live; the main block's own tag wins a clash (Software, DateTime).
        try:
            for sub_id, sub_val in exif_raw.get_ifd(0x8769).items():
                sub = TAGS.get(sub_id, str(sub_id))
                if sub not in _POINTERS:
                    exif.setdefault(sub, _jsonable(sub_val))
        except Exception:  # an unreadable sub-block leaves the main tags as they are
            exif.setdefault("ExifSubBlock", "present but unreadable")
    return exif, gps


def extract_image_metadata(data: bytes) -> ImageMetadata:
    """Extract format, dimensions, EXIF and GPS from image bytes."""
    # (no process-wide warnings filter: this runs in a thread pool, and the cap below
    # fires before Pillow's own bomb warning; past twice that, open() itself raises)
    try:
        img = Image.open(io.BytesIO(data), formats=READ_FORMATS)
        if img.width * img.height > MAX_DECODE_PIXELS:
            raise ImageError(
                f"image too large to read here: {img.width} x {img.height} pixels "
                f"(limit {MAX_DECODE_PIXELS:,})"
            )
        img.load()
        exif, gps = _read_exif(img)
    except ImageError:
        raise
    except Image.DecompressionBombError as exc:
        raise ImageError(f"image too large to read here: {_reason(record_text(exc))}") from exc
    # A malformed file can fail in the decoder or in the EXIF parser with any of these
    # (Pillow 13 raises KeyError on a TIFF whose tag table is cut short): every one is
    # "this is not a readable image", a 400, never an unhandled 500.
    except (
        UnidentifiedImageError,
        OSError,
        ValueError,
        SyntaxError,
        KeyError,
        IndexError,
        StructError,
    ) as exc:
        raise ImageError(f"not a readable image: {_reason(record_text(exc))}") from exc

    observations: list[str] = []
    if not exif:
        observations.append("No EXIF metadata present (often stripped by platforms).")
    if "Software" in exif:
        observations.append(f"Editing/processing software tag present: {exif['Software']!r}.")
    if not any(k in exif for k in ("DateTime", "DateTimeOriginal", "DateTimeDigitized")):
        observations.append("No capture/modification timestamp in EXIF.")
    if gps:
        observations.append("GPS coordinates are embedded in the image.")
    if "Make" in exif or "Model" in exif:
        cam = " ".join(str(exif.get(k, "")) for k in ("Make", "Model")).strip()
        observations.append(f"Camera make/model recorded: {cam}.")

    return ImageMetadata(
        format=img.format,
        width=img.width,
        height=img.height,
        exif=exif,
        gps=gps,
        observations=observations,
    )

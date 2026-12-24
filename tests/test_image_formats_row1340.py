"""Row 1340: the image check reads a fixed list of image kinds, told apart by content.

Open Omniscience - Global Intelligence Platform for Investigative Journalism
Copyright (C) 2026 Ideotion. GPL-3.0-or-later.
"""

from __future__ import annotations

import ast
import io
from pathlib import Path

import pytest
from PIL import Image, features

from src.verification.metadata import READ_FORMATS, ImageError, extract_image_metadata

_ROOT = Path(__file__).resolve().parents[1]


def _image(fmt: str) -> bytes:
    out = io.BytesIO()
    extra = {"save_all": True, "append_images": [Image.new("RGB", (4, 3))]} if fmt == "MPO" else {}
    Image.new("RGB", (4, 3), (200, 10, 10)).save(out, format=fmt, **extra)
    return out.getvalue()


@pytest.mark.parametrize("fmt", [*READ_FORMATS, "MPO"])
def test_every_listed_kind_is_read(fmt):
    need = {"AVIF": "avif", "WEBP": "webp", "JPEG2000": "jpg_2000", "JPEG": "jpg", "MPO": "jpg", "PNG": "zlib"}.get(fmt)
    if need and not features.check(need):
        pytest.skip(f"this Pillow build has no {fmt}")
    meta = extract_image_metadata(_image(fmt))
    assert (meta.format, meta.width, meta.height) == (fmt, 4, 3)


def test_the_list_is_the_one_ruled():
    assert READ_FORMATS == ("JPEG", "PNG", "GIF", "BMP", "TIFF", "WEBP", "JPEG2000", "AVIF")


@pytest.mark.parametrize("fmt", ["PPM", "PCX", "TGA", "SGI", "ICO"])
def test_a_kind_not_on_the_list_is_refused(fmt):
    with pytest.raises(ImageError, match="^not a readable image"):
        extract_image_metadata(_image(fmt))


def test_every_image_opened_in_the_app_names_its_kinds():
    seen: list[str] = []
    for path in sorted((_ROOT / "src").rglob("*.py")):
        text = path.read_text(encoding="utf-8")
        if "PIL" not in text:
            continue
        for n in ast.walk(ast.parse(text)):
            if isinstance(n, ast.Call) and ast.unparse(n.func).endswith("Image.open"):
                assert any(k.arg == "formats" for k in n.keywords), f"{path}:{n.lineno}"
                seen.append(path.relative_to(_ROOT).as_posix())
    assert seen == ["src/verification/metadata.py"]

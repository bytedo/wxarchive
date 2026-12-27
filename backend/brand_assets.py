"""Editable brand vectors embedded directly into completely offline pages."""
from __future__ import annotations

import re
from pathlib import Path
from urllib.parse import quote


from _paths import runtime_root

_BRAND_DIR = runtime_root() / "assets" / "brand"
BRAND_SVG = (_BRAND_DIR / "app-mark.svg").read_text(encoding="utf-8").strip()
BRAND_SMALL_SVG = (_BRAND_DIR / "app-mark-small.svg").read_text(encoding="utf-8").strip()


def brand_logo(size: int = 28) -> str:
    """Decorative mark beside an existing text title, without duplicate speech.

    Small marks have optically heavier strokes. Only this local, fixed SVG is
    embedded; page content never becomes SVG markup or a runtime request.
    """
    if not isinstance(size, int) or isinstance(size, bool) or not 16 <= size <= 1024:
        raise ValueError("Brand mark size must be an integer between 16 and 1024")
    artwork = BRAND_SMALL_SVG if size <= 32 else BRAND_SVG
    artwork = re.sub(r"\s*<title>.*?</title>", "", artwork, flags=re.DOTALL)
    return artwork.replace('width="64" height="64"',
                           f'width="{size}" height="{size}" class="brand-logo" '
                           'aria-hidden="true" focusable="false"', 1)


def favicon_link() -> str:
    """A local data URL works even when the archive is moved or renamed."""
    encoded = quote(BRAND_SMALL_SVG, safe="")
    return f'<link rel="icon" type="image/svg+xml" href="data:image/svg+xml,{encoded}">'

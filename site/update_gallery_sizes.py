"""Stamp the screenshot gallery with the PNG sizes in an assembled Pages site."""
import argparse
import json
from pathlib import Path
import re
import struct


def png_size(path: Path) -> tuple[int, int]:
    with path.open("rb") as image:
        header = image.read(24)
    if len(header) != 24 or header[:16] != b"\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDR":
        raise ValueError(f"Invalid PNG header: {path}")
    width, height = struct.unpack(">II", header[16:24])
    if not width or not height:
        raise ValueError(f"Invalid PNG dimensions: {path}")
    return width, height


def update_dimensions(page: str, screenshots: Path) -> str:
    shots = re.findall(r'\bdata-shot="([a-z0-9-]+)"', page)
    if not shots or len(shots) != len(set(shots)):
        raise ValueError("Expected unique screenshot gallery tabs")
    sizes = {shot: png_size(screenshots / f"{shot}.png") for shot in shots}
    page, count = re.subn(
        r"^const SHOT_SIZES = .*;$",
        "const SHOT_SIZES = " + json.dumps(sizes, separators=(",", ":")) + ";",
        page,
        flags=re.MULTILINE,
    )
    if count != 1:
        raise ValueError("Expected one screenshot size map")

    def default_size(match: re.Match[str]) -> str:
        width, height = sizes[match.group(2)]
        return f'{match.group(1)} width="{width}" height="{height}"'

    page, count = re.subn(
        r'(<img id="shot-img" src="screenshots/([a-z0-9-]+)\.png"[^>]*?) width="\d+" height="\d+"',
        default_size,
        page,
    )
    if count != 1:
        raise ValueError("Expected one default gallery image")
    return page


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("site", type=Path, help="Assembled site directory")
    site = parser.parse_args().site
    index = site / "index.html"
    index.write_text(update_dimensions(index.read_text(encoding="utf-8"), site / "screenshots"), encoding="utf-8")


if __name__ == "__main__":
    main()

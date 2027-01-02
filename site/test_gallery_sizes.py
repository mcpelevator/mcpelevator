import json
import re
import struct
import tempfile
import unittest
from pathlib import Path

from update_gallery_sizes import png_size, update_dimensions


class GallerySizesTests(unittest.TestCase):
    def test_assembled_site_matches_tracked_png_headers(self):
        root = Path(__file__).resolve().parents[1]
        source = (root / "site/index.html").read_text(encoding="utf-8")
        screenshots = root / "docs/screenshots"
        stamped = update_dimensions(source, screenshots)
        shot_map = json.loads(re.search(r"^const SHOT_SIZES = (.*);$", stamped, re.M).group(1))
        self.assertEqual(
            set(shot_map), set(re.findall(r'\bdata-shot="([a-z0-9-]+)"', source))
        )
        for shot, size in shot_map.items():
            self.assertEqual(tuple(size), png_size(screenshots / f"{shot}.png"))
        self.assertEqual(stamped, update_dimensions(stamped, screenshots))

    def test_refresh_updates_all_tabs_and_initial_image(self):
        page = '''<button data-shot="default"></button>
<button data-shot="phone"></button>
<img id="shot-img" src="screenshots/default.png" alt="Example" width="1" height="1">
const SHOT_SIZES = {};
'''
        with tempfile.TemporaryDirectory() as folder:
            images = Path(folder)
            for name, dimensions in (("default", (33, 22)), ("phone", (7, 19))):
                (images / f"{name}.png").write_bytes(
                    b"\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDR" + struct.pack(">II", *dimensions)
                )
            stamped = update_dimensions(page, images)
            self.assertIn('width="33" height="22"', stamped)
            self.assertIn('const SHOT_SIZES = {"default":[33,22],"phone":[7,19]};', stamped)
            self.assertEqual(stamped, update_dimensions(stamped, images))
            with self.assertRaises(FileNotFoundError):
                update_dimensions(page.replace('data-shot="phone"', 'data-shot="missing"'), images)
            with self.assertRaises(ValueError):
                update_dimensions(page.replace('data-shot="phone"', 'data-shot="default"'), images)

    def test_reject_bad_or_empty_png_header(self):
        with tempfile.TemporaryDirectory() as folder:
            png = Path(folder) / "broken.png"
            for header in (b"not a png", b"\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDR" + bytes(8)):
                png.write_bytes(header)
                with self.assertRaises(ValueError):
                    png_size(png)


if __name__ == "__main__":
    unittest.main()

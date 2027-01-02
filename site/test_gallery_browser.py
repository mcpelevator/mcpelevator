"""Optional real-browser regression: pip install playwright; playwright install chromium."""
import asyncio
from functools import partial
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer
import os
from pathlib import Path
import shutil
import tempfile
import threading
import unittest
from urllib.parse import urlsplit

from update_gallery_sizes import png_size, update_dimensions

try:
    from playwright.async_api import async_playwright
except ImportError:
    async_playwright = None


class QuietHandler(SimpleHTTPRequestHandler):
    def log_message(self, *_args):
        pass


@unittest.skipIf(async_playwright is None, "Install Playwright for browser checks")
class GalleryBrowserTests(unittest.IsolatedAsyncioTestCase):
    async def test_cold_switches_keep_the_selected_image_ratio(self):
        root = Path(__file__).resolve().parents[1]
        with tempfile.TemporaryDirectory() as folder:
            built = Path(folder)
            shutil.copytree(root / "docs/screenshots", built / "screenshots")
            shutil.copytree(root / "site/connect", built / "connect")
            for logo in ("mcpelevator.svg", "mcpelevator.png"):
                shutil.copy2(root / "assets" / logo, built / logo)
            source = (root / "site/index.html").read_text(encoding="utf-8")
            (built / "index.html").write_text(
                update_dimensions(source, built / "screenshots"), encoding="utf-8"
            )
            server = ThreadingHTTPServer(("127.0.0.1", 0), partial(QuietHandler, directory=built))
            thread = threading.Thread(target=server.serve_forever, daemon=True)
            thread.start()
            try:
                async with async_playwright() as playwright:
                    browser = await playwright.chromium.launch(
                        executable_path=os.getenv("CHROMIUM_EXECUTABLE")
                    )
                    try:
                        for width, height in ((1440, 900), (390, 844)):
                            await self.check_gallery(browser, server.server_port, built, width, height)
                        await self.check_no_js(browser, server.server_port, built)
                    finally:
                        await browser.close()
            finally:
                server.shutdown()
                thread.join()
                server.server_close()

    async def check_gallery(self, browser, port, built, width, height):
        page = await browser.new_page(viewport={"width": width, "height": height})
        gates = {"servers-mobile.png": asyncio.Event()}  # also used by the mobile hero

        async def delay(route):
            if urlsplit(route.request.url).netloc != f"127.0.0.1:{port}":
                await route.abort()
                return
            name = route.request.url.rsplit("/", 1)[-1]
            if name in gates:
                await gates[name].wait()
            await route.continue_()

        async def dimensions():
            return await image.evaluate(
                """i => ({height: i.getBoundingClientRect().height,
                           width: i.getBoundingClientRect().width,
                           complete: i.complete})"""
            )

        try:
            await page.route("**/*", delay)
            await page.goto(f"http://127.0.0.1:{port}", wait_until="domcontentloaded")
            await page.locator("#screens").scroll_into_view_if_needed()
            image = page.locator("#shot-img")
            await image.evaluate("(i) => i.decode()")
            tabs = await page.locator("[data-shot]").evaluate_all(
                "(tabs) => tabs.map(t => ({id:t.id, shot:t.dataset.shot, alt:t.dataset.alt}))"
            )
            # Start with the two most different aspect ratios, then exercise every other tab.
            order = ["servers-mobile", "add-server"] + [
                tab["shot"] for tab in tabs
                if tab["shot"] not in {"server-detail", "servers-mobile", "add-server"}
            ]
            for shot in order:
                with self.subTest(viewport=width, shot=shot):
                    tab = next(t for t in tabs if t["shot"] == shot)
                    gates.setdefault(shot + ".png", asyncio.Event())
                    if width < 700:
                        await page.locator("#shot-picker").select_option(tab["id"])
                    else:
                        await page.locator("#" + tab["id"]).click()
                    # Wait for the changed image to be pending before releasing the network.
                    await page.wait_for_function(
                        "shot => {const i=document.querySelector('#shot-img');"
                        "return i.getAttribute('src') === 'screenshots/'+shot+'.png' && !i.complete;}",
                        arg=shot, timeout=5000,
                    )
                    pending = await dimensions()
                    self.assertFalse(pending["complete"])
                    gates[shot + ".png"].set()
                    await image.evaluate("(i) => i.decode()")
                    loaded = await dimensions()
                    self.assertAlmostEqual(pending["height"], loaded["height"], delta=1)
                    self.assertAlmostEqual(pending["width"], loaded["width"], delta=1)
                    iw, ih = png_size(built / "screenshots" / (shot + ".png"))
                    self.assertAlmostEqual(
                        loaded["height"], (loaded["width"] - 2) * ih / iw + 2, delta=1
                    )
                    self.assertEqual(await image.get_attribute("width"), str(iw))
                    self.assertEqual(await image.get_attribute("height"), str(ih))
                    self.assertEqual(await image.get_attribute("alt"), tab["alt"])
                    self.assertEqual(await page.locator("#viewer").get_attribute("aria-labelledby"), tab["id"])
                    self.assertEqual(await page.locator("#shot-full").get_attribute("href"), f"screenshots/{shot}.png")
            # Warm return to the default image, including the desktop keyboard path.
            if width < 700:
                await page.locator("#shot-picker").select_option("tab-server-detail")
            else:
                await page.locator("#tab-settings-plugins").focus()
                await page.keyboard.press("ArrowDown")
                self.assertEqual(await page.evaluate("document.activeElement.id"), "tab-server-detail")
            await image.evaluate("(i) => i.decode()")
            self.assertEqual(await image.get_attribute("src"), "screenshots/server-detail.png")
            self.assertEqual(await page.locator("#viewer").get_attribute("aria-labelledby"), "tab-server-detail")
        finally:
            for gate in gates.values():
                gate.set()
            await page.close()

    async def check_no_js(self, browser, port, built):
        page = await browser.new_page(java_script_enabled=False)
        try:
            async def local_only(route):
                if urlsplit(route.request.url).netloc == f"127.0.0.1:{port}":
                    await route.continue_()
                else:
                    await route.abort()
            await page.route("**/*", local_only)
            await page.goto(f"http://127.0.0.1:{port}", wait_until="domcontentloaded")
            image = page.locator("#shot-img")
            await image.scroll_into_view_if_needed()
            width, height = png_size(built / "screenshots/server-detail.png")
            self.assertEqual(await image.get_attribute("width"), str(width))
            self.assertEqual(await image.get_attribute("height"), str(height))
            self.assertEqual(await page.locator("#shot-full").get_attribute("href"), "screenshots/server-detail.png")
        finally:
            await page.close()


if __name__ == "__main__":
    unittest.main()

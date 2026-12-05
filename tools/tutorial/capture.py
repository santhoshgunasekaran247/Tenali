"""Take the app screenshots used by the tutorial videos and the PDF guide.

Every step in web/src/content/tutorials/*.json that has a "screen" is opened in the sample
"tenali-demo" workspace and saved to tools/tutorial/.cache/screens/. Run seed_demo.py first.

    TENALI_DEMO_PASSWORD=... python tools/tutorial/capture.py [--only /portal/help]
"""
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

from playwright.sync_api import sync_playwright

import seed_demo

ROOT = Path(__file__).resolve().parents[2]
CONTENT = ROOT / "web" / "src" / "content" / "tutorials"
SCREENS = Path(__file__).resolve().parent / ".cache" / "screens"
VIEWPORT = {"width": 1440, "height": 900}
# Hide the floating assistant button and toasts so they do not cover the screen being explained.
QUIET_CSS = ".tenali-launcher, .floating-notice { display: none !important; }"


def screen_file(path: str) -> Path:
    return SCREENS / (path.strip("/").replace("/", "_") + ".png")


def screens_in_guides() -> list[str]:
    seen: list[str] = []
    for guide in sorted(CONTENT.glob("*.json")):
        for chapter in json.loads(guide.read_text(encoding="utf-8"))["chapters"]:
            for step in chapter["steps"]:
                if step.get("screen") and step["screen"] not in seen:
                    seen.append(step["screen"])
    return seen


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--only", action="append", help="capture only this screen path (repeatable)")
    args = parser.parse_args()
    if len(seed_demo.PASSWORD) < 12:
        sys.exit("Set TENALI_DEMO_PASSWORD for the demo owner account.")
    client = seed_demo.Client()
    seed_demo.sign_in(client)
    cookies = [{"name": c.name, "value": c.value, "url": seed_demo.WEB} for c in client.jar
               if c.name in {"tenali_session", "tenali_csrf"}]
    paths = args.only or screens_in_guides()
    SCREENS.mkdir(parents=True, exist_ok=True)
    with sync_playwright() as playwright:
        browser = playwright.chromium.launch(channel="msedge")
        context = browser.new_context(viewport=VIEWPORT, device_scale_factor=1.5, locale="en-IN")
        context.add_cookies(cookies)
        page = context.new_page()
        for path in paths:
            page.goto(f"{seed_demo.WEB}/c/{seed_demo.SLUG}{path}", wait_until="load")
            try:
                page.wait_for_load_state("networkidle", timeout=6000)
            except Exception:
                pass
            page.add_style_tag(content=QUIET_CSS)
            for attempt in range(2):
                try:
                    page.wait_for_function("!/Loading/.test(document.body.innerText)", timeout=20000)
                    break
                except Exception:
                    if attempt:
                        sys.exit(f"{path} was still loading after two tries; check the test API.")
                    page.reload(wait_until="load")
                    page.add_style_tag(content=QUIET_CSS)
            page.wait_for_timeout(1200)
            if "/login" in page.url:
                sys.exit(f"Not signed in when opening {path}; check the demo password.")
            page.screenshot(path=str(screen_file(path)))
            print("captured", path)
        browser.close()


if __name__ == "__main__":
    main()

"""Capture Collecta social sign-in screenshots.

Run twice: once against a server started WITH dummy Google+Apple
env vars (COLLECTA_SHOT_PREFIX=configured) and once against one
started with none (COLLECTA_SHOT_PREFIX=unconfigured).
Env:  COLLECTA_BASE (default http://127.0.0.1:5058),
      COLLECTA_SHOT_PREFIX (default "configured").
"""
import os

from playwright.sync_api import sync_playwright

BASE = os.environ.get("COLLECTA_BASE", "http://127.0.0.1:5058")
PREFIX = os.environ.get("COLLECTA_SHOT_PREFIX", "configured")
OUT = os.path.join(os.path.dirname(__file__), "screenshots-oauth-2026-12-12")
os.makedirs(OUT, exist_ok=True)


def shot(page, name):
    path = os.path.join(OUT, name)
    page.screenshot(path=path, full_page=True)
    print("saved", name)


def main():
    with sync_playwright() as pw:
        browser = pw.chromium.launch()
        for label, width, height in (
            ("390", 390, 844),
            ("440", 440, 956),
            ("desktop", 1440, 900),
        ):
            context = browser.new_context(viewport={"width": width, "height": height})
            page = context.new_page()
            page.goto(f"{BASE}/login")
            page.wait_for_load_state("networkidle")
            shot(page, f"login-{PREFIX}-{label}.png")
            if PREFIX == "configured" and label == "390":
                page.goto(f"{BASE}/signup")
                page.wait_for_load_state("networkidle")
                shot(page, f"signup-{PREFIX}-{label}.png")
            context.close()
        browser.close()


if __name__ == "__main__":
    main()

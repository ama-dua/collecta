"""Capture the congratulations feature against the seeded demo DB.

Each viewport walks a different demo member through the real
flow: add contact details on the member edit form, record the
payment that completes their dues, land on the congratulations
screen, then return to the dues-year page where the Congratulate
action now shows on their row.

Expects the app running at BASE with the demo data seeded.
Run:  python take_screenshots_congrats.py
"""
import os

from playwright.sync_api import sync_playwright

BASE = os.environ.get("COLLECTA_BASE", "http://127.0.0.1:5059")
OUT = os.path.join(os.path.dirname(__file__), "screenshots-congrats-2026-12-12")
os.makedirs(OUT, exist_ok=True)


def shot(page, name):
    path = os.path.join(OUT, name)
    page.screenshot(path=path, full_page=True)
    print("saved", name)


def flow(page, suffix, member_name, phone, email, amount, edit_shot):
    page.goto(f"{BASE}/login")
    page.fill("input[name=email]", "demo@collecta.app")
    page.fill("input[name=password]", "demo1234")
    page.click("button[type=submit]")
    page.wait_for_url("**/dashboard")

    page.click("a.linkcard")
    page.wait_for_load_state("networkidle")

    # Add contact details through the new member edit form.
    page.locator("li", has_text=member_name).locator("text=Edit").click()
    page.wait_for_load_state("networkidle")
    page.fill("input[name=phone]", phone)
    page.fill("input[name=email]", email)
    if edit_shot:
        shot(page, f"member-edit-{suffix}.png")
    page.click("button[type=submit]")
    page.wait_for_load_state("networkidle")

    page.click("text=Open year")
    page.wait_for_load_state("networkidle")
    year_url = page.url

    # Record the payment that completes this member's dues.
    page.locator(".memberrow", has_text=member_name).locator(
        "text=Record payment"
    ).click()
    page.wait_for_load_state("networkidle")
    page.fill("input[name=amount]", amount)
    page.fill("input[name=date]", "2026-12-10")
    page.click("button[type=submit]")
    page.wait_for_url("**/congratulate")
    shot(page, f"congratulations-{suffix}.png")

    page.click("text=Done")
    page.wait_for_url(year_url)
    shot(page, f"dues-year-congratulate-{suffix}.png")


def main():
    with sync_playwright() as pw:
        browser = pw.chromium.launch()
        # Juliana has $165 of $180 — one $15 payment completes her.
        phone390 = browser.new_context(viewport={"width": 390, "height": 844})
        flow(
            phone390.new_page(), "390", "Juliana Addo",
            "+1 (612) 555-0142", "juliana.addo@example.com", "15", True,
        )
        # Dorcas has $120 of $180 — one $60 payment completes her.
        phone440 = browser.new_context(viewport={"width": 440, "height": 956})
        flow(
            phone440.new_page(), "440", "Dorcas Ampofo",
            "612 555 0117", "dorcas.ampofo@example.com", "60", True,
        )
        # Mercy owes $50 of her $150 upfront rate.
        desktop = browser.new_context(viewport={"width": 1440, "height": 900})
        flow(
            desktop.new_page(), "desktop", "Mercy Tetteh",
            "(612) 555-0193", "mercy.tetteh@example.com", "50", False,
        )
        browser.close()


if __name__ == "__main__":
    main()

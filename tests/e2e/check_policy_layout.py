"""Run with uv run --with playwright python -m tests.e2e.check_policy_layout OUTPUT_DIR."""

import argparse
import os
from pathlib import Path

from playwright.sync_api import sync_playwright

from tests.unit.test_policy_page import render


def check(output_dir: Path):
    output_dir.mkdir(parents=True, exist_ok=True)
    with sync_playwright() as playwright:
        chrome = Path("/Applications/Google Chrome.app/Contents/MacOS/Google Chrome")
        executable = os.getenv("CHROMIUM_PATH") or (str(chrome) if chrome.exists() else None)
        browser = playwright.chromium.launch(executable_path=executable)
        for label, width in [("desktop", 1440), ("phone", 390)]:
            page = browser.new_page(viewport={"width": width, "height": 900}, has_touch=label == "phone")
            page.set_content(render())
            page.locator("#provider-docs summary").focus()
            page.keyboard.press("Enter")
            assert page.locator("#provider-docs table").is_visible()
            assert page.evaluate("document.documentElement.scrollWidth <= innerWidth")
            positions = page.locator("details[open] thead tr").evaluate_all(
                "rows => rows.map(row => Array.from(row.cells, c => c.getBoundingClientRect().x))"
            )
            assert len(positions) == 2 and positions[0] == positions[1]
            assert page.locator("details[open] td .seg").evaluate_all(
                "segs => segs.every(s => s.getBoundingClientRect().right <= s.closest('td').getBoundingClientRect().right)"
            )
            if label == "phone":
                assert page.locator("#provider-docs .scroll-x").evaluate("e => e.scrollWidth > e.clientWidth")
            page.screenshot(path=output_dir / f"policy-{label}.png", full_page=True)
            page.close()
        browser.close()


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("output_dir", type=Path)
    check(parser.parse_args().output_dir)

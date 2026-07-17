"""Render every screen in a real browser, capture console errors, screenshot.

Not part of the test suite (it needs a browser); this is the visual check the
brief asks for, and it's the only way to know the JS actually runs rather than
merely parses.
"""

import subprocess
import sys
import time

from playwright.sync_api import sync_playwright

PORT = 8899
DATA = "/tmp/dash"
OUT = "/tmp/shots"

subprocess.run(["mkdir", "-p", OUT], check=True)
subprocess.run(
    [sys.executable, "scripts/seed.py", "--data-dir", DATA, "--reset"],
    check=True,
    capture_output=True,
)

server = subprocess.Popen(
    [sys.executable, "-m", "queuectl_web", "--port", str(PORT), "--data-dir", DATA],
    stdout=subprocess.DEVNULL,
    stderr=subprocess.DEVNULL,
)
time.sleep(2)

errors = []
shots = []

try:
    with sync_playwright() as p:
        browser = p.chromium.launch()

        def grab(name, path="/", theme="light", width=1600, height=1000, prep=None):
            page = browser.new_page(
                viewport={"width": width, "height": height},
                color_scheme=theme,
                device_scale_factor=2,
            )
            page.on(
                "console",
                lambda m: errors.append(f"[{name}] console.{m.type}: {m.text}")
                if m.type == "error"
                else None,
            )
            page.on("pageerror", lambda e: errors.append(f"[{name}] pageerror: {e}"))
            page.goto(f"http://127.0.0.1:{PORT}{path}", wait_until="domcontentloaded")
            page.wait_for_timeout(1800)
            if prep:
                prep(page)
                page.wait_for_timeout(700)
            out = f"{OUT}/{name}.png"
            page.screenshot(path=out)
            shots.append(out)
            page.close()

        grab("01-overview-light", "/#/overview", "light")
        grab("02-overview-dark", "/#/overview", "dark")
        grab("03-jobs", "/#/jobs", "light")
        grab("04-dlq", "/#/dlq", "light")
        grab("05-config", "/#/config", "light")
        grab("06-enqueue", "/#/enqueue", "dark")
        grab("07-workers", "/#/workers", "light")
        grab(
            "08-drawer-backoff",
            "/#/jobs",
            "light",
            prep=lambda pg: pg.click('.strip[data-state="failed"]'),
        )
        grab(
            "09-drawer-dead",
            "/#/dlq",
            "dark",
            prep=lambda pg: pg.click(".strip--dlq .strip__cmd"),
        )
        grab("10-mobile", "/#/jobs", "light", width=380, height=820)
        grab("11-mobile-overview", "/#/overview", "dark", width=380, height=820)
        browser.close()
finally:
    server.terminate()
    server.wait(timeout=10)

print(f"screenshots: {len(shots)}")
for s in shots:
    print("  ", s)
print(f"\nconsole errors: {len(errors)}")
for e in errors:
    print("  !!", e)
sys.exit(1 if errors else 0)

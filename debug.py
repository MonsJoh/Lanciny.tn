"""
Debug script - dumps TanitJobs page HTML so we can find the real selectors
Run this first, then check debug_output/page.html
"""

import asyncio
import random
from pathlib import Path
from playwright.async_api import async_playwright

URL = "https://www.tanitjobs.com/offres-emploi/"

USER_AGENTS = [
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/122.0.0.0 Safari/537.36",
    "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/121.0.0.0 Safari/537.36",
]

async def main():
    Path("debug_output").mkdir(exist_ok=True)

    async with async_playwright() as p:
        browser = await p.chromium.launch(
            headless=False,  # Show browser so you can see what's happening
            args=["--no-sandbox", "--disable-blink-features=AutomationControlled"]
        )
        context = await browser.new_context(
            user_agent=random.choice(USER_AGENTS),
            viewport={"width": 1280, "height": 800},
            locale="fr-TN",
            timezone_id="Africa/Tunis",
        )
        await context.add_init_script("""
            Object.defineProperty(navigator, 'webdriver', { get: () => undefined });
        """)

        page = await context.new_page()

        print(f"→ Navigating to {URL} ...")
        await page.goto(URL, wait_until="domcontentloaded", timeout=40000)
        await asyncio.sleep(3)  # Let JS render after DOM loads

        # Wait a bit for JS to render
        await asyncio.sleep(4)

        # Scroll down to trigger lazy loading
        for _ in range(5):
            await page.mouse.wheel(0, 500)
            await asyncio.sleep(0.8)

        # Save full HTML
        html = await page.content()
        with open("debug_output/page.html", "w", encoding="utf-8") as f:
            f.write(html)
        print(f"✓ Saved full HTML to debug_output/page.html ({len(html)} chars)")

        # Try to find all <a> tags containing job-related hrefs
        all_links = await page.eval_on_selector_all(
            "a[href]",
            "els => els.map(el => ({ href: el.href, text: el.innerText.trim().slice(0, 80), classes: el.className }))"
        )

        job_links = [l for l in all_links if any(k in l["href"] for k in ["/offre", "/job", "/emploi", "/poste"])]
        print(f"\n✓ Found {len(job_links)} potential job links:")
        for l in job_links[:20]:
            print(f"   {l['href']}")
            print(f"   text={l['text']!r}  classes={l['classes']!r}")
            print()

        # Dump all unique class names on the page for selector hunting
        all_classes = await page.eval_on_selector_all(
            "*[class]",
            "els => [...new Set(els.flatMap(el => [...el.classList]))].sort()"
        )
        with open("debug_output/classes.txt", "w") as f:
            f.write("\n".join(all_classes))
        print(f"✓ Saved {len(all_classes)} unique CSS classes to debug_output/classes.txt")

        # Screenshot
        await page.screenshot(path="debug_output/screenshot.png", full_page=True)
        print("✓ Screenshot saved to debug_output/screenshot.png")

        await browser.close()
        print("\nDone. Check debug_output/ folder.")

if __name__ == "__main__":
    asyncio.run(main())
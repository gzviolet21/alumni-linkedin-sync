"""Create a reusable LinkedIn Playwright session file for optional '--mode browser' or '--mode hybrid' runs.

Note: Default '--mode search' does NOT require a LinkedIn session or Playwright.
"""

import asyncio
import os

from dotenv import load_dotenv
from linkedin_scraper import BrowserManager

from sync_alumni_linkedin import is_authwall_or_challenge


async def main() -> None:
    load_dotenv()
    session_file = os.getenv("LINKEDIN_SESSION_FILE", "session.json")

    async with BrowserManager(headless=False) as browser:
        await browser.page.goto("https://www.linkedin.com/login")
        print("Log in to LinkedIn manually in the opened browser window.")
        print("Wait until your LinkedIn home/feed page is fully loaded.")
        input("When you are fully logged in, come back here and press Enter...")

        current_url = browser.page.url or ""
        title = await browser.page.title()
        if is_authwall_or_challenge(current_url, title):
            raise RuntimeError(
                f"Browser still appears to be on a login or verification page ({current_url}). "
                "Complete login manually in the browser before saving the session."
            )

        await browser.save_session(session_file)
        print(f"Saved LinkedIn session to {session_file}")


if __name__ == "__main__":
    asyncio.run(main())

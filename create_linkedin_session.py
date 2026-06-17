import os

from dotenv import load_dotenv
from linkedin_scraper import BrowserManager


async def main() -> None:
    load_dotenv()
    session_file = os.getenv("LINKEDIN_SESSION_FILE", "session.json")

    async with BrowserManager(headless=False) as browser:
        await browser.page.goto("https://www.linkedin.com/login")
        print("Log in to LinkedIn in the browser window.")
        print("Wait until your LinkedIn home/feed page is fully loaded.")
        input("When you are fully logged in, come back here and press Enter...")
        await browser.save_session(session_file)
        print(f"Saved LinkedIn session to {session_file}")


if __name__ == "__main__":
    import asyncio

    asyncio.run(main())

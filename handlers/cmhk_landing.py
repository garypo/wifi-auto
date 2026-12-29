#!/usr/bin/env python3
"""
Handler for the 'Wi-Fi.HK via CMHK' captive portal
(China Mobile Hong Kong 'govwifihotspot' platform).

Portal flow (captured 2026-12-29 by portal_debug.py):
  1. Any HTTP probe gets a 302 to
     https://govwifihotspot.wifi.hk.chinamobile.com/auth?...reason=Un-Auth-Captive...
  2. That auth URL JS-redirects to /en/landing (title " WiFi Login",
     body id "cmhk-default"), which shows the Terms and Conditions.
  3. The single control is
        <a id="connect-btn"> <a class="btn-social-login-method
        btn btn-lg cmhk-pink" href="/en/connect">Agree and Connect</a>
     Clicking it navigates to /en/connect, which performs the actual
     authorisation with the AC controller.
  4. After that, Internet works (the original StartURL gets ?res=success).

Notes:
  - The hotspot SSID itself contains invisible characters (a leading
    space and a zero-width space in " Wi​-Fi.HK via CMHK"); use
    portal_debug.py --fuzzy or exact-escaped SSIDs in config.
  - If the /en/connect page ever changes layout, re-run:
        portal_debug.py capture --hotspot "Wi-Fi.HK via CMHK" --fuzzy
    and adjust the selectors below (also see artifacts' controls.json).
"""

import logging
import os
import re
import subprocess
import time
from typing import Optional

from handlers.base import BasePortalHandler, register_handler

logger = logging.getLogger(__name__)

PORTAL_HOST = "govwifihotspot.wifi.hk.chinamobile.com"
PROBE_URL = "http://connectivitycheck.gstatic.com/generate_204"

CONNECT_XPATHS = [
    "//a[contains(@href, '/connect')]",
    "//a[contains(@class, 'cmhk-pink')]",
    "//li[@id='connect-btn']//a",
]

# Buttons that a connect/success page may show after authorisation
CONTINUE_TEXT_RE = re.compile(
    r"(agree|accept|connect|continue|done|enter|start|go\s*online|"
    r"確定|接受|同意|連接|連線|繼續)",
    re.IGNORECASE,
)


@register_handler
class CmhkLandingHandler(BasePortalHandler):
    """Handler for the Wi-Fi.HK via CMHK captive portal using Chrome."""

    name = "cmhk_landing"

    def __init__(self, iface: str = "wlan0", timeout: int = 90):
        super().__init__(iface, timeout)
        self._chrome_proc = None

    # ------------------------------------------------------------------ #

    def detect(self) -> bool:
        """True if an HTTP probe redirects to the CMHK portal."""
        try:
            result = subprocess.run(
                ["curl", "-s", "--connect-timeout", "10",
                 "-D", "-", "-o", "/dev/null", "http://1.1.1.1/"],
                capture_output=True, text=True, timeout=15
            )
            headers = result.stdout.lower()
            if "chinamobile.com" in headers or PORTAL_HOST in headers:
                logger.info("CMHK portal detected (redirect)")
                return True
        except Exception as e:
            logger.debug(f"CMHK detect error: {e}")
        return False

    # ------------------------------------------------------------------ #

    def handle(self) -> bool:
        logger.info("Handling CMHK (Wi-Fi.HK via CMHK) portal via Chrome...")

        browser = self._start_chrome()
        if not browser:
            return False

        try:
            # Step 1: trigger the redirect to the portal
            if not self._go_to_portal(browser):
                return False

            # Step 2: agree and connect on the landing page
            if not self._click_agree_and_connect(browser):
                return False

            # Step 3: wait through the connect/success stage for Internet
            return self._wait_for_internet(browser)

        except Exception as e:
            logger.error(f"CMHK handler error: {e}", exc_info=True)
            return False
        finally:
            self._stop_chrome(browser)

    # ------------------------------------------------------------------ #

    def _go_to_portal(self, browser) -> bool:
        """Navigate the probe URL and wait for the CMHK landing page."""
        from selenium.webdriver.support.ui import WebDriverWait
        from selenium.common.exceptions import TimeoutException

        from connectivity import ConnectivityChecker
        checker = ConnectivityChecker(iface=self.iface)

        logger.info(f"Navigating to {PROBE_URL}...")
        try:
            browser.get(PROBE_URL)
        except Exception as e:
            logger.warning(f"Navigation exception (page may still load): {e}")

        url = self._await_ready(browser)
        logger.info(f"After probe: url={url}")

        # Already online / portal not triggered?
        if PORTAL_HOST not in url:
            # Might still be redirecting; give it a couple of seconds
            for _ in range(3):
                time.sleep(2)
                url = browser.current_url or ""
                if PORTAL_HOST in url:
                    break
            else:
                if checker.has_internet():
                    logger.info("No portal redirect and Internet works "
                                "(already authenticated)")
                    return False  # handled: caller sees connection works
                logger.error(f"Unexpected page, no CMHK portal: {url[:120]}")
                return False

        # Wait for the landing page DOM (auth page JS-redirects there)
        deadline = time.time() + 20
        while time.time() < deadline:
            u = browser.current_url or ""
            t = browser.title or ""
            if "/landing" in u or "cmhk" in (t + u).lower():
                logger.info(f"Landing page reached: url={u} title={t!r}")
                return True
            time.sleep(1)
        # The auth URL itself may render a connect button too; be tolerant
        logger.info(f"Proceeding without explicit landing URL "
                    f"(url={browser.current_url})")
        return True

    def _click_agree_and_connect(self, browser) -> bool:
        """Find and click the 'Agree and Connect' control."""
        from selenium.webdriver.common.by import By
        from selenium.common.exceptions import WebDriverException

        for xpath in CONNECT_XPATHS:
            try:
                elems = browser.find_elements(By.XPATH, xpath)
                for el in elems:
                    try:
                        if el.is_displayed():
                            logger.info(f"Clicking 'Agree and Connect' "
                                        f"({xpath})...")
                            try:
                                el.click()
                            except WebDriverException:
                                # Headless sometimes refuses native clicks
                                browser.execute_script("arguments[0].click();",
                                                       el)
                            return True
                    except WebDriverException as e:
                        logger.debug(f"Click attempt failed: {e}")
            except WebDriverException as e:
                logger.debug(f"Locate attempt {xpath} failed: {e}")

        # Last resort: navigate the /connect href directly
        try:
            href = browser.execute_script(
                "var a = document.querySelector('#connect-btn a');"
                "return a ? a.href : null;")
            if href:
                logger.info(f"Navigating connect href directly: {href}")
                browser.get(href)
                return True
        except Exception as e:
            logger.debug(f"Direct href navigation failed: {e}")

        logger.error("Could not find 'Agree and Connect' control")
        return False

    def _wait_for_internet(self, browser) -> bool:
        """
        After clicking connect, the portal authorises the session. Watch
        for Internet; meanwhile click through 'continue/done' style pages
        if the portal shows any (e.g. consent or advertisement pages).
        """
        from selenium.webdriver.common.by import By
        from selenium.webdriver.support.ui import WebDriverWait
        from selenium.common.exceptions import WebDriverException

        from connectivity import ConnectivityChecker
        checker = ConnectivityChecker(iface=self.iface)

        url = self._await_ready(browser)
        logger.info(f"After agree: url={url} title={browser.title!r}")

        deadline = time.time() + self.timeout
        clicked = 0
        while time.time() < deadline:
            if checker.has_internet():
                logger.info("Internet available after connect! "
                            "(portal authorised)")
                return True

            # Look for a continuation button; click at most a few times
            if clicked < 5:
                try:
                    elems = browser.find_elements(By.XPATH,
                                                  "//button | //a")
                    for el in elems:
                        try:
                            text = (el.text or "").strip()
                            if (el.is_displayed() and text
                                    and CONTINUE_TEXT_RE.search(text)):
                                logger.info(f"Clicking continuation "
                                            f"control: {text[:40]!r}")
                                browser.execute_script(
                                    "arguments[0].click();", el)
                                clicked += 1
                                time.sleep(3)
                                break
                        except WebDriverException:
                            continue
                except WebDriverException:
                    pass

            time.sleep(3)

        logger.warning("Timed out waiting for Internet after connect")
        return False

    def _await_ready(self, browser) -> str:
        """Wait for document readyState complete, return current URL."""
        from selenium.webdriver.support.ui import WebDriverWait
        from selenium.common.exceptions import TimeoutException
        try:
            WebDriverWait(browser, 15).until(
                lambda d: d.execute_script(
                    "return document.readyState") == "complete")
        except TimeoutException:
            logger.warning("Page load timeout, continuing anyway...")
        return browser.current_url or ""

    # ------------------------------------------------------------------ #
    # Chrome plumbing (same, proven setup used by wifi_hk / portal_debug)
    # ------------------------------------------------------------------ #

    CHROMEDRIVER_PATHS = [
        "/usr/local/bin/chromedriver-snap",
        "/usr/local/bin/chromedriver",
    ]
    CHROME_BINARY_PATHS = [
        "/snap/bin/chromium",
        "/usr/bin/chromium",
        "/usr/bin/chromium-browser",
        "/usr/bin/google-chrome",
        "/usr/bin/google-chrome-stable",
        "/opt/chrome/chrome-linux64/chrome",
    ]

    def _start_chrome(self):
        from selenium import webdriver
        from selenium.webdriver.chrome.options import Options
        from selenium.webdriver.chrome.service import Service

        driver = next((p for p in self.CHROMEDRIVER_PATHS
                       if os.path.isfile(p)), None)
        browser = next((p for p in self.CHROME_BINARY_PATHS
                        if os.path.isfile(p)), None)
        if not driver or not browser:
            logger.error("chromedriver / chrome binary not found")
            return None

        self._chrome_proc = subprocess.Popen(
            [
                browser,
                "--headless=new",
                "--no-sandbox",
                "--disable-dev-shm-usage",
                "--disable-gpu",
                "--ignore-ssl-errors=yes",
                "--ignore-certificate-errors",
                "--window-size=1440,900",
                "--remote-debugging-port=9222",
                "--remote-debugging-address=127.0.0.1",
            ],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
        time.sleep(3)

        opts = Options()
        opts.add_argument("--no-sandbox")
        opts.add_argument("--disable-dev-shm-usage")
        opts.add_argument("--ignore-ssl-errors=yes")
        opts.add_argument("--ignore-certificate-errors")
        opts.debugger_address = "127.0.0.1:9222"
        opts.page_load_strategy = "eager"
        service = Service(executable_path=driver)
        browser_obj = webdriver.Chrome(service=service, options=opts)
        browser_obj.set_page_load_timeout(30)
        logger.debug(f"Chrome started (browser={browser}, driver={driver})")
        return browser_obj

    def _stop_chrome(self, browser=None):
        try:
            if browser:
                browser.quit()
        except Exception:
            pass
        if self._chrome_proc:
            proc, self._chrome_proc = self._chrome_proc, None
            try:
                proc.terminate()
                proc.wait(timeout=5)
            except Exception:
                try:
                    proc.kill()
                except Exception:
                    pass

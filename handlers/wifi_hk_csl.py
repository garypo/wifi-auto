#!/usr/bin/env python3
"""
Handler for "Wi-Fi.HK via CSL" captive portal.

This is a WISPr-based captive portal operated by csl (HKT). The flow is:

1. HTTP probe to any external URL -> 302 redirect to
   https://hotspot3.cslwifi.com/ulogin.jsp?UI=...&UURL=...&MA=<mac>&RN=...&OS=...&SSID=...&APMAC=...
2. GET the ulogin.jsp URL (with a cookie jar) -> 302 to a welcome page,
   setting session cookies (os, airnasport, SID).
3. GET the welcome page -> 200 with a "free 60-minute WiFi" registration form.
4. POST /OnlineSubscription/WifiSpecialZone/mobile with
   so_step=40&so_planid=276&so_fail=D1 -> 302 to newpass.jsp, which sets the
   login cookies and enables Internet access.

The whole flow is cookie-driven, so we use curl with a cookie jar.
"""

import logging
import time
import subprocess
import re
import tempfile
import os
import urllib.parse
from typing import Optional
from handlers.base import BasePortalHandler, register_handler

logger = logging.getLogger(__name__)


@register_handler
class WifiHkCslHandler(BasePortalHandler):
    """Handler for Wi-Fi.HK via CSL (WISPr) captive portal."""

    name = "wifi_hk_csl"

    PROBE_URL = "http://1.1.1.1/"
    # The WISPr login endpoint (host may vary; we follow the redirect).
    SUBSCRIBE_PATH = "/OnlineSubscription/WifiSpecialZone/mobile"

    def detect(self) -> bool:
        """Check if we're on the CSL captive portal."""
        try:
            result = subprocess.run(
                ['curl', '-s', '--connect-timeout', '10',
                 '-D', '-', '-o', '/dev/null', self.PROBE_URL],
                capture_output=True, text=True, timeout=15
            )
            headers = result.stdout.lower()
            if 'cslwifi.com' in headers or 'wispr' in headers:
                logger.info("CSL portal detected (redirect)")
                return True
            # Check body for WISPr XML signature
            result2 = subprocess.run(
                ['curl', '-s', '--connect-timeout', '10', self.PROBE_URL],
                capture_output=True, text=True, timeout=15
            )
            if 'WISPAccessGatewayParam' in result2.stdout \
                    or 'cslwifi.com' in result2.stdout:
                logger.info("CSL portal detected (body)")
                return True
        except Exception as e:
            logger.debug(f"Detect error: {e}")
        return False

    def _get_redirect_url(self) -> Optional[str]:
        """Get the ulogin.jsp redirect URL from the HTTP probe."""
        for attempt in range(3):
            try:
                result = subprocess.run(
                    ['curl', '-s', '--connect-timeout', '10',
                     '-D', '-', '-o', '/dev/null', self.PROBE_URL],
                    capture_output=True, text=True, timeout=15
                )
                match = re.search(r'Location:\s*(\S+)',
                                  result.stdout, re.IGNORECASE)
                if match:
                    return match.group(1).strip()
            except Exception as e:
                logger.debug(f"Get redirect attempt {attempt+1}: {e}")
            time.sleep(2)
        return None

    def _curl(self, args: list, timeout: int = 20) -> tuple:
        """Run curl, return (returncode, stdout)."""
        try:
            result = subprocess.run(
                ['curl', '-s', '-k', '--connect-timeout', '10'] + args,
                capture_output=True, text=True, timeout=timeout
            )
            return result.returncode, result.stdout
        except Exception as e:
            logger.debug(f"curl error: {e}")
            return -1, ""

    def handle(self) -> bool:
        """Handle the CSL captive portal."""
        logger.info("Handling Wi-Fi.HK via CSL captive portal...")

        # Use a temp cookie jar to maintain the session
        cookie_jar = os.path.join(tempfile.gettempdir(),
                                  f"csl_cookies_{os.getpid()}.txt")
        try:
            # Step 1: Get the ulogin.jsp redirect URL
            redirect_url = self._get_redirect_url()
            if not redirect_url:
                logger.error("Could not get CSL portal redirect URL")
                return False

            logger.info(f"Portal URL: {redirect_url[:120]}")

            # Step 2: Follow the redirect chain with cookies.
            # GET ulogin.jsp -> 302 welcome.jsp (sets session cookies)
            rc, _ = self._curl(
                ['-c', cookie_jar, '-b', cookie_jar,
                 '-D', '-', '-o', '/dev/null', redirect_url]
            )
            time.sleep(1)

            # Step 3: POST the free-WiFi subscription form.
            # This is the accept action for the 60-minute free WiFi.
            post_data = urllib.parse.urlencode({
                'so_step': '40',
                'so_planid': '276',
                'so_fail': 'D1',
            })

            # The subscription endpoint is on the same host as the redirect.
            parsed = urllib.parse.urlparse(redirect_url)
            host = f"{parsed.scheme}://{parsed.netloc}"
            subscribe_url = host + self.SUBSCRIBE_PATH

            logger.info(f"Submitting subscription to {subscribe_url}")
            rc, out = self._curl(
                ['-c', cookie_jar, '-b', cookie_jar,
                 '-D', '-', '-o', '/dev/null',
                 '-X', 'POST',
                 '-H', 'Content-Type: application/x-www-form-urlencoded',
                 '-d', post_data,
                 subscribe_url]
            )
            logger.debug(f"Subscribe response headers: {out[:300]}")

            # Step 4: Follow the newpass.jsp redirect to complete login
            rc, out = self._curl(
                ['-c', cookie_jar, '-b', cookie_jar,
                 '-D', '-', '-o', '/dev/null',
                 f"{host}/newpass.jsp"]
            )
            logger.debug(f"newpass response headers: {out[:300]}")

            # Step 5: Verify connectivity (poll, provisioning can be slow)
            from connectivity import ConnectivityChecker
            checker = ConnectivityChecker(iface=self.iface)
            deadline = time.time() + 30
            while time.time() < deadline:
                if checker.has_internet():
                    logger.info("CSL portal handled successfully!")
                    return True
                time.sleep(3)

            logger.warning("Portal handled but no Internet connectivity")
            return False

        finally:
            # Clean up the cookie jar
            try:
                if os.path.exists(cookie_jar):
                    os.remove(cookie_jar)
            except Exception:
                pass

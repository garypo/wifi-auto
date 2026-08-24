#!/usr/bin/env python3
"""
Handler for JudWiFi (Judiciary WiFi) captive portal.

The JudWiFi portal is a Cisco IOS captive portal (not the legacy
wifi1.judiciary.hk login). The flow is:

1. HTTP probe to any external URL -> the Cisco IOS HTTP server returns a
   "JudWiFi Service" page (title "JudWiFi Service") with an Accept button.
2. The Accept button's submitAction() sets buttonClicked=4 and submits the
   form to the redirect URL (https://virtual.judiciary.hk/login.html?...).
3. POST buttonClicked=4&redirect_url=<url>&err_flag=0 to that URL accepts
   the terms and enables Internet access.
"""

import logging
import time
import subprocess
import re
import urllib.parse
from typing import Optional
from handlers.base import BasePortalHandler, register_handler

logger = logging.getLogger(__name__)


@register_handler
class JudWiFiHandler(BasePortalHandler):
    """Handler for JudWiFi (Cisco IOS) captive portal."""

    name = "judwifi"

    PORTAL_TITLE = "JudWiFi Service"
    PROBE_URL = "http://1.1.1.1/"
    # The Cisco IOS portal redirects here for the accept form.
    LOGIN_URL = "https://virtual.judiciary.hk/login.html"

    def detect(self) -> bool:
        """Check if we're on a JudWiFi captive portal."""
        try:
            result = subprocess.run(
                ['curl', '-s', '--connect-timeout', '10',
                 '-D', '-', '-o', '/dev/null', self.PROBE_URL],
                capture_output=True, text=True, timeout=15
            )
            headers = result.stdout.lower()
            if 'judiciary.hk' in headers or 'virtual.judiciary' in headers:
                logger.info("JudWiFi portal detected (redirect)")
                return True
            # Also check the body for the Cisco IOS portal signature
            result2 = subprocess.run(
                ['curl', '-s', '--connect-timeout', '10', self.PROBE_URL],
                capture_output=True, text=True, timeout=15
            )
            if 'JudWiFi' in result2.stdout or 'buttonClicked' in result2.stdout:
                logger.info("JudWiFi portal detected (body)")
                return True
        except Exception as e:
            logger.debug(f"Detect error: {e}")
        return False

    def _get_redirect_url(self) -> Optional[str]:
        """Get the portal redirect URL from the HTTP probe Location header."""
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

    def handle(self) -> bool:
        """Handle the JudWiFi captive portal."""
        logger.info("Handling JudWiFi captive portal...")

        # Step 1: Get the redirect URL (the accept form location)
        redirect_url = self._get_redirect_url()
        if not redirect_url:
            # Fall back to the known login URL
            redirect_url = self.LOGIN_URL
            logger.info(f"No redirect found, using {redirect_url}")

        logger.info(f"Portal URL: {redirect_url[:100]}")

        # Step 2: POST the accept action (buttonClicked=4)
        # The Cisco IOS portal accepts terms via a POST with buttonClicked=4.
        post_data = urllib.parse.urlencode({
            'buttonClicked': '4',
            'redirect_url': self.PROBE_URL,
            'err_flag': '0',
        })

        logger.info(f"Submitting accept to {redirect_url[:100]}")
        try:
            result = subprocess.run(
                ['curl', '-s', '--connect-timeout', '10', '-k',
                 '-X', 'POST',
                 '-H', 'Content-Type: application/x-www-form-urlencoded',
                 '-d', post_data,
                 redirect_url],
                capture_output=True, text=True, timeout=20
            )
            logger.debug(f"Accept response: {result.stdout[:200]}")
        except Exception as e:
            logger.error(f"Accept POST failed: {e}")
            return False

        # Step 3: Verify connectivity (poll, provisioning can be slow)
        from connectivity import ConnectivityChecker
        checker = ConnectivityChecker(iface=self.iface)
        deadline = time.time() + 30
        while time.time() < deadline:
            if checker.has_internet():
                logger.info("JudWiFi portal handled successfully!")
                return True
            time.sleep(3)

        logger.warning("Portal handled but no Internet connectivity")
        return False

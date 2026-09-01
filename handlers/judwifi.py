#!/usr/bin/env python3
"""
Handler for JudWiFi (Judiciary WiFi) captive portal.

The JudWiFi portal uses a Web Authentication Redirect (meta-refresh in the
body, not an HTTP Location header). The flow is:

1. HTTP probe to any external URL -> the portal returns HTTP 200 with a
   <META http-equiv="refresh" content="1; URL=https://wifi1.judiciary.hk:20000/index.html?RedirectUrl=...">
2. The login page at wifi1.judiciary.hk:20000 has a form with anonymous=ENABLE
   and two checkboxes (checkbox, checkbox1) that must be checked.
3. POST to https://wifi1.judiciary.hk:20000/login with:
   username=&password=&RedirectUrl=<url>&anonymous=ENABLE&anonymousurl=
   &checkbox=on&checkbox1=on&accesscode=
4. The portal authenticates the session and internet becomes available.

Note: The portal also supports a Cisco IOS style (virtual.judiciary.hk with
buttonClicked=4) at some locations. This handler tries the wifi1.judiciary.hk
method first (meta-refresh redirect), then falls back to the Cisco IOS method.
"""

import logging
import time
import subprocess
import re
import urllib.parse
import tempfile
import os
from typing import Optional
from handlers.base import BasePortalHandler, register_handler

logger = logging.getLogger(__name__)


@register_handler
class JudWiFiHandler(BasePortalHandler):
    """Handler for JudWiFi captive portal (wifi1.judiciary.hk)."""

    name = "judwifi"

    PROBE_URL = "http://1.1.1.1/"
    LOGIN_HOST = "wifi1.judiciary.hk:20000"
    LOGIN_URL = f"https://{LOGIN_HOST}/login"
    LOGIN_PAGE_URL = f"https://{LOGIN_HOST}/login.html"

    def detect(self) -> bool:
        """Check if we're on a JudWiFi captive portal."""
        try:
            result = subprocess.run(
                ['curl', '-s', '--connect-timeout', '10', self.PROBE_URL],
                capture_output=True, text=True, timeout=15
            )
            body = result.stdout
            if 'judiciary.hk' in body.lower() or 'JudWiFi' in body:
                logger.info("JudWiFi portal detected")
                return True
            # Also check headers for redirect
            result2 = subprocess.run(
                ['curl', '-s', '--connect-timeout', '10',
                 '-D', '-', '-o', '/dev/null', self.PROBE_URL],
                capture_output=True, text=True, timeout=15
            )
            if 'judiciary.hk' in result2.stdout.lower():
                logger.info("JudWiFi portal detected (redirect header)")
                return True
        except Exception as e:
            logger.debug(f"Detect error: {e}")
        return False

    def _get_portal_url(self) -> Optional[str]:
        """
        Get the portal URL from the HTTP probe response.

        The JudWiFi portal returns HTTP 200 (not 302) with a meta-refresh
        redirect in the body:
        <META http-equiv="refresh" content="1; URL=https://wifi1.judiciary.hk:20000/index.html?RedirectUrl=...">

        Some locations use HTTP 302 with a Location header instead.
        """
        for attempt in range(3):
            try:
                # Get headers first
                result = subprocess.run(
                    ['curl', '-s', '--connect-timeout', '10',
                     '-D', '-', '-o', '/dev/null', self.PROBE_URL],
                    capture_output=True, text=True, timeout=15
                )
                # Check for Location header (302 redirect)
                match = re.search(r'Location:\s*(\S+)',
                                  result.stdout, re.IGNORECASE)
                if match:
                    url = match.group(1).strip()
                    if 'judiciary.hk' in url:
                        return url

                # Get body for meta-refresh redirect
                result2 = subprocess.run(
                    ['curl', '-s', '--connect-timeout', '10', self.PROBE_URL],
                    capture_output=True, text=True, timeout=15
                )
                body = result2.stdout
                # Parse meta-refresh: content="1; URL=https://..."
                match = re.search(
                    r'URL=(https?://[^\s"\'<>]+)',
                    body, re.IGNORECASE
                )
                if match:
                    return match.group(1)

            except Exception as e:
                logger.debug(f"Get portal URL attempt {attempt+1}: {e}")
            time.sleep(2)
        return None

    def _extract_redirect_url_param(self, portal_url: str) -> str:
        """Extract the RedirectUrl parameter from the portal URL."""
        parsed = urllib.parse.urlparse(portal_url)
        params = urllib.parse.parse_qs(parsed.query)
        redirect_url = params.get('RedirectUrl', [self.PROBE_URL])[0]
        return redirect_url

    def handle(self) -> bool:
        """Handle the JudWiFi captive portal."""
        logger.info("Handling JudWiFi captive portal...")

        # Step 1: Get the portal URL (from meta-refresh or Location header)
        portal_url = self._get_portal_url()

        if portal_url:
            logger.info(f"Portal URL: {portal_url[:100]}")
            redirect_url = self._extract_redirect_url_param(portal_url)
        else:
            # No redirect found -- try the known login page directly
            portal_url = self.LOGIN_PAGE_URL
            redirect_url = self.PROBE_URL
            logger.info(f"No redirect found, using {portal_url}")

        # Step 2: Get a session cookie by visiting the login page
        cookie_file = tempfile.mktemp(prefix='judwifi_cookie_', suffix='.txt')
        try:
            login_page_url = f"{self.LOGIN_PAGE_URL}?RedirectUrl={urllib.parse.quote(redirect_url, safe='')}"
            logger.info(f"Fetching login page: {login_page_url[:80]}")
            subprocess.run(
                ['curl', '-s', '--connect-timeout', '10', '-k',
                 '-c', cookie_file,
                 login_page_url],
                capture_output=True, text=True, timeout=15
            )

            # Step 3: POST the accept form with checkbox=on (required)
            post_data = urllib.parse.urlencode({
                'username': '',
                'password': '',
                'RedirectUrl': redirect_url,
                'anonymous': 'ENABLE',
                'anonymousurl': '',
                'checkbox': 'on',
                'checkbox1': 'on',
                'accesscode': '',
            })

            logger.info(f"Submitting accept to {self.LOGIN_URL}")
            result = subprocess.run(
                ['curl', '-s', '--connect-timeout', '10', '-k',
                 '-b', cookie_file, '-c', cookie_file,
                 '-X', 'POST',
                 '-H', 'Content-Type: application/x-www-form-urlencoded',
                 '-H', f'Referer: {login_page_url}',
                 '-d', post_data,
                 self.LOGIN_URL],
                capture_output=True, text=True, timeout=20
            )
            logger.debug(f"Accept response: {result.stdout[:200]}")

        except Exception as e:
            logger.error(f"Accept POST failed: {e}")
            return False
        finally:
            if os.path.exists(cookie_file):
                os.unlink(cookie_file)

        # Step 4: Verify connectivity (provisioning can take a few seconds)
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
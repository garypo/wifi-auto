#!/usr/bin/env python3
"""
Portal Debug / Hotspot Onboarding Tool

Assists in writing captive-portal handling scripts for NEW hotspots on
remote machines (typically reached via SSH):

  capture   Connects to the target hotspot, drives its captive portal in
            headless Chrome, saves the page image + source for analysis,
            then RESTORES the original Internet connection so the machine
            becomes reachable again.

  apply     Connects to the target hotspot and runs a (possibly amended)
            handler against the live portal. Success: stays connected
            (Internet works, SSH is unaffected). Failure: saves fresh
            artifacts of the portal for analysis, then restores.

  restore   Manual safety door: reconnects a known-good hotspot / wired
            route after an interrupted iteration.

Because connecting to the target hotspot kills the SSH transport through
it, run this tool DETACHED (nohup / tmux / systemd-run) with a log file:

    sudo nohup python3 portal_debug.py capture --hotspot "NewSSID" \
        > /tmp/portal_debug.log 2>&1 &

While this tool runs, the wifi-auto daemon stands down (a lock file is
written) and resumes automatically when the tool finishes.
"""

import argparse
import json
import logging
import os
import re
import subprocess
import sys
import time
import urllib.error
import urllib.request
from datetime import datetime
from typing import Optional

# Add project directory to path
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

import yaml
from main import DEBUG_LOCK_PATH
from scanner import WifiScanner, WifiNetwork
from connector import WifiConnector
from connectivity import ConnectivityChecker
from netmgr import NetworkManager
from handlers.base import get_handler, list_handlers, NoRedirectHandler

logger = logging.getLogger("portal-debug")

PROJECT_DIR = os.path.dirname(os.path.abspath(__file__))
ARTIFACT_ROOT = "/var/lib/wifi-auto/portal_debug"
STATUS_PATH = "/run/wifi-auto/portal_debug.status"

PROBE_URLS = [
    "http://connectivitycheck.gstatic.com/generate_204",
    "http://1.1.1.1/",
    "http://neverssl.com/",
]

USER_AGENT = ("Mozilla/5.0 (X11; Linux x86_64; rv:120.0) "
              "Gecko/20100101 Firefox/120.0")


# ---------------------------------------------------------------------------
# Config / handler loading
# ---------------------------------------------------------------------------

def load_config(config_path: Optional[str]) -> dict:
    """Load config from an explicit path or the usual defaults."""
    candidates = [config_path,
                  "/opt/wifi-auto/config.yaml",
                  os.path.join(PROJECT_DIR, "config.yaml"),
                  "config.yaml"]
    for p in candidates:
        if p and os.path.exists(p):
            with open(p, 'r') as f:
                return yaml.safe_load(f) or {}
    return {}


def load_handlers():
    """Dynamically import all portal handler modules."""
    import importlib
    handler_dir = os.path.join(PROJECT_DIR, 'handlers')
    if os.path.isdir(handler_dir):
        for filename in os.listdir(handler_dir):
            if filename.endswith('.py') and filename not in \
                    ('__init__.py', 'base.py'):
                try:
                    importlib.import_module(f'handlers.{filename[:-3]}')
                except Exception as e:
                    logger.error(f"Failed to load handler {filename}: {e}")
    return list_handlers()


def find_hotspot_config(config: dict, ssid: str) -> Optional[dict]:
    """Find a hotspot entry in config by SSID (psk/handler for restore)."""
    for h in config.get('hotspots', []):
        if h.get('ssid') == ssid:
            return h
    return None


# ---------------------------------------------------------------------------
# Portal location (HTTP only, no browser needed)
# ---------------------------------------------------------------------------

def find_portal_redirect(timeout: int = 10) -> Optional[str]:
    """
    Discover the captive portal redirect URL by making plain HTTP
    requests that a portal will intercept (30x redirect or meta refresh).
    """
    for url in PROBE_URLS:
        try:
            req = urllib.request.Request(url)
            req.add_header("User-Agent", USER_AGENT)
            opener = urllib.request.build_opener(NoRedirectHandler)
            opener.open(req, timeout=timeout)
        except urllib.error.HTTPError as e:
            if e.code in (301, 302, 303, 307, 308):
                location = e.headers.get("Location", "")
                if location:
                    logger.info(f"Portal redirect: {url} -> {location}")
                    return location
        except Exception as e:
            logger.debug(f"Portal probe {url}: {e}")

    # No redirect header: fetch a page and look for meta refresh
    for url in ("http://neverssl.com/", "http://example.com/"):
        try:
            req = urllib.request.Request(url)
            req.add_header("User-Agent", USER_AGENT)
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                body = resp.read(65536).decode('utf-8', errors='ignore')
            m = re.search(
                r'<meta[^>]+http-equiv=["\']?refresh["\']?[^>]+'
                r'content=["\']?\d+;\s*url=([^"\'>\s]+)', body, re.IGNORECASE)
            if m:
                found = m.group(1)
                if not found.startswith("http"):
                    found = "http://" + found
                logger.info(f"Meta refresh portal URL: {found}")
                return found
            if "<form" in body.lower() or "accept" in body.lower():
                logger.info(f"Probe page itself looks like a portal: {url}")
                return url
        except Exception as e:
            logger.debug(f"Meta refresh probe {url}: {e}")

    return None


# ---------------------------------------------------------------------------
# Headless Chrome capture (local copy of the wifi_hk handler plumbing so
# that this tool stays self-contained and never depends on handler guts)
# ---------------------------------------------------------------------------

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


class ChromeCaptor:
    """Start/stop headless Chrome and save page snapshots."""

    def __init__(self):
        self._proc = None

    @staticmethod
    def available() -> bool:
        try:
            import selenium  # noqa: F401
        except ImportError:
            return False
        driver = any(os.path.isfile(p) for p in CHROMEDRIVER_PATHS)
        browser = any(os.path.isfile(p) for p in CHROME_BINARY_PATHS)
        return driver and browser

    def start(self):
        from selenium import webdriver
        from selenium.webdriver.chrome.options import Options
        from selenium.webdriver.chrome.service import Service

        driver = next((p for p in CHROMEDRIVER_PATHS
                       if os.path.isfile(p) and os.access(p, os.X_OK)), None)
        browser = next((p for p in CHROME_BINARY_PATHS if os.path.isfile(p)),
                       None)
        if not driver or not browser:
            raise RuntimeError("chromedriver / chromium binary not found")

        self._proc = subprocess.Popen(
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

    def stop(self, browser=None):
        if browser:
            try:
                browser.quit()
            except Exception:
                pass
        if self._proc:
            try:
                self._proc.terminate()
                self._proc.wait(timeout=5)
            except Exception:
                try:
                    self._proc.kill()
                except Exception:
                    pass
            self._proc = None


def _save_controls_inventory(browser, outdir: str, tag: str) -> Optional[str]:
    """Dump every clickable element (link/button/input) with selectors."""
    js = """
      var out = [];
      document.querySelectorAll('a, button, input, [role="button"]').forEach(
        function(e) {
          var r = e.getBoundingClientRect();
          out.push({
            tag: e.tagName.toLowerCase(),
            id: e.id || '',
            cls: String(e.className || ''),
            type: e.getAttribute('type') || '',
            name: e.getAttribute('name') || '',
            text: ((e.innerText || e.value || '') + '').trim().slice(0, 100),
            href: e.href || '',
            onclick: e.getAttribute('onclick') || '',
            x: Math.round(r.x), y: Math.round(r.y),
            w: Math.round(r.width), h: Math.round(r.height)
          });
        });
      return out;
    """
    try:
        controls = browser.execute_script(js)
        fname = f"controls_{tag}.json"
        with open(os.path.join(outdir, fname), 'w', encoding='utf-8') as f:
            json.dump(controls, f, indent=2, ensure_ascii=False)
        return fname
    except Exception as e:
        logger.debug(f"Controls inventory failed: {e}")
        return None


def _fullpage_screenshot(browser, path: str) -> bool:
    """Screenshot the whole page by resizing the window to content size."""
    try:
        height = browser.execute_script(
            "return Math.max(document.body.scrollHeight, "
            "document.documentElement.scrollHeight, 900)")
        width = browser.execute_script(
            "return Math.max(document.body.scrollWidth, "
            "document.documentElement.scrollWidth, 1440)")
        browser.set_window_size(min(width, 6000), min(height, 12000))
        time.sleep(1)
        return browser.save_screenshot(path)
    except Exception as e:
        logger.debug(f"Full-page screenshot fallback: {e}")
        try:
            return browser.save_screenshot(path)
        except Exception:
            return False


def save_portal_snapshots(browser, outdir: str, portal_url: str,
                          tag: str = '', second_delay: float = 5.0) -> list:
    """
    Navigate to the portal URL in headless Chrome and save screenshot,
    page source, cookies and iframe artifacts under outdir. Takes two
    snapshots: right after load, and again after a short delay (some
    portals auto-progress or JS-redirect between the two).
    Returns a list of snapshot summaries.
    """
    from selenium.webdriver.common.by import By

    def save_page(name: str) -> dict:
        info = {"tag": name}
        try:
            info["url"] = browser.current_url
        except Exception:
            info["url"] = "?"
        try:
            browser.save_screenshot(
                os.path.join(outdir, f"screenshot_{name}.png"))
            info["screenshot"] = f"screenshot_{name}.png"
        except Exception as e:
            logger.warning(f"Screenshot {name} failed: {e}")
        # Full-page view: resize to content so nothing is below the fold
        full = _fullpage_screenshot(
            browser, os.path.join(outdir, f"screenshot_{name}_full.png"))
        if full:
            info["screenshot_full"] = f"screenshot_{name}_full.png"
            try:
                browser.set_window_size(1440, 900)  # restore normal viewport
            except Exception:
                pass
        try:
            info["title"] = browser.title
            info["page_height"] = browser.execute_script(
                "return document.documentElement.scrollHeight")
        except Exception:
            pass
        controls = _save_controls_inventory(browser, outdir, name)
        if controls:
            info["controls"] = controls
        try:
            html = browser.execute_script(
                "return document.documentElement.outerHTML")
            fname = f"source_{name}.html"
            with open(os.path.join(outdir, fname), 'w',
                      encoding='utf-8') as f:
                f.write(html or "")
            info["source"] = fname
        except Exception as e:
            logger.warning(f"Page source {name} failed: {e}")
        try:
            with open(os.path.join(outdir, "cookies.json"), 'w') as f:
                json.dump(browser.get_cookies(), f, indent=2)
        except Exception:
            pass
        # Every iframe gets saved separately (login pages are often framed)
        try:
            frames = []
            root = browser.current_window_handle
            for i, elem in enumerate(browser.find_elements(By.TAG_NAME,
                                                           "iframe")):
                try:
                    src = elem.get_attribute("src") or ""
                    browser.switch_to.frame(elem)
                    body = browser.execute_script(
                        "return document.documentElement.outerHTML")
                    browser.switch_to.default_content()
                    browser.switch_to.window(root)
                    fname = f"iframe_{name}_{i}.html"
                    with open(os.path.join(outdir, fname), 'w',
                              encoding='utf-8') as f:
                        f.write(body)
                    frames.append({"index": i, "src": src, "file": fname})
                except Exception as e:
                    logger.debug(f"iframe {i} capture failed: {e}")
                    try:
                        browser.switch_to.default_content()
                        browser.switch_to.window(root)
                    except Exception:
                        pass
            info["iframes"] = frames
        except Exception:
            info["iframes"] = []
        logger.info(f"Saved portal snapshot '{name}' "
                    f"(url={info.get('url')})")
        return info

    snap_tag = tag or '1st'
    try:
        browser.get(portal_url)
    except Exception as e:
        # Page may still have loaded despite the timeout — check for artifacts
        logger.warning(f"Browser navigation issue (may still have loaded): {e}")

    snapshots = [save_page(snap_tag)]

    if second_delay > 0:
        time.sleep(second_delay)
        try:
            browser.refresh()
        except Exception:
            pass
        time.sleep(2)
        snapshots.append(save_page(f"{snap_tag}_later"))

    return snapshots


def http_only_snapshot(portal_url: str, outdir: str) -> list:
    """Fallback when Chrome/Selenium is unavailable: HTTP-only artifacts."""
    body = None
    url = portal_url
    try:
        req = urllib.request.Request(portal_url)
        req.add_header("User-Agent", USER_AGENT)
        with urllib.request.urlopen(req, timeout=15) as resp:
            body = resp.read(1024 * 1024).decode('utf-8', errors='ignore')
            url = resp.geturl()
    except Exception as e:
        logger.warning(f"HTTP-only fetch failed: {e}")
    if body:
        with open(os.path.join(outdir, "source_http.html"), 'w',
                  encoding='utf-8') as f:
            f.write(body)
    return [{"tag": "http", "url": url, "chrome": False}]


# ---------------------------------------------------------------------------
# The debugger
# ---------------------------------------------------------------------------

class PortalDebugger:
    def __init__(self, config: dict, lock_path: str = DEBUG_LOCK_PATH):
        self.config = config or {}
        self.lock_path = lock_path

        iface_cfg = config.get('interfaces', {})
        self.wifi_iface = iface_cfg.get('wifi', 'wlan0')
        self.wired_iface = iface_cfg.get('wired', 'eth0')
        self.prefer_wifi = iface_cfg.get('prefer_wifi', True)

        scan_cfg = config.get('scan', {})
        conn_cfg = config.get('connection', {})
        net_cfg = config.get('connectivity', {})

        self.scanner = WifiScanner(
            iface=self.wifi_iface,
            timeout=scan_cfg.get('scan_timeout', 30),
            signal_threshold=scan_cfg.get('signal_threshold', -85.0),
        )
        self.connector = WifiConnector(
            iface=self.wifi_iface,
            connect_timeout=conn_cfg.get('connect_timeout', 30),
            dhcp_timeout=conn_cfg.get('dhcp_timeout', 45),
        )
        self.checker = ConnectivityChecker(
            test_urls=net_cfg.get('test_urls'),
            dns_hosts=net_cfg.get('dns_test_hosts'),
            ping_hosts=net_cfg.get('ping_hosts'),
            ping_count=net_cfg.get('ping_count', 2),
            ping_timeout=net_cfg.get('ping_timeout', 3),
            test_timeout=net_cfg.get('test_timeout', 10),
            iface=self.wifi_iface,
        )
        self.netmgr = NetworkManager(
            wifi_iface=self.wifi_iface, wired_iface=self.wired_iface,
        )

    # -- lock / status ------------------------------------------------------

    def acquire_lock(self) -> bool:
        try:
            lock_dir = os.path.dirname(self.lock_path)
            if lock_dir:
                os.makedirs(lock_dir, exist_ok=True)
            with open(self.lock_path, 'w') as f:
                f.write(str(os.getpid()))
        except OSError as e:
            # Non-fatal: worst case the daemon won't know to stand down
            logger.warning(f"Could not write lock {self.lock_path}: {e}")
        return True

    def release_lock(self):
        try:
            os.remove(self.lock_path)
        except OSError:
            pass

    def write_status(self, result: str, detail: str = "", artifacts: str = ""):
        """Drop a status file so an SSH session can check outcome at a glance."""
        try:
            os.makedirs(os.path.dirname(STATUS_PATH), exist_ok=True)
            with open(STATUS_PATH, 'w') as f:
                json.dump({
                    "ts": datetime.now().isoformat(timespec='seconds'),
                    "command": getattr(self, "_current_cmd", ""),
                    "result": result,
                    "detail": detail,
                    "artifacts": artifacts,
                }, f, indent=2)
        except OSError as e:
            logger.debug(f"Could not write status file: {e}")

    # -- connection helpers ---------------------------------------------------

    def snapshot(self) -> dict:
        """Record the connection state so it can be restored later."""
        conn = self.connector.get_current_connection()
        snap = {
            'wifi_ssid': conn.get('ssid') if conn else None,
            'wifi_ip': self.connector.get_current_ip(),
            'gw_ip': self.netmgr.get_default_gateway(),
            'gw_iface': self.netmgr.get_default_iface(),
        }
        logger.info(f"Pre-state: wifi={snap['wifi_ssid']!r} "
                    f"ip={snap['wifi_ip']} default={snap['gw_ip']} "
                    f"via {snap['gw_iface']}")
        return snap

    def route_through_wifi(self) -> bool:
        """Make the WiFi interface the default route (like the daemon does)."""
        if not self.prefer_wifi:
            return True
        wifi_gw = self.netmgr.get_wifi_gateway()
        if wifi_gw:
            self.netmgr.remove_wired_gateway()
            return self.netmgr.set_wifi_as_default(wifi_gw)
        logger.warning("No WiFi gateway found for routing")
        return False

    @staticmethod
    def clean_ssid(ssid: str) -> str:
        """
        Normalise an SSID for fuzzy matching: drop zero-width/invisible
        characters (portals love ' Wi\\u200b-Fi.HK' style SSIDs), strip
        surrounding whitespace, casefold.
        """
        invisible = {'​', '‌', '‍', '⁠', '﻿',
                     ' ', ' ', ' '}
        return ''.join(
            ch for ch in (ssid or '') if ch not in invisible
        ).strip().casefold()

    def find_network(self, ssid: str, attempts: int = 3,
                     fuzzy: bool = False) -> Optional[WifiNetwork]:
        """Scan and locate the target SSID (radios and portals can be slow)."""
        for i in range(attempts):
            networks = self.scanner.scan()
            for net in networks:
                if net.ssid == ssid:
                    return net
            if fuzzy:
                target = self.clean_ssid(ssid)
                matches = [(net.signal, net) for net in networks
                           if self.clean_ssid(net.ssid) == target]
                if matches:
                    matches.sort(key=lambda m: -m[0])
                    if matches[0][1].ssid != ssid:
                        logger.info(f"Fuzzy match for '{ssid}' -> "
                                    f"{matches[0][1].ssid!r}")
                    return matches[0][1]
            if i < attempts - 1:
                logger.info(f"'{ssid}' not in scan (attempt {i + 1}/"
                            f"{attempts}), retrying...")
                time.sleep(5)
        logger.error(f"Target hotspot '{ssid}' not found in scan")
        return None

    def connect_and_route(self, ssid: str, psk: str = "",
                          hidden: bool = False, fuzzy: bool = False) -> bool:
        net = self.find_network(ssid, fuzzy=fuzzy)
        if not net:
            return False
        if not self.connector.connect(net, psk=psk, hidden=hidden):
            return False
        return self.route_through_wifi()

    def has_internet_after(self, settle: float = 3) -> bool:
        time.sleep(settle)
        return self.checker.has_internet()

    # -- handler ------------------------------------------------------------

    def run_handler(self, handler_name: str, ssid: str) -> bool:
        handler = get_handler(handler_name)
        if not handler:
            logger.error(f"Handler '{handler_name}' not found. "
                         f"Available: {list_handlers()}")
            return False
        logger.info(f"Running portal handler '{handler_name}' "
                    f"for '{ssid}'...")
        try:
            return bool(handler.handle())
        except Exception as e:
            logger.error(f"Handler '{handler_name}' raised: {e}",
                         exc_info=True)
            return False

    def capture_handler_outcome(self, outdir: str, ssid: str, snap: dict,
                                handler_name: str) -> bool:
        """
        Run a handler, record success/failure, and on failure save a
        snapshot of the portal's current state (which shows what the
        amended script still gets wrong).
        """
        sub = os.path.join(outdir, "handler_run")
        os.makedirs(sub, exist_ok=True)
        hr = self.run_handler(handler_name, ssid)
        with open(os.path.join(sub, "handler_result.txt"), 'w') as f:
            f.write("SUCCESS\n" if hr else "FAILED\n")
        if not hr:
            logger.info("Handler failed — capturing post-failure portal "
                        "state for analysis")
            redirect = find_portal_redirect()
            url = redirect or PROBE_URLS[-1]
            captor = ChromeCaptor()
            try:
                if captor.available():
                    save_portal_snapshots(captor.start(), sub, url,
                                          tag="post", second_delay=3)
                else:
                    http_only_snapshot(url, sub)
            except Exception as e:
                logger.warning(f"Post-failure capture failed: {e}")
            finally:
                captor.stop()
        self.write_meta(sub, ssid, snap,
                        {"handler": handler_name, "handler_result": hr})
        return hr

    # -- restore --------------------------------------------------------------

    def restore(self, snap: dict) -> bool:
        """
        Restore the pre-state connection so the machine becomes reachable
        again. Order: original WiFi -> wired route -> configured hotspots.
        """
        logger.info("=== Restoring original connectivity ===")
        restored = False

        # 1) The hotspot that was providing Internet before
        if snap.get('wifi_ssid'):
            cfg = find_hotspot_config(self.config, snap['wifi_ssid']) or {}
            try:
                current = self.connector.current_ssid
                if current and current != snap['wifi_ssid']:
                    self.connector.disconnect()
                    time.sleep(2)

                if self.connect_and_route(snap['wifi_ssid'],
                                          cfg.get('psk', ''),
                                          cfg.get('hidden', False)):
                    # Re-run its portal handler if one is configured and
                    # the portal did not open by itself
                    if cfg.get('handler') and not \
                            self.has_internet_after(settle=2):
                        self.run_handler(cfg['handler'], snap['wifi_ssid'])
                    # If the default route was originally wired, wiring
                    # wins again after the WiFi association
                    if snap.get('gw_iface') and \
                            snap['gw_iface'] != self.wifi_iface:
                        logger.info("Original default route was wired; "
                                    "making wired primary again...")
                        self.netmgr.restore_wired_gateway()
                    restored = self.has_internet_after()
                else:
                    logger.warning(f"Could not reconnect to original "
                                   f"hotspot '{snap['wifi_ssid']}'")
            except Exception as e:
                logger.error(f"Restore via original hotspot failed: {e}",
                             exc_info=True)

        # 2) If there was no (or a failed) WiFi path: wired fallback
        if not restored and snap.get('gw_ip') and \
                snap.get('gw_iface') == self.wired_iface:
            logger.info("Falling back to wired route...")
            try:
                if self.connector.current_ssid:
                    self.connector.disconnect()
                restored = self.netmgr.restore_wired_gateway() and \
                    self.has_internet_after()
            except Exception as e:
                logger.warning(f"Wired fallback failed: {e}")

        # 3) Last resort: configured hotspots in priority order
        if not restored:
            hotspots = sorted(self.config.get('hotspots', []),
                              key=lambda h: h.get('priority', 999))
            for h in hotspots:
                if h.get('ssid') == snap.get('wifi_ssid'):
                    continue  # already tried
                logger.info(f"Last-resort fallback: trying '{h['ssid']}'...")
                try:
                    if self.connect_and_route(h['ssid'], h.get('psk', ''),
                                              h.get('hidden', False)):
                        if h.get('handler') and not \
                                self.has_internet_after(settle=2):
                            self.run_handler(h['handler'], h['ssid'])
                        if self.has_internet_after():
                            restored = True
                            break
                        self.connector.disconnect()
                except Exception as e:
                    logger.warning(f"Fallback '{h['ssid']}' failed: {e}")

        # Final verification so "reconnect in a minute" is reliable
        if restored or not snap.get('wifi_ssid') and not snap.get('gw_ip'):
            for _ in range(2):
                if self.has_internet_after():
                    restored = True
                    break

        if restored:
            logger.info("Internet connection RESTORED "
                        "(SSH should be reachable again)")
        else:
            logger.error("Could NOT verify Internet after restore — use "
                         "console access or 'portal_debug.py restore'")
        return restored

    # -- artifacts ------------------------------------------------------------

    def make_artifact_dir(self, ssid: str) -> str:
        slug = re.sub(r'[^\w\-.]', '_', ssid) or 'unconfigured'
        outdir = os.path.join(
            ARTIFACT_ROOT, slug, datetime.now().strftime('%Y%m%d-%H%M%S'))
        os.makedirs(outdir, exist_ok=True)
        return outdir

    def write_meta(self, outdir: str, ssid: str, snap: dict,
                   extra: dict = None, redirect: Optional[str] = None,
                   chrome: Optional[bool] = None):
        meta = {
            "timestamp": datetime.now().isoformat(timespec='seconds'),
            "ssid": ssid,
            "wifi_ip": self.connector.get_current_ip(),
            "portal_redirect_url": redirect,
            "chrome_capture": chrome,
            "pre_state": snap,
        }
        if extra:
            meta.update(extra)
        try:
            with open(os.path.join(outdir, "meta.json"), 'w') as f:
                json.dump(meta, f, indent=2)
        except OSError as e:
            logger.warning(f"Could not write meta.json: {e}")

    def capture_artifacts(self, outdir: str, ssid: str, snap: dict) -> dict:
        """Discover the portal and save page image + source (passive)."""
        result = {}
        redirect = find_portal_redirect()
        result["redirect_url"] = redirect
        if not redirect:
            logger.warning("No captive portal redirect detected (open "
                           "access, or portal mechanism not HTTP-based)")
        with open(os.path.join(outdir, "redirect_url.txt"), 'w') as f:
            f.write((redirect or "NONE") + "\n")

        portal_url = redirect or PROBE_URLS[-1]
        captor = ChromeCaptor()
        chrome = captor.available()
        if not chrome:
            logger.warning("Chrome/Selenium unavailable — HTTP-only "
                           "artifacts (no screenshot)")
        try:
            if chrome:
                result["snapshots"] = save_portal_snapshots(
                    captor.start(), outdir, portal_url,
                    second_delay=5)
            else:
                result["snapshots"] = http_only_snapshot(portal_url, outdir)
        except Exception as e:
            logger.error(f"Browser capture failed: {e}", exc_info=True)
        finally:
            captor.stop()

        self.write_meta(outdir, ssid, snap, extra=result,
                        redirect=redirect, chrome=chrome)
        return result


# ---------------------------------------------------------------------------
# Sub-command flows
# ---------------------------------------------------------------------------

def cmd_capture(debugger: PortalDebugger, args) -> int:
    try:
        if os.path.exists(args.lock_path):
            logger.warning(f"Another run owns the lock {args.lock_path}. "
                           f"Aborting.")
            return 2
        debugger.acquire_lock()
        debugger._current_cmd = "capture"
        debugger.write_status("running", detail=f"capture {args.hotspot}")

        snap = debugger.snapshot()
        try:
            portal_cfg = find_hotspot_config(debugger.config,
                                             args.hotspot) or {}
            psk = args.psk if args.psk is not None else \
                portal_cfg.get('psk', '')

            if not debugger.connect_and_route(args.hotspot, psk,
                                              args.hidden, fuzzy=args.fuzzy):
                logger.error(f"Could not connect to '{args.hotspot}'")
                debugger.write_status("failed",
                                      detail=f"could not connect to "
                                      f"'{args.hotspot}'")
                return 1

            outdir = debugger.make_artifact_dir(args.hotspot)
            logger.info(f"Artifacts will be saved to: {outdir}")
            result = debugger.capture_artifacts(outdir, args.hotspot, snap)

            if args.handler:
                hr = debugger.capture_handler_outcome(
                    outdir, args.hotspot, snap, args.handler)
                result["handler_result"] = hr

            debugger.write_status(
                "done", detail=f"capture of '{args.hotspot}' finished",
                artifacts=outdir)
            print(f"\n=== Capture complete ===\nArtifacts: {outdir}")
            return 0
        finally:
            # ALWAYS restore connectivity and free the daemon, even on error
            debugger.restore(snap)
    except Exception as e:
        logger.error(f"Capture failed: {e}", exc_info=True)
        try:
            debugger.write_status("failed", detail=str(e))
        except Exception:
            pass
        return 1
    finally:
        debugger.release_lock()


def cmd_apply(debugger: PortalDebugger, args) -> int:
    if os.path.exists(args.lock_path):
        logger.warning(f"Another run owns the lock {args.lock_path}. "
                       f"Aborting.")
        return 2
    debugger.acquire_lock()
    debugger._current_cmd = "apply"
    debugger.write_status("running", detail=f"apply {args.hotspot}")

    success = False          # True => keep the new connection
    must_restore = [True]    # restore unless everything succeeded

    try:
        snap = debugger.snapshot()
        try:
            portal_cfg = find_hotspot_config(debugger.config,
                                             args.hotspot) or {}
            psk = args.psk if args.psk is not None else \
                portal_cfg.get('psk', '')
            handler_name = args.handler or portal_cfg.get('handler')

            if not debugger.connect_and_route(args.hotspot, psk,
                                              args.hidden, fuzzy=args.fuzzy):
                logger.error(f"Could not connect to '{args.hotspot}'")
                debugger.write_status("failed", detail="could not connect")
                return 1

            success = debugger.has_internet_after()
            if success:
                logger.info("Open access — Internet available without "
                            "portal handling")
            elif handler_name:
                success = debugger.run_handler(handler_name, args.hotspot)
                if success:
                    success = debugger.has_internet_after()

            if success:
                must_restore[0] = False
                logger.info(f"SUCCESS — staying connected to "
                            f"'{args.hotspot}'. Add it to config.yaml "
                            f"and restart wifi-auto when ready.")
                debugger.write_status(
                    "done", detail=f"handler works on '{args.hotspot}'")
                return 0

            # Failure: capture the portal's current state, then restore
            logger.error("Handler did not produce Internet connectivity")
            try:
                outdir = debugger.make_artifact_dir(args.hotspot)
                redirect = find_portal_redirect()
                url = redirect or PROBE_URLS[-1]
                captor = ChromeCaptor()
                chrome = captor.available()
                try:
                    if chrome:
                        save_portal_snapshots(captor.start(), outdir, url,
                                              tag='fail', second_delay=3)
                    else:
                        http_only_snapshot(url, outdir)
                finally:
                    captor.stop()
                debugger.write_meta(outdir, args.hotspot, snap,
                                    extra={"handler": handler_name,
                                           "context": "apply_failed"},
                                    redirect=redirect, chrome=chrome)
                print(f"\n=== Handler FAILED — artifacts at {outdir} ===")
            except Exception as e:
                logger.warning(f"Failure capture failed: {e}")
            debugger.write_status(
                "failed", detail=f"handler failed on '{args.hotspot}'")
            return 1
        finally:
            # Success keeps the new connection; failure restores the old one
            if must_restore[0]:
                debugger.restore(snap)
    except Exception as e:
        logger.error(f"Apply failed: {e}", exc_info=True)
        try:
            debugger.write_status("failed", detail=str(e))
        except Exception:
            pass
        return 1
    finally:
        debugger.release_lock()


def cmd_restore(debugger: PortalDebugger, args) -> int:
    if os.path.exists(args.lock_path):
        logger.warning(f"Another run owns the lock {args.lock_path}. "
                       f"Aborting.")
        return 2
    debugger.acquire_lock()
    debugger._current_cmd = "restore"
    try:
        snap = debugger.snapshot()
        if args.ssid:
            snap = {
                "wifi_ssid": args.ssid,
                "wifi_ip": None,
                "gw_ip": snap.get('gw_ip'),
                "gw_iface": snap.get('gw_iface'),
            }
            # Register an ad-hoc hotspot so restore() can find handler/psk
            if find_hotspot_config(debugger.config, args.ssid) is None:
                debugger.config.setdefault('hotspots', []).append(
                    {"ssid": args.ssid, "priority": 1,
                     "handler": args.handler})
        ok = debugger.restore(snap)
        debugger.write_status("done" if ok else "failed",
                              detail="manual restore")
        return 0 if ok else 1
    finally:
        debugger.release_lock()


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------

def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Captive portal debugging tool for new hotspots",
        formatter_class=argparse.ArgumentDefaultsHelpFormatter,
    )
    parser.add_argument('-v', '--verbose', action='store_true',
                        help='Debug-level logging')
    common = argparse.ArgumentParser(add_help=False)
    common.add_argument('-c', '--config', default=None,
                        help='Path to config.yaml')
    common.add_argument('--lock-path', default=DEBUG_LOCK_PATH,
                        help='Daemon stand-down lock file')
    sub = parser.add_subparsers(dest='cmd', required=True)

    # capture -----------------------------------------------------------
    p = sub.add_parser('capture', parents=[common],
                       help='Connect to the target hotspot, capture the '
                            'portal page, then restore connectivity')
    p.add_argument('--hotspot', required=True, help='SSID to connect to')
    p.add_argument('--psk', default=None,
                   help='WiFi password (omit for open networks; also '
                        'looked up in config.yaml by SSID)')
    p.add_argument('--hidden', action='store_true',
                   help='Target SSID is hidden')
    p.add_argument('--handler', default=None, metavar='NAME',
                   help='After capturing, also run this portal handler '
                        'against the live portal (post-failure state is '
                        'captured automatically if it fails)')
    p.add_argument('--fuzzy', action='store_true',
                   help='Match target SSID ignoring zero-width/invisible '
                        'characters, surrounding whitespace and case')

    # apply ---------------------------------------------------------------
    p = sub.add_parser('apply', parents=[common],
                       help='Connect and run the (amended) handler; stay '
                            'connected on success, capture + restore on '
                            'failure')
    p.add_argument('--hotspot', required=True, help='SSID to connect to')
    p.add_argument('--psk', default=None,
                   help='WiFi password (open network if omitted)')
    p.add_argument('--hidden', action='store_true',
                   help='Target SSID is hidden')
    p.add_argument('--handler', default=None, metavar='NAME',
                   help='Handler to run (defaults to the one configured '
                        'for this SSID)')
    p.add_argument('--fuzzy', action='store_true',
                   help='Match target SSID ignoring zero-width/invisible '
                        'characters, surrounding whitespace and case')

    # restore ---------------------------------------------------------------
    p = sub.add_parser('restore', parents=[common],
                       help='Manually reconnect a known-good connection')
    p.add_argument('--ssid', default=None,
                   help='Specific hotspot to restore; defaults to trying '
                        'configured hotspots in priority order')
    p.add_argument('--handler', default=None, metavar='NAME',
                   help='Handler to pair with --ssid when the hotspot is '
                        'not in config.yaml')

    return parser


def main() -> int:
    args = build_parser().parse_args()
    logging.basicConfig(
        level=logging.DEBUG if args.verbose else logging.INFO,
        format='%(asctime)s [%(levelname)s] %(name)s: %(message)s')

    config = load_config(args.config)
    load_handlers()
    debugger = PortalDebugger(config, lock_path=args.lock_path)

    if args.cmd == 'capture':
        return cmd_capture(debugger, args)
    if args.cmd == 'apply':
        return cmd_apply(debugger, args)
    if args.cmd == 'restore':
        return cmd_restore(debugger, args)
    return 2


if __name__ == '__main__':
    sys.exit(main())
